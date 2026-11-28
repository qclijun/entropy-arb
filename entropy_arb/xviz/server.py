"""Read-only local web service for browsing cross-venue spread-reversion backtests.

Serves the static terminal page and JSON built by `views`; pair detail is
recomputed in a worker thread with the shared `backtest_pair`. No path here
writes to an exchange, `logs/xbooks/` or any service.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path
from dataclasses import asdict
from typing import Any, Mapping, Optional

from aiohttp import web

from entropy_arb.cross import sim, store
from entropy_arb.cross.backtest import FEES_PATH, PairReplay, backtest_pair, replay_pair
from entropy_arb.cross.quotes import (
    DEFAULT_DATA_ROOT,
    ROOT,
    cache_dir_for,
    day_start_ts,
    load_quotes,
    normalize_days,
    warmup_start_ts,
)

from . import guard, views
from .freezes import FREEZES_DIR, TARGET_HOURS, FreezeError, Freezes, current_fees
from .health import HEALTH_CACHE, scan_day
from .live import Live
from .reruns import XBACKTEST, Busy, Reruns, cli_args

HOST = "127.0.0.1"   # loopback only: the page has no login
PORT = 8765
RUNS_DIR = ROOT / "logs" / "xviz" / "runs"
STATIC_DIR = Path(__file__).resolve().parent / "static"
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

KEEPALIVE_S = 30
RUNS_KEY = web.AppKey("runs_dir", Path)
DATA_KEY = web.AppKey("data_root", Path)
SUBS_KEY: web.AppKey[set[Any]] = web.AppKey("subscribers")
RERUNS_KEY = web.AppKey("reruns", Reruns)
LIVE_KEY = web.AppKey("live", Live)
FREEZES_KEY = web.AppKey("freezes", Freezes)
HEALTH_KEY = web.AppKey("health_cache", Path)


@lru_cache(maxsize=8)
def _read_json(path: Path, mtime_ns: int) -> dict[str, Any]:
    """Parsed result JSON, reused until the file changes (callers must not mutate it)."""
    return json.loads(path.read_text())


def load_run(runs_dir: Path, run_id: str) -> dict[str, Any]:
    if not _RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=f"bad run id {run_id!r}")
    path = runs_dir / run_id / "result.json"
    if not path.is_file():
        raise web.HTTPNotFound(text=f"no run {run_id!r}")
    return _read_json(path, path.stat().st_mtime_ns)


def list_runs(runs_dir: Path) -> list[dict[str, Any]]:
    """Run metadata, newest first."""
    out = []
    for path in runs_dir.glob("*/result.json"):
        run_id = path.parent.name
        if not _RUN_ID.fullmatch(run_id):
            continue
        res = load_run(runs_dir, run_id)
        out.append({"id": run_id, "generated_at": res["generated_at"], "days": res["days"],
                    "params": res["params"], "summary": res["summary"]})
    out.sort(key=lambda r: r["generated_at"], reverse=True)
    return out


def tuning(run: Mapping[str, Any], raw: Mapping[str, str]) -> tuple[sim.Params, float]:
    """The run's params and primary entry with the user's overrides applied and guard-checked."""
    rp = run["params"]
    p = guard.parse(raw, views.params_from(rp))
    entry = guard.parse_entries(raw["entry"])[0] if raw.get("entry") else float(rp["primary_entry"])
    if any(raw.get(k) not in (None, "") for k in (*guard.FIELDS, "entry")):
        guard.check(p, [entry], float(rp["depth_usd"]))
    return p, entry


def _replay(run: Mapping[str, Any], row: Mapping[str, Any], p: sim.Params, entry: float,
            live: Optional[Live] = None) -> PairReplay:
    """Replay with the run's days; today's quotes come from the live hot zone when it was built
    at the same notional / max_age_ms (otherwise both legs' CSVs are re-read, the hot zone untouched)."""
    root, warm = Path(run["data_root"]), bool(run["params"]["warmup"])
    days = normalize_days(run["days"])
    hot = live.day if live is not None and live.usable_for(root, p) else None
    rep: Optional[PairReplay]
    if live is None or hot not in days or (days == [hot] and warm and p.window > live.p.window):
        rep = backtest_pair(root, days, row["symbol"], row["a"], row["b"], row["fee_rt"],
                            [entry], p, cache_dir=cache_dir_for(root), warmup=warm)
    else:
        assert hot is not None
        past = [d for d in days if d != hot]
        since = day_start_ts(hot) - (p.window if warm and not past else 0)
        legs = []
        for m in (row["a"], row["b"]):
            q = load_quotes(root, past, m, p, cache_dir=cache_dir_for(root), warmup=warm) if past else {}
            q.update(live.leg_quotes(m, since))
            legs.append(q)
        rep = replay_pair(row["symbol"], row["a"], row["b"], legs[0], legs[1], row["fee_rt"], [entry], p,
                          start_ts=warmup_start_ts(days, p, warm))
    if rep is None:
        raise web.HTTPNotFound(text=f"pair {row['id']!r} has no overlapping ticks")
    return rep


def compute_pair(run: Mapping[str, Any], pair_id: str, p: Optional[sim.Params] = None,
                 entry: Optional[float] = None, live: Optional[Live] = None) -> dict[str, Any]:
    """Replay one ranked pair with the run's days and fees, under `p`/`entry` (default: the run's),
    beside the run's own parameters for comparison."""
    row = next((r for r in run["rows"] if r["id"] == pair_id), None)
    if row is None:
        raise web.HTTPNotFound(text=f"pair {pair_id!r} not in run")
    base, base_entry = views.params_from(run["params"]), float(run["params"]["primary_entry"])
    p, entry = p or base, base_entry if entry is None else entry
    detail = views.pair_detail(_replay(run, row, p, entry, live), entry, p)
    if (p, entry) == (base, base_entry):
        base_kpi = detail["kpi"]
    else:
        b = _replay(run, row, base, base_entry, live)
        base_kpi = views.kpis(b.rounds[base_entry], b.stats["hours"], base)
    return {**detail, "days": run["days"], "tuned": (p, entry) != (base, base_entry),
            "params": {**asdict(p), "entry": entry},
            "baseline": {"params": {**asdict(base), "entry": base_entry}, "kpi": base_kpi}}


def depth_cap(data_root: Path) -> float:
    """Collector depth cap (`depth_usd`) of the latest recorded day."""
    days = store.days(data_root)
    if not days:
        raise web.HTTPServiceUnavailable(text=f"no recorded days under {data_root}")
    return float(store.read_manifest(data_root, days[-1])[0]["depth_usd"])


def _json(payload: Any) -> web.Response:
    resp = web.json_response(payload, dumps=lambda o: json.dumps(o, allow_nan=False))
    resp.enable_compression()
    return resp


async def index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def get_runs(req: web.Request) -> web.Response:
    return _json(await asyncio.to_thread(list_runs, req.app[RUNS_KEY]))


async def get_run(req: web.Request) -> web.Response:
    run_id = req.match_info["id"]
    run = await asyncio.to_thread(load_run, req.app[RUNS_KEY], run_id)
    return _json({"id": run_id, "generated_at": run["generated_at"], "days": run["days"],
                  "params": run["params"], "summary": run["summary"],
                  "rows": views.ranking(run)})


async def get_pair(req: web.Request) -> web.Response:
    run_id, pair_id = req.query.get("run"), req.query.get("pair")
    if not run_id or not pair_id:
        raise web.HTTPBadRequest(text="need ?run=<id>&pair=<a~b>")
    run = await asyncio.to_thread(load_run, req.app[RUNS_KEY], run_id)
    try:
        p, entry = tuning(run, req.query)
    except guard.ParamError as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    return _json(await asyncio.to_thread(compute_pair, run, pair_id, p, entry, req.app[LIVE_KEY]))


async def get_live(req: web.Request) -> web.Response:
    return _json(req.app[LIVE_KEY].snapshot(time.time()))


async def post_run(req: web.Request) -> web.Response:
    """Start a full rerun with one global parameter set (400 on guard failure, 409 when busy)."""
    try:
        body = await req.json()
    except ValueError:
        raise web.HTTPBadRequest(text="body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="body must be a JSON object")
    depth = await asyncio.to_thread(depth_cap, req.app[DATA_KEY])
    try:
        p = guard.parse(body, sim.Params())
        entries = guard.parse_entries(body.get("entry", "15,25"))
        last = guard.num("last", body["last"], int) if body.get("last") not in (None, "") else None
        if last is not None and last < 1:
            raise guard.ParamError("last 必须 >= 1")
        guard.check(p, entries, depth)
    except guard.ParamError as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    params = {**asdict(p), "entries": entries, "last": last}
    try:
        job = await req.app[RERUNS_KEY].start(cli_args(p, entries, last), params)
    except Busy as e:
        raise web.HTTPConflict(text=str(e)) from None
    return _json(job.snapshot())


async def delete_run(req: web.Request) -> web.Response:
    if not req.app[RERUNS_KEY].cancel(req.match_info["id"]):
        raise web.HTTPNotFound(text="no such running rerun")
    return _json({"cancelling": req.match_info["id"]})


def publish(app: web.Application, event: str, data: dict[str, Any]) -> None:
    for q in app[SUBS_KEY]:
        try:
            q.put_nowait((event, data))
        except asyncio.QueueFull:
            pass   # a stalled browser misses lines; the next snapshot catches it up


async def events(req: web.Request) -> web.StreamResponse:
    """SSE: rerun snapshot on connect, then rerun progress lines, with a 30 s keepalive comment."""
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(req)
    q: asyncio.Queue[Optional[tuple[str, dict[str, Any]]]] = asyncio.Queue(maxsize=2000)
    req.app[SUBS_KEY].add(q)
    try:
        q.put_nowait(("live", req.app[LIVE_KEY].snapshot(time.time())))
        job = req.app[RERUNS_KEY].job
        if job is not None:
            q.put_nowait(("rerun", job.snapshot()))
        loop = asyncio.get_running_loop()
        next_ka = loop.time() + KEEPALIVE_S
        while True:
            try:   # keepalive on a fixed 30 s cadence, whether or not events are flowing
                item = await asyncio.wait_for(q.get(), max(0.0, next_ka - loop.time()))
            except asyncio.TimeoutError:
                await resp.write(b": keepalive\n\n")
                next_ka = loop.time() + KEEPALIVE_S
                continue
            if item is None:
                break
            await resp.write(f"event: {item[0]}\ndata: {json.dumps(item[1])}\n\n".encode())
    except ConnectionResetError:
        pass
    finally:
        req.app[SUBS_KEY].discard(q)
    return resp


async def get_freezes(req: web.Request) -> web.Response:
    fz = req.app[FREEZES_KEY]

    def build() -> dict[str, Any]:
        recs = fz.records()
        return {"target_hours": TARGET_HOURS,
                "superseded_total": sum(r["status"] == "superseded" for r in recs),
                "freezes": [fz.summary(r, with_forward=r["status"] == "active") for r in recs]}

    return _json(await asyncio.to_thread(build))


async def get_freeze(req: web.Request) -> web.Response:
    fz, fid = req.app[FREEZES_KEY], req.match_info["id"]

    def build() -> dict[str, Any]:
        rec = fz.get(fid)
        return {**fz.summary(rec, with_forward=False), "forward": fz.forward(rec)}

    try:
        return _json(await asyncio.to_thread(build))
    except FreezeError as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    except KeyError:
        raise web.HTTPNotFound(text=f"no freeze {fid!r}") from None


async def post_freeze(req: web.Request) -> web.Response:
    """Freeze one pair's params at the newest tick on disk (never a client-chosen time)."""
    try:
        body = await req.json()
    except ValueError:
        raise web.HTTPBadRequest(text="body must be JSON") from None
    if not isinstance(body, dict) or not body.get("run") or not body.get("pair"):
        raise web.HTTPBadRequest(text="need {run, pair, ...params}")
    if "freeze_ts" in body:
        raise web.HTTPBadRequest(text="freeze_ts 由服务端取该配对最新已落盘 tick，不接受客户端指定")
    run_id, pair_id = str(body["run"]), str(body["pair"])
    run = await asyncio.to_thread(load_run, req.app[RUNS_KEY], run_id)
    row = next((r for r in run["rows"] if r["id"] == pair_id), None)
    if row is None:
        raise web.HTTPNotFound(text=f"pair {pair_id!r} not in run")
    try:
        p, entry = tuning(run, body)
        guard.check(p, [entry], float(run["params"]["depth_usd"]))
    except guard.ParamError as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    fz, live = req.app[FREEZES_KEY], req.app[LIVE_KEY]

    def build() -> dict[str, Any]:
        fees = current_fees(fz.data_root, row["a"], row["b"], fz.fees_path)
        at_now = {**run, "rows": [{**row, "fee_rt": 2 * (fees[row["a"]] + fees[row["b"]])}]}
        baseline = compute_pair(at_now, pair_id, p, entry, live)["kpi"]   # in-sample, at the frozen fees
        return fz.create(run_id, row, p, entry, baseline, run["days"])

    try:
        return _json(await asyncio.to_thread(build))
    except FreezeError as e:
        raise web.HTTPBadRequest(text=str(e)) from None


def _health(app: web.Application, day: Optional[str], window: str, now: float) -> dict[str, Any]:
    live, root = app[LIVE_KEY], app[DATA_KEY]
    if day is None or day == live.day:
        if not live.ready:
            return {"status": "warming_up"}
        return live.health_summary(now, window)
    if day not in store.days(root):
        raise web.HTTPNotFound(text=f"no recorded day {day!r}")
    return scan_day(root, day, app[HEALTH_KEY], cache_dir_for(root))


async def get_health(req: web.Request) -> web.Response:
    """?day=YYYY-MM-DD (default today) &window=all|1h (1h: today only)."""
    day, window = req.query.get("day") or None, req.query.get("window", "all")
    if window not in ("all", "1h") or (window == "1h" and day not in (None, req.app[LIVE_KEY].day)):
        raise web.HTTPBadRequest(text="window must be all, or 1h for today")
    summary = await asyncio.to_thread(_health, req.app, day, window, time.time())
    return _json({"summary": summary, "today": req.app[LIVE_KEY].day,
                  "days": await asyncio.to_thread(store.days, req.app[DATA_KEY])})


async def get_health_overview(req: web.Request) -> web.Response:
    """One line per recorded day (scanned once, then cached)."""
    def build() -> list[dict[str, Any]]:
        out = []
        for day in store.days(req.app[DATA_KEY]):
            s = _health(req.app, day, "all", time.time())
            if s.get("status") == "warming_up":
                continue
            out.append({k: s[k] for k in ("day", "uptime_pct", "uptime_level", "markets", "gap_level", "source")}
                       | {"gaps": len(s["gaps"])})
        return out
    return _json(await asyncio.to_thread(build))


async def _on_shutdown(app: web.Application) -> None:
    subs: set[asyncio.Queue[Any]] = app[SUBS_KEY]
    for q in subs:
        if not q.full():
            q.put_nowait(None)   # ends the SSE handler loop
    await app[RERUNS_KEY].close()


async def _live_loop(app: web.Application) -> AsyncIterator[None]:
    """Tail in the background so the port answers (and history works) while the hot zone warms up."""
    task = asyncio.create_task(app[LIVE_KEY].run(lambda ev, data: publish(app, ev, data)))
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def make_app(runs_dir: Path = RUNS_DIR, data_root: Path = DEFAULT_DATA_ROOT, script: Path = XBACKTEST,
             freezes_dir: Path = FREEZES_DIR, fees_path: Path = FEES_PATH,
             health_cache: Path = HEALTH_CACHE) -> web.Application:
    app = web.Application()
    app[RUNS_KEY] = runs_dir
    app[DATA_KEY] = data_root
    app[SUBS_KEY] = set()
    app[RERUNS_KEY] = Reruns(runs_dir, data_root, lambda ev, data: publish(app, ev, data), script)
    app[LIVE_KEY] = Live(data_root, fees_path=fees_path)
    app[FREEZES_KEY] = Freezes(freezes_dir, data_root, fees_path)
    app[HEALTH_KEY] = health_cache
    app.on_shutdown.append(_on_shutdown)
    app.cleanup_ctx.append(_live_loop)
    app.router.add_get("/", index)
    app.router.add_get("/api/runs", get_runs)
    app.router.add_post("/api/runs", post_run)
    app.router.add_get("/api/runs/{id}", get_run)
    app.router.add_delete("/api/runs/{id}", delete_run)
    app.router.add_get("/api/events", events)
    app.router.add_get("/api/live", get_live)
    app.router.add_get("/api/freezes", get_freezes)
    app.router.add_post("/api/freezes", post_freeze)
    app.router.add_get("/api/freezes/{id}", get_freeze)
    app.router.add_get("/api/health", get_health)
    app.router.add_get("/api/health/overview", get_health_overview)
    app.router.add_get("/api/pair", get_pair)
    app.router.add_static("/static", STATIC_DIR)
    return app


def serve(port: int = PORT, runs_dir: Path = RUNS_DIR) -> None:
    web.run_app(make_app(runs_dir), host=HOST, port=port)
