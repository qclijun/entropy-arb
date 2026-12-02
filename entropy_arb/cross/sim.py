"""Spread-reversion replay over two markets' sampled quotes.

Pure functions — no I/O, no clock. The rule being replayed:

  spread   = ln(price on A / price on B), in bps
  center   = median of the mid spread over the trailing window
  enter    when the edge left after paying everything — both legs' taker fees
           in and out, and crossing both books again to get out — is at least
           the entry threshold, assuming the spread returns to the center
  leave    when the mid spread is back at the center (revert), has moved
           stop_bps further against the position (stop), or max_hold passed
  re-arm   after a stop, only once the mid spread has been back at the center:
           a level shift otherwise stops out again on every tick

Decisions use the books of `lag` ticks ago and fill at the current tick's
depth-walked prices, so nothing trades on a quote it could not have reached.
Funding is not modelled.
"""
from __future__ import annotations

import math
from bisect import bisect_left, insort
from collections import Counter, deque
from dataclasses import dataclass
from typing import Optional

Level = tuple[float, float]
Quote = tuple[float, float, float, float]   # best bid, best ask, sell fill, buy fill


@dataclass(frozen=True)
class Params:
    notional: float = 2000.0    # USD per leg
    interval: int = 10          # seconds between ticks
    window: int = 7200          # seconds of history behind the center
    min_fill: float = 0.5       # share of the window that must hold data
    exit_bps: float = 0.0       # leave when the mid deviation is within this
    stop_bps: float = 30.0      # leave when the mid spread moved this far against
    max_hold: int = 86400       # seconds
    lag: int = 1                # ticks between seeing a book and trading it
    max_age_ms: int = 1000      # books the venue confirmed longer ago are not quotes; both legs within it ⇒ within it of each other


@dataclass(frozen=True)
class Round:
    t_in: int
    t_out: int
    side: int          # -1 short A / long B, +1 long A / short B
    pnl_bps: float     # net of fees, on one leg's notional
    reason: str        # revert | stop | time | open (still held when data ended)


@dataclass
class Spreads:
    t: list[int]
    mid: list[float]
    sell: list[float]               # executable: sell A, buy B
    buy: list[float]                # executable: buy A, sell B
    center: list[Optional[float]]   # None while the window is too empty


def vwap(levels: list[Level], usd: float) -> Optional[float]:
    """Average price of trading `usd` into best-first levels; None if they run out."""
    got = qty = 0.0
    for px, sz in levels:
        take = min(sz, (usd - got) / px)
        got += take * px
        qty += take
        if got >= usd * (1 - 1e-9):
            return got / qty
    return None


def quote(bids: list[Level], asks: list[Level], usd: float) -> Optional[Quote]:
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return None
    sell, buy = vwap(bids, usd), vwap(asks, usd)
    return None if sell is None or buy is None else (bids[0][0], asks[0][0], sell, buy)


def _median(ordered: list[float]) -> float:
    n = len(ordered)
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def tick_spreads(qa: Quote, qb: Quote) -> tuple[float, float, float]:
    """Compute (mid, sell, buy) spreads in bps for one paired tick."""
    mid = 1e4 * math.log((qa[0] + qa[1]) / (qb[0] + qb[1]))
    sell = 1e4 * math.log(qa[2] / qb[3])
    buy = 1e4 * math.log(qa[3] / qb[2])
    return mid, sell, buy


class RollingCenter:
    """Incremental trailing-window median state machine, excluding the current tick."""

    def __init__(self, p: Params) -> None:
        self._window = p.window
        self._need = p.min_fill * p.window / p.interval
        self._queue: deque[tuple[int, float]] = deque()
        self._ordered: list[float] = []

    def __len__(self) -> int:
        return len(self._ordered)

    def push(self, t: int, mid: float) -> Optional[float]:
        """Advance to strictly newer tick `t`, returning past-window center (or None) before inserting `mid`."""
        if self._queue and t <= self._queue[-1][0]:
            raise ValueError(f"timestamps must strictly increase: {t} <= {self._queue[-1][0]}")
        cutoff = t - self._window
        while self._queue and self._queue[0][0] <= cutoff:
            del self._ordered[bisect_left(self._ordered, self._queue.popleft()[1])]
        center = _median(self._ordered) if len(self._ordered) >= self._need else None
        self._queue.append((t, mid))
        insort(self._ordered, mid)
        return center


def spreads(a: dict[int, Quote], b: dict[int, Quote], p: Params,
            start_ts: Optional[int] = None) -> Spreads:
    out = Spreads([], [], [], [], [])
    tracker = RollingCenter(p)
    for t in sorted(a.keys() & b.keys()):
        mid, sell, buy = tick_spreads(a[t], b[t])
        center = tracker.push(t, mid)
        if start_ts is not None and t < start_ts:
            continue
        out.t.append(t)
        out.mid.append(mid)
        out.sell.append(sell)
        out.buy.append(buy)
        out.center.append(center)
    return out


def exit_pnl(side: int, ea: float, eb: float, xa: float, xb: float) -> float:
    """Gross bps on one leg's notional: opened at ea / eb on A / B, closed at xa / xb."""
    if side < 0:
        return 1e4 * ((ea - xa) / ea + (xb - eb) / eb)
    return 1e4 * ((xa - ea) / ea + (eb - xb) / eb)


def close_pnl(side: int, ea: float, eb: float, qa: Quote, qb: Quote) -> float:
    """Gross bps on one leg's notional from closing now, at depth, a position opened at ea / eb."""
    return exit_pnl(side, ea, eb, qa[3] if side < 0 else qa[2], qb[2] if side < 0 else qb[3])


@dataclass
class Rule:
    """The entry/exit rule on one decision tick, shared by the replay and the live executor.

    `decide` reads a tick and returns +-1 (open that side), a close reason, or None;
    it never assumes a fill. The caller reports what actually filled with
    `opened` / `closed`, so a live leg that did not fill leaves the rule flat.
    """
    entry_bps: float
    fee_rt_bps: float
    p: Params
    side: int = 0          # -1 short A / long B, +1 long A / short B, 0 flat
    t_in: int = 0          # fill time of the open
    mid_in: float = 0.0    # mid spread at the open's fill
    stopped: int = 0       # side of the last stop; 0 = free to enter

    def decide(self, t: int, mid: float, sell: float, buy: float,
               center: Optional[float]) -> int | str | None:
        p = self.p
        if self.side == 0:
            if center is None:
                return None
            if self.stopped:
                if (mid - center) * -self.stopped <= p.exit_bps:
                    self.stopped = 0
                return None
            cross = buy - sell     # mid..fill going in, plus the same coming out
            if mid - center - cross - self.fee_rt_bps >= self.entry_bps:
                return -1
            if center - mid - cross - self.fee_rt_bps >= self.entry_bps:
                return 1
            return None
        if t < self.t_in:
            return None            # decided on a book older than our own fill
        away = (mid - center) * -self.side if center is not None else None
        return ("revert" if away is not None and away <= p.exit_bps else
                "stop" if (mid - self.mid_in) * -self.side >= p.stop_bps else
                "time" if t - self.t_in >= p.max_hold else None)

    def opened(self, side: int, t_in: int, mid_in: float) -> None:
        self.side, self.t_in, self.mid_in = side, t_in, mid_in

    def closed(self, reason: str) -> None:
        self.side, self.stopped = 0, self.side if reason == "stop" else 0

    def state(self) -> dict:
        return {"side": self.side, "t_in": self.t_in, "mid_in": self.mid_in, "stopped": self.stopped}

    def restore(self, state: dict) -> None:
        self.side, self.t_in = int(state["side"]), int(state["t_in"])
        self.mid_in, self.stopped = float(state["mid_in"]), int(state["stopped"])


def simulate(a: dict[int, Quote], b: dict[int, Quote], s: Spreads, entry_bps: float,
             fee_rt_bps: float, p: Params) -> list[Round]:
    rounds: list[Round] = []
    rule = Rule(entry_bps, fee_rt_bps, p)
    ea = eb = 0.0
    max_gap = (p.lag + 2) * p.interval
    for i in range(p.lag, len(s.t)):
        k, t = i - p.lag, s.t[i]          # decide on tick k, trade on tick i
        if t - s.t[k] > max_gap:
            continue                      # the book we decided on is gone by now
        act = rule.decide(s.t[k], s.mid[k], s.sell[k], s.buy[k], s.center[k])
        if isinstance(act, int):
            ea, eb = (a[t][2], b[t][3]) if act < 0 else (a[t][3], b[t][2])
            rule.opened(act, t, s.mid[i])
        elif act:
            side = rule.side
            rounds.append(Round(rule.t_in, t, side, close_pnl(side, ea, eb, a[t], b[t]) - fee_rt_bps, act))
            rule.closed(act)
    side, t_in = rule.side, rule.t_in
    if side:
        t = s.t[-1]
        rounds.append(Round(t_in, t, side, close_pnl(side, ea, eb, a[t], b[t]) - fee_rt_bps, "open"))
    return rounds


def describe(s: Spreads, p: Params) -> dict:
    """What the spread looked like, before any trading rule."""
    devs = sorted(m - c for m, c in zip(s.mid, s.center) if c is not None)
    pct = lambda q: devs[min(len(devs) - 1, int(q * len(devs)))] if devs else None  # noqa: E731
    return {
        "hours": len(s.t) * p.interval / 3600,
        "level": _median(sorted(s.mid)) if s.mid else None,
        "dev_std": math.sqrt(sum(d * d for d in devs) / len(devs)) if devs else None,
        "dev_low": pct(0.01), "dev_high": pct(0.99),
        "cross": _median(sorted(y - x for x, y in zip(s.sell, s.buy))) if s.t else None,
    }


def summarize(rounds: list[Round], hours: float, p: Params) -> dict:
    usd = [r.pnl_bps / 1e4 * p.notional for r in rounds]
    return {
        "rounds": len(rounds),
        "wins": sum(u > 0 for u in usd),
        "usd": sum(usd),
        "usd_day": sum(usd) / hours * 24 if hours else 0.0,
        "worst_usd": min(usd, default=0.0),
        "hold_min": sum(r.t_out - r.t_in for r in rounds) / len(rounds) / 60 if rounds else 0.0,
        "exits": dict(Counter(r.reason for r in rounds)),
    }
