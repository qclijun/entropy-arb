"""Queue- and latency-aware replay of post-only (ALO) quotes on a rebuilt Arcus book.

Time is engine time (µs). A quote decided on an event at engine time t is seen at t + feed_us
and reaches the engine at t + feed_us + entry_us (ALO skips the taker speed bump; cancels take
cancel_us on the priority lane). On arrival an ALO that would cross is rejected; otherwise it
joins the back of its level: ahead = the level's size at that moment (our own size is not in the
recorded book). Queue bounds, chosen per run:
- 'averse': only trades at our price shrink `ahead`; other size leaving the level shrinks it
  only when the level drops below `ahead` (cancels are assumed to come from behind us).
- 'prop': in addition, size leaving the level beyond what trades explain shrinks `ahead`
  pro rata (cancels spread evenly through the queue).
Trades through our price (worse for the maker than our level) fill the remainder in full.
"""
from __future__ import annotations

import bisect
import math
import random
from array import array
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from entropy_arb.cross.arcus_l2 import Event, Rebuilder

Quote = Tuple[float, float]            # (price, qty)


@dataclass
class Order:
    side: str                          # 'buy' | 'sell'
    px: float
    qty: float
    arrive_us: int
    cancel_at_us: Optional[int] = None
    ahead: Optional[float] = None      # set on arrival
    last_lvl: float = 0.0              # level size at our price after the previous book event
    filled: float = 0.0
    state: str = "pending"             # pending → resting → filled | canceled | rejected


@dataclass
class SimFill:
    ts_us: int
    side: str
    px: float
    qty: float


@dataclass
class Sim:
    feed_us: int
    entry_us: int
    cancel_us: int
    queue: str = "averse"
    sampler: Optional[Callable[[str], int]] = None   # per-kind delay draws (µs); None = fixed delays above
    orders: List[Order] = field(default_factory=list)
    fills: List[SimFill] = field(default_factory=list)
    mids: Tuple[array, array] = field(default_factory=lambda: (array("q"), array("d")))
    done: int = 0                      # orders pruned after reaching a terminal state
    record_mids: bool = True           # False when a runner shares one mid series across sims
    rejected: int = 0
    _trade_left: Dict[Tuple[str, float], float] = field(default_factory=dict)

    def live(self, side: str) -> Optional[Order]:
        for o in self.orders:
            if o.side == side and o.state in ("pending", "resting") and o.cancel_at_us is None:
                return o
        return None

    def _delay(self, kind: str, fixed_us: int) -> int:
        return self.sampler(kind) if self.sampler is not None else fixed_us

    def requote(self, now_us: int, side: str, want: Optional[Quote]) -> None:
        """Strategy intent seen at engine time now_us (already including feed delay)."""
        cur = self.live(side)
        if cur is not None and want is not None and abs(cur.px - want[0]) < 1e-12 and cur.qty - cur.filled > 0:
            return
        if cur is not None:
            cur.cancel_at_us = now_us + self._delay("cancel", self.cancel_us)
        if want is not None and want[1] > 0:
            self.orders.append(Order(side, want[0], want[1], now_us + self._delay("entry", self.entry_us)))

    def _level(self, rb: Rebuilder, side: str, px: float) -> float:
        return (rb.book.bids if side == "buy" else rb.book.asks).get(px, 0.0)

    def _advance(self, now_us: int, rb: Rebuilder) -> None:
        for o in self.orders:
            if o.state == "pending" and o.arrive_us <= now_us:
                if o.cancel_at_us is not None and o.cancel_at_us <= o.arrive_us:
                    o.state = "canceled"
                    continue
                b, _, a, _ = rb.book.top()
                crosses = (a is not None and o.px >= a) if o.side == "buy" else (b is not None and o.px <= b)
                if crosses:
                    o.state = "rejected"; self.rejected += 1
                else:
                    o.state, o.ahead = "resting", self._level(rb, o.side, o.px)
                    o.last_lvl = o.ahead
            if o.state == "resting" and o.cancel_at_us is not None and o.cancel_at_us <= now_us:
                o.state = "canceled"

    def _fill(self, o: Order, q: float, ts_us: int) -> None:
        q = min(q, o.qty - o.filled)
        if q <= 0:
            return
        o.filled += q
        self.fills.append(SimFill(ts_us, o.side, o.px, q))
        if o.qty - o.filled <= 1e-12:
            o.state = "filled"

    def on_event(self, ev: Event, rb: Rebuilder,
                 strategy: Optional[Callable[[int, Rebuilder, "Sim"], None]] = None) -> None:
        if ev.ts_us is None:
            return
        now = ev.ts_us
        self._advance(now, rb)
        if ev.kind == "trade":
            for t in ev.contents:                     
                px, sz = float(t["price"]), float(t["size"])
                maker = "sell" if t["side"] == "BUY" else "buy"   # the taker buys from resting sells
                self._trade_left[(maker, px)] = self._trade_left.get((maker, px), 0.0) + sz
                for o in self.orders:
                    if o.state != "resting" or o.side != maker:
                        continue
                    through = px < o.px if maker == "buy" else px > o.px
                    if through:
                        self._fill(o, o.qty, now)
                    elif px == o.px:
                        take = min(sz, o.ahead or 0.0)
                        o.ahead = (o.ahead or 0.0) - take
                        self._fill(o, sz - take, now)
        elif ev.kind == "book":
            b, _, a, _ = rb.book.top()
            if self.record_mids and b is not None and a is not None:
                self.mids[0].append(now); self.mids[1].append((a + b) / 2)
            for o in self.orders:
                if o.state != "resting":
                    continue
                lvl = self._level(rb, o.side, o.px)
                key = (o.side, o.px)
                dec = max(0.0, o.last_lvl - lvl)
                explained = min(dec, self._trade_left.get(key, 0.0))   # trades already moved `ahead`
                self._trade_left[key] = self._trade_left.get(key, 0.0) - explained
                if self.queue == "prop" and o.ahead and o.last_lvl > 0:
                    o.ahead -= (dec - explained) * o.ahead / o.last_lvl  # cancels spread pro rata
                o.ahead = max(0.0, min(o.ahead or 0.0, lvl))
                o.last_lvl = lvl
            if strategy is not None:
                strategy(now + self._delay("feed", self.feed_us), rb, self)
        if len(self.orders) > 64:                       # keep the per-event loops O(live orders)
            live = [o for o in self.orders if o.state in ("pending", "resting")]
            self.done += len(self.orders) - len(live)
            self.orders = live

    def mid_at(self, ts_us: int) -> Optional[float]:
        i = bisect.bisect_right(self.mids[0], ts_us) - 1
        return self.mids[1][i] if i >= 0 else None


def lognormal_sampler(seed: int, medians_us: Dict[str, float], sigma_log: float = 0.5) -> Callable[[str], int]:
    """Deterministic per-kind lognormal delay draws (µs) from a seed.

    Fit to measured quantiles offline: sigma_log from ln(p99/p50)/2.326, e.g. the
    2026-12-12 Tokyo VPS REST RTTs (Lighter p50 4.8ms/p99 20.2ms -> sigma ~0.62;
    Arcus p50 12.3ms/p99 26.8ms -> sigma ~0.33). Feed delays measured on WS
    recv-srv are tighter (Arcus p50 10ms); the caller picks medians per kind.
    """
    rng = random.Random(seed)
    return lambda kind: max(1, int(math.exp(rng.gauss(math.log(medians_us[kind]), sigma_log))))


def markouts(sim: Sim, horizons_s: Iterable[float] = (0.1, 1, 5, 30), maker_fee_bps: float = 0.0) -> Dict[str, float]:
    """Notional-weighted, maker-side bp per fill: spread = vs mid at fill; adverse(h) = mid move to
    t+h against us (positive = cost); net(h) = spread − adverse(h) − fee. Funding, inventory and
    hedge legs are added by the strategy layer (08), not here."""
    tot = sum(f.px * f.qty for f in sim.fills)
    if not tot:
        return {}
    out = {"notional": tot, "fills": float(len(sim.fills))}
    def wavg(fn: Callable[[SimFill], Optional[float]]) -> float:
        num = 0.0
        for f in sim.fills:
            v = fn(f)
            num += (v or 0.0) * f.px * f.qty
        return num / tot
    sgn = {"buy": 1, "sell": -1}
    out["spread_bp"] = wavg(lambda f: sgn[f.side] * ((sim.mid_at(f.ts_us) or f.px) - f.px) / f.px * 1e4)
    for h in horizons_s:
        out[f"adverse_{h:g}s_bp"] = wavg(
            lambda f: sgn[f.side] * ((sim.mid_at(f.ts_us) or f.px) - (sim.mid_at(f.ts_us + int(h * 1e6)) or f.px)) / f.px * 1e4)
        out[f"net_{h:g}s_bp"] = out["spread_bp"] - out[f"adverse_{h:g}s_bp"] - maker_fee_bps
    return out
