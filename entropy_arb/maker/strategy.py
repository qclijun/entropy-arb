"""Strategy: a pure function from a market snapshot to desired quotes (no I/O)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from entropy_arb.book import OrderBook, floor_step
from entropy_arb.maker.venue import MarketMeta


@dataclass(frozen=True)
class Quote:
    px: float
    qty: float  # desired resting (remaining) quantity


@dataclass(frozen=True)
class Desired:
    bid: Optional[Quote] = None
    ask: Optional[Quote] = None


def decide(book: OrderBook, meta: MarketMeta, quote: Mapping[str, Any]) -> Desired:
    """Tracer version: one bid at mid - d_target. Full section-5 rules land in ticket 03."""
    mid = book.mid()
    if mid is None:
        return Desired()
    px = meta.round_px(mid * (1 - quote["d_target_bps"] / 1e4), up=False)
    qty = floor_step(quote["size_usd"] / px, meta.qty_step)
    if qty * px < meta.min_notional:
        return Desired()
    return Desired(bid=Quote(px, qty))
