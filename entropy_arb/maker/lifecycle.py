"""Order lifecycle: turn desired quotes into place / cancel calls, one order per side.

Every send is preceded by an `intent` event in the ledger. A side gets a new
order only after its previous order reached a terminal state, so a side never
has two live orders. Desired quantity means remaining quantity: partial fills
are not topped up, but a remaining quantity above the desired one is cancelled.

Debounce: a price change is acted on only after the order rested
`t_min_rest_sec` and only if it moves at least `min_reprice_bps`; a side the
strategy dropped, or one whose remaining is too large, is cancelled at once.
After a post-only reject the side waits for the next book update; `n_reject`
rejects in a row pause it for `t_backoff_sec`.

A timed-out place is queried by its clientOrderId at once and on every pass:
found open, it is adopted; found terminal, it is finalised; never found within
`unknown_window_sec`, it is declared lost and the side is released. Until then
the side places nothing and its full remaining counts toward worst-case risk.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Mapping, Optional, Tuple

from entropy_arb.book import floor_step
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.strategy import Desired, Quote
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, LOST, OPEN, RATE_LIMITED, REJECTED,
                                     TERMINAL, UNKNOWN, Fill, OrderRequest, Venue, VenueError,
                                     VenueRejected, coid_part)

LIVE, PARTIAL, CANCEL_PENDING = "live", "partial", "cancel_pending"


@dataclass
class _Chain:
    batch_id: str
    target_qty: float
    initial_close_qty: float = 0.0
    ledger_fills: Dict[str, float] = field(default_factory=dict)
    venue_fills: Dict[str, float] = field(default_factory=dict)
    first_fill_ts: Optional[float] = None
    closed: bool = False

    @property
    def filled(self) -> float:
        coids = set(self.ledger_fills) | set(self.venue_fills)
        return sum(max(self.ledger_fills.get(k, 0.0), self.venue_fills.get(k, 0.0)) for k in coids)

    @property
    def open_filled(self) -> float:
        return max(0.0, self.filled - self.initial_close_qty)

    def record_fill(self, coid: str, qty: float, ts: float) -> None:
        self.ledger_fills[coid] = self.ledger_fills.get(coid, 0.0) + qty
        self.first_fill_ts = ts if self.first_fill_ts is None else min(self.first_fill_ts, ts)

    def record_venue_filled(self, coid: str, filled_qty: float) -> None:
        self.venue_fills[coid] = max(self.venue_fills.get(coid, 0.0), filled_qty)

    def remaining(self, step: float) -> float:
        return 0.0 if self.closed else floor_step(max(0.0, self.target_qty - self.open_filled), step)

    def is_complete(self, half_step: float) -> bool:
        return self.target_qty - self.open_filled < half_step


@dataclass
class _Order:
    coid: str
    side: str
    px: float
    qty: float
    state: str
    placed_at: float
    filled: float = 0.0
    deadline: float = float("inf")  # UNKNOWN only: give up looking after this
    cancelling: bool = False        # a cancel for this order is in flight

    @property
    def remaining(self) -> float:
        return self.qty - self.filled


class Lifecycle:
    def __init__(self, venue: Venue, ledger: Ledger, market: str, instance: str,
                 clock: Callable[[], float], cfg: Mapping[str, Any],
                 order_chain: bool = False) -> None:
        self.venue, self.ledger, self.market = venue, ledger, market
        self.instance, self.clock, self.cfg = instance, clock, cfg
        self._order_chain = order_chain
        self.live: Dict[str, _Order] = {}  # side -> its one non-terminal order
        self._chains: Dict[str, _Chain] = {}
        self._coid_chain: Dict[str, _Chain] = {}
        self._seq = len(ledger.events("intent"))  # keeps coids unique across restarts
        self._rejects: Dict[str, int] = {}             # side -> post-only rejects in a row
        self._reject_book: Dict[str, float] = {}       # side -> book ts of the last reject
        self._backoff_until: Dict[str, float] = {}
        self.errors = 0  # consecutive place/cancel transport failures (risk: N_err)
        self._unknown_since: Optional[float] = None
        self._lost_unresolved: bool = False
        # side -> (coid, venue filled qty, since): a final the ledger has not booked yet
        self._unbooked: Dict[str, Tuple[str, float, float]] = {}

    def resting(self) -> Desired:
        """Our non-terminal orders as (price, remaining), for the strategy snapshot."""
        q = {s: Quote(o.px, o.remaining, placed_at=o.placed_at) for s, o in self.live.items()}
        return Desired(bid=q.get("buy"), ask=q.get("sell"))

    def chain_remainings(self) -> Dict[str, float]:
        """Remaining open-chain quantities by side (0.0 when waiting for batch exit)."""
        step = self.venue.meta(self.market).qty_step
        return {side: c.remaining(step) for side, c in self._chains.items()}

    def peek_fill_batch(self, f: Fill) -> Dict[str, Any]:
        """Return batch_id and earliest fill timestamp for a chain fill, or {}."""
        if not self._order_chain:
            return {}
        c = self._coid_chain.get(f.coid)
        if c is None:
            return {}
        first_ts = min(c.first_fill_ts, f.ts) if c.first_fill_ts is not None else f.ts
        return {"batch_id": c.batch_id, "first_fill_ts": first_ts}

    def release_exited_chains(self, batch_exited: bool) -> None:
        """Release filled order chains only when batch exit criteria are all met."""
        if not self._order_chain or not batch_exited:
            return
        half_step = self.venue.meta(self.market).qty_step / 2
        for side, c in list(self._chains.items()):
            if side not in self.live and c.filled >= half_step:
                del self._chains[side]

    def order_states(self) -> Dict[str, str]:
        """Current non-terminal passive order states by side."""
        return {side: o.state for side, o in self.live.items()}

    def open_chain_sides(self) -> FrozenSet[str]:
        """Sides with an active or filled-but-unreleased opening chain."""
        half_step = self.venue.meta(self.market).qty_step / 2
        return frozenset(
            side for side, c in self._chains.items() if side in self.live or c.filled >= half_step
        )

    def active_batch_id(self) -> Optional[str]:
        """Batch ID of a non-closed or open-order chain on the passive venue, if any."""
        for side, c in self._chains.items():
            if side in self.live or not c.closed:
                return c.batch_id
        for c in self._chains.values():
            return c.batch_id
        return None

    @property
    def has_unknown(self) -> bool:
        return any(o.state == UNKNOWN for o in self.live.values())

    def oldest_unknown_age(self) -> float:
        """Age in seconds since an unresolved UNKNOWN order was first seen, or 0.0."""
        if self._unknown_since is not None:
            return max(0.0, self.clock() - self._unknown_since)
        return 0.0

    def on_clean_reconcile(self) -> None:
        """Clear unresolved LOST latch once REST reconcile confirms venue positions."""
        self._lost_unresolved = False
        if not self.has_unknown:
            self._unknown_since = None

    def worst_case(self, position: float) -> Tuple[float, float]:
        """(longest, shortest) position if every non-terminal order fills in full."""
        rem = {s: o.remaining for s, o in self.live.items()}
        return position + rem.get("buy", 0.0), position - rem.get("sell", 0.0)

    def _log(self, kind: str, coid: str, **data: Any) -> None:
        if self._order_chain and coid in self._coid_chain:
            c = self._coid_chain[coid]
            data.setdefault("batch_id", c.batch_id)
            if c.first_fill_ts is not None:
                data.setdefault("first_fill_ts", c.first_fill_ts)
        self.ledger.append(kind, ts=self.clock(), market=self.market, venue=self.venue.name,
                           coid=coid, **data)

    def _final(self, o: _Order, state: str, venue_filled: Optional[float] = None) -> None:
        filled = max(o.filled, venue_filled) if venue_filled is not None else o.filled
        self._log("order_final", o.coid, state=state, filled=filled)
        if filled > o.filled + self.venue.meta(self.market).qty_step / 2:
            self._unbooked[o.side] = (o.coid, filled, self.clock())
        del self.live[o.side]
        if not self._order_chain:
            return
        c = self._coid_chain.get(o.coid)
        if c is None:
            return
        if venue_filled is not None:
            c.record_venue_filled(o.coid, venue_filled)
        half_step = self.venue.meta(self.market).qty_step / 2
        if c.open_filled < half_step and state in (CANCELED, REJECTED, RATE_LIMITED, LOST):
            if self._chains.get(o.side) is c:
                del self._chains[o.side]
        elif c.is_complete(half_step):
            c.closed = True

    def on_fill(self, f: Fill) -> None:
        """Book a newly ledgered fill against our live order."""
        if self._order_chain:
            c = self._coid_chain.get(f.coid)
            if c is not None:
                c.record_fill(f.coid, f.qty, f.ts)
        o = self.live.get(f.side)
        if o is None or o.coid != f.coid:
            return
        o.filled += f.qty
        if o.remaining < self.venue.meta(self.market).qty_step / 2:
            self._final(o, FILLED)
        elif o.state == LIVE:
            o.state = PARTIAL

    def _must_cancel(self, o: _Order, want: Optional[Quote]) -> bool:
        slack = self.cfg["qty_tol"] + self.venue.meta(self.market).qty_step / 2
        if want is None or o.remaining > want.qty + slack:
            return True
        rested = self.clock() - o.placed_at >= self.cfg["t_min_rest_sec"]
        return rested and abs(want.px - o.px) / o.px * 1e4 >= self.cfg["min_reprice_bps"] - 1e-9

    def _may_place(self, side: str) -> bool:
        if self.clock() < self._backoff_until.get(side, float("-inf")):
            return False
        last_reject = self._reject_book.get(side)
        return last_reject is None or self.venue.book(self.market).last_update_ts > last_reject

    async def apply(self, desired: Desired) -> None:
        for side, want in (("buy", desired.bid), ("sell", desired.ask)):
            o = self.live.get(side)
            if o and o.state == UNKNOWN:
                await self._probe(o)
                o = self.live.get(side)
            if o and o.state in (LIVE, PARTIAL) and not o.cancelling and self._must_cancel(o, want):
                reason = (desired.why.get(side) or "dropped") if want is None else (
                    "oversize" if o.remaining > want.qty + self.cfg["qty_tol"]
                    + self.venue.meta(self.market).qty_step / 2 else "reprice")
                if self._order_chain and (
                    want is None or want.is_reducing
                    or (want.open_qty is not None and want.open_qty <= 0)
                ):
                    c = self._chains.get(side)
                    if c is not None and c.open_filled >= self.venue.meta(self.market).qty_step / 2:
                        c.closed = True
                if await self._cancel(o, reason):
                    o.state = CANCEL_PENDING
            if o and o.state == CANCEL_PENDING:
                st = await self.venue.query_order(o.coid)
                if st and st.state in TERMINAL:
                    self._final(o, st.state, venue_filled=st.filled_qty)
            if side not in self.live and want and self._may_place(side) and not (
                    want.reduce_only and self._fill_unbooked(side)):
                await self._place(side, want)

    def _fill_unbooked(self, side: str) -> bool:
        """A reduce-only quote is sized to the booked position, so wait until the last
        final's venue fills reach the ledger; otherwise it re-sells the same inventory.
        Bounded by `unknown_window_sec`: the deadline IOC unwind still backs this up."""
        pend = self._unbooked.get(side)
        if pend is None:
            return False
        coid, qty, since = pend
        if (self.ledger.filled(self.venue.name, coid) >= qty - self.venue.meta(self.market).qty_step / 2
                or self.clock() - since >= self.cfg["unknown_window_sec"]):
            del self._unbooked[side]
            return False
        return True

    async def _place(self, side: str, want: Quote) -> None:
        extra: Dict[str, Any] = {}
        if self._order_chain and not want.is_reducing:
            meta = self.venue.meta(self.market)
            open_want = want.open_qty if want.open_qty is not None else want.qty
            close_want = max(0.0, want.qty - open_want)
            c = self._chains.get(side)
            if c is not None:
                if c.closed:
                    return
                rem = c.remaining(meta.qty_step)
                open_capped = min(open_want, rem)
                qty = floor_step(close_want + open_capped, meta.qty_step)
                is_red = open_capped <= 0 and close_want > 0
                if qty <= 0 or qty < meta.min_qty or qty * want.px < meta.min_notional:
                    if open_capped <= 0:
                        c.closed = True
                    return
                want = Quote(want.px, qty, reduce_only=want.reduce_only,
                             is_reducing=is_red, open_qty=open_capped)
            else:
                c = _Chain(
                    batch_id=f"{self.instance}-{coid_part(self.market)}-{side}-b{self._seq + 1}",
                    target_qty=open_want,
                    initial_close_qty=close_want,
                )
                self._chains[side] = c
        self._seq += 1
        coid = f"{self.instance}-{coid_part(self.market)}-{side}-{self._seq}"
        if self._order_chain and not want.is_reducing and side in self._chains:
            self._coid_chain[coid] = self._chains[side]
        self._log("intent", coid, action="place", side=side, px=want.px, qty=want.qty,
                  reduce_only=want.reduce_only, **extra)
        try:
            result = await self.venue.place(OrderRequest(coid, self.market, side, want.px, want.qty,
                                                         reduce_only=want.reduce_only,
                                                         is_reducing=want.is_reducing))
            self.errors = 0
        except VenueRejected as e:  # a definite refusal: the order does not exist (spec: N_err)
            self.errors += 1
            self._log("venue_error", coid, call="place", error=str(e))
            result = REJECTED
        except VenueError as e:  # it may have reached the venue: treat as unknown
            self.errors += 1
            self._log("venue_error", coid, call="place", error=str(e))
            result = UNKNOWN
        self._log("place_result", coid, result=result)
        o = _Order(coid, side, want.px, want.qty, LIVE if result == ACCEPTED else UNKNOWN,
                   self.clock())
        self.live[side] = o
        if result == UNKNOWN:
            if self._unknown_since is None:
                self._unknown_since = self.clock()
            o.deadline = self.clock() + self.cfg["unknown_window_sec"]
            await self._probe(o)
        elif result == ACCEPTED:
            self._rejects[side] = 0
        elif result == RATE_LIMITED:  # never placed: re-price on the next book, not a reject
            self._final(o, RATE_LIMITED)
            self._reject_book[side] = self.venue.book(self.market).last_update_ts
        else:  # post-only or venue rejected: no chasing, wait for the next book
            self._final(o, REJECTED)
            self._reject_book[side] = self.venue.book(self.market).last_update_ts
            self._rejects[side] = self._rejects.get(side, 0) + 1
            if self._rejects[side] >= self.cfg["n_reject"]:
                self._rejects[side] = 0
                self._backoff_until[side] = self.clock() + self.cfg["t_backoff_sec"]
                self._log("side_backoff", coid, side=side, until=self._backoff_until[side])

    def fast_cancel(self, side: str, reason: str, **note: Any) -> Optional[Awaitable[None]]:
        """Claim this side's live order for a cancel sent outside apply(); returns the send
        for the caller to schedule, or None if nothing is cancellable or a cancel is in flight.
        The next apply() sees CANCEL_PENDING and finalises the order as usual."""
        o = self.live.get(side)
        if o is None or o.state not in (LIVE, PARTIAL) or o.cancelling:
            return None
        o.cancelling = True  # claimed now: the send runs only on the next loop turn
        return self._fast_cancel(o, reason, note)

    async def _fast_cancel(self, o: _Order, reason: str, note: Dict[str, Any]) -> None:
        try:
            if await self._cancel(o, reason, **note) and o.state in (LIVE, PARTIAL):
                o.state = CANCEL_PENDING
        finally:
            o.cancelling = False

    async def _cancel(self, o: _Order, reason: str = "", **note: Any) -> bool:
        """Send a cancel; False if it failed in transport (the order stays as it was)."""
        self._log("intent", o.coid, action="cancel", reason=reason, **note)
        o.cancelling = True
        try:
            ack = await self.venue.cancel(o.coid)
        except VenueError as e:
            self.errors += 1
            self._log("venue_error", o.coid, call="cancel", error=str(e))
            return False
        finally:
            o.cancelling = False
        self.errors = 0
        self._log("cancel_ack", o.coid, ack=ack)
        return True

    async def _probe(self, o: _Order) -> None:
        """Ask the venue about an UNKNOWN order by its clientOrderId."""
        st = await self.venue.query_order(o.coid)
        if st is None:
            if self.clock() >= o.deadline:
                # best effort: should it surface late, it must not rest beside a replacement
                self._lost_unresolved = True
                await self._cancel(o)
                self._final(o, LOST)
        elif st.state == OPEN:
            o.state = PARTIAL if o.filled > 0 else LIVE
            self._log("order_found", o.coid, state=st.state, filled=st.filled_qty)
            if not self.has_unknown and not self._lost_unresolved:
                self._unknown_since = None
        else:
            self._final(o, st.state, venue_filled=st.filled_qty)
            if not self.has_unknown and not self._lost_unresolved:
                self._unknown_since = None
