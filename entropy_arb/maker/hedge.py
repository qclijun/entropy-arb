"""Hedge executor: close the gap between the hedge target and what is booked.

The target (desired hedge-venue position, base units) comes from the strategy;
this module only makes it true without duplicates: one IOC at a time, priced
at the hedge venue mid +/- slip (or, with `max_slip_bps`, the opposite touch +/- slip
capped at mid +/- max_slip_bps, so a wide spread still crosses), quantities in base units. A short or empty
IOC is not chased: the next attempt waits for a fresh hedge-venue book. A
timed-out IOC is queried, never blindly resent; if the venue still does not
know it after `unknown_window_sec`, it is declared lost and the diff resent.

The same executor runs the L3 unwind on the passive venue with
`reduce_only=True`, booking fills through the core's own pull.

The intent records the mid the IOC was priced on, so the weekly report can split
the hedge leg's P&L into basis (against that mid) and slippage (fill vs mid).
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, List, NamedTuple, Optional

from entropy_arb.book import floor_step
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.venue import (LOST, RATE_LIMITED, REJECTED, TERMINAL, UNKNOWN, OrderRequest,
                                     Fill, RateLimited, Venue, VenueError, VenueRejected, coid_part)

PUSH_GRACE_SEC = 1.0  # with pushed fills booked, REST only backs up a push this late


class _Sent(NamedTuple):
    coid: str
    qty: float
    book_ts: float     # hedge-venue book the IOC was priced on
    deadline: float    # give up looking for it after this
    sent_at: float


class Hedger:
    def __init__(self, venue: Venue, ledger: Ledger, market: str, instance: str,
                 clock: Callable[[], float], slip_bps: float, unknown_window_sec: float,
                 reduce_only: bool = False, tag: str = "hedge",
                 pull_fills: Optional[Callable[[], Awaitable[None]]] = None,
                 reconcile_on_lost: bool = False,
                 dynamic_reduce_only: bool = False,
                 max_slip_bps: Optional[float] = None,
                 idle_sync_sec: float = 0.0,
                 book_pushes: bool = False,
                 band_usd: float = 0.0) -> None:
        self.venue, self.ledger, self.market = venue, ledger, market
        self.instance, self.clock, self.slip_bps = instance, clock, slip_bps
        self.unknown_window_sec = unknown_window_sec
        self.reduce_only, self.tag = reduce_only, tag
        self.reconcile_on_lost = reconcile_on_lost
        self.dynamic_reduce_only = dynamic_reduce_only
        self.max_slip_bps = max_slip_bps
        # our IOCs are booked before `_pending` clears, so with nothing out the pre-step pull only
        # catches outside trades; on a tight request budget it delayed every hedge (live 2026-12-05)
        self.idle_sync_sec = idle_sync_sec
        self._pulled_at = float("-inf")
        # with pushes booking fills, the idle pull is only a backstop: a failing one (live
        # 2026-12-13 Lighter 405 bursts) backs off 1x, 2x, 4x .. idle_sync_sec (cap 60 s)
        self._idle_wait = idle_sync_sec
        self._idle_fails = 0
        # only for a venue whose pushed trades are the REST trades (Lighter: same trade_id);
        # the ledger dedupes by fill_id, so the later REST copy is a no-op
        self.book_pushes = book_pushes
        self.band_usd = band_usd
        self._pushed: List[Fill] = []
        if book_pushes:
            venue.subscribe_fills(self._pushed.append)
        self._pull = pull_fills or self.sync_fills  # the passive venue's fills go through the core
        self._seq = len(ledger.events("intent"))
        self._cursor = ledger.last_cursor(venue.name, market)
        self._in_flight = False
        self._pending: Optional[_Sent] = None  # IOC sent, outcome not booked yet
        self._lost_reconcile_coid: Optional[str] = None  # LOST IOC awaiting position reconcile
        self._late: Optional[str] = None  # coid already logged as fill_late
        self._wait_book_after: Optional[float] = None  # book ts of the last short IOC
        self.errors = 0  # consecutive place transport failures (risk: N_err)
        self._retry_at = 0.0  # after a venue refusal: back off 1, 2, 4 .. 30 s

    def _log(self, kind: str, coid: str, **data: Any) -> None:
        self.ledger.append(kind, ts=self.clock(), market=self.market, venue=self.venue.name,
                           coid=coid, **data)

    @property
    def has_unknown(self) -> bool:
        """An IOC is in flight or out whose outcome is not booked yet, or LOST awaits reconcile."""
        return self._in_flight or self._pending is not None or self._lost_reconcile_coid is not None

    @property
    def has_pushed_fills(self) -> bool:
        """True when WS fills arrived and have not been booked yet."""
        return bool(self._pushed)

    @property
    def tradable(self) -> bool:
        """Last order went through, the stream is up and the book has a mid."""
        # shortcut: one failure flips it until the next success and book age is ignored;
        # revisit with the live Lighter adapter (ticket 13)
        return self.errors == 0 and self.venue.book(self.market).mid() is not None \
            and self.venue.disconnected_at() is None

    async def sync_fills(self) -> None:
        fills, cursor = await self.venue.fetch_fills(self.market, self._cursor)
        for f in fills:
            self.ledger.book_fill(self.venue.name, f)
        if cursor != self._cursor:
            self.ledger.save_cursor(self.clock(), self.venue.name, self.market, cursor)
            self._cursor = cursor

    async def _idle_pull(self) -> None:
        try:
            await self._pull()
        except (VenueError, RateLimited) as e:
            if not self.book_pushes:
                raise  # REST is the only fill source: the caller must see it
            self._pulled_at = self.clock()
            self._idle_fails += 1
            self._idle_wait = min(max(self.idle_sync_sec, 1.0) * 2 ** (self._idle_fails - 1), 60.0)
            self._log("venue_error", "", call="idle_sync", error=str(e)[:300],
                      retry_in=self._idle_wait)
            return
        self._pulled_at = self.clock()
        self._idle_fails, self._idle_wait = 0, self.idle_sync_sec

    def _book_pushed(self) -> None:
        pushed, self._pushed[:] = list(self._pushed), []
        for f in pushed:
            self.ledger.book_fill(self.venue.name, f)

    async def _reconcile_after_lost(self) -> bool:
        """Reconcile venue position after a LOST IOC before allowing replacement hedges."""
        coid = self._lost_reconcile_coid
        assert coid is not None
        try:  # step() already pulled fills this tick
            held = await self.venue.position(self.market)
        except RateLimited:
            return False
        except VenueError as e:
            self.errors += 1
            self._log("venue_error", coid, call="position", error=str(e))
            return False
        self.errors = 0
        booked = self.ledger.inventory(self.market, self.venue.name)
        dev = held - booked
        self.ledger.append(
            "reconcile_adjust", ts=self.clock(), market=self.market, venue=self.venue.name,
            coid=coid, source="hedge_lost", side="buy" if dev >= 0 else "sell",
            qty=abs(dev), deviation=dev, booked=booked, venue_position=held,
        )
        self._lost_reconcile_coid = None
        return True

    async def _settle(self) -> bool:
        """Book the pending IOC's outcome; False while the venue cannot say."""
        assert self._pending
        coid, qty, book_ts, deadline, sent_at = self._pending
        st = await self.venue.query_order(coid)
        step = self.venue.meta(self.market).qty_step
        self._book_pushed()
        covered = st is not None and st.state in TERMINAL \
            and self.ledger.filled(self.venue.name, coid) >= st.filled_qty - step / 2
        if not covered and (not self.book_pushes or self.clock() >= sent_at + PUSH_GRACE_SEC):
            await self._pull()
        if st is None and self.clock() >= deadline:
            self._log("order_final", coid, state=LOST, filled=0.0)
            self._pending = None
            if self.reconcile_on_lost:
                self._lost_reconcile_coid = coid
                return await self._reconcile_after_lost()
            return True
        if st is None or st.state not in TERMINAL:
            return False
        # the venue reports an order terminal before its trades are listed (live Lighter):
        # never clear before the fill is booked, or the diff is resent and a late fill
        # double-counts against reconcile; a fill that never lists stays unhedged -> risk L2/L3
        booked = self.ledger.filled(self.venue.name, coid)
        if booked < st.filled_qty - step / 2:
            if self.clock() >= deadline and self._late != coid:
                self._late = coid
                self._log("fill_late", coid, filled=st.filled_qty, booked=booked)
            return False
        self._log("order_final", coid, state=st.state, filled=st.filled_qty)
        short = st.filled_qty < qty - step / 2
        self._wait_book_after = book_ts if short else None
        self._pending = None
        return True

    async def step(self, target: Optional[float], *, sync: bool = True,
                   force: bool = False, **note: Any) -> None:
        """Move this venue's booked position toward `target`; `note` is logged on the intent.

        `target=None` books fills and settles an IOC already out, but sends nothing.
        `sync=False` when the caller already pulled fills for this step.
        `force=True` bypasses the optional Whalley-Wilmott no-trade band.
        """
        if self._in_flight:
            return
        self._book_pushed()
        if sync and self._pending is None and self._lost_reconcile_coid is not None:
            await self._pull()
            self._pulled_at = self.clock()
        elif sync and self._pending is None and (  # _settle pulls for a pending IOC itself
                self.clock() - self._pulled_at >= self._idle_wait):
            await self._idle_pull()
        if self._lost_reconcile_coid is not None and not await self._reconcile_after_lost():
            return
        if self._pending and not await self._settle():
            return
        if target is None:
            return
        book, meta = self.venue.book(self.market), self.venue.meta(self.market)
        mid = book.mid()
        if mid is None or self.clock() < self._retry_at or (
                self._wait_book_after is not None and book.last_update_ts <= self._wait_book_after):
            return
        booked = self.ledger.inventory(self.market, self.venue.name)
        diff = target - booked
        qty = floor_step(abs(diff), meta.qty_step)
        if qty < meta.min_qty or qty * mid < meta.min_notional:
            return  # inside the dead zone; accumulates into the next fill
        if not force and self.band_usd > 0 and abs(diff) * mid < self.band_usd:
            return  # inside the Whalley-Wilmott no-trade band
        side = "buy" if diff > 0 else "sell"
        half_step = meta.qty_step / 2
        order_reduce_only = self.reduce_only or (
            self.dynamic_reduce_only and (
                (booked < -half_step and side == "buy" and qty <= abs(booked) + half_step)
                or (booked > half_step and side == "sell" and qty <= booked + half_step)
            )
        )
        sign = 1 if side == "buy" else -1
        if self.max_slip_bps is None:
            raw = mid * (1 + sign * self.slip_bps / 1e4)
        else:  # anchor on the touch we take; the mid cap guards a stale or broken book
            touch = (book.best_ask() if side == "buy" else book.best_bid()) or mid  # mid set => both exist
            raw = touch * (1 + sign * self.slip_bps / 1e4)
            cap = mid * (1 + sign * self.max_slip_bps / 1e4)
            raw = min(raw, cap) if side == "buy" else max(raw, cap)
        # round toward mid so the limit never exceeds the slip cap
        px = meta.round_px(raw, up=side != "buy")
        self._seq += 1
        coid = f"{self.instance}-{coid_part(self.market)}-{self.tag}-{self._seq}"
        self._log("intent", coid, action="place", side=side, px=px, qty=qty, ioc=True,
                  reduce_only=order_reduce_only, mid=mid, **note)  # mid: weekly slippage
        self._in_flight = True
        try:
            result = await self.venue.place(OrderRequest(coid, self.market, side, px, qty,
                                                         post_only=False, reduce_only=order_reduce_only))
            self.errors = 0
            self._retry_at = 0.0
        except VenueRejected as e:  # refused: certainly not placed, retry on a fresh book
            self.errors += 1
            self._retry_at = self.clock() + min(30.0, 2.0 ** (self.errors - 1))
            self._log("venue_error", coid, call="place", error=str(e), rejected=True)
            result = REJECTED
        except VenueError as e:  # it may have reached the venue: treat as unknown
            self.errors += 1
            self._log("venue_error", coid, call="place", error=str(e))
            result = UNKNOWN
        finally:
            self._in_flight = False
        stamps = getattr(self.venue, "send_stamps", None)  # optional: Lighter latency chain
        self._log("place_result", coid, result=result, **(stamps.pop(coid, {}) if stamps else {}))
        if result in (RATE_LIMITED, REJECTED):  # never placed: re-price on the next hedge-venue book
            self._log("order_final", coid, state=result, filled=0.0)
            self._wait_book_after = book.last_update_ts
            return
        now = self.clock()
        self._pending = _Sent(coid, qty, book.last_update_ts, now + self.unknown_window_sec, now)
        if result != UNKNOWN:
            await self._settle()
