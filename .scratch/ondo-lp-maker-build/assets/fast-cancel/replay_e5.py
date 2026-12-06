"""E5 tick replay calibration ladder and fast cancel off vs on, against the live E5 ledger.

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/replay_e5.py [variant ...]

Variants are cumulative calibration steps (see VARIANTS); default runs all of them.

E5 = live run 12-05 21:03:24 CST ($60/$240, commit 138802d) up to the end of the 12-05
tick file (12-06 08:00 CST). Writes one ledger per variant next to this file and prints
the replay report plus latency.py's per-reason cancel table for each, then the live one.
"""
import asyncio
import copy
import dataclasses
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.tick_replay import LatencyModel, load_lighter_ticks, load_ondo_raw, run_tick_replay  # noqa: E402

HERE = Path(__file__).resolve().parent
DAY = ROOT / "logs/ticks/2026-12-05"
T0, T1 = 1796475804.5, 1796515195.0
LIVE_DB = ROOT / "live/logs/maker-live.db"
RTT = 133.0  # LatencyModel.ondo_rtt_ms, matches live cancel ack p50 ~140 ms
# name -> (recorded receive times, LatencyModel overrides); fast cancel is a separate switch
VARIANTS = {
    "v0-legacy": (False, {}, False),
    "v1-recv": (True, {}, False),                                            # books seen at recv
    "v2-query": (True, {"ondo_query_ms": RTT}, False),                       # + query_order RTT
    "v3-ledger": (True, {"ondo_query_ms": RTT, "ledger_append_ms": 6.3}, False),  # + disk commits
    "v3-ledger-fast": (True, {"ondo_query_ms": RTT, "ledger_append_ms": 6.3}, True),
}
STRIP = "-strip"  # suffix: remove the live run's own resting orders from the recorded book


def live_orders():
    """[(start, end, side, px, qty, fills)] for every live Ondo order: accepted -> final."""
    c = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    o = {}
    for kind, ts, coid, data in c.execute(
            "select kind, ts, coid, data from events where venue='ondo' and ts between ? and ? and kind in "
            "('intent','place_result','fill','order_final') order by seq", (T0 - 60, T1 + 60)):
        d = json.loads(data or "{}")
        if kind == "intent" and d.get("action") == "place":
            o[coid] = [None, T1 + 60, d["side"], d["px"], d["qty"], []]
        elif coid not in o:
            continue
        elif kind == "place_result" and d.get("result") == "accepted":
            o[coid][0] = ts
        elif kind == "fill":
            o[coid][5].append((ts, d["qty"]))
        elif kind == "order_final":
            o[coid][1] = ts
    return sorted(tuple(v) for v in o.values() if v[0] is not None)


def strip_own(books, orders):
    """Subtract the live orders resting at each frame's time (remaining qty) from that frame."""
    out, i, active = [], 0, []
    for fr in books:
        ts = fr[0]
        while i < len(orders) and orders[i][0] <= ts:
            active.append(orders[i])
            i += 1
        active = [a for a in active if a[1] > ts]
        if active:
            bids, asks = dict(fr[1]), dict(fr[2])
            for _, _, side, px, qty, fills in active:
                rem = qty - sum(q for t, q in fills if t <= ts)
                lvl = bids if side == "buy" else asks
                if px in lvl and rem > 0:
                    left = lvl[px] - rem
                    if left > 1e-9:
                        lvl[px] = left
                    else:
                        del lvl[px]
            fr = (ts, bids, asks) + tuple(fr[3:])
        out.append(fr)
    return out


def run(name: str):
    strip = name.endswith(STRIP)
    recv, over, fast = VARIANTS[name.removesuffix(STRIP)]
    cfg, h = load_maker_config(str(ROOT / "live/config-maker.yaml"))
    cfg = copy.deepcopy(cfg)
    cfg["quote"]["size_usd"], cfg["quote"]["pos_cap_usd"] = 60.0, 240.0  # the E5 sizing
    lat = dataclasses.replace(LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=fast), **over)
    books, trades = load_ondo_raw(DAY / "ondo.raw.tsv.gz", recv=recv)
    if strip:
        books = strip_own(books, live_orders())
    ticks = load_lighter_ticks(DAY / "lighter.SNDK.csv", recv_lag_ms=lat.lighter_ws_ms if recv else None)
    path = HERE / f"replay-e5-{name}.db"
    path.unlink(missing_ok=True)
    ledger = Ledger(str(path))
    rep = asyncio.run(run_tick_replay(name, cfg, h, books, trades, ticks, lat,
                                      t_min=T0, t_max=T1, ledger=ledger))
    ledger.close()
    rew = {k: sum(v) / 3600 for k, v in rep.block_rew.items()}  # notional*exp(-k d)*sec, per hour of quoting
    return name, path, (f"fills {rep.fills}  notional ${rep.ondo_notional:,.0f}  net ${rep.net_pnl:.3f}  "
                        f"cost/$10k ${rep.cost_per_10k:.3f}  places {rep.places}  cancels {rep.cancels}  "
                        f"quoted {rep.quoted_sec / 3600:.2f}h  R(k) score/h "
                        + " ".join(f"k{k}:{v:,.0f}" for k, v in rew.items())
                        + f"  recon_err ${rep.reconcile_err:.4f}  L2+ {rep.risk_l2_plus}  bad {rep.bad_quotes}")


def table(db: Path, since: float, until: float) -> str:
    return subprocess.run([sys.executable, str(HERE / "latency.py"), str(db), "--since", str(since),
                           "--until", str(until)], capture_output=True, text=True, check=True).stdout


if __name__ == "__main__":
    names = sys.argv[1:] or list(VARIANTS)
    with ProcessPoolExecutor(min(len(names), 2)) as ex:  # ~2.4 GB each; the session memcg caps at 12 GB
        results = list(ex.map(run, names))
    for name, path, line in results:
        print(f"== replay {name} {VARIANTS[name.removesuffix(STRIP)]}\n{line}\n{table(path, 0, 1e18)}")
    print(f"== live E5 ledger\n{table(LIVE_DB, T0, T1)}")
