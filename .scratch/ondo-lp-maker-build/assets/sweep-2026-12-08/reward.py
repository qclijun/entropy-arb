"""Score replay ledgers with the calibrated reward model (k=0) on a 1 s grid.

    uv run python .scratch/ondo-lp-maker-build/assets/sweep-2026-12-08/reward.py SEG DB [DB ...]

Ondo samples one random instant per minute. A fixed 6/min grid is phase-sensitive (E5 live
orders: $0.355 vs $0.185 for grids 9.7 s apart), so score every second and report the mean,
plus the min/max over the ten 6/min phases as the sampling noise. Competitor depth = recorded
raw book minus the live run's own resting orders; our quotes = the ledger's orders.
"""
import bisect
import glob
import os
import pickle
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".scratch/ondo-lp-maker-build/assets/fast-cancel"))
from entropy_arb.maker import rewards as RW  # noqa: E402

MKT, BUDGET = "SNDK-USD.P", 6250.0  # week 6: $125k maker pool / 20 markets
LIVE_DB = ROOT / "live/logs/maker-live.db"
PER_MIN = 60


def snaps_for(seg):
    os.environ["SEG"] = seg
    import replay_e5 as R
    cache = Path(f"/tmp/ondochk/snaps1s-{seg}.pkl")
    if cache.exists():
        return R.T0, R.T1, pickle.load(open(cache, "rb"))
    files = sorted(glob.glob(str(ROOT / "logs/ticks/2026-12-0[5-7]/ondo.raw.tsv.gz")))
    snaps = RW.load_depth_raw(files, MKT, R.T0, R.T1, per_minute=PER_MIN)
    cache.parent.mkdir(exist_ok=True)
    pickle.dump(snaps, open(cache, "wb"))
    return R.T0, R.T1, snaps


def quotes_by_ts(snaps, orders):
    """Sweep line: snapshot ts -> our live quotes (same as RW.live_quotes, without the O(n) scan)."""
    orders = sorted(orders, key=lambda o: o.start)
    starts = [o.start for o in orders]
    out, active, i = {}, [], 0
    for s in snaps:  # load_depth_raw yields ascending ts
        j = bisect.bisect_right(starts, s.ts)
        active.extend(orders[i:j])
        i = j
        active = [o for o in active if o.end > s.ts]
        out[s.ts] = RW.live_quotes(active, s)
    return out


def score(snaps, ours, live, k):
    return RW.simulate_quotes(snaps, lambda s: ours[s.ts], k, BUDGET,
                              actual_quotes=lambda s: live[s.ts]).reward_usd


def phases(snaps, ours, live, k, n=PER_MIN // 6):
    out = []
    for ph in range(n):
        sub = [RW.Snapshot(s.ts, s.mid, s.depth, s.spread_bps, s.levels, s.weight * n)
               for s in snaps[ph::n]]
        out.append(score(sub, ours, live, k))
    return min(out), max(out)


if __name__ == "__main__":
    seg, dbs = sys.argv[1], sys.argv[2:]
    t0, t1, snaps = snaps_for(seg)
    live_orders = [o for o in RW.load_orders_from_db(str(LIVE_DB), MKT) if o.end > t0 and o.start < t1]
    live = quotes_by_ts(snaps, live_orders)
    print(f"{seg}: {len(snaps)} snapshots (1 s) over {(t1 - t0) / 3600:.2f} h")
    for db in [str(LIVE_DB)] + dbs:
        ours = live if db == str(LIVE_DB) else quotes_by_ts(snaps, RW.load_orders_from_db(db, MKT))
        lo, hi = phases(snaps, ours, live, 0.0)
        print(f"{Path(db).name}: reward k0 ${score(snaps, ours, live, 0.0):.4f} "
              f"(6/min phases ${lo:.4f}-${hi:.4f})  k0.5 ${score(snaps, ours, live, 0.5):.4f}", flush=True)
