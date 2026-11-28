from __future__ import annotations

import asyncio
import json
import math
import subprocess
import sys
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from entropy_arb.cross import sim, store
from entropy_arb.cross.backtest import replay_pair
from entropy_arb.cross.symbols import Market
from entropy_arb.xviz import views
from entropy_arb.xviz.server import STATIC_DIR, make_app

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-01-05"
T0 = 1767571200  # 2026-01-05 00:00 UTC


def _q(mid: float, half: float = 0.005) -> sim.Quote:
    return (mid - half, mid + half, mid - half, mid + half)


def _row(pair: str, hours: float, entries: dict[str, dict]) -> dict:
    a, b = pair.split("~")
    return {"id": pair, "symbol": a.split(".")[1], "a": a, "b": b, "venue_a": a.split(".")[0],
            "venue_b": b.split(".")[0], "fee_rt": 4.0, "hours": hours, "entries": entries}


def _entry(rounds: int, usd_day: float, hold_min: float = 5.0, exits: dict | None = None) -> dict:
    return {"rounds": rounds, "wins": rounds, "usd": usd_day, "usd_day": usd_day, "worst_usd": 0.0,
            "hold_min": hold_min, "exits": exits or {"revert": rounds}}


def test_ranking_uses_primary_entry_only_and_flags_small_samples():
    result = {
        "params": {"primary_entry_key": "15"},
        "rows": [
            _row("hl.A~arcus.A", 100, {"15": _entry(20, 5.0), "25": _entry(20, 99.0)}),
            _row("hl.B~arcus.B", 100, {"15": _entry(20, 8.0), "25": _entry(20, 1.0)}),
            _row("hl.C~arcus.C", 47.9, {"15": _entry(30, 1.0), "25": _entry(30, 1.0)}),
            _row("hl.D~arcus.D", 100, {"15": _entry(9, 2.0, exits={"time": 1}), "25": _entry(9, 1.0)}),
            _row("hl.E~arcus.E", 48, {"15": _entry(10, 0.5, hold_min=60), "25": _entry(10, 0.5)}),
        ],
    }
    rows = views.ranking(result)
    assert [r["id"] for r in rows] == ["hl.B~arcus.B", "hl.A~arcus.A", "hl.D~arcus.D",
                                       "hl.C~arcus.C", "hl.E~arcus.E"]
    by = {r["id"]: r for r in rows}
    assert by["hl.A~arcus.A"]["usd_day"] == 5.0          # not the 25bp tier's 99
    assert [by[k]["small"] for k in ("hl.A~arcus.A", "hl.C~arcus.C", "hl.D~arcus.D", "hl.E~arcus.E")] == \
        [False, True, True, False]
    assert by["hl.D~arcus.D"]["funding_warn"] and by["hl.E~arcus.E"]["funding_warn"]
    assert not by["hl.A~arcus.A"]["funding_warn"]


def test_kpis_ex_best_and_win_rate():
    p = sim.Params(notional=1000)
    rounds = [sim.Round(0, 60, 1, 50.0, "revert"), sim.Round(100, 160, -1, -10.0, "stop"),
              sim.Round(200, 260, 1, 20.0, "revert")]
    k = views.kpis(rounds, 48.0, p)
    assert math.isclose(k["usd"], 6.0)
    assert math.isclose(k["ex_best_usd"], 1.0)            # drop the +$5 round
    assert math.isclose(k["ex_best_usd_day"], 0.5)
    assert math.isclose(k["win_rate"], 200 / 3)
    assert k["small"] and not k["funding_warn"]
    empty = views.kpis([], 0.0, p)
    assert empty["ex_best_usd"] == 0.0 and empty["win_rate"] == 0.0


def test_pair_detail_gaps_band_cum_and_round_markers():
    p = sim.Params(window=600, min_fill=0.5, interval=10, exit_bps=0.0, stop_bps=500.0)
    ts = [T0 + 10 * i for i in range(240)]
    ts += [ts[-1] + 180 + 10 * i for i in range(59)]    # 180 s apart: still joined
    ts += [ts[-1] + 190 + 10 * i for i in range(60)]       # 190 s apart: broken
    qa, qb = {}, {}
    for i, t in enumerate(ts):
        qa[t] = _q(100 * (1 + 0.004 * math.sin(i / 15)))
        qb[t] = _q(100.0)
    rep = replay_pair("X", "hl.X", "arcus.X", qa, qb, 4.0, [10.0], p)
    assert rep is not None and rep.rounds[10.0]
    d = views.pair_detail(rep, 10.0, p)
    s = d["series"]
    assert len({len(v) for v in s.values()}) == 1
    gap_rows = [i for i, t in enumerate(s["t"]) if s["mid"][i] is None]
    assert len(gap_rows) == 1                             # only the 190 s gap
    g = gap_rows[0]
    assert all(s[k][g] is None for k in views.SERIES if k != "t")
    assert s["t"][g - 1] < s["t"][g] < s["t"][g + 1]
    sp = rep.spreads
    for i, t in enumerate(sp.t):
        j = s["t"].index(t)
        c = sp.center[i]
        if c is None:
            assert s["dev"][j] is None and s["band_hi"][j] is None
            continue
        assert math.isclose(s["dev"][j], round(sp.mid[i] - c, 3))
        assert math.isclose(s["band_hi"][j], round(sp.buy[i] - sp.sell[i] + 4.0 + 10.0, 3))
        assert s["band_lo"][j] == -s["band_hi"][j]
    rounds = rep.rounds[10.0]
    usd = [r.pnl_bps / 1e4 * p.notional for r in rounds]
    assert math.isclose(s["cum_usd"][-1], round(sum(usd), 2), abs_tol=0.011)
    assert [v for v in s["pnl_bar"] if v is not None] == [round(u, 2) for u in usd]
    first = d["rounds"][0]
    assert first["focus"] == [rounds[0].t_in - 1800, rounds[0].t_out + 1800]
    assert first["dev_in"] == s["dev"][s["t"].index(rounds[0].t_in)]
    assert d["kpi"]["rounds"] == len(rounds)


def _write_fixture(data: Path) -> None:
    ms = [Market("hl", "ZZTEST", "ZZTEST", 1.0), Market("arcus", "ZZTEST", "ZZTEST", 1.0)]
    store.write_manifest(data, DAY, ms, {"interval": 10, "depth_usd": 25000})
    for m in ms:
        lines = [store.HEADER]
        for i in range(3000):
            if 1500 <= i < 1530:                          # a 5-minute collector gap
                continue
            mid = 100 * (1 + 0.004 * math.sin(i / 40)) if m.venue == "hl" else 100.0
            bids, asks = [(f"{mid - 0.005:.4f}", "1000")], [(f"{mid + 0.005:.4f}", "1000")]
            lines.append(f"{T0 + 10 * i},100,{store.encode(bids)},{store.encode(asks)}\n")
        (data / DAY / f"{m.id}.csv").write_text("".join(lines))


def test_server_end_to_end_against_xbacktest_out(tmp_path):
    data, runs = tmp_path / "xbooks", tmp_path / "runs"
    _write_fixture(data)
    out = runs / "r1" / "result.json"
    subprocess.run([sys.executable, str(ROOT / "tools" / "xbacktest.py"), "--data", str(data),
                    "--out", str(out), "--entry", "10,25", "--window", "1800", "--jobs", "1",
                    "--fees", str(tmp_path / "nofees.yaml")],
                   check=True, capture_output=True)

    async def go() -> None:
        async with TestClient(TestServer(make_app(runs))) as c:
            html = await (await c.get("/")).text()
            assert "/static/vendor/uPlot.iife.min.js" in html
            for path in ("/static/app.js", "/static/app.css", "/static/vendor/uPlot.iife.min.js",
                         "/static/vendor/uPlot.min.css"):
                assert (await c.get(path)).status == 200

            listed = await (await c.get("/api/runs")).json()
            assert [r["id"] for r in listed] == ["r1"]
            run = await (await c.get("/api/runs/r1")).json()
            assert [r["id"] for r in run["rows"]] == ["arcus.ZZTEST~hl.ZZTEST"]
            row = run["rows"][0]

            resp = await c.get("/api/pair", params={"run": "r1", "pair": row["id"]})
            assert resp.status == 200
            det = await resp.json()
            assert det["entry"] == 10.0 and det["days"] == [DAY]
            assert det["kpi"]["rounds"] == row["rounds"] > 0
            assert math.isclose(det["kpi"]["usd_day"], row["usd_day"])
            assert det["kpi"]["small"] == row["small"] is True   # 8 h of data
            assert None in det["series"]["mid"]                  # the 5-minute gap is broken

            assert (await c.get("/api/pair", params={"run": "r1", "pair": "x~y"})).status == 404
            assert (await c.get("/api/pair", params={"run": "r1"})).status == 400
            assert (await c.get("/api/runs/..")).status in (400, 404)
            assert (await c.get("/api/runs/.hidden")).status == 400
            assert (await c.get("/api/runs/nope")).status == 404

    asyncio.run(go())
    assert json.loads(out.read_text())["params"]["primary_entry_key"] == "10"


def test_static_page_has_no_external_requests():
    for f in ("index.html", "app.js", "app.css"):
        text = (STATIC_DIR / f).read_text()
        assert "http://" not in text and "https://" not in text and "//cdn" not in text, f
