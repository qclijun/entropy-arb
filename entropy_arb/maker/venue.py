"""Venue adapter contract shared by the simulator and real venues.

An adapter only reports what the venue said; retries, de-duplication and
state derivation belong to the core. Sides are 'buy' / 'sell'.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Callable, List, Optional, Protocol, Tuple

from entropy_arb.book import OrderBook

# place() outcomes: an explicit post-only rejection is a normal answer, not an error
ACCEPTED = "accepted"
REJECTED_POST_ONLY = "rejected_post_only"
UNKNOWN = "unknown"  # timed out; the order may or may not exist
RATE_LIMITED = "rate_limited"  # refused for rate (429): certainly not placed

# query_order() states
OPEN, FILLED, CANCELED, REJECTED = "open", "filled", "canceled", "rejected"
TERMINAL = (FILLED, CANCELED, REJECTED)
# core verdict, not a venue state: an unknown order still not found when its window ended
LOST = "lost"


class VenueError(Exception):
    """A request failed in transport; for a place, the order may or may not exist."""


class RateLimited(Exception):
    """The venue refused a request for rate (HTTP 429); safe to retry later."""


@dataclass(frozen=True)
class MarketMeta:
    qty_step: float
    min_notional: float
    price_tick: float
    min_qty: float = 0.0  # venue minimum base amount, if any

    def round_px(self, px: float, up: bool) -> float:
        """Snap to the tick grid; `up` rounds toward +inf (asks), else toward -inf (bids)."""
        ticks = round(px / self.price_tick, 6)  # absorb float noise before floor/ceil
        return round((math.ceil(ticks) if up else math.floor(ticks)) * self.price_tick, 10)


@dataclass(frozen=True)
class OrderRequest:
    coid: str
    market: str
    side: str
    px: float
    qty: float
    post_only: bool = True  # False = IOC
    reduce_only: bool = False


@dataclass(frozen=True)
class Fill:
    fill_id: str
    coid: str
    market: str
    side: str
    px: float
    qty: float
    ts: float
    fee: float = 0.0  # quote currency paid to the venue, positive = a cost

    @property
    def signed_qty(self) -> float:
        return self.qty if self.side == "buy" else -self.qty


@dataclass(frozen=True)
class OrderStatus:
    coid: str
    state: str
    filled_qty: float


def start_venue_tasks(venue: "Venue", stop: asyncio.Event,
                      notify: Optional[Callable[[], None]] = None) -> List[asyncio.Task]:
    """Start a real adapter's streams; the simulator has none, so this is a no-op there."""
    start = getattr(venue, "start_tasks", None)
    return list(start(stop, notify)) if start is not None else []


class Venue(Protocol):
    # shortcut: dead-man heartbeat and book pushes join the contract with the
    # real adapters (ticket 12)
    name: str

    def meta(self, market: str) -> MarketMeta: ...

    def book(self, market: str) -> OrderBook: ...

    # private fill push: early trigger only, unordered, no replay after a disconnect
    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None: ...

    async def place(self, req: OrderRequest) -> str: ...

    async def cancel(self, coid: str) -> bool: ...

    async def cancel_all(self, market: str) -> None: ...

    async def query_order(self, coid: str) -> Optional[OrderStatus]: ...

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]: ...

    async def position(self, market: str) -> float: ...

    async def margin_ratio(self) -> float:
        """Account margin used / margin balance."""
        ...

    def disconnected_at(self) -> Optional[float]:
        """When the private (or hedge book/account) stream dropped; None while connected."""
        ...

    def in_liquidation(self) -> bool:
        """A liquidation event or an account_in_liquidation reject was seen."""
        ...
