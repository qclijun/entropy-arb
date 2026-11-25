"""SPY strategy (ticket 01 tracer): pure single-sided post-only bid quoting, no I/O."""
from __future__ import annotations

from typing import Any, Mapping

from entropy_arb.book import floor_step
from entropy_arb.maker.strategy import Desired, Quote, Snapshot, _others, book_stale

_EPS = 1e-9


def decide(snap: Snapshot, cfg: Mapping[str, Any]) -> Desired:
    """Return single-sided Arcus best-bid quote without topping up partial fills."""
    if book_stale(snap.book, snap.now, cfg):
        return Desired()
    bids = _others(snap.book.bids, snap.resting.bid)
    asks = _others(snap.book.asks, snap.resting.ask)
    if not bids or not asks or max(bids) >= min(asks):
        return Desired()
    px = snap.meta.round_px(max(bids), up=False)
    if px <= 0 or px >= min(asks):
        return Desired()
    if snap.chain_remaining is not None and "buy" in snap.chain_remaining:
        headroom = max(0.0, cfg["pos_cap_usd"] / px - max(0.0, snap.position))
        qty = floor_step(min(max(0.0, snap.chain_remaining["buy"]), headroom), snap.meta.qty_step)
    elif snap.batch_view is not None and snap.batch_view.waiting_exit_buy:
        return Desired()
    elif snap.position > _EPS:
        if snap.resting.bid is None:
            return Desired()
        qty = floor_step(snap.resting.bid.qty, snap.meta.qty_step)
    else:
        qty = floor_step(min(cfg["size_usd"], cfg["pos_cap_usd"]) / px, snap.meta.qty_step)
    if qty <= 0 or qty < snap.meta.min_qty or qty * px < snap.meta.min_notional:
        return Desired()
    return Desired(bid=Quote(px, qty), ask=None)
