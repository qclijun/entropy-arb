"""Leg execution for one regression pair, B order (ticket 04).

The first leg (config `first`) goes alone as an IOC capped `FIRST_CAP_BPS`
past this tick's depth price; only what it actually filled is sent to the second leg,
as IOCs from `SECOND_CAP_BPS`, widening `WIDEN_BPS` per retry, within `RETRY_SEC`. If the
second leg still falls more than a step short, the trader books what each leg holds,
flattens the first leg's excess and raises `Halt`: an unhedged leg is the one thing
this module fixes by itself, and then it stops. Closing runs the same order; whatever either leg closed is returned for
the caller to finish on later ticks or to level.

Each IOC is placed, then queried until the venue reports it final; every leg is a
`leg` ledger event with its coid, limit, filled quantity, average price and latency.
A venue that reports no average is booked at the limit, flagged `avg_est`: a
worst-case price until fills are reconciled (ticket 05). An IOC whose outcome the venue
never settles leaves the position unknown: `Halt`. An order under the venue's minimum size or
notional is never sent: a second leg stops following (the trader levels), any other IOC halts.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, NamedTuple, Optional, cast

from entropy_arb.book import floor_step
from entropy_arb.cross import live, sim
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.venue import (ACCEPTED, RATE_LIMITED, REJECTED, TERMINAL, UNKNOWN, MarketMeta, OrderRequest,
                                     OrderStatus, RateLimited, Venue, VenueError, VenueRejected, coid_part)


class Halt(Exception):
    """Stop trading: a leg is unhedged or its state is unknown. The message says which."""


@dataclass(frozen=True)
class Leg:
    venue: Venue
    market: str

    @property
    def meta(self) -> MarketMeta:
        return self.venue.meta(self.market)


class Legs(NamedTuple):
    q1: float                 # filled on the first leg
    p1: Optional[float]       # its average price
    q2: float
    p2: Optional[float]


def tradable(qty: float, px: float, meta: MarketMeta) -> bool:
    """Clears the venue's minimum size and notional."""
    return qty >= meta.min_qty and qty * px >= meta.min_notional


def size(notional: float, px: float, *metas: MarketMeta) -> float:
    """Base quantity for `notional` on every venue's step grid (steps nest); 0 if under any minimum."""
    q = floor_step(notional / px, max(m.qty_step for m in metas))
    return q if all(tradable(q, px, m) for m in metas) else 0.0


class Executor:
    FIRST_CAP_BPS = 3.0
    SECOND_CAP_BPS = 10.0
    WIDEN_BPS = 5.0
    RETRIES = 3
    RETRY_SEC = 2.0          # no second-leg retry starts later than this after the first try
    RETRY_PAUSE_SEC = 0.25
    FLATTEN_CAP_BPS = 30.0
    SETTLE_SEC = 5.0         # an IOC not final this long after place() returned is unknown
    POLL_SEC = 0.05

    def __init__(self, first: Leg, second: Leg, ledger: Ledger, instance: str, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 wall: Callable[[], float] = time.time) -> None:
        self.first, self.second, self.ledger, self.instance = first, second, ledger, instance
        self.clock, self.sleep, self.wall = clock, sleep, wall
        self._seq = len(ledger.events("leg"))
        self.errors = 0                          # consecutive IOCs that met a venue error

    async def ioc(self, leg: Leg, side: str, qty: float, ref_px: float, cap_bps: float, why: str,
                  reduce_only: bool = False) -> tuple[float, Optional[float]]:
        """One IOC capped `cap_bps` past `ref_px`; (filled, average price). Halts if it never settles."""
        meta = leg.meta
        if not tradable(qty, ref_px, meta):      # the venue would only reject it, every tick
            raise Halt(f"{leg.venue.name} {why} {qty} under the venue minimum: close by hand")
        sign = 1 if side == "buy" else -1
        px = meta.round_px(ref_px * (1 + sign * cap_bps / 1e4), up=side != "buy")   # never past the cap
        self._seq += 1
        coid = f"{self.instance}-{coid_part(leg.market)}-{self._seq}"
        t0 = self.clock()
        error = None
        try:
            result = await leg.venue.place(OrderRequest(coid, leg.market, side, px, qty, post_only=False,
                                                        reduce_only=reduce_only))
        except VenueRejected as e:
            result, error = REJECTED, str(e)
        except VenueError as e:                  # may have reached the venue
            result, error = UNKNOWN, str(e)
        st: Optional[OrderStatus] = None
        if result in (ACCEPTED, UNKNOWN):
            placed = self.clock()                # place() may itself wait (lighter up to 10s)
            while True:
                try:
                    st = await leg.venue.query_order(coid)
                except (VenueError, RateLimited) as e:   # a failed query says nothing: ask again
                    error = str(e)
                if (st and st.state in TERMINAL) or self.clock() - placed >= self.SETTLE_SEC:
                    break
                await self.sleep(self.POLL_SEC)
        filled = st.filled_qty if st else 0.0
        avg = (st.avg_px or px) if st and filled > 0 else None
        settled = result not in (ACCEPTED, UNKNOWN) or (st is not None and st.state in TERMINAL)
        self.errors = self.errors + 1 if error or result == RATE_LIMITED else 0
        self.ledger.append("leg", ts=self.wall(), market=leg.market, venue=leg.venue.name, coid=coid,
                           why=why, side=side, px=px, ref_px=ref_px, qty=qty, result=result,
                           state=st.state if st else None, filled=filled, avg_px=avg,
                           avg_est=bool(filled and not (st and st.avg_px)),
                           ms=round((self.clock() - t0) * 1000), error=error)
        if not settled:
            raise Halt(f"{leg.venue.name} {coid} ({why}) never settled: position unknown")
        return filled, avg

    async def _follow(self, side: str, qty: float, ref_px: float, why: str,
                      reduce_only: bool) -> tuple[float, Optional[float]]:
        """Second leg: up to `qty`, retrying wider while short and inside the window."""
        meta = self.second.meta
        got = cost = 0.0
        start = self.clock()
        for i in range(1 + self.RETRIES):
            rest = floor_step(qty - got, meta.qty_step)
            if rest < meta.qty_step / 2 or not tradable(rest, ref_px, meta):
                break
            if i:
                if self.clock() - start >= self.RETRY_SEC:
                    break
                await self.sleep(self.RETRY_PAUSE_SEC)
            q, p = await self.ioc(self.second, side, rest, ref_px, self.SECOND_CAP_BPS + i * self.WIDEN_BPS,
                                  why, reduce_only)
            got, cost = got + q, cost + q * (p or 0.0)
        return got, (cost / got if got else None)

    def unhedged(self, gap: float) -> bool:
        """More than a step apart: the second leg did not follow (sub-step residue is the grids' rounding)."""
        return gap > max(self.first.meta.qty_step, self.second.meta.qty_step)

    async def open(self, side1: str, side2: str, qty: float, ref1: float, ref2: float) -> Optional[Legs]:
        """Open `qty` on both legs, the second as far as it follows; None when the first filled nothing."""
        q1, p1 = await self.ioc(self.first, side1, qty, ref1, self.FIRST_CAP_BPS, "open")
        if q1 <= 0:
            return None
        q2, p2 = await self._follow(side2, q1, ref2, "open", reduce_only=False)
        return Legs(q1, p1, q2, p2)

    async def flatten(self, leg: Leg, side: str, qty: float, ref_px: float) -> tuple[float, Optional[float]]:
        """Reduce-only IOC `FLATTEN_CAP_BPS` past `ref_px` on one leg; (taken off, average price)."""
        # shortcut: capped off this tick's depth price, which may be a few seconds old after a
        # failed hedge; walk the live book if a flatten ever misses
        return await self.ioc(leg, side, qty, ref_px, self.FLATTEN_CAP_BPS, "flatten", reduce_only=True)

    async def free_margin(self) -> float:
        """The smaller venue's available margin in USD; 0 when a venue cannot say."""
        got = [await cast(Any, leg.venue).equity() for leg in (self.first, self.second)]  # adapters' (equity, free)
        return min(g[1] if g else 0.0 for g in got)

    async def close(self, side1: str, side2: str, qty: float, ref1: float, ref2: float) -> Legs:
        """Close up to `qty`, first leg first; the second follows what the first closed, as far as it can."""
        q1, p1 = await self.ioc(self.first, side1, qty, ref1, self.FIRST_CAP_BPS, "close", reduce_only=True)
        if q1 <= 0:
            return Legs(0.0, None, 0.0, None)
        q2, p2 = await self._follow(side2, q1, ref2, "close", reduce_only=True)
        return Legs(q1, p1, q2, p2)              # the caller levels a second leg that fell short


class Trader:
    """Live: the pair's signals executed in B order, the legs' actual fills booked into the rule.

    A close that the first leg only partly fills leaves the pair `closing`: every later tick
    with books closes the rest, whatever the rule now says, and after `CLOSING_ALERT_SEC`
    an `alert` event is written once. `Halt` from the executor is logged as a `halt` event,
    then propagates: stop trading.

    Every event carries the position (`pos`, with the rule in `state`): a restart resumes
    from the newest one (`restore`) after `reconcile` agrees with the venues. New opens
    stop while: today's realized loss (UTC day) exceeds `MAX_DAY_LOSS_USD` — opens only
    happen flat, so nothing is unrealized then; either venue's free margin is under
    `min_margin` (half the notional per leg); or, until a restart, after `MAX_ERRORS` consecutive venue errors.
    A stale book (> `max_age_ms`, 1s) already yields no quote and so no open. Legs more
    than a step apart are levelled first: the excess is flattened, the only automatic close.
    """
    CLOSING_ALERT_SEC = 60.0
    MAX_DAY_LOSS_USD = 10.0
    MAX_ERRORS = 3
    MARGIN_RETRY_SEC = 10.0                  # a failed margin check is not asked again sooner

    def __init__(self, pair: live.Pair, ex: Executor, *, first_is_a: bool, ledger: Ledger, market: str,
                 notional: float, wall: Callable[[], float] = time.time) -> None:
        self.pair, self.ex, self.first_is_a, self.ledger, self.market = pair, ex, first_is_a, ledger, market
        self.notional, self.wall = notional, wall
        self.q1 = self.q2 = 0.0                  # open quantity on the first / second leg
        self.closing: Optional[dict] = None
        self.blocked: Optional[str] = None       # sticky until a restart: no new opens
        self.block_logged: Optional[str] = None
        self.halt_reason: Optional[str] = None   # set by FillCheck; raised on the next tick
        self.margin_retry_at, self.margin_why = 0.0, ""

    def _log(self, kind: str, **data: Any) -> None:
        pos = {"ea": self.pair.ea, "eb": self.pair.eb, "q1": self.q1, "q2": self.q2, "closing": self.closing}
        self.ledger.append(kind, ts=self.wall(), market=self.market, paper=False,
                           state=self.pair.rule.state(), pos=pos, **data)

    def restore(self) -> None:
        """Resume the position of the ledger's newest live trader event; none: flat."""
        rows = [e for e in self.ledger.events() if "pos" in e]
        if not rows:
            return
        ev = rows[-1]
        self.pair.rule.restore(ev["state"])
        pos = ev["pos"]
        self.pair.ea, self.pair.eb, self.q1, self.q2 = pos["ea"], pos["eb"], pos["q1"], pos["q2"]
        self.closing = pos["closing"]

    def close_all(self, reason: str) -> None:
        """Start closing the whole position; each later tick with books closes what is left."""
        if self.pair.rule.side and not self.closing:
            self.closing = {"reason": reason, "since": self.wall(), "alerted": False,
                            "q1": 0.0, "c1": 0.0, "q2": 0.0, "c2": 0.0}

    def held(self) -> tuple[float, float]:
        """Signed position (+ long) this trader holds on the first and second leg."""
        long_a = 1 if self.pair.rule.side > 0 else -1
        s1 = long_a if self.first_is_a else -long_a
        return s1 * self.q1, -s1 * self.q2

    async def reconcile(self) -> Optional[str]:
        """What the venues hold against what this trader holds; None when they agree."""
        bad = []
        for leg, want in zip((self.ex.first, self.ex.second), self.held()):
            got = await leg.venue.position(leg.market)
            if abs(got - want) > leg.meta.qty_step / 2:
                bad.append(f"{leg.venue.name} {leg.market}: venue {got}, ledger {want}")
        return "; ".join(bad) or None

    @property
    def min_margin(self) -> float:
        return self.notional / 2         # free margin per venue to open: $250 at the original $500/leg

    def day_usd(self) -> float:
        """Live rounds' realized USD since 00:00 UTC."""
        start = self.wall() // 86400 * 86400
        return sum(e["usd"] for e in self.ledger.events("round") if e["ts"] >= start and not e.get("paper"))

    async def _why_not_open(self) -> Optional[str]:
        if self.ex.errors >= self.MAX_ERRORS and not self.blocked:
            self.blocked = f"{self.ex.errors} consecutive venue errors"
        if self.blocked:
            return self.blocked
        if (usd := self.day_usd()) < -self.MAX_DAY_LOSS_USD:
            return f"day loss ${-usd:.2f}"
        if self.wall() < self.margin_retry_at:
            return self.margin_why
        try:
            free = await self.ex.free_margin()
            why = f"free margin ${free:.0f}" if free < self.min_margin else ""
        except (VenueError, RateLimited) as e:
            why = f"free margin unknown: {e}"
        if why:
            self.margin_retry_at, self.margin_why = self.wall() + self.MARGIN_RETRY_SEC, why
        return why or None

    def _legs(self, side: int, qa: sim.Quote, qb: sim.Quote, opening: bool) -> tuple[str, float, str, float]:
        """(first side, its depth price, second side, its depth price) for pair side `side`."""
        sell_a = (side < 0) == opening          # short A opens by selling A and closes by buying it
        a = ("sell", qa[2]) if sell_a else ("buy", qa[3])
        b = ("buy", qb[3]) if sell_a else ("sell", qb[2])
        (s1, r1), (s2, r2) = (a, b) if self.first_is_a else (b, a)
        return s1, r1, s2, r2

    def _ab(self, p1: Optional[float], p2: Optional[float]) -> tuple[float, float]:
        pa, pb = (p1, p2) if self.first_is_a else (p2, p1)
        return float(pa or 0.0), float(pb or 0.0)

    async def tick(self, t: int, qa: Optional[sim.Quote], qb: Optional[sim.Quote]) -> None:
        try:
            await self._tick(t, qa, qb)
        except Halt as e:
            self._log("halt", reason=str(e), t=t, q1=self.q1, q2=self.q2)
            raise

    async def _tick(self, t: int, qa: Optional[sim.Quote], qb: Optional[sim.Quote]) -> None:
        if self.halt_reason:
            raise Halt(self.halt_reason)
        sig = self.pair.signal(t, qa, qb)        # every tick: the center moves on
        if qa and qb and self.ex.unhedged(abs(self.q1 - self.q2)):
            await self._level(t, qa, qb)
            return
        if self.closing:
            if qa and qb:
                await self._close(t, qa, qb)
            if self.closing and not self.closing["alerted"] and \
                    self.wall() - self.closing["since"] > self.CLOSING_ALERT_SEC:
                self.closing["alerted"] = True
                self._log("alert", what="closing", closing_sec=self.wall() - self.closing["since"],
                          q1=self.q1, q2=self.q2)
            return
        if sig is None:
            return
        assert qa and qb                          # a signal needs both books
        if sig["kind"] == "close":
            self.close_all(sig["reason"])
            await self._close(t, qa, qb)
            return
        if why := await self._why_not_open():
            if why != self.block_logged:
                self._log("block", why=why, t=t)
                self.block_logged = why
            return
        side = sig["side"]
        s1, r1, s2, r2 = self._legs(side, qa, qb, opening=True)
        qty = size(self.notional, r1, self.ex.first.meta, self.ex.second.meta)
        if not qty:
            self._log("skip", why="size under a venue minimum", t=t, px=r1)
            return
        legs = await self.ex.open(s1, s2, qty, r1, r2)
        if legs is None:
            self._log("no_fill", t=t, side=side, qty=qty, px=r1)
            return
        slip = (legs.p1 or r1) / r1 - 1 if s1 == "buy" else 1 - (legs.p1 or r1) / r1
        edge = sig["edge_bps"] - slip * 1e4       # the edge left at the first leg's actual price
        self.q1, self.q2 = legs.q1, legs.q2
        ea, eb = self._ab(legs.p1, legs.p2)
        ev = self.pair.opened(t, side, sig["mid"], ea, eb, decided_t=sig["decided_t"],
                              decided_mid=sig["decided_mid"], center=sig["center"], q1=legs.q1, q2=legs.q2, qty=qty,
                              edge_bps=sig["edge_bps"], edge_filled_bps=edge,
                              degraded=edge < self.pair.rule.entry_bps)
        self._log(ev.pop("kind"), **ev)
        if self.ex.unhedged(abs(self.q1 - self.q2)):  # the hedge fell short: level, then stop
            await self._level(t, qa, qb)
            if self.q1 <= 0:
                self.pair.rule.closed("unhedged")   # nothing left open
            raise Halt(f"second leg hedged {legs.q2} of {legs.q1}; first leg levelled to {self.q1}")

    async def _close(self, t: int, qa: sim.Quote, qb: sim.Quote) -> None:
        c = self.closing
        assert c is not None
        s1, r1, s2, r2 = self._legs(self.pair.rule.side, qa, qb, opening=False)
        legs = await self.ex.close(s1, s2, self.q1, r1, r2)
        c["q1"] += legs.q1
        c["c1"] += legs.q1 * (legs.p1 or 0.0)
        c["q2"] += legs.q2
        c["c2"] += legs.q2 * (legs.p2 or 0.0)
        self.q1 = floor_step(max(self.q1 - legs.q1, 0.0), self.ex.first.meta.qty_step)
        self.q2 = max(self.q2 - legs.q2, 0.0)
        if self.ex.unhedged(abs(self.q1 - self.q2)):
            await self._level(t, qa, qb)          # finishes the round if that was the rest
            return
        if self.q1 > 0:
            if legs.q1:
                self._log("close_part", t=t, q1_done=legs.q1, q2_done=legs.q2)
            return
        self._finish(t)

    def _finish(self, t: int) -> None:
        c = self.closing
        assert c is not None
        xa, xb = self._ab(c["c1"] / c["q1"], c["c2"] / c["q2"] if c["q2"] else None)
        ev = self.pair.closed(t, c["reason"], xa, xb, q1=c["q1"], q2=c["q2"],
                              closing_sec=self.wall() - c["since"])
        ev["usd"] = ev["pnl_bps"] / 1e4 * c["q1"] * (self.pair.ea if self.first_is_a else self.pair.eb)  # filled size
        self.closing = None
        self._log(ev.pop("kind"), **ev)

    async def _level(self, t: int, qa: sim.Quote, qb: sim.Quote) -> None:
        """The legs hold more than a step apart: flatten the excess on the longer one, or halt."""
        s1, r1, s2, r2 = self._legs(self.pair.rule.side, qa, qb, opening=False)
        first_longer = self.q1 > self.q2
        leg, side, ref = (self.ex.first, s1, r1) if first_longer else (self.ex.second, s2, r2)
        excess = floor_step(abs(self.q1 - self.q2), leg.meta.qty_step)
        done, avg = await self.ex.flatten(leg, side, excess, ref)
        if first_longer:
            self.q1 -= done
        else:
            self.q2 -= done
        if self.closing:                          # flattened quantity is part of the close
            k = "1" if first_longer else "2"
            self.closing["q" + k] += done
            self.closing["c" + k] += done * (avg or ref)
        self._log("level", t=t, venue=leg.venue.name, excess=excess, done=done)
        if self.ex.unhedged(abs(self.q1 - self.q2)):
            raise Halt(f"levelling {leg.venue.name}: flattened {done} of {excess}")
        if self.closing and self.q1 <= 0:
            self._finish(t)


class FillCheck:
    """Background reconciliation: books both legs' venue fills (with fees) into the ledger and,
    for every IOC this run sent, compares the venue's fills with what `query_order` reported.
    `poll` returns the first mismatch, which should halt trading."""
    GRACE_SEC = 30.0                             # fills may be listed a little after the order settles

    def __init__(self, legs: tuple[Leg, ...], ledger: Ledger, wall: Callable[[], float] = time.time) -> None:
        self.legs, self.ledger, self.wall = legs, ledger, wall
        self.cursor: dict[str, Optional[str]] = {}
        self.since = max((e["seq"] for e in ledger.events("leg")), default=0)

    async def poll(self) -> Optional[str]:
        for leg in self.legs:
            name = leg.venue.name
            fills, self.cursor[name] = await leg.venue.fetch_fills(leg.market, self.cursor.get(name))
            for f in fills:
                self.ledger.book_fill(name, f)
        step = {leg.venue.name: leg.meta.qty_step for leg in self.legs}
        for e in self.ledger.events("leg", self.since):
            if self.wall() - e["ts"] < self.GRACE_SEC:
                continue
            got = self.ledger.filled(e["venue"], e["coid"])
            if abs(got - e["filled"]) > step[e["venue"]] / 2:
                return f"{e['venue']} {e['coid']}: venue fills {got}, booked {e['filled']}"
        return None
