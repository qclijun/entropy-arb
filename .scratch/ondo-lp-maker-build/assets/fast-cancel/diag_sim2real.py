"""Sim-to-Real diagnostics for the E5 tick replay (read-only).

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/diag_sim2real.py

1. Feed lag: local recv - server time for Ondo depth/trades and Lighter tops (the replay keys
   on server time and adds ondo_ws_ms=15 / lighter_ws_ms=59).
2. Fill model: does every live E5 Ondo fill have a raw trade print at its price and time?
   The replay only fills on trade prints at or through our price.
"""
import bisect
import csv
import gzip
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from entropy_arb.maker.tick_replay import _iso_to_sec  # noqa: E402

DAY = ROOT / "logs/ticks/2026-12-05"
T0, T1 = 1796475804.5, 1796515195.0


def q(xs, *ps):
    xs = sorted(xs)
    return " ".join(f"p{int(p * 100)}={xs[min(len(xs) - 1, int(p * len(xs)))]:.0f}" for p in ps) + f" n={len(xs)}"


lag_book, lag_trade, trades = [], [], []
with gzip.open(DAY / "ondo.raw.tsv.gz", "rt") as f:
    for line in f:
        recv, _, raw = line.split("\t", 2)
        msg = json.loads(raw)
        ch = msg.get("channel")
        if msg.get("type") != "update" or ch not in ("depthBooksPerps", "tradesPerps"):
            continue
        for d in msg.get("data") or []:
            if d.get("market") != "SNDK-USD.P":
                continue
            ts = _iso_to_sec(d.get("time"))
            if ts is None or not T0 <= ts < T1:
                continue
            (lag_book if ch == "depthBooksPerps" else lag_trade).append(int(recv) - ts * 1e3)
            if ch == "tradesPerps":
                trades.append((ts, float(d["price"]), float(d["size"]), d.get("aggressor_side")))
lag_l = []
with open(DAY / "lighter.SNDK.csv") as f:
    for r in csv.DictReader(f):
        if T0 * 1e3 <= int(r["srv_ms"]) < T1 * 1e3:
            lag_l.append(int(r["recv_ms"]) - int(r["srv_ms"]))
print("== 1. feed lag ms (recv - server)")
print("ondo depth  ", q(lag_book, .1, .5, .9, .99))
print("ondo trades ", q(lag_trade, .1, .5, .9, .99))
print("lighter top ", q(lag_l, .1, .5, .9, .99))

trades.sort()
tts = [t[0] for t in trades]
c = sqlite3.connect(f"file:{ROOT}/live/logs/maker-live.db?mode=ro", uri=True)
fills = [(ts, coid, json.loads(d)) for ts, coid, d in c.execute(
    "select ts, coid, data from events where kind='fill' and venue='ondo' and ts between ? and ? order by ts",
    (T0, T1))]
print(f"\n== 2. fill model: {len(fills)} live Ondo fills in E5")
match, dts, no_match = 0, [], []
for ts, coid, d in fills:
    i, j = bisect.bisect_left(tts, ts - 3), bisect.bisect_right(tts, ts + 3)
    agg = "sell" if d["side"] == "buy" else "buy"
    hits = [t for t in trades[i:j] if abs(t[1] - d["px"]) < 1e-9 and t[3] == agg]
    if hits:
        match += 1
        dts.append(min((t[0] - ts) * 1e3 for t in hits if True))
    else:
        through = [t for t in trades[i:j] if t[3] == agg and (t[1] <= d["px"] if d["side"] == "buy" else t[1] >= d["px"])]
        no_match.append((ts, d["side"], d["px"], d["qty"], len(trades[i:j]), len(through)))
print(f"with a same-price opposite-aggressor print within ±3 s: {match}")
if dts:
    print("print ts - ledger fill ts (ms):", q(dts, .1, .5, .9))
print(f"without: {len(no_match)}; first 10 (ts, side, px, qty, prints ±3 s, prints at/through px):")
for r in no_match[:10]:
    print("  ", r)
print(f"\nraw trade prints in E5: {len(trades)}, notional ${sum(p * s for _, p, s, _ in trades):,.0f}")
