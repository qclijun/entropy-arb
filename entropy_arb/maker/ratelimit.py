"""Per-venue request budget in front of an adapter (spec 3.1, section 2).

A token bucket of `per_sec` per venue; `burst` defaults to one second's worth.
Any window of T seconds admits at most `burst + per_sec * T` calls, so a venue
quota of N per rolling minute holds while `burst + 60 * per_sec <= N`. When calls
must wait, they leave in priority order: cancel > hedge IOC > fill / status
queries > new post-only quotes. A `RateLimited` answer (HTTP 429) pauses the
whole venue for `pause_sec` and is logged. Cancels and queries are retried in
their original queue position; an order placement is not (its price would be
stale) and returns RATE_LIMITED for the caller to re-price on the next book.
"""
from __future__ import annotations

import asyncio
import heapq
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from entropy_arb.book import OrderBook
from entropy_arb.maker.venue import (RATE_LIMITED, Fill, MarketMeta, OrderRequest,
                                     OrderStatus, RateLimited, Venue)

MANUAL_CANCEL, CANCEL, HEDGE, TAKER_REDUCE, QUERY, REDUCE_QUOTE, QUOTE = range(7)  # lower leaves first


class RateLimitedVenue:
    def __init__(self, inner: Venue, per_sec: float, pause_sec: float,
                 log: Callable[..., None], *, max_retries: Optional[int] = None,
                 burst: Optional[float] = None) -> None:
        if per_sec <= 0:
            raise ValueError(f"{inner.name}: per_sec must be positive, got {per_sec}")
        if burst is not None and not burst >= 1:
            raise ValueError(f"{inner.name}: burst must be >= 1, got {burst}")
        self.inner, self.name = inner, inner.name
        self.per_sec, self.pause_sec, self._log = per_sec, pause_sec, log
        self.max_retries = max_retries  # None: retry forever; the live loop bounds it
        self._burst = max(1.0, per_sec) if burst is None else float(burst)
        self._tokens, self._last = self._burst, time.monotonic()
        self._paused_until = 0.0
        self._queue: List[Tuple[int, int, asyncio.Future]] = []
        self._seq = 0
        self._timer: Optional[asyncio.TimerHandle] = None

    # ---- scheduling ----
    def _dispatch(self) -> None:
        now = time.monotonic()  # same clock as the loop's call_later
        self._tokens = min(self._burst, self._tokens + max(0.0, now - self._last) * self.per_sec)
        self._last = max(self._last, now)
        if now >= self._paused_until:
            while self._queue and self._tokens >= 1:
                _, _, fut = heapq.heappop(self._queue)
                if not fut.done():  # skip waiters whose task was cancelled
                    self._tokens -= 1
                    fut.set_result(None)
        if self._queue and self._timer is None:
            wait = max(self._paused_until - now, (1 - self._tokens) / self.per_sec, 0.0)
            self._timer = asyncio.get_running_loop().call_later(wait, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        self._dispatch()

    def _pause(self, name: str) -> None:
        # shortcut: ticket 06 escalates repeated failures; the live loop bounds retries
        self._paused_until = self._last = time.monotonic() + self.pause_sec
        self._tokens = 0.0  # nothing accrues during the pause
        self._log("rate_limited", venue=self.name, call=name, pause_sec=self.pause_sec)

    async def _call(self, prio: int, name: str, fn: Callable[[], Awaitable[Any]],
                    retry: bool = True) -> Any:
        self._seq += 1
        seq = self._seq  # a retry keeps its place among equal priorities
        attempts = 0
        while True:
            fut = asyncio.get_running_loop().create_future()
            heapq.heappush(self._queue, (prio, seq, fut))
            self._dispatch()
            await fut
            try:
                res = await fn()
            except RateLimited:
                self._pause(name)
                if not retry:
                    return RATE_LIMITED
                attempts += 1
                if self.max_retries is not None and attempts > self.max_retries:
                    raise  # let the caller (the live loop) see the venue is not answering
            else:
                if not retry and res == RATE_LIMITED:
                    self._pause(name)
                return res

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        return self.inner.meta(market)

    def book(self, market: str) -> OrderBook:
        return self.inner.book(market)

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self.inner.subscribe_fills(cb)

    @property
    def send_stamps(self) -> Optional[Dict[str, Dict[str, float]]]:
        return getattr(self.inner, "send_stamps", None)

    def start_tasks(self, stop: asyncio.Event,
                    notify: Optional[Callable[[], None]] = None) -> List[asyncio.Task]:
        return self.inner.start_tasks(stop, notify)

    async def place(self, req: OrderRequest) -> str:
        if req.post_only:
            prio = REDUCE_QUOTE if (req.reduce_only or req.is_reducing) else QUOTE
        else:
            prio = TAKER_REDUCE if req.reduce_only else HEDGE
        return await self._call(prio, "place", lambda: self.inner.place(req), retry=False)

    async def cancel(self, coid: str) -> bool:
        return await self._call(CANCEL, "cancel", lambda: self.inner.cancel(coid))

    async def cancel_all(self, market: str) -> None:
        await self._call(CANCEL, "cancel_all", lambda: self.inner.cancel_all(market))

    async def manual_cancel_all(self, market: str) -> None:
        """Operator-issued cancel-all always takes highest priority."""
        await self._call(MANUAL_CANCEL, "cancel_all", lambda: self.inner.cancel_all(market))

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        return await self._call(QUERY, "query_order", lambda: self.inner.query_order(coid))

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        return await self._call(QUERY, "fetch_fills", lambda: self.inner.fetch_fills(market, cursor))

    async def position(self, market: str) -> float:
        return await self._call(QUERY, "position", lambda: self.inner.position(market))

    async def margin_ratio(self) -> float:
        return await self._call(QUERY, "margin_ratio", self.inner.margin_ratio)

    def disconnected_at(self) -> Optional[float]:
        return self.inner.disconnected_at()

    def in_liquidation(self) -> bool:
        return self.inner.in_liquidation()
