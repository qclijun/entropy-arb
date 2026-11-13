"""Hedge executor: close the gap between the hedge target and what is booked.

The target (desired hedge-venue position, base units) comes from the strategy;
this module only makes it true without duplicates: one IOC at a time, priced
at the hedge venue mid +/- slip, quantities in base units. A short or empty
IOC is not chased: the next attempt waits for a fresh hedge-venue book. A
timed-out IOC is queried, never blindly resent; if the venue still does not
know it after `unknown_window_sec`, it is declared lost and the diff resent.
"""
from __future__ import annotations

from typing import Any, Callable, NamedTuple, Optional

from entropy_arb.book import floor_step
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.venue import (LOST, RATE_LIMITED, TERMINAL, UNKNOWN, OrderRequest, Venue,
                                     VenueError)


class _Sent(NamedTuple):
    coid: str
    qty: float
    book_ts: float     # hedge-venue book the IOC was priced on
    deadline: float    # give up looking for it after this


class Hedger:
    def __init__(self, venue: Venue, ledger: Ledger, market: str, instance: str,
                 clock: Callable[[], float], slip_bps: float, unknown_window_sec: float) -> None:
        self.venue, self.ledger, self.market = venue, ledger, market
        self.instance, self.clock, self.slip_bps = instance, clock, slip_bps
        self.unknown_window_sec = unknown_window_sec
        self._seq = len(ledger.events("intent"))
        self._cursor = ledger.last_cursor(venue.name, market)
        self._pending: Optional[_Sent] = None  # IOC sent, outcome not booked yet
        self._wait_book_after: Optional[float] = None  # book ts of the last short IOC
        self.errors = 0  # consecutive place transport failures (risk: N_err)

    def _log(self, kind: str, coid: str, **data: Any) -> None:
        self.ledger.append(kind, ts=self.clock(), market=self.market, venue=self.venue.name,
                           coid=coid, **data)

    @property
    def has_unknown(self) -> bool:
        """An IOC is out whose outcome is not booked yet."""
        return self._pending is not None

    async def sync_fills(self) -> None:
        fills, cursor = await self.venue.fetch_fills(self.market, self._cursor)
        for f in fills:
            self.ledger.book_fill(self.venue.name, f)
        if cursor != self._cursor:
            self.ledger.save_cursor(self.clock(), self.venue.name, self.market, cursor)
            self._cursor = cursor

    async def _settle(self) -> bool:
        """Book the pending IOC's outcome; False while the venue cannot say."""
        assert self._pending
        coid, qty, book_ts, deadline = self._pending
        st = await self.venue.query_order(coid)
        await self.sync_fills()
        if st is None and self.clock() >= deadline:
            self._log("order_final", coid, state=LOST, filled=0.0)
            self._pending = None
            return True
        if st is None or st.state not in TERMINAL:
            return False
        self._log("order_final", coid, state=st.state, filled=st.filled_qty)
        short = st.filled_qty < qty - self.venue.meta(self.market).qty_step / 2
        self._wait_book_after = book_ts if short else None
        self._pending = None
        return True

    async def step(self, target: float, **note: Any) -> None:
        """Move the booked hedge position toward `target`; `note` is logged on the intent."""
        await self.sync_fills()
        if self._pending and not await self._settle():
            return
        book, meta = self.venue.book(self.market), self.venue.meta(self.market)
        mid = book.mid()
        if mid is None or (self._wait_book_after is not None
                           and book.last_update_ts <= self._wait_book_after):
            return
        diff = target - self.ledger.inventory(self.market, self.venue.name)
        qty = floor_step(abs(diff), meta.qty_step)
        if qty < meta.min_qty or qty * mid < meta.min_notional:
            return  # inside the dead zone; accumulates into the next fill
        side = "buy" if diff > 0 else "sell"
        # round toward mid so the limit never exceeds the slip cap
        px = meta.round_px(mid * (1 + (1 if side == "buy" else -1) * self.slip_bps / 1e4),
                           up=side != "buy")
        self._seq += 1
        coid = f"{self.instance}-{self.market}-hedge-{self._seq}"
        self._log("intent", coid, action="place", side=side, px=px, qty=qty, ioc=True, **note)
        try:
            result = await self.venue.place(OrderRequest(coid, self.market, side, px, qty, post_only=False))
            self.errors = 0
        except VenueError as e:  # it may have reached the venue: treat as unknown
            self.errors += 1
            self._log("venue_error", coid, call="place", error=str(e))
            result = UNKNOWN
        self._log("place_result", coid, result=result)
        if result == RATE_LIMITED:  # never sent: re-price on the next hedge-venue book
            self._log("order_final", coid, state=RATE_LIMITED, filled=0.0)
            self._wait_book_after = book.last_update_ts
            return
        self._pending = _Sent(coid, qty, book.last_update_ts, self.clock() + self.unknown_window_sec)
        if result != UNKNOWN:
            await self._settle()
