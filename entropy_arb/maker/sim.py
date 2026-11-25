"""Simulated venue for replay and fault injection.

As the passive venue, other participants' book is synthesised from the depth
sampler's bps bins; `book()` adds our resting orders on top, as a real venue
would show them. Our resting order fills when a public trade
from the opposite aggressor prints at or through our price. As the hedge venue,
the book is the recorded top of book and IOC orders take from it.

Fills are pushed to subscribers at once and become visible to the REST pull
after an optional delay; missed pushes, phantom pushes and unknown place
results can be injected.
"""
from __future__ import annotations

import asyncio
from typing import Callable, Dict, List, Optional, Tuple

from entropy_arb.book import OrderBook, floor_step
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, REJECTED,
                                     REJECTED_POST_ONLY, UNKNOWN, Fill, MarketMeta,
                                     OrderRequest, OrderStatus, RateLimited, VenueError)

BINS = ((0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 10), (10, 25))  # bps from mid


class _Order:
    def __init__(self, req: OrderRequest) -> None:
        self.req = req
        self.filled = 0.0
        self.state = OPEN


class SimVenue:
    def __init__(self, metas: Dict[str, MarketMeta], name: str = "sim") -> None:
        self.name = name
        self.now = 0.0  # replay clock; advanced by every replay input
        self._metas = metas
        self._books = {m: OrderBook() for m in metas}
        self._orders: Dict[str, _Order] = {}
        self._fills: List[Tuple[float, Fill]] = []  # (visible to REST from, fill)
        self._pos = {m: 0.0 for m in metas}
        self._subs: List[Callable[[Fill], None]] = []
        self._unknown: Optional[bool] = None  # next place() times out; order executed?
        self._limited = 0  # this many next contract calls answer 429
        self._errors = 0   # this many next place/cancel calls fail in transport
        self._rejects = 0  # this many next post-only placements are rejected
        self.taker_rest_delay = 0.0  # taker fills reach REST after this (live Lighter lags)
        self._reject_side: Optional[str] = None
        self._cancel_pending_polls: int = 0
        self._canceling: Dict[str, int] = {}
        self.margin = 0.0                       # injectable account state
        self.down_since: Optional[float] = None
        self.liquidating = False

    def _fill(self, o: _Order, px: float, q: float, *, push: bool = True, rest_delay: float = 0.0) -> None:
        r = o.req
        o.filled += q
        self._pos[r.market] += q if r.side == "buy" else -q
        f = Fill(f"{r.coid}:{len(self._fills) + 1}", r.coid, r.market, r.side, px, q, self.now)
        self._fills.append((self.now + rest_delay, f))
        if push:
            for cb in self._subs:
                cb(f)

    # ---- replay inputs (not part of the venue contract) ----
    def set_depth(self, market: str, row: Dict[str, str], ts: float) -> None:
        """Rebuild the book from one sampler row: each bin becomes one level at its
        centre, except the innermost non-empty bin, which sits at the touch."""
        # shortcut: one level per bin loses intra-bin shape; fine for 0-5 bps rules
        mid, half = float(row["mid"]), float(row["spread_bps"]) / 2
        meta = self._metas[market]
        book = self._books[market]
        book.bids.clear()
        book.asks.clear()
        for side, levels, sign in (("bid", book.bids, -1), ("ask", book.asks, 1)):
            at_touch = True
            for lo, hi in BINS:
                notional = float(row[f"{side}_{lo}_{hi}"])
                if notional <= 0:
                    continue
                d = half if at_touch else max((lo + hi) / 2, half)
                at_touch = False
                px = meta.round_px(mid * (1 + sign * d / 1e4), up=sign > 0)
                levels[px] = levels.get(px, 0.0) + notional / px
        book.ready = True
        book.last_update_ts = book.alive_ts = self.now = ts

    def set_top(self, market: str, *, bid: float, ask: float, notional: float, ts: float) -> None:
        """Hedge venue book: `notional` USD resting at each side of the recorded touch."""
        # shortcut: one level per side; real Lighter SNDK has ~$0.7-1.1M within 25 bps
        book = self._books[market]
        book.bids = {bid: notional / bid}
        book.asks = {ask: notional / ask}
        book.ready = True
        book.last_update_ts = book.alive_ts = self.now = ts

    def on_trade(self, market: str, *, ts: float, px: float, notional: float, aggressor: str,
                 push: bool = True, rest_delay: float = 0.0) -> None:
        """A public trade; `push=False` injects a missed push, `rest_delay` a lagging REST."""
        self.now = ts
        step = self._metas[market].qty_step
        left = notional / px
        for o in self._orders.values():
            r = o.req
            if o.state != OPEN or r.market != market or r.side == aggressor:
                continue
            if (px > r.px) if r.side == "buy" else (px < r.px):
                continue
            # shortcut: no queue position; we are first at our price. Upgrade with a
            # queue-share model if replay fills look too generous.
            q = floor_step(min(r.qty - o.filled, left), step)
            # shortcut: a resting reduce-only order keeps its size and only its fills stop at
            # flat; real venues may shrink or cancel it, check against the Ondo sandbox (ticket 12)
            if r.reduce_only:
                pos = self._pos[market]
                q = min(q, floor_step(max(0.0, pos if r.side == "sell" else -pos), step))
            if q <= 0:
                continue
            left -= q
            self._fill(o, r.px, q, push=push, rest_delay=rest_delay)
            if r.qty - o.filled < step / 2:
                o.state = FILLED

    def others_book(self, market: str) -> OrderBook:
        """Other participants only (replay checks; not part of the venue contract)."""
        return self._books[market]

    def open_orders(self, market: str) -> List[Tuple[OrderRequest, float]]:
        """Resting orders with their remaining quantity (replay checks)."""
        return [(o.req, o.req.qty - o.filled) for o in self._orders.values()
                if o.state == OPEN and o.req.market == market and o.req.post_only]

    def push_phantom(self, f: Fill) -> None:
        """Inject a pushed fill that never happened (REST will not show it)."""
        for cb in self._subs:
            cb(f)

    def inject_position(self, market: str, delta: float) -> None:
        """Move the venue position without any fill the REST pull will report."""
        self._pos[market] += delta

    def inject_fill(self, market: str, side: str, px: float, qty: float,
                    coid: str = "injected") -> None:
        """Book a fill as if a resting order filled; `coid` need not own a live order."""
        self._pos[market] += qty if side == "buy" else -qty
        f = Fill(f"{coid}:{len(self._fills) + 1}", coid, market, side, px, qty,
                 self.now)
        self._fills.append((self.now, f))
        for cb in self._subs:
            cb(f)

    def inject_cancel_pending(self, polls: int) -> None:
        """Require `polls` query_order() calls before cancel() reaches CANCELED."""
        self._cancel_pending_polls = polls

    def inject_rate_limit(self, calls: int) -> None:
        """The next `calls` async contract calls raise RateLimited."""
        self._limited = calls

    def inject_error(self, calls: int) -> None:
        """The next `calls` place/cancel/cancel_all calls raise VenueError before reaching the book."""
        self._errors = calls

    def inject_post_only_reject(self, calls: int, side: Optional[str] = None) -> None:
        """Reject the next `calls` post-only placements (all sides unless `side` is set)."""
        self._rejects, self._reject_side = calls, side

    def _fail(self) -> None:
        if self._errors:
            self._errors -= 1
            raise VenueError(self.name)

    def _gate(self) -> None:
        if self._limited:
            self._limited -= 1
            raise RateLimited(self.name)

    def inject_unknown(self, executed: bool) -> None:
        """Next place() times out; the order either went through or never arrived."""
        self._unknown = executed

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        return self._metas[market]

    def book(self, market: str) -> OrderBook:
        out = self._books[market].copy()
        for r, left in self.open_orders(market):
            levels = out.bids if r.side == "buy" else out.asks
            levels[r.px] = levels.get(r.px, 0.0) + left
        return out

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)

    def start_tasks(self, stop: asyncio.Event,
                    notify: Optional[Callable[[], None]] = None) -> List[asyncio.Task]:
        return []

    async def place(self, req: OrderRequest) -> str:
        self._gate()
        self._fail()
        unknown, self._unknown = self._unknown, None
        if unknown is False:
            return UNKNOWN
        if req.post_only and self._rejects and (
                self._reject_side is None or req.side == self._reject_side):
            self._rejects -= 1
            if not self._rejects:
                self._reject_side = None
            return REJECTED_POST_ONLY
        o = _Order(req)
        self._orders[req.coid] = o
        book = self._books[req.market]  # others only: we never trade with ourselves here
        buy = req.side == "buy"
        if req.post_only:
            best = book.best_ask() if buy else book.best_bid()
            if best is not None and (req.px >= best if buy else req.px <= best):
                o.state = REJECTED
                return REJECTED_POST_ONLY
        else:  # IOC: take opposite levels within the limit, cancel the rest
            levels = book.asks if buy else book.bids
            step = self._metas[req.market].qty_step
            pos = self._pos[req.market]
            limit = min(req.qty, max(0.0, -pos if buy else pos)) if req.reduce_only else req.qty
            for px in sorted(levels, reverse=not buy):
                if (px > req.px) if buy else (px < req.px):
                    break
                q = floor_step(min(limit - o.filled, levels[px]), step)
                if q <= 0:
                    break
                levels[px] -= q
                if levels[px] <= 0:
                    del levels[px]
                self._fill(o, px, q, rest_delay=self.taker_rest_delay)
            o.state = FILLED if req.qty - o.filled < step / 2 else CANCELED
        return UNKNOWN if unknown else ACCEPTED

    async def cancel(self, coid: str) -> bool:
        self._gate()
        self._fail()
        o = self._orders.get(coid)
        if o and o.state == OPEN:
            if self._cancel_pending_polls > 0:
                self._canceling[coid] = self._cancel_pending_polls
            else:
                o.state = CANCELED
        return o is not None

    async def cancel_all(self, market: str) -> None:
        self._gate()
        self._fail()
        for o in self._orders.values():
            if o.state == OPEN and o.req.market == market:
                o.state = CANCELED
                self._canceling.pop(o.req.coid, None)

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        self._gate()
        o = self._orders.get(coid)
        if o and o.state == OPEN and coid in self._canceling:
            self._canceling[coid] -= 1
            if self._canceling[coid] <= 0:
                del self._canceling[coid]
                o.state = CANCELED
        return OrderStatus(coid, o.state, o.filled) if o else None

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        self._gate()
        start = end = int(cursor or 0)
        while end < len(self._fills) and self._fills[end][0] <= self.now:  # REST is in order
            end += 1
        return [f for _, f in self._fills[start:end] if f.market == market], str(end)

    async def position(self, market: str) -> float:
        self._gate()
        return self._pos[market]

    async def margin_ratio(self) -> float:
        self._gate()
        return self.margin

    def disconnected_at(self) -> Optional[float]:
        return self.down_since

    def in_liquidation(self) -> bool:
        return self.liquidating
