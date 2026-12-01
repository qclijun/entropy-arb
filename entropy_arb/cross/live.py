"""Live / paper executor core for one regression pair: the replay's loop, one tick at a time.

Pure — no I/O, no clock. `Pair.step` is `sim.simulate` unrolled: it decides on the
valid tick `lag` ticks back (if that book is recent enough) and fills at this tick's
depth-walked prices, so a paper run on the 1s feed trades exactly like the 1s replay
of the same books. Paper fills are the replay's fills; the live executor (ticket 04)
will report real ones to `Rule.opened` / `closed` instead.
"""
from __future__ import annotations

from collections import deque
from typing import Optional

from . import sim

Snapshot = Optional[tuple[int, list, list]]   # feeds' (age_ms, bids, asks); prices may be JSON strings


def quote_of(got: Snapshot, p: sim.Params) -> Optional[sim.Quote]:
    """The replay's quote for a feed snapshot: none unless the venue confirmed it within max_age_ms."""
    if got is None or not 0 <= got[0] <= p.max_age_ms:
        return None
    bids, asks = ([(float(px), float(sz)) for px, sz in side] for side in got[1:])
    return sim.quote(bids, asks, p.notional)


class Pair:
    def __init__(self, entry_bps: float, fee_rt_bps: float, p: sim.Params) -> None:
        self.p = p
        self.rule = sim.Rule(entry_bps, fee_rt_bps, p)
        self.center = sim.RollingCenter(p)
        self.seen: deque[tuple[int, float, float, float, Optional[float]]] = deque(maxlen=p.lag)
        self.ea = self.eb = 0.0          # open fill prices on A and B

    def warm(self, t: int, qa: Optional[sim.Quote], qb: Optional[sim.Quote]) -> None:
        """History before the run: feeds the center only, as the replay's warmup does."""
        if qa and qb:
            self.center.push(t, sim.tick_spreads(qa, qb)[0])

    def step(self, t: int, qa: Optional[sim.Quote], qb: Optional[sim.Quote]) -> Optional[dict]:
        """One tick; returns the open or round it caused, if any."""
        if not (qa and qb):
            return None
        mid, sell, buy = sim.tick_spreads(qa, qb)
        center = self.center.push(t, mid)
        ev = None
        if len(self.seen) == self.p.lag and t - self.seen[0][0] <= (self.p.lag + 2) * self.p.interval:
            k = self.seen[0]
            act = self.rule.decide(*k)
            if isinstance(act, int):
                self.ea, self.eb = (qa[2], qb[3]) if act < 0 else (qa[3], qb[2])
                self.rule.opened(act, t, mid)
                ev = {"kind": "open", "t": t, "side": act, "ea": self.ea, "eb": self.eb,
                      "mid": mid, "decided_t": k[0], "decided_mid": k[1], "center": k[4]}
            elif act:
                side = self.rule.side
                pnl = sim.close_pnl(side, self.ea, self.eb, qa, qb) - self.rule.fee_rt_bps
                ev = {"kind": "round", "t_in": self.rule.t_in, "t_out": t, "side": side,
                      "pnl_bps": pnl, "usd": pnl / 1e4 * self.p.notional, "reason": act,
                      "xa": qa[3] if side < 0 else qa[2], "xb": qb[2] if side < 0 else qb[3]}
                self.rule.closed(act)
        self.seen.append((t, mid, sell, buy, center))
        return ev
