"""Order lifecycle: turn desired quotes into place / cancel calls, one order per side.

Every send is preceded by an `intent` event in the ledger. A side gets a new
order only after its previous order reached a terminal state, so a side never
has two live orders. Desired quantity means remaining quantity: partial fills
are not topped up.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.strategy import Desired, Quote
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, REJECTED, UNKNOWN,
                                     Fill, OrderRequest, Venue)

LIVE, PARTIAL, CANCEL_PENDING = "live", "partial", "cancel_pending"
TERMINAL = (FILLED, CANCELED, REJECTED)


@dataclass
class _Order:
    coid: str
    side: str
    px: float
    qty: float
    state: str
    filled: float = 0.0


class Lifecycle:
    def __init__(self, venue: Venue, ledger: Ledger, market: str, instance: str,
                 clock: Callable[[], float]) -> None:
        self.venue, self.ledger, self.market = venue, ledger, market
        self.instance, self.clock = instance, clock
        self.live: Dict[str, _Order] = {}  # side -> its one non-terminal order
        self._seq = len(ledger.events("intent"))  # keeps coids unique across restarts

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
        if o.qty - o.filled < self.venue.meta(self.market).qty_step / 2:
            self._final(o, FILLED)
        elif o.state == LIVE:
            o.state = PARTIAL

    async def apply(self, desired: Desired) -> None:
        for side, want in (("buy", desired.bid), ("sell", desired.ask)):
            o = self.live.get(side)
            if o and o.state in (LIVE, PARTIAL) and (want is None or want.px != o.px):
                self._log("intent", o.coid, action="cancel")
                ack = await self.venue.cancel(o.coid)
                self._log("cancel_ack", o.coid, ack=ack)
                o.state = CANCEL_PENDING
            if o and o.state == CANCEL_PENDING:
                st = await self.venue.query_order(o.coid)
                if st and st.state in TERMINAL:
                    self._final(o, st.state)
            # shortcut: an UNKNOWN place blocks its side until ticket 04 resolves it
            if side not in self.live and want:
                await self._place(side, want)

    async def _place(self, side: str, want: Quote) -> None:
        self._seq += 1
        coid = f"{self.instance}-{self.market}-{side}-{self._seq}"
        self._log("intent", coid, action="place", side=side, px=want.px, qty=want.qty)
        result = await self.venue.place(OrderRequest(coid, self.market, side, want.px, want.qty))
        self._log("place_result", coid, result=result)
        o = _Order(coid, side, want.px, want.qty, LIVE if result == ACCEPTED else UNKNOWN)
        self.live[side] = o
        if result not in (ACCEPTED, UNKNOWN):  # post-only rejected
            self._final(o, REJECTED)

