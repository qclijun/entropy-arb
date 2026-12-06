"""Why does the replay miss live fills? Align each live E5 Ondo fill with the replay's quotes.

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/diag_align.py [replay.db]

For every live fill (exchange ts, side, px), look at the replay ledger at that instant on the
same side: an order at the same price (should have filled), one farther from mid (by how many
ticks), or none, then why none: the last replay cancel/skip reason and the replay position
against the cap. Also compares live vs replay position paths.
"""
import bisect
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from diag_lag import fit_e5_ondo_clock_offset  # noqa: E402

T0, T1 = 1796475804.5, 1796515195.0
TICK = 0.01


def orders(c, t0=float("-inf"), t1=float("inf")):
    o, fills = {}, []
    init_pos = 0.0
    if t0 > float("-inf"):
        for kind, data in c.execute(
                "select kind, data from events where venue='ondo' and ts < ? and kind in ('fill','reconcile_adjust') order by seq",
                (t0,)):
            d = json.loads(data or "{}")
            q = float(d["qty"])
            init_pos += q if d["side"] == "buy" else -q
    for kind, ts, coid, data in c.execute(
            "select kind, ts, coid, data from events where venue='ondo' and ts between ? and ? and kind in "
            "('intent','order_final','fill','reconcile_adjust') order by seq", (max(t0, -1e18), min(t1, 1e18))):
        d = json.loads(data or "{}")
        if kind == "intent" and d.get("action") == "place":
            o[coid] = {"start": ts, "end": float("inf"), "side": d["side"], "px": d["px"], "why": None}
        elif kind == "intent" and d.get("action") == "cancel" and coid in o:
            o[coid]["why"] = d.get("reason")
        elif kind == "order_final" and coid in o:
            o[coid]["end"], o[coid]["state"] = ts, d.get("state")
        elif kind == "fill":
            fills.append((ts, d["side"], d["px"], d["qty"], False))
        elif kind == "reconcile_adjust":
            fills.append((ts, d["side"], 0.0, d["qty"], True))
    return o, fills, init_pos


def pos_path(fills, init_pos=0.0, t_start=float("-inf")):
    ts, pos, p = [t_start], [init_pos], init_pos
    for t, side, _, q, _ in sorted(fills):
        p += q if side == "buy" else -q
        ts.append(t)
        pos.append(p)
    return ts, pos


def pos_at(path, t):
    i = bisect.bisect_right(path[0], t) - 1
    return path[1][i] if i >= 0 else 0.0


def main():
    args = [a for a in sys.argv[1:] if a != "--shift-live-clock"]
    db = args[0] if args else str(HERE / "replay-e5-v3-ledger-strip.db")
    shift_live = ("--shift-live-clock" in sys.argv[1:]) or ("v5-clock" in db) or ("v6-lag" in db)
    live = sqlite3.connect(f"file:{ROOT}/live/logs/maker-live.db?mode=ro", uri=True)
    sim = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    _, lfills_all, l_init = orders(live, T0, T1)
    if shift_live:
        d0, slope = fit_e5_ondo_clock_offset()
        lfills_all = [
            (t - (d0 + slope * ((t - T0) / 3600.0)) / 1000.0 if not is_adj else t, side, px, q, is_adj)
            for t, side, px, q, is_adj in lfills_all
        ]
    sorders, sfills_all, s_init = orders(sim)
    lfills = [f for f in lfills_all if not f[4]]
    sfills = [f for f in sfills_all if not f[4]]
    by_side = {"buy": [], "sell": []}
    for v in sorders.values():
        by_side[v["side"]].append(v)
    lpath, spath = pos_path(lfills_all, l_init, T0 - 1.0), pos_path(sfills_all, s_init, T0 - 1.0)
    cats, why, far, caps = Counter(), Counter(), Counter(), Counter()
    for t, side, px, _, _ in lfills:
        act = [v for v in by_side[side] if v["start"] <= t < v["end"]]
        if act:
            gap = round(min((px - v["px"]) if side == "buy" else (v["px"] - px) for v in act) / TICK)
            if gap <= 0:
                cats["replay order at/through the live fill price"] += 1
            else:
                cats["replay order farther from mid"] += 1
                far[min(gap, 10)] += 1
            continue
        cats["no replay order on that side"] += 1
        prev = [v for v in by_side[side] if v["end"] <= t]
        last = max(prev, key=lambda v: v["end"]) if prev else None
        why[(last or {}).get("why") or (last or {}).get("state") or "never quoted"] += 1
        sp = pos_at(spath, t) * px
        caps["replay at cap on this side" if (sp >= 240 - 30 if side == "buy" else sp <= -240 + 30)
             else "replay below cap"] += 1
    n = len(lfills)
    print(f"live fills {n}; replay fills {len(sfills)} ({db})")
    for k, v in cats.most_common():
        print(f"  {k:<45}{v:>5} ({v / n:.0%})")
    print("  farther by ticks (10 = 10+):", dict(sorted(far.items())))
    print("  no order -> last replay order on that side ended by:", dict(why.most_common()))
    print("  no order -> replay inventory:", dict(caps))
    grid = [T0 + i * 60 for i in range(int((T1 - T0) / 60))]
    lp = [pos_at(lpath, t) for t in grid]
    sp = [pos_at(spath, t) for t in grid]
    share = lambda xs, f: sum(1 for x in xs if f(x)) / len(xs)  # noqa: E731
    for name, xs in (("live", lp), ("replay", sp)):
        print(f"  {name:<7} minutes long>={0.5:.1f} {share(xs, lambda x: x >= 0.5):.0%}  "
              f"short<=-0.5 {share(xs, lambda x: x <= -0.5):.0%}  |pos|>=1.8 (near $240 cap) "
              f"{share(xs, lambda x: abs(x) >= 1.8):.0%}")


if __name__ == "__main__":
    main()
