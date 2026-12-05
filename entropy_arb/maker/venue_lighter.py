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
from typing import Any, Callable, Dict, List, Mapping, NoReturn, Optional, Tuple

from entropy_arb.book import OrderBook
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED, TERMINAL,
                                     UNKNOWN, Fill, MarketMeta, OrderRequest, OrderStatus,
                                     RateLimited, VenueError, VenueRejected)
from entropy_arb.maker.corporate import SETTLEMENT  # Lighter trade type == our coid tag
from entropy_arb.venue_lighter import LighterVenue, OPEN_STATUSES, is_rate_limited


RH_STANDARD_ORDERS_PER_MIN = 60


def _ws_from_http(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.startswith("https://"):
        return "wss://" + clean[len("https://"):] + "/stream"
    if clean.startswith("http://"):
        return "ws://" + clean[len("http://"):] + "/stream"
    raise RuntimeError(f"unsupported Lighter base_url scheme: {base_url!r}")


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
                 name: str = "lighter", settle_timeout_sec: float = 10.0,
                 env: Optional[Mapping[str, str]] = None,
                 base_url: Optional[str] = None,
                 ws_url: Optional[str] = None,
                 chain_id: Optional[int] = None,
                 orders_per_min: int = RH_STANDARD_ORDERS_PER_MIN,
                 proxy: Optional[str] = None) -> "LighterHedgeVenue":
        """Build the adapter from `.env` (spec: live entry and the ticket-16 gate).

        The recorded profile's WS URL carries `?readonly=true` for data
        collection; the authenticated account-orders stream needs plain `/stream`.
        """
        from entropy_arb.config import LIGHTER_ENV_KEYS, LIGHTER_PROFILES, LighterCreds, VenueConf
        from entropy_arb.venue_lighter import LighterVenue

        if profile not in LIGHTER_PROFILES or profile not in LIGHTER_ENV_KEYS:
            raise RuntimeError(f"unknown Lighter profile {profile!r}")
        if orders_per_min <= 0:
            raise RuntimeError(f"invalid Lighter orders_per_min: {orders_per_min}")
        e = os.environ if env is None else env
        acct_key, key_idx_key, secret_key = LIGHTER_ENV_KEYS[profile]
        keys = (acct_key, key_idx_key, secret_key)
        vals = {key: (e.get(key) or "").strip() for key in keys}
        missing = [key for key in keys if not vals[key]]
        if missing:
            raise RuntimeError("missing " + " / ".join(missing))
        try:
            account_index = int(vals[acct_key])
            key_index = int(vals[key_idx_key])
        except ValueError as exc:
            raise RuntimeError(f"invalid {acct_key} / {key_idx_key}: {exc}") from exc

        recorded = LIGHTER_PROFILES[profile]
        rh = profile == "lighter-rh"
        env_api, env_ws, env_chain = ((e.get(k) or "").strip() if rh else "" for k in
                                      ("LIGHTER_RH_BASE_URL", "LIGHTER_RH_WS_URL", "LIGHTER_RH_CHAIN_ID"))
        eff_api = (base_url or env_api or recorded.api_url).strip()
        if ws_url or env_ws:
            eff_ws = (ws_url or env_ws).strip()
        elif base_url or env_api:
            eff_ws = _ws_from_http(eff_api)
        else:
            # data collection appends ?readonly=true; the authenticated stream needs /stream
            eff_ws = recorded.ws_url
        eff_ws = eff_ws.split("?")[0]

        eff_chain = chain_id
        if eff_chain is None and env_chain:
            try:
                eff_chain = int(env_chain)
            except ValueError as exc:
                raise RuntimeError(f"invalid LIGHTER_RH_CHAIN_ID: {exc}") from exc
        if eff_chain is None:
            eff_chain = recorded.chain_id
        if eff_chain <= 0:
            raise RuntimeError(f"invalid Lighter chain_id: {eff_chain}")

        live_profile = dataclasses.replace(recorded, api_url=eff_api, ws_url=eff_ws, chain_id=eff_chain)
        label = "RH" if profile == "lighter-rh" else "LIGHTER"
        conf = VenueConf(key="hedge", kind="lighter", label=label, symbol=market,
                         fee_bps=0.0, cap_usd=0.0, orders_per_min=orders_per_min,
                         lighter_profile=live_profile,
                         lighter_creds=LighterCreds(account_index, key_index, vals[secret_key]))
        return cls(LighterVenue(conf, session, settle_timeout_sec, proxy=proxy), market, name=name)

    @classmethod
    def from_rh_env(cls, session: Any, market: str = "SPY", *, name: str = "lighter-rh",
                    settle_timeout_sec: float = 10.0, env: Optional[Mapping[str, str]] = None,
                    base_url: Optional[str] = None, ws_url: Optional[str] = None,
                    chain_id: Optional[int] = None,
                    orders_per_min: int = RH_STANDARD_ORDERS_PER_MIN,
                    proxy: Optional[str] = None) -> "LighterHedgeVenue":
        """Build the Robinhood Lighter hedge adapter (60 req/min Standard tier, independent chain/keys)."""
        return cls.from_env(
            session, market, profile="lighter-rh", name=name,
            settle_timeout_sec=settle_timeout_sec, env=env,
            base_url=base_url, ws_url=ws_url, chain_id=chain_id,
            orders_per_min=orders_per_min, proxy=proxy,
        )

    def __init__(self, base: LighterVenue, market: str = "SNDK", *, name: str = "lighter",
                 clock: Callable[[], float] = time.time) -> None:
        self.base, self.market, self.name = base, market, name
        self.clock = clock
        self._cois: Dict[str, int] = {}
        self._by_coi: Dict[int, str] = {}
        self._results: Dict[str, OrderStatus] = {}
        self._subs: List[Callable[[Fill], None]] = []
        self._liquidating = False
        self._settled = False  # a market-settlement trade was seen (delist, decision 12)
        self.send_stamps: Dict[str, Dict[str, float]] = {}  # coid -> latency-chain stamps
        self.keepalive_sec = 10.0  # under aiohttp's 15 s idle close; ~6 req/min of Lighter's 60

    async def load(self) -> None:
        await self.base.load_market()

    def init_signer(self) -> None:
        self.base.init_signer()

    def start_tasks(self, stop: asyncio.Event,
                    notify: Optional[Callable[[], None]] = None) -> List[asyncio.Task]:
        """Book and account streams; `notify` is only a wake-up hint for the live loop."""
        tasks = self.base.start_tasks(stop, notify or (lambda: None), live=True)
        if self.base.orders_feed is not None:
            self.base.orders_feed.on_trades = self._on_ws_trades
        tasks.append(asyncio.create_task(self._keepalive(stop), name=f"keepalive-{self.name}"))
        return tasks

    async def _keepalive(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.base.warm_signer()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.keepalive_sec)
            except asyncio.TimeoutError:
                pass

    async def close(self) -> None:
        await self.base.close()

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        b = self.base
        return MarketMeta(qty_step=10 ** -b.size_decimals,
                          min_notional=b.min_quote or 10.0,
                          price_tick=10 ** -b.price_decimals,
                          min_qty=b.min_base)

    def book(self, market: str) -> OrderBook:
        return self.base.book

    def px_round(self, px: float, round_up: bool) -> float:
        return self.base.px_round(px, round_up)

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)  # WS trades: same trade_id and fields as REST (probed 2026-12-05)

    def _on_ws_trades(self, raws: List[Dict[str, Any]]) -> None:
        for t in raws:
            if not self._ours(t):
                continue
            kind = str(t.get("type") or "").lower()
            if kind == "liquidation":
                self._liquidating = True
            elif kind == SETTLEMENT:
                self._settled = True
            f = self._fill(t)
            for cb in self._subs:
                cb(f)

    async def place(self, req: OrderRequest) -> str:
        if req.qty <= 0:  # live 2026-11-20: a zero-size reduce-only IOC filled the whole position
            raise VenueError(f"lighter place: non-positive qty {req.qty}")
        t_send = self.clock()  # past the rate limiter: signing starts now
        coi = self.base._next_coi()  # one counter per venue, shared with the legacy path
        self._cois[req.coid] = coi
        self._by_coi[coi] = req.coid
        try:
            result = await self.base.send_taker(
                is_buy=req.side == "buy", qty=req.qty, limit_px=req.px,
                reduce_only=req.reduce_only, client_order_index=coi)
        except Exception as e:
            try:
                self._raise_call_error("place", e)
            except RateLimited:
                return RATE_LIMITED
        ack = getattr(self.base, "last_tx_ack", None)
        self.send_stamps[req.coid] = {"t_send": t_send, **({"t_tx_ack": ack} if ack and ack >= t_send else {})}
        err = str(result.get("err") or "")
        status = str(result.get("status") or "")
        if "liquidation" in err.lower() or "liquidation" in status.lower():
            self._liquidating = True
        if err.startswith("RATE_LIMITED") or is_rate_limited(msg=err):
            return RATE_LIMITED
        if status == "send-failed":
            raise (VenueRejected if result.get("rejected") else VenueError)(err or "lighter send-failed")
        filled = float(result.get("filled_base") or 0.0)
        if result.get("unresolved") or status in ("timeout", "sent-unconfirmed"):
            self._results.pop(req.coid, None)
            return UNKNOWN
        step = self.meta(self.market).qty_step
        avg = result.get("avg_px")
        self._results[req.coid] = OrderStatus(req.coid, _status(status, filled, req.qty, step),
                                             filled, float(avg) if avg and filled > 0 else None)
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
        return self._parse_order_status(coid, order)

    async def cancel(self, coid: str) -> bool:
        cached = self._results.get(coid)
        if cached and cached.state in TERMINAL:
            return True
        coi = self._cois.get(coid)
        if coi is None:
            return False
        order = await self._order(coi)
        if order is None:
            return True
        if self._parse_order_status(coid, order).state in TERMINAL:
            return True
        signer = self._require_signer()
        try:
            _tx, resp, err = await signer.cancel_order(
                self.base.market_id, int(order["order_index"]))
        except Exception as e:
            self._raise_call_error("cancel", e)
        self._check_tx_resp("cancel", resp, err)
        return True

    async def cancel_all(self, market: str) -> None:
        from lighter import SignerClient
        signer = self._require_signer()
        try:
            # Lighter's Go signer requires timestamp_ms=0 with CANCEL_ALL_TIF_IMMEDIATE.
            _tx, resp, err = await signer.cancel_all_orders(
                SignerClient.CANCEL_ALL_TIF_IMMEDIATE, 0,
                cancel_all_market_index=self.base.market_id)
        except Exception as e:
            self._raise_call_error("cancel_all", e)
        self._check_tx_resp("cancel_all", resp, err)

    async def fetch_fills(self, market: str,
                          cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        if cursor is None:
            return [], f"ts:{int(self.clock() * 1000) - 1000}"
        if not cursor.startswith("ts:"):
            raise VenueError(f"lighter fetch_fills: invalid cursor {cursor!r}")
        start = int(cursor[3:])
        base = {"market_id": self.base.market_id, "market_type": "perp",
                "account_index": self._account_index, "sort_by": "timestamp",
                "sort_dir": "desc", "limit": 100}
        raws: List[Dict[str, Any]] = []
        page_cursor: Optional[str] = None
        reached_start = False
        for _ in range(20):  # bounded walk through desc pages newer than the cursor
            params = dict(base)
            if page_cursor:
                params["cursor"] = page_cursor
            data = await self._get_auth("/api/v1/trades", params)
            page = data.get("trades") or []
            if not page:
                reached_start = True
                break
            for t in page:
                ts_ms = int(t.get("timestamp") or 0)
                if ts_ms < start:
                    reached_start = True
                    break
                raws.append(t)
            page_cursor = data.get("next_cursor")
            if reached_start or not page_cursor:
                break
        if not reached_start and page_cursor:
            raise VenueError("lighter fetch_fills: exceeded page limit before cursor")
        ours = [t for t in raws if self._ours(t)]
        for t in ours:
            kind = str(t.get("type") or "").lower()
            if kind == "liquidation":
                self._liquidating = True
            elif kind == SETTLEMENT:
                self._settled = True
        ours.reverse()  # chronological order (oldest -> newest)
        fills = [self._fill(t) for t in ours]
        last = max((int(t["timestamp"]) for t in ours if t.get("timestamp")), default=None)
        next_cursor = f"ts:{last - 1}" if last is not None else cursor
        return fills, next_cursor

    async def market_status(self) -> str:
        """RH market status for the corporate-action gate; anything but `active` trips L3."""
        if self._settled:
            return SETTLEMENT
        data = await self.base._get("/api/v1/orderBooks")
        for ob in data.get("order_books") or []:
            if ob.get("symbol") == self.market:
                return str(ob.get("status") or "unknown")
        return "missing"

    async def account_limits(self) -> Dict[str, Any]:
        """Signed read-only tier and sendTx quota limits (`/api/v1/accountLimits`)."""
        return await self._get_auth("/api/v1/accountLimits", {"account_index": self._account_index})

    async def equity(self) -> Optional[Tuple[float, float]]:
        """Return (total_asset_value, available_balance) in USDG, or None when unreadable."""
        try:
            return await self.base.fetch_equity()
        except Exception as e:
            self._raise_call_error("equity", e)

    async def market_imf(self) -> Tuple[float, Dict[str, Any]]:
        """Return (effective_initial_margin_fraction, orderBookDetails_entry) for this market."""
        try:
            data = await self.base._get("/api/v1/orderBookDetails",
                                       params={"market_id": self.base.market_id})
        except Exception as e:
            self._raise_call_error("orderBookDetails", e)
        details = data.get("order_book_details") or []
        detail = next((d for d in details
                       if int(d.get("market_id", -1)) == self.base.market_id
                       or d.get("symbol") == self.market), None)
        if detail is None:
            raise VenueError(f"lighter orderBookDetails missing {self.market}")
        default_imf = float(detail.get("default_initial_margin_fraction") or 5000) / 10_000.0
        try:
            acct = await self.base._account()
        except Exception as e:
            self._raise_call_error("account", e)
        if acct:
            for p in acct.get("positions") or []:
                if int(p.get("market_id", -1)) != self.base.market_id:
                    continue
                raw_imf = p.get("initial_margin_fraction")
                margin_set = int(p.get("margin_set_flag") or 0) != 0
                has_pos = abs(float(p.get("position") or 0.0)) > 0.0
                if raw_imf not in (None, "") and (margin_set or has_pos):
                    pct = float(raw_imf)
                    if pct > 0:
                        return pct / 100.0, dict(detail)
        return default_imf, dict(detail)

    async def position(self, market: str) -> float:
        try:
            return await self.base.fetch_position()
        except Exception as e:
            self._raise_call_error("position", e)

    async def margin_ratio(self) -> float:
        try:
            account = await self.base.fetch_equity()
        except Exception as e:
            self._raise_call_error("margin_ratio", e)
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
        return self._liquidating or bool(self.base.orders_feed and self.base.orders_feed.liquidating)

    # ---- Lighter REST helpers ----
    @property
    def _account_index(self) -> int:
        c = self.base.conf.lighter_creds
        if c is None or c.account_index is None:
            raise VenueError("lighter account index missing")
        return int(c.account_index)

    def _require_signer(self) -> Any:
        if self.base.signer is None:
            raise VenueError("lighter signer not initialized")
        return self.base.signer

    def _raise_call_error(self, op: str, exc: Exception) -> NoReturn:
        if isinstance(exc, (RateLimited, VenueError)):
            raise exc
        if "liquidation" in str(exc).lower():
            self._liquidating = True
        if is_rate_limited(exc=exc):
            raise RateLimited("lighter") from exc
        raise VenueError(f"lighter {op}: {exc}") from exc

    def _check_tx_resp(self, op: str, resp: Any, err: Any) -> None:
        code = int(getattr(resp, "code", 200) or 200)
        if err is None and code == 200:
            return
        msg = str(err) if err is not None else \
            f"code={code} msg={getattr(resp, 'message', None)}"
        if "liquidation" in msg.lower():
            self._liquidating = True
        if is_rate_limited(code=code, msg=msg):
            raise RateLimited("lighter")
        raise VenueError(f"lighter {op}: {msg}")

    def _parse_order_status(self, coid: str, order: Dict[str, Any]) -> OrderStatus:
        filled = float(order.get("filled_base_amount") or 0)
        step = self.meta(self.market).qty_step
        raw_status = str(order.get("status") or "")
        if "liquidation" in raw_status.lower():
            self._liquidating = True
        status = _status(raw_status, filled,
                         float(order.get("initial_base_amount") or 0), step)
        quote = float(order.get("filled_quote_amount") or 0)
        st = OrderStatus(coid, status, filled, quote / filled if filled > 0 and quote > 0 else None)
        if status in TERMINAL:
            self._results[coid] = st
        return st

    async def _auth(self) -> str:
        signer = self._require_signer()
        auth, err = signer.create_auth_token_with_expiry()
        if err is not None:
            raise VenueError(f"lighter auth: {err}")
        return auth

    async def _get_auth(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.base._get(path, params=params,
                                        headers={"Authorization": await self._auth()})
        except Exception as e:
            self._raise_call_error(f"REST {path}", e)
        code = int(data.get("code", 200) or 200)
        if code != 200:
            msg = str(data.get("message") or code)
            if is_rate_limited(code=code, msg=msg):
                raise RateLimited("lighter")
            raise VenueError(f"lighter REST {path}: {msg}")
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
        raw_client = raw.get("ask_client_id_str" if ask else "bid_client_id_str")
        if raw_client in (None, "", "0", 0):
            raw_client = raw.get("ask_client_id" if ask else "bid_client_id")
        client_str = str(raw_client) if raw_client not in (None, "", "0", 0) else ""
        core = self._by_coi.get(int(client_str)) if client_str.isdigit() else None
        fill_id = str(raw.get("trade_id_str") or raw["trade_id"])
        if str(raw.get("type") or "").lower() == SETTLEMENT:
            # delist at mark, no fee; the fixed coid is how the core spots it (cross-event)
            return Fill(fill_id, SETTLEMENT, self.market, side, float(raw["price"]),
                        float(raw["size"]), int(raw["timestamp"]) / 1000.0, 0.0)
        maker = bool(raw.get("is_maker_ask")) if ask else not bool(raw.get("is_maker_ask"))
        rate = float(raw.get("maker_fee" if maker else "taker_fee") or 0)
        usd = float(raw.get("usd_amount") or 0) or \
            float(raw.get("size") or 0) * float(raw.get("price") or 0)
        return Fill(fill_id, str(core or client_str or fill_id),
                    self.market, side, float(raw["price"]), float(raw["size"]),
                    int(raw["timestamp"]) / 1000.0, usd * rate / 1e6)
