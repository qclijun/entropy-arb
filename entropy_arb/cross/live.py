"""Live / paper executor core for one regression pair: the replay's loop, one tick at a time.

Pure — no I/O, no clock. `Pair.step` is `sim.simulate` unrolled: it decides on the
valid tick `lag` ticks back (if that book is recent enough) and fills at this tick's
depth-walked prices, so a paper run on the 1s feed trades exactly like the 1s replay
of the same books. `signal` only decides; `opened` / `closed` record what filled:
`step` fills every signal at this tick's depth prices (paper = the replay's fills),
the live executor reports the legs' actual average prices instead.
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

    def signal(self, t: int, qa: Optional[sim.Quote], qb: Optional[sim.Quote]) -> Optional[dict]:
        """One tick: what the rule wants now, assuming no fill — open (side) or close (reason)."""
        if not (qa and qb):
            return None
        mid, sell, buy = sim.tick_spreads(qa, qb)
        center = self.center.push(t, mid)
        sig = None
        if len(self.seen) == self.p.lag and t - self.seen[0][0] <= (self.p.lag + 2) * self.p.interval:
            k = self.seen[0]
            act = self.rule.decide(*k)
            if isinstance(act, int):
                sig = {"kind": "open", "t": t, "side": act, "mid": mid, "qa": qa, "qb": qb,
                       "decided_t": k[0], "decided_mid": k[1], "center": k[4],
                       "edge_bps": abs(k[1] - k[4]) - (k[3] - k[2]) - self.rule.fee_rt_bps}  # type: ignore[operator]
            elif act:
                sig = {"kind": "close", "t": t, "reason": act, "mid": mid, "qa": qa, "qb": qb}
        self.seen.append((t, mid, sell, buy, center))
        return sig

    def opened(self, t: int, side: int, mid: float, ea: float, eb: float, **info: object) -> dict:
        self.ea, self.eb = ea, eb
        self.rule.opened(side, t, mid)
        return {"kind": "open", "t": t, "side": side, "ea": ea, "eb": eb, "mid": mid, **info}

    def closed(self, t: int, reason: str, xa: float, xb: float, **info: object) -> dict:
        side, t_in = self.rule.side, self.rule.t_in
        pnl = sim.exit_pnl(side, self.ea, self.eb, xa, xb) - self.rule.fee_rt_bps
        self.rule.closed(reason)
        return {"kind": "round", "t_in": t_in, "t_out": t, "side": side, "pnl_bps": pnl,
                "usd": pnl / 1e4 * self.p.notional, "reason": reason, "xa": xa, "xb": xb, **info}

    def step(self, t: int, qa: Optional[sim.Quote], qb: Optional[sim.Quote]) -> Optional[dict]:
        """Paper: fill this tick's signal at its depth prices; returns the open or round, if any."""
        sig = self.signal(t, qa, qb)
        if sig is None:
            return None
        qa, qb = sig["qa"], sig["qb"]
        if sig["kind"] == "open":
            side = sig["side"]
            ea, eb = (qa[2], qb[3]) if side < 0 else (qa[3], qb[2])
            return self.opened(t, side, sig["mid"], ea, eb, decided_t=sig["decided_t"],
                               decided_mid=sig["decided_mid"], center=sig["center"])
        side = self.rule.side
        return self.closed(t, sig["reason"], qa[3] if side < 0 else qa[2], qb[2] if side < 0 else qb[3])
