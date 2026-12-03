#!/usr/bin/env python3
"""Why do ANT 1s rounds that exit on 'revert' lose? Decompose each round of the 1s replay.

For side s (-1 short A / long B, +1 long A / short B), in bps of one leg, all spreads signed so
positive = in our favour:
  E      expected gross at the decision  = dev_k - cross_k  (what the entry rule assumes)
  slip_in  entry fill vs decision         (lag 1 tick)
  drift    center at exit decision minus center at entry decision (toward us = loss)
  over     how far past the center mid was at the exit decision
  slip_out exit fill vs exit decision      (lag 1 tick)
  xcross   half-cross at exit fill vs half-cross at entry decision
  G      realized gross = close_pnl; net = G - fee_rt
"""
import dataclasses
import statistics as st
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tools"))
import xgate  # noqa: E402
from entropy_arb.cross import sim, store  # noqa: E402
from entropy_arb.cross.quotes import cache_dir_for, load_quotes  # noqa: E402

entry = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
lag = int(sys.argv[2]) if len(sys.argv) > 2 else 1
data = xgate.DATA
a, b, fee_rt = xgate.pair_of(data, "ANT", ["arcus", "lighter"])
p = dataclasses.replace(sim.Params(), interval=1, notional=500.0, lag=lag,
                        max_age_ms=int(sys.argv[3]) if len(sys.argv) > 3 else sim.Params().max_age_ms)
days = store.days(data)
qa, qb = (load_quotes(data, days, m.id, p, cache_dir=cache_dir_for(data)) for m in (a, b))
s = sim.spreads(qa, qb, p)
rule = sim.Rule(entry, fee_rt, p)
rows, cur = [], None
for i in range(p.lag, len(s.t)):
    k, t = i - p.lag, s.t[i]
    if t - s.t[k] > (p.lag + 2) * p.interval:
        continue
    act = rule.decide(s.t[k], s.mid[k], s.sell[k], s.buy[k], s.center[k])
    if isinstance(act, int):
        sd = act
        ea, eb = (qa[t][2], qb[t][3]) if sd < 0 else (qa[t][3], qb[t][2])
        rule.opened(sd, t, s.mid[i])
        cur = dict(t=t, side=sd, k=k, i=i, ea=ea, eb=eb)
    elif act:
        sd = rule.side
        g = sim.close_pnl(sd, cur["ea"], cur["eb"], qa[t][:4], qb[t][:4])
        ki, ii = cur["k"], cur["i"]
        fav = -sd                                   # +1: we want mid to fall (short A)
        half_k = (s.buy[ki] - s.sell[ki]) / 2
        e_px = s.sell if sd < 0 else s.buy          # spread we enter at
        x_px = s.buy if sd < 0 else s.sell          # spread we leave at
        rows.append(dict(
            t=cur["t"], hold=t - cur["t"], reason=act, side=sd,
            dev=(s.mid[ki] - s.center[ki]) * fav, cross=2 * half_k,
            E=(s.mid[ki] - s.center[ki]) * fav - 2 * half_k,
            slip_in=(e_px[ii] - e_px[ki]) * fav,
            drift=-(s.center[k] - s.center[ki]) * fav,
            over=-(s.mid[k] - s.center[k]) * fav,
            slip_out=-(x_px[i] - x_px[k]) * fav,
            xcross=-((s.buy[i] - s.sell[i]) / 2 - half_k),
            G=g, net=g - fee_rt))
        rule.closed(act)
print(f"ANT arcus~lighter 1s, entry {entry:g}, lag {lag}, fee_rt {fee_rt:.2f}bp, {len(rows)} rounds, "
      f"{time.strftime('%m-%d %H:%M', time.gmtime(s.t[0]))}..{time.strftime('%m-%d %H:%M', time.gmtime(s.t[-1]))} UTC")
keys = ["dev", "cross", "E", "slip_in", "drift", "over", "slip_out", "xcross", "G", "net"]
print("median " + " ".join(f"{k}={st.median(r[k] for r in rows):+.1f}" for k in keys))
print("mean   " + " ".join(f"{k}={st.mean(r[k] for r in rows):+.1f}" for k in keys))
print("hold s: median", st.median(r["hold"] for r in rows), " <=5s:", sum(r["hold"] <= 5 for r in rows))
print("\n t(UTC)       side hold reason " + " ".join(f"{k:>7}" for k in keys))
for r in rows:
    print(f" {time.strftime('%m-%d %H:%M:%S', time.gmtime(r['t']))} {r['side']:+d} {r['hold']:5d} {r['reason']:6} "
          + " ".join(f"{r[k]:+7.1f}" for k in keys))

# Which leg makes the spike: mid moves (bps) of A and B around each entry decision k (k-1 -> k -> k+1).
print("\nentry spikes: per-leg mid move, bps (A = %s, B = %s)" % (a.id, b.id))
print(" t(UTC)          A k-1>k  A k>k+1  B k-1>k  B k>k+1  gap k-1,k,k+1 (s)")
import math
mid = lambda q: (q[0] + q[1]) / 2  # noqa: E731
tidx = {t: j for j, t in enumerate(s.t)}
for r in rows:
    ii = tidx[r["t"]]; k = ii - p.lag
    if k < 1:
        continue
    t0, t1, t2 = s.t[k - 1], s.t[k], s.t[k + 1]
    mv = lambda q, x, y: 1e4 * math.log(mid(q[y]) / mid(q[x]))  # noqa: E731
    print(f" {time.strftime('%m-%d %H:%M:%S', time.gmtime(t1))} {mv(qa, t0, t1):+8.1f} {mv(qa, t1, t2):+8.1f} "
          f"{mv(qb, t0, t1):+8.1f} {mv(qb, t1, t2):+8.1f}  {t1 - t0},{t2 - t1}")
