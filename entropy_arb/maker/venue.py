"""Venue adapter contract shared by the simulator and real venues.

An adapter only reports what the venue said; retries, de-duplication and
state derivation belong to the core. Sides are 'buy' / 'sell'.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Protocol, Tuple

from entropy_arb.book import OrderBook

# place() outcomes: an explicit post-only rejection is a normal answer, not an error
ACCEPTED = "accepted"
REJECTED_POST_ONLY = "rejected_post_only"
UNKNOWN = "unknown"  # timed out; the order may or may not exist

# query_order() states
OPEN, FILLED, CANCELED, REJECTED = "open", "filled", "canceled", "rejected"


@dataclass(frozen=True)
class MarketMeta:
    qty_step: float
    min_notional: float
    price_tick: float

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


@dataclass(frozen=True)
class OrderStatus:
    coid: str
    state: str
    filled_qty: float


class Venue(Protocol):
    # shortcut: cancel-all, margin, dead-man heartbeat and pushes join the contract
    # with the tickets that first use them (04/06/12)
    name: str

    def meta(self, market: str) -> MarketMeta: ...

    def book(self, market: str) -> OrderBook: ...

    async def place(self, req: OrderRequest) -> str: ...

    async def cancel(self, coid: str) -> bool: ...

    async def query_order(self, coid: str) -> Optional[OrderStatus]: ...

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]: ...

    async def position(self, market: str) -> float: ...
