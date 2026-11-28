from __future__ import annotations

import asyncio
import json
import math
import stat
import subprocess
import sys
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from entropy_arb.cross import quotes, sim, store
from entropy_arb.cross.symbols import Market
from entropy_arb.xviz.freezes import Freezes
from entropy_arb.xviz.server import make_app

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-01-06"
S = 1767657600                  # 2026-01-06 00:00 UTC
HL, AR = Market("hl", "ZZTEST", "ZZTEST", 1.0), Market("arcus", "ZZTEST", "ZZTEST", 1.0)
PAIR = "arcus.ZZTEST~hl.ZZTEST"


def _mid(m: str, t: int) -> float:
    return 100 * (1 + 0.003 * math.sin((t - S) / 400)) if m == HL.id else 100.0


def _write(root: Path, t_from: int, t_to: int) -> None:
    for m in (HL.id, AR.id):
        path = root / DAY / f"{m}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            if f.tell() == 0:
                f.write(store.HEADER)
            for t in range(t_from, t_to, 10):
                mid = _mid(m, t)
                f.write(f"{t},100,{mid - 0.005:.4f}:1000,{mid + 0.005:.4f}:1000\n")


def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    data, runs, fees = tmp_path / "xbooks", tmp_path / "runs", tmp_path / "fees.yaml"
    store.write_manifest(data, DAY, [HL, AR], {"interval": 10, "depth_usd": 25000})
    _write(data, S, S + 6 * 3600)
    fees.write_text("discount:\n  hl: 0.2\n")
    subprocess.run([sys.executable, str(ROOT / "tools" / "xbacktest.py"), "--data", str(data),
                    "--out", str(runs / "r1" / "result.json"), "--entry", "10", "--window", "1800",
                    "--jobs", "1", "--fees", str(fees)], check=True, capture_output=True)
    return data, runs, fees


def test_freeze_is_server_timed_immutable_and_superseded_on_refreeze(tmp_path):
    data, runs, fees = _setup(tmp_path)
    fdir = tmp_path / "freezes"

    async def go() -> None:
        app = make_app(runs, data, freezes_dir=fdir, fees_path=fees)
        async with TestClient(TestServer(app)) as c:
            body = {"run": "r1", "pair": PAIR}
            assert (await c.post("/api/freezes", json={**body, "freeze_ts": S + 60})).status == 400
            assert (await c.post("/api/freezes", json={**body, "lag": 0})).status == 400
            assert (await c.post("/api/freezes", json={**body, "window": 599})).status == 400
            assert (await c.post("/api/freezes", json={"run": "r1", "pair": "x~y"})).status == 404
            r = await c.post("/api/freezes", json={**body, "entry": 12})
            assert r.status == 200, await r.text()
            first = await r.json()
            assert first["freeze_ts"] == S + 6 * 3600 - 10            # newest tick on disk
            assert first["params"]["entry"] == 12.0 and first["params"]["window"] == 1800
            assert math.isclose(first["fee_rt"], 2 * (1.0 * 0.8 + 1.0))
            assert first["baseline"]["rounds"] > 0 and first["baseline"]["days"] == [DAY]
            path = fdir / f"{first['id']}.json"
            original = path.read_bytes()
            assert not path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
            for method in ("put", "patch", "delete"):
                assert (await getattr(c, method)(f"/api/freezes/{first['id']}")).status == 405

            _write(data, S + 6 * 3600, S + 7 * 3600)
            await asyncio.sleep(1.1)                                   # ids are per-second
            second = await (await c.post("/api/freezes", json=body)).json()
            assert second["freeze_ts"] == S + 7 * 3600 - 10
            listing = await (await c.get("/api/freezes")).json()
            by = {f["id"]: f for f in listing["freezes"]}
            assert by[first["id"]]["status"] == "superseded" and by[first["id"]]["superseded"]["by"] == second["id"]
            assert by[second["id"]]["status"] == "active" and by[second["id"]]["superseded_count"] == 1
            assert listing["superseded_total"] == 1
            assert path.read_bytes() == original                       # never rewritten
            assert "forward_kpi" in by[second["id"]] and "forward_kpi" not in by[first["id"]]
            assert not by[second["id"]]["fee_changed"]

            fees.write_text("discount:\n  hl: 0.5\n")
            again = await (await c.get(f"/api/freezes/{second['id']}")).json()
            assert again["fee_changed"] and math.isclose(again["fee_rt_now"], 2 * (0.5 + 1.0))
            assert again["forward"]["freeze_ts"] == second["freeze_ts"]
            assert (await c.get("/api/freezes/nope")).status == 404
            assert (await c.get("/api/freezes/..")).status in (400, 404)

    asyncio.run(go())


def test_forward_warms_center_before_freeze_but_never_enters_before_it(tmp_path):
    data, _, fees = _setup(tmp_path)
    _write(data, S + 6 * 3600, S + 12 * 3600)
    p = sim.Params(window=1800, stop_bps=500)
    fz = Freezes(tmp_path / "freezes", data, fees)
    qa = quotes.load_quotes(data, [DAY], AR.id, p, cache_dir=None)
    qb = quotes.load_quotes(data, [DAY], HL.id, p, cache_dir=None)
    full = sim.spreads(qa, qb, p)
    whole = sim.simulate(qa, qb, full, 10.0, 3.6, p)
    straddle = next(r for r in whole if r.t_out - r.t_in >= 60 and r.t_in > S + 2 * p.window)  # open across the freeze
    ft = straddle.t_in + 20
    rec = {"id": "x", "pair": PAIR, "symbol": "ZZTEST", "a": AR.id, "b": HL.id, "freeze_ts": ft,
           "params": {**p.__dict__, "entry": 10.0}, "fee_rt": 3.6}
    fwd = fz.forward(rec)
    assert fwd["rounds"] and all(r["t_in"] > ft for r in fwd["rounds"])
    assert not any(r["t_in"] == straddle.t_in for r in fwd["rounds"])
    s = fwd["series"]
    assert s["t"][0] == ft - p.window                                  # chart starts window before
    first_after = next(i for i, t in enumerate(full.t) if t > ft)
    j = s["t"].index(full.t[first_after])
    assert s["center"][j] == round(full.center[first_after], 3)      # center warmed by pre-freeze ticks
    expected = [r for r in sim.simulate(qa, qb, sim.spreads(qa, qb, p, start_ts=ft + 1), 10.0, 3.6, p)]
    assert [(r["t_in"], r["t_out"], r["reason"]) for r in fwd["rounds"]] == [(r.t_in, r.t_out, r.reason) for r in expected]
    assert 0 < fwd["progress_pct"] < 100 and math.isclose(fwd["forward_hours"], fwd["kpi"]["hours"])
