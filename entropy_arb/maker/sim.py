"""Simulated passive venue replaying sampled depth and public trades.

The book holds other participants only, synthesised from the depth sampler's
bps bins. Our resting order fills when a public trade from the opposite
aggressor prints at or through our price.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from entropy_arb.book import OrderBook, floor_step
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, REJECTED,
                                     REJECTED_POST_ONLY, Fill, MarketMeta,
                                     OrderRequest, OrderStatus)

BINS = ((0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 10), (10, 25))  # bps from mid


class _Order:
    def __init__(self, req: OrderRequest) -> None:
        self.req = req
        self.filled = 0.0
        self.state = OPEN


class SimVenue:
    name = "sim"

    def __init__(self, metas: Dict[str, MarketMeta]) -> None:
        self._metas = metas
        self._books = {m: OrderBook() for m in metas}
        self._orders: Dict[str, _Order] = {}
        self._fills: List[Fill] = []
        self._pos = {m: 0.0 for m in metas}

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
        book.last_update_ts = book.alive_ts = ts

    def on_trade(self, market: str, *, ts: float, px: float, notional: float, aggressor: str) -> None:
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
            if q <= 0:
                continue
            left -= q
            o.filled += q
            if r.qty - o.filled < step / 2:
                o.state = FILLED
            self._pos[market] += q if r.side == "buy" else -q
            self._fills.append(Fill(f"sim-{len(self._fills) + 1}", r.coid, market, r.side, r.px, q, ts))

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        return self._metas[market]

    def book(self, market: str) -> OrderBook:
        return self._books[market]

    async def place(self, req: OrderRequest) -> str:
        o = _Order(req)
        self._orders[req.coid] = o
        book = self._books[req.market]
        best = book.best_ask() if req.side == "buy" else book.best_bid()
        if best is not None and (req.px >= best if req.side == "buy" else req.px <= best):
            o.state = REJECTED
            return REJECTED_POST_ONLY
        return ACCEPTED

    async def cancel(self, coid: str) -> bool:
        o = self._orders.get(coid)
        if o and o.state == OPEN:
            o.state = CANCELED
        return o is not None

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        o = self._orders.get(coid)
        return OrderStatus(coid, o.state, o.filled) if o else None

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        start = int(cursor or 0)
        return [f for f in self._fills[start:] if f.market == market], str(len(self._fills))

    async def position(self, market: str) -> float:
        return self._pos[market]
