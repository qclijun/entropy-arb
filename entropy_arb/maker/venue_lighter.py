"""Lighter Core hedge-venue adapter for the maker core.

`LighterVenue` already owns the SDK signer, market metadata, book feed and the
account-orders settlement stream. This module adds only the maker-core venue
contract around it: string clientOrderIds, IOC results as terminal states,
fill pulls by timestamp cursor, position/margin reads, and disconnect flags for
the 5 s risk rule. It reuses `send_taker`, `AccountOrdersFeed`, `load_market`,
`px_round` and `fetch_position`; it does not reuse the old dual-leg Engine or
adopt on-chain state as truth.

No order is sent by tests; `base.send_taker` is injected/recorded there.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED, TERMINAL,
                                     UNKNOWN, Fill, MarketMeta, OrderRequest, OrderStatus,
                                     VenueError)
from entropy_arb.venue_lighter import AccountOrdersFeed, LighterVenue, OPEN_STATUSES


def _status(raw: str, filled: float, qty: float, step: float) -> str:
    if raw == "filled":
        return FILLED
    if raw in OPEN_STATUSES:
        return FILLED if qty > 0 and filled >= qty - step / 2 else OPEN
    if raw.startswith("canceled"):
        return CANCELED
    return CANCELED  # rejected/expired/unknown terminal state must not hang a side


class LighterHedgeVenue:
    kind = "lighter"

    @classmethod
    def from_env(cls, session: Any, market: str = "SNDK", *, profile: str = "lighter",
                 name: str = "lighter", settle_timeout_sec: float = 10.0
                 ) -> "LighterHedgeVenue":
        """Build the adapter from `.env` (spec: live entry and the ticket-16 gate).

        The recorded profile's WS URL carries `?readonly=true` for data
        collection; the authenticated account-orders stream needs plain `/stream`.
        """
        env = os.environ
        keys = ("LIGHTER_ACCOUNT_INDEX", "LIGHTER_API_KEY_INDEX", "LIGHTER_API_PRIVATE_KEY")
        missing = [key for key in keys if not env.get(key)]
        if missing:
            raise RuntimeError("missing " + " / ".join(missing))
        from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf
        from entropy_arb.venue_lighter import LighterVenue

        recorded = LIGHTER_PROFILES[profile]
        # data collection appends ?readonly=true; the authenticated stream needs /stream
        live_profile = dataclasses.replace(recorded, ws_url=recorded.ws_url.split("?")[0])
        account_index, key_index, secret = (env[k] for k in keys)
        conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=market,
                         fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                         lighter_profile=live_profile,
                         lighter_creds=LighterCreds(int(account_index), int(key_index), secret))
        return cls(LighterVenue(conf, session, settle_timeout_sec), market, name=name)

    def __init__(self, base: LighterVenue, market: str = "SNDK", *, name: str = "lighter",
                 clock: Callable[[], float] = time.time) -> None:
        self.base, self.market, self.name = base, market, name
        self.clock = clock
        self._cois: Dict[str, int] = {}
        self._by_coi: Dict[int, str] = {}
        self._results: Dict[str, OrderStatus] = {}
        self._subs: List[Callable[[Fill], None]] = []
        self._liquidating = False

    async def load(self) -> None:
        await self.base.load_market()

    def init_signer(self) -> None:
        self.base.init_signer()

    def start_tasks(self, stop: asyncio.Event,
                    notify: Optional[Callable[[], None]] = None) -> List[asyncio.Task]:
        """Book and account streams; `notify` is only a wake-up hint for the live loop."""
        return self.base.start_tasks(stop, notify or (lambda: None), live=True)

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        b = self.base
        return MarketMeta(qty_step=10 ** -b.size_decimals,
                          min_notional=b.min_quote or 10.0,
                          price_tick=10 ** -b.price_decimals,
                          min_qty=b.min_base)

    def book(self, market: str):
        return self.base.book

    def px_round(self, px: float, round_up: bool) -> float:
        return self.base.px_round(px, round_up)

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)  # fills are pulled by REST; pushes only wake the live loop

    async def place(self, req: OrderRequest) -> str:
        coi = self.base._next_coi()  # one counter per venue, shared with the legacy path
        self._cois[req.coid] = coi
        self._by_coi[coi] = req.coid
        try:
            result = await self.base.send_taker(
                is_buy=req.side == "buy", qty=req.qty, limit_px=req.px,
                reduce_only=req.reduce_only, client_order_index=coi)
        except Exception as e:
            raise VenueError(f"lighter place: {e}") from e
        err = str(result.get("err") or "")
        status = str(result.get("status") or "")
        if "liquidation" in err.lower() or "liquidation" in status.lower():
            self._liquidating = True
        if err.startswith("RATE_LIMITED"):
            return RATE_LIMITED
        if status == "send-failed":
            raise VenueError(err or "lighter send-failed")
        filled = float(result.get("filled_base") or 0.0)
        if result.get("unresolved") or status in ("timeout", "sent-unconfirmed"):
            self._results.pop(req.coid, None)
            return UNKNOWN
        step = self.meta(self.market).qty_step
        self._results[req.coid] = OrderStatus(req.coid, _status(status, filled, req.qty, step),
                                             filled)
        return ACCEPTED

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        cached = self._results.get(coid)
        if cached and cached.state in TERMINAL:
            return cached
        coi = self._cois.get(coid)
        if coi is None:
            return None
        order = await self._order(coi)
        if order is None:
            return None
        filled = float(order.get("filled_base_amount") or 0)
        step = self.meta(self.market).qty_step
        raw_status = str(order.get("status") or "")
        if "liquidation" in raw_status:
            self._liquidating = True
        status = _status(raw_status, filled,
                         float(order.get("initial_base_amount") or 0), step)
        st = OrderStatus(coid, status, filled)
        if status in TERMINAL:
            self._results[coid] = st
        return st

    async def cancel(self, coid: str) -> bool:
        coi = self._cois.get(coid)
        if coi is None:
            return False
        order = await self._order(coi)
        if order is None:
            return True
        _tx, resp, err = await self.base.signer.cancel_order(
            self.base.market_id, int(order["order_index"]))
        if err is not None or (getattr(resp, "code", 200) or 200) != 200:
            raise VenueError(f"lighter cancel: {err or resp}")
        return True

    async def cancel_all(self, market: str) -> None:
        from lighter import SignerClient
        _tx, resp, err = await self.base.signer.cancel_all_orders(
            SignerClient.CANCEL_ALL_TIF_IMMEDIATE, int(self.clock() * 1000),
            cancel_all_market_index=self.base.market_id)
        if err is not None or (getattr(resp, "code", 200) or 200) != 200:
            raise VenueError(f"lighter cancel_all: {err or resp}")

    async def fetch_fills(self, market: str,
                          cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        if cursor is None:
            return [], f"ts:{int(self.clock() * 1000) - 1000}"
        start = int(cursor[3:]) if cursor.startswith("ts:") else None
        base = {"market_id": self.base.market_id, "market_type": "perp",
                "account_index": self._account_index, "sort_by": "timestamp",
                "sort_dir": "desc", "limit": 100}
        if start is not None:
            base["from"] = start
        raws: List[Dict[str, Any]] = []
        page_cursor: Optional[str] = cursor if cursor and not cursor.startswith("ts:") else None
        for _ in range(20):  # bounded walk through pages newer than the cursor
            params = dict(base)
            if page_cursor:
                params["cursor"] = page_cursor
            data = await self._get_auth("/api/v1/trades", params)
            page = data.get("trades") or []
            raws += page
            page_cursor = data.get("next_cursor")
            if not page_cursor or not page:
                break
        ours = [t for t in raws if self._ours(t)]
        fills = [self._fill(t) for t in ours]
        last = max((int(t["timestamp"]) for t in ours if t.get("timestamp")), default=None)
        next_cursor = f"ts:{last - 1}" if last is not None else cursor
        return fills, next_cursor

    async def position(self, market: str) -> float:
        return await self.base.fetch_position()

    async def margin_ratio(self) -> float:
        account = await self.base.fetch_equity()
        if not account:
            return 1.0  # unreadable equity must not look healthy
        eq, free = account
        if not eq or eq <= 0 or free is None:
            return 1.0
        return max(0.0, min(1.0, 1.0 - free / eq))

    def disconnected_at(self) -> Optional[float]:
        downs = [f.down_since for f in (self.base.book_feed, self.base.orders_feed)
                 if f is not None and f.down_since is not None]
        return min(downs) if downs else None

    def in_liquidation(self) -> bool:
        return self._liquidating

    # ---- Lighter REST helpers ----
    @property
    def _account_index(self) -> int:
        c = self.base.conf.lighter_creds
        if c is None or c.account_index is None:
            raise VenueError("lighter account index missing")
        return int(c.account_index)

    async def _auth(self) -> str:
        if self.base.signer is None:
            raise VenueError("lighter signer not initialized")
        auth, err = self.base.signer.create_auth_token_with_expiry()
        if err is not None:
            raise VenueError(f"lighter auth: {err}")
        return auth

    async def _get_auth(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.base._get(path, params=params,
                                        headers={"Authorization": await self._auth()})
        except VenueError:
            raise
        except Exception as e:
            raise VenueError(f"lighter REST {path}: {e}") from e
        if int(data.get("code", 200) or 200) != 200:
            raise VenueError(f"lighter REST {path}: {data.get('message') or data.get('code')}")
        return data

    async def _order(self, coi: int) -> Optional[Dict[str, Any]]:
        data = await self._get_auth("/api/v1/accountOrders", {
            "account_index": self._account_index, "client_order_indexes": str(coi)})
        for o in data.get("orders") or []:
            if int(o.get("client_order_index", -1)) == coi:
                return o
        return None

    def _ours(self, trade: Dict[str, Any]) -> bool:
        acct = self._account_index
        return int(trade.get("ask_account_id", -1)) == acct or \
            int(trade.get("bid_account_id", -1)) == acct

    def _fill(self, raw: Dict[str, Any]) -> Fill:
        acct = self._account_index
        ask = int(raw.get("ask_account_id", -1)) == acct
        side = "sell" if ask else "buy"
        client = raw.get("ask_client_id_str" if ask else "bid_client_id_str") or \
            raw.get("trade_id_str")
        core = self._by_coi.get(int(client)) if str(client).isdigit() else None
        maker = bool(raw.get("is_maker_ask")) if ask else not bool(raw.get("is_maker_ask"))
        rate = float(raw.get("maker_fee" if maker else "taker_fee") or 0)
        usd = float(raw.get("usd_amount") or 0) or \
            float(raw.get("size") or 0) * float(raw.get("price") or 0)
        return Fill(str(raw.get("trade_id_str") or raw["trade_id"]), str(core or client),
                    self.market, side, float(raw["price"]), float(raw["size"]),
                    int(raw["timestamp"]) / 1000.0, usd * rate / 1e6)
