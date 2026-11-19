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

from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.strategy import Desired, Quote
from entropy_arb.maker.venue import (ACCEPTED, FILLED, LOST, OPEN, RATE_LIMITED, REJECTED,
                                     TERMINAL, UNKNOWN, Fill, OrderRequest, Venue, VenueError,
                                     coid_part)

LIVE, PARTIAL, CANCEL_PENDING = "live", "partial", "cancel_pending"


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

    @property
    def remaining(self) -> float:
        return self.qty - self.filled


class Lifecycle:
    def __init__(self, venue: Venue, ledger: Ledger, market: str, instance: str,
                 clock: Callable[[], float], cfg: Mapping[str, Any]) -> None:
        self.venue, self.ledger, self.market = venue, ledger, market
        self.instance, self.clock, self.cfg = instance, clock, cfg
        self.live: Dict[str, _Order] = {}  # side -> its one non-terminal order
        self._seq = len(ledger.events("intent"))  # keeps coids unique across restarts
        self._rejects: Dict[str, int] = {}             # side -> post-only rejects in a row
        self._reject_book: Dict[str, float] = {}       # side -> book ts of the last reject
        self._backoff_until: Dict[str, float] = {}
        self.errors = 0  # consecutive place/cancel transport failures (risk: N_err)

    def resting(self) -> Desired:
        """Our non-terminal orders as (price, remaining), for the strategy snapshot."""
        q = {s: Quote(o.px, o.remaining) for s, o in self.live.items()}
        return Desired(bid=q.get("buy"), ask=q.get("sell"))

    @property
    def has_unknown(self) -> bool:
        return any(o.state == UNKNOWN for o in self.live.values())

    def worst_case(self, position: float) -> Tuple[float, float]:
        """(longest, shortest) position if every non-terminal order fills in full."""
        rem = {s: o.remaining for s, o in self.live.items()}
        return position + rem.get("buy", 0.0), position - rem.get("sell", 0.0)

    def _log(self, kind: str, coid: str, **data: Any) -> None:
        self.ledger.append(kind, ts=self.clock(), market=self.market, venue=self.venue.name,
                           coid=coid, **data)

    def _final(self, o: _Order, state: str) -> None:
        self._log("order_final", o.coid, state=state, filled=o.filled)
        del self.live[o.side]

    def on_fill(self, f: Fill) -> None:
        """Book a newly ledgered fill against our live order."""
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
            if o and o.state in (LIVE, PARTIAL) and self._must_cancel(o, want) \
                    and await self._cancel(o):
                o.state = CANCEL_PENDING
            if o and o.state == CANCEL_PENDING:
                st = await self.venue.query_order(o.coid)
                if st and st.state in TERMINAL:
                    self._final(o, st.state)
            if side not in self.live and want and self._may_place(side):
                await self._place(side, want)

    async def _place(self, side: str, want: Quote) -> None:
        self._seq += 1
        coid = f"{self.instance}-{coid_part(self.market)}-{side}-{self._seq}"
        self._log("intent", coid, action="place", side=side, px=want.px, qty=want.qty,
                  reduce_only=want.reduce_only)
        try:
            result = await self.venue.place(OrderRequest(coid, self.market, side, want.px, want.qty,
                                                         reduce_only=want.reduce_only))
            self.errors = 0
        except VenueError as e:  # it may have reached the venue: treat as unknown
            self.errors += 1
            self._log("venue_error", coid, call="place", error=str(e))
            result = UNKNOWN
        self._log("place_result", coid, result=result)
        o = _Order(coid, side, want.px, want.qty, LIVE if result == ACCEPTED else UNKNOWN,
                   self.clock())
        self.live[side] = o
        if result == UNKNOWN:
            o.deadline = self.clock() + self.cfg["unknown_window_sec"]
            await self._probe(o)
        elif result == ACCEPTED:
            self._rejects[side] = 0
        elif result == RATE_LIMITED:  # never placed: re-price on the next book, not a reject
            self._final(o, RATE_LIMITED)
            self._reject_book[side] = self.venue.book(self.market).last_update_ts
        else:  # post-only rejected: no chasing, wait for the next book
            self._final(o, REJECTED)
            self._reject_book[side] = self.venue.book(self.market).last_update_ts
            self._rejects[side] = self._rejects.get(side, 0) + 1
            if self._rejects[side] >= self.cfg["n_reject"]:
                self._rejects[side] = 0
                self._backoff_until[side] = self.clock() + self.cfg["t_backoff_sec"]
                self._log("side_backoff", coid, side=side, until=self._backoff_until[side])

    async def _cancel(self, o: _Order) -> bool:
        """Send a cancel; False if it failed in transport (the order stays as it was)."""
        self._log("intent", o.coid, action="cancel")
        try:
            ack = await self.venue.cancel(o.coid)
        except VenueError as e:
            self.errors += 1
            self._log("venue_error", o.coid, call="cancel", error=str(e))
            return False
        self.errors = 0
        self._log("cancel_ack", o.coid, ack=ack)
        return True

    async def _probe(self, o: _Order) -> None:
        """Ask the venue about an UNKNOWN order by its clientOrderId."""
        st = await self.venue.query_order(o.coid)
        if st is None:
            if self.clock() >= o.deadline:
                # best effort: should it surface late, it must not rest beside a replacement
                await self._cancel(o)
                self._final(o, LOST)
        elif st.state == OPEN:
            o.state = PARTIAL if o.filled > 0 else LIVE
            self._log("order_found", o.coid, state=st.state, filled=st.filled_qty)
        else:
            self._final(o, st.state)
