"""Read-only local web service for browsing cross-venue spread-reversion backtests.

Serves the static terminal page and JSON built by `views`; pair detail is
recomputed in a worker thread with the shared `backtest_pair`. No path here
writes to an exchange, `logs/xbooks/` or any service.
"""
from __future__ import annotations

import asyncio
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from aiohttp import web

from entropy_arb.cross.backtest import backtest_pair
from entropy_arb.cross.quotes import ROOT, cache_dir_for

from . import views

HOST = "127.0.0.1"   # loopback only: the page has no login
PORT = 8765
RUNS_DIR = ROOT / "logs" / "xviz" / "runs"
STATIC_DIR = Path(__file__).resolve().parent / "static"
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

RUNS_KEY = web.AppKey("runs_dir", Path)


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


def compute_pair(run: dict[str, Any], pair_id: str) -> dict[str, Any]:
    """Replay one ranked pair with exactly the run's days, params and fees."""
    row = next((r for r in run["rows"] if r["id"] == pair_id), None)
    if row is None:
        raise web.HTTPNotFound(text=f"pair {pair_id!r} not in run")
    rp = run["params"]
    p = views.params_from(rp)
    entry = float(rp["primary_entry"])
    root = Path(run["data_root"])
    rep = backtest_pair(root, run["days"], row["symbol"], row["a"], row["b"], row["fee_rt"],
                        [entry], p, cache_dir=cache_dir_for(root), warmup=rp["warmup"])
    if rep is None:
        raise web.HTTPNotFound(text=f"pair {pair_id!r} has no overlapping ticks")
    return {**views.pair_detail(rep, entry, p), "params": rp, "days": run["days"]}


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
    return _json(await asyncio.to_thread(compute_pair, run, pair_id))


def make_app(runs_dir: Path = RUNS_DIR) -> web.Application:
    app = web.Application()
    app[RUNS_KEY] = runs_dir
    app.router.add_get("/", index)
    app.router.add_get("/api/runs", get_runs)
    app.router.add_get("/api/runs/{id}", get_run)
    app.router.add_get("/api/pair", get_pair)
    app.router.add_static("/static", STATIC_DIR)
    return app


def serve(port: int = PORT, runs_dir: Path = RUNS_DIR) -> None:
    web.run_app(make_app(runs_dir), host=HOST, port=port)
