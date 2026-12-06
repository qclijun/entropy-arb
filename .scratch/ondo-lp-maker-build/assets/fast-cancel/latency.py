"""Fast-cancel acceptance telemetry from the live ledger (read-only).

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/latency.py [db] [--since UNIX_TS]

Per cancel reason (guard / touch from the step, guard_fast / touch_fast from the push path):
  react_ms  intent.ts - book_ts  (book update that showed the breach -> cancel sent; fast path only)
  ack_ms    cancel_ack.ts - intent.ts  (Ondo cancel round trip)
  lost      orders with fill_push.ts >= cancel intent.ts (same local clock; fallback to fill.ts)
  pre       orders with fill_push.ts < cancel intent.ts (pushed before cancel intent, e.g. blind/late)
Baseline before the change (stage2, E5, from raw ticks): guard breach -> cancel intent p50 235 ms, p90 1715 ms.
"""
import argparse
import json
import sqlite3
from collections import defaultdict


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("db", nargs="?", default="live/logs/maker-live.db")
    ap.add_argument("--since", type=float, help="default: the last run event")
    ap.add_argument("--until", type=float, default=float("inf"))
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    since = a.since if a.since is not None else c.execute(
        "select max(ts) from events where kind='run'").fetchone()[0]
    rows = c.execute("select kind, ts, coid, data from events where ts >= ? and ts < ? and venue='ondo' "
                     "and kind in ('intent','cancel_ack','fill','fill_push') order by seq",
                     (since, min(a.until, 1e18))).fetchall()
    intent, ack, fills, pushes, notional = {}, {}, defaultdict(list), defaultdict(list), 0.0
    for kind, ts, coid, data in rows:
        d = json.loads(data or "{}")
        if kind == "intent" and d.get("action") == "cancel" and coid not in intent:
            intent[coid] = (ts, d)
        elif kind == "cancel_ack" and coid not in ack:
            ack[coid] = ts
        elif kind == "fill":
            fills[coid].append(ts)
            notional += d["px"] * d["qty"]
        elif kind == "fill_push":
            pushes[coid].append(ts)
    by = defaultdict(lambda: {"n": 0, "react": [], "ack": [], "lost": 0, "pre": 0})
    for coid, (ts, d) in intent.items():
        b = by[d.get("reason", "")]
        b["n"] += 1
        if d.get("book_ts"):
            b["react"].append((ts - d["book_ts"]) * 1e3)
        if coid in ack:
            b["ack"].append((ack[coid] - ts) * 1e3)
        ftimes = pushes[coid] or fills[coid]
        is_lost = any(f >= ts for f in ftimes)
        b["lost"] += is_lost
        b["pre"] += bool(ftimes) and not is_lost
    print(f"since {since:.3f}; ondo fills {sum(map(len, fills.values()))}, notional ${notional:,.0f}; cancels by reason")
    print(f"{'reason':<14}{'n':>6}{'react p50':>11}{'p90':>8}{'ack p50':>9}{'p90':>8}{'lost':>6}{'pre':>6}")
    for r, b in sorted(by.items(), key=lambda kv: -kv[1]["n"]):
        print(f"{r:<14}{b['n']:>6}{pct(b['react'], .5):>11.0f}{pct(b['react'], .9):>8.0f}"
              f"{pct(b['ack'], .5):>9.0f}{pct(b['ack'], .9):>8.0f}{b['lost']:>6}{b['pre']:>6}")


if __name__ == "__main__":
    main()
