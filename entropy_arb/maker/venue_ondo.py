"""Ondo Perps venue adapter (sandbox/production REST + WS).

Signed REST is the source of truth: a fill is only booked when the cursor pull
returns it. The WebSocket book/fills/orders channels are early triggers and
liveness only; a disconnect is reported to the risk gate, which asks for a
REST reconcile before quoting again. There is no amend endpoint: replacing an
order is cancel-then-place, exactly what the lifecycle already does.

The HTTP transport is injectable so the mapping and signing can be tested
without an account. `OndoVenue.from_env(..., sandbox=None)` reads
`ONDO_SANDBOX_API_*` or `ONDO_API_*` with `ONDO_BASE_URL` / `ONDO_WS_URL`
(deriving WS from the base URL when omitted); `sandbox=False` selects
production (`api.ondoperps.xyz`) and `sandbox=True` enforces sandbox
(`api.ondoperps-sandbox.xyz`).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import aiohttp

from entropy_arb.book import OrderBook
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED,
                                     REJECTED, REJECTED_POST_ONLY, UNKNOWN, Fill, MarketMeta,
                                     OrderRequest, OrderStatus, RateLimited, VenueError,
                                     VenueRejected)

Transport = Callable[[str, str, Mapping[str, str], bytes], Awaitable[Tuple[int, Dict[str, Any]]]]
SANDBOX_BASE = "https://api.ondoperps-sandbox.xyz"
SANDBOX_WS = "wss://api.ondoperps-sandbox.xyz/ws"
PROD_BASE = "https://api.ondoperps.xyz"
PROD_WS = "wss://api.ondoperps.xyz/ws"
QUERY_TIMEOUT_SEC = 10.0   # read-only pulls tolerate a blip; order mutations stay at 5s
log = logging.getLogger(__name__)


class OndoError(VenueRejected):  # a 4xx / success=false answer; 5xx and timeouts stay VenueError
    def __init__(self, code: str, message: str = "", status: int = 0) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.status = code, status


class PostOnlyReject(OndoError):
    pass


class OrderNotFound(OndoError):
    pass


class AlreadyTerminal(OndoError):
    pass


class LiquidationError(OndoError):
    pass


class DelayedPathRequired(OndoError):
    """400 `must_use_delayed_path`; Ondo Perps rest-spec defines no /delayed endpoint (Spot only)."""
    pass


def _default_ws_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.startswith("https://"):
        return "wss://" + clean[len("https://"):] + "/ws"
    if clean.startswith("http://"):
        return "ws://" + clean[len("http://"):] + "/ws"
    raise RuntimeError(f"unsupported Ondo base_url scheme: {base_url!r}")


def _check_url_pair(base: str, ws: str) -> None:
    if ("sandbox" in base.lower()) != ("sandbox" in ws.lower()):
        raise RuntimeError(f"mismatched Ondo REST and WS environments: {base} vs {ws}")


@dataclass(frozen=True)
class OndoCredentials:
    key_id: str
    secret: str
    base_url: str = SANDBOX_BASE
    ws_url: str = SANDBOX_WS

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *,
                 sandbox: Optional[bool] = None) -> "OndoCredentials":
        """Load credentials from env.

        sandbox=False forces production keys (`ONDO_API_*`) and PROD_BASE/PROD_WS;
        sandbox=True requires sandbox keys or an explicit sandbox URL;
        sandbox=None keeps sandbox-preferred fallback for compatibility.
        """
        e = os.environ if env is None else env
        sb_key, sb_sec = e.get("ONDO_SANDBOX_API_KEY_ID", ""), e.get("ONDO_SANDBOX_API_SECRET", "")
        ws_override = ""
        if sandbox is False:
            key, secret = e.get("ONDO_API_KEY_ID", ""), e.get("ONDO_API_SECRET", "")
            if not (key and secret):
                raise RuntimeError("missing Ondo production API credentials")
            base = e.get("ONDO_BASE_URL") or PROD_BASE
            ws_override = e.get("ONDO_WS_URL", "")
        elif sb_key or sb_sec:
            if not (sb_key and sb_sec):
                raise RuntimeError("missing Ondo sandbox API key or secret")
            key, secret = sb_key, sb_sec
            base = e.get("ONDO_SANDBOX_BASE_URL") or SANDBOX_BASE
            ws_override = e.get("ONDO_SANDBOX_WS_URL", "")
        else:
            key, secret = e.get("ONDO_API_KEY_ID", ""), e.get("ONDO_API_SECRET", "")
            if sandbox is True:
                base = e.get("ONDO_SANDBOX_BASE_URL") or e.get("ONDO_BASE_URL") or ""
                if "sandbox" not in base.lower():
                    raise RuntimeError("sandbox mode requires ONDO_SANDBOX_API_* or a sandbox ONDO_BASE_URL")
                if not (key and secret):
                    raise RuntimeError("missing Ondo sandbox API credentials")
                ws_override = e.get("ONDO_SANDBOX_WS_URL") or e.get("ONDO_WS_URL", "")
            else:
                if not (key and secret):
                    raise RuntimeError("missing Ondo API credentials")
                if e.get("ONDO_SANDBOX_BASE_URL"):
                    base = e["ONDO_SANDBOX_BASE_URL"]
                    ws_override = e.get("ONDO_SANDBOX_WS_URL", "")
                else:
                    base = e.get("ONDO_BASE_URL") or SANDBOX_BASE
                    ws_override = e.get("ONDO_WS_URL", "")

        ws = ws_override or _default_ws_url(base)
        if sandbox is True and ("sandbox" not in base.lower() or "sandbox" not in ws.lower()):
            raise RuntimeError(f"refusing non-sandbox Ondo URLs in sandbox mode: {base} / {ws}")
        if sandbox is False and ("sandbox" in base.lower() or "sandbox" in ws.lower()):
            raise RuntimeError(f"refusing sandbox Ondo URLs in production mode: {base} / {ws}")
        _check_url_pair(base, ws)
        return cls(key, secret, base, ws)


def sign_rest(secret: str, timestamp_ms: int, method: str, path: str, body: str) -> str:
    """hex(HMAC-SHA256(secret, timestamp + METHOD + path-with-query + body))."""
    msg = f"{timestamp_ms}{method.upper()}{path}{body}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def sign_ws(secret: str, timestamp_ms: int) -> str:
    msg = f"{timestamp_ms}ondo_perps_ws_login"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def _parse_ts(text: str) -> float:
    """ISO-8601 with a Z; trim fractional seconds to the 6 digits fromisoformat takes."""
    clean = text.replace("Z", "+00:00")
    clean = re.sub(r"\.(\d{6})\d+", r".\1", clean)
    return dt.datetime.fromisoformat(clean).timestamp()


class AiohttpTransport:
    def __init__(self, session: Any, base_url: str, timeout: float = 5.0) -> None:
        self.session, self.base_url, self.timeout = session, base_url, timeout

    async def __call__(self, method: str, path: str, headers: Mapping[str, str],
                       body: bytes) -> Tuple[int, Dict[str, Any]]:
        async with self.session.request(method, self.base_url + path, headers=headers,
                                        data=body or None,
                                        timeout=aiohttp.ClientTimeout(
                                            total=QUERY_TIMEOUT_SEC if method == "GET" else self.timeout)) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = {}
            return r.status, data if isinstance(data, dict) else {}


class OndoRest:
    def __init__(self, creds: OndoCredentials, *, transport: Optional[Transport] = None,
                 session: Any = None, clock_ms: Callable[[], int] = lambda: int(time.time() * 1000)
                 ) -> None:
        self.creds, self.clock_ms = creds, clock_ms
        if transport is None and session is None:
            raise ValueError("OndoRest needs a transport or an aiohttp session")
        self.transport = transport or AiohttpTransport(session, creds.base_url)

    async def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
                       *, signed: bool = True, raw: bool = False) -> Any:
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers: Dict[str, str] = {"Content-Type": "application/json"} if body is not None else {}
        if signed:
            ts = str(self.clock_ms())
            headers |= {"ONDO-KEY-ID": self.creds.key_id, "ONDO-TIMESTAMP": ts,
                        "ONDO-SIGN": sign_rest(self.creds.secret, int(ts), method, path, payload)}
        try:
            status, data = await self.transport(method, path, headers, payload.encode())
        except asyncio.TimeoutError as e:
            raise VenueError(f"ondo timeout {method} {path}") from e
        except Exception as e:  # transport failure, caller decides unknown vs retry
            if isinstance(e, (RateLimited, VenueError)):
                raise
            raise VenueError(f"ondo transport {method} {path}: {e}") from e
        if status == 429:
            raise RateLimited("ondo")
        if status >= 500:
            raise VenueError(f"ondo {status} {method} {path}")
        if status < 300 and not data:
            return None
        code = str(data.get("error_code") or data.get("error") or "")
        if status == 400 or data.get("success") is False or data.get("error_code"):
            if code == "post_only_has_match":
                raise PostOnlyReject(code)
            if code == "order_not_found":
                raise OrderNotFound(code)
            # the first two are what production returns (2026-12-05); the rest were guessed
            if code in ("order_already_canceled", "order_already_fully_filled",
                        "order_already_cancelled", "order_already_filled",
                        "order_not_in_cancellable_state"):
                raise AlreadyTerminal(code)
            if code == "account_in_liquidation":
                raise LiquidationError(code)
            if code == "must_use_delayed_path":
                # Ondo's rest-spec.json defines /delayed endpoints for Spot only, not Perps.
                raise DelayedPathRequired(code, str(data.get("error") or ""), status)
            raise OndoError(code or "bad_request", str(data.get("error") or ""), status)
        return data if raw else data.get("result")

    async def markets(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/markets", signed=False)

    async def create_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request("POST", "/v1/perps/orders", payload)

    async def cancel_order(self, coid: str) -> Any:
        path = "/v1/perps/orders/client:" + urllib.parse.quote(coid, safe="")
        return await self._request("DELETE", path)

    async def cancel_all(self, market: str) -> Any:
        return await self._request("DELETE", "/v1/perps/orders?" + urllib.parse.urlencode(
            {"market": market}))

    async def get_order(self, coid: str) -> Dict[str, Any]:
        path = "/v1/perps/orders/client:" + urllib.parse.quote(coid, safe="")
        return await self._request("GET", path)

    async def get_fills(self, market: str, *, cursor: Optional[str] = None,
                        start_ms: Optional[int] = None, limit: int = 1000) -> Dict[str, Any]:
        q = {"market": market, "limit": str(limit)}
        if start_ms is not None:
            q["startTime"] = str(start_ms)
        if cursor:
            q["cursor"] = cursor
        return await self._request("GET", "/v1/perps/fills?" + urllib.parse.urlencode(q),
                                   raw=True)

    async def positions(self) -> List[Dict[str, Any]]:
        return await self._request("GET", "/v1/perps/positions")

    async def funding_fees(self, market: str, start_ms: int, end_ms: int,
                           *, cursor: Optional[str] = None) -> Dict[str, Any]:
        query = {"market": market, "startTime": str(start_ms), "endTime": str(end_ms),
                 "limit": "1000"}
        if cursor:
            query["cursor"] = cursor
        return await self._request("GET", "/v1/perps/funding_fees?" + urllib.parse.urlencode(query),
                                   raw=True)

    async def balance(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/perps/balance")

    async def schedule(self) -> Dict[str, Any]:
        """Public rewards schedule (spec 4/8): weekly pools and activity windows."""
        return await self._request("GET", "/v1/rewards/v2/schedule", signed=False, raw=True)

    async def reward_history(self) -> Any:
        """Authenticated weekly maker rewards (spec 7.3/7.6); read-only.

        The response shape is not documented from this repo, so the raw payload
        is returned and `rewards.parse_history` does the tolerant mapping.
        """
        return await self._request("GET", "/v1/rewards/v2/history", raw=True)


def _num(value: float) -> str:
    return f"{value:.10f}".rstrip("0").rstrip(".")


def _status(raw: str) -> str:
    """Resting states stay OPEN; known and unknown terminal states resolve."""
    if raw in ("open", "pending", "untriggered"):
        return OPEN
    if raw == "fullyfilled":
        return FILLED
    if raw == "canceled":
        return CANCELED
    return REJECTED  # rejected / expired / a future terminal state; never hang a side


class OndoVenue:
    kind = "ondo"

    def __init__(self, rest: OndoRest, market: str, *, name: str = "ondo",
                 min_notional_usd: float = 10.0, clock: Callable[[], float] = time.time) -> None:
        self.rest, self.market, self.name = rest, market, name
        self.min_notional_usd, self.clock = min_notional_usd, clock
        self._book = OrderBook()
        self.info: Dict[str, Any] = {}
        self._meta: Optional[MarketMeta] = None
        self._subs: List[Callable[[Fill], None]] = []
        self._down_since: Optional[float] = None
        self._liquidating = False
        self._last_order_update: Optional[float] = None
        self._ws: Optional["OndoWS"] = None

    @classmethod
    def from_env(cls, market: str, session: Any, *, sandbox: Optional[bool] = None,
                 env: Optional[Mapping[str, str]] = None, **kw: Any) -> "OndoVenue":
        creds = OndoCredentials.from_env(env, sandbox=sandbox)
        return cls(OndoRest(creds, session=session), market, **kw)

    async def load(self) -> None:
        data = await self.rest.markets()
        pairs = ((data or {}).get("perps") or {}).get("tradingPairs") or []
        pair = next((p for p in pairs if p.get("market") == self.market), None)
        if pair is None:
            raise RuntimeError(f"{self.market} not listed in /v1/markets")
        self.info = pair
        impact = float(pair.get("impactPriceQuoteSize") or 0)
        self._meta = MarketMeta(qty_step=float(pair["baseIncrement"]),
                                min_notional=self.min_notional_usd,
                                price_tick=float(pair["quoteIncrement"]),
                                impact_quote_size=impact)

    @property
    def ahead_depth_usd(self) -> float:
        """`impactPriceQuoteSize`: the depth the weekend oracle samples."""
        if self._meta is not None:
            return self._meta.impact_quote_size
        return float(self.info.get("impactPriceQuoteSize") or 0)

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        if self._meta is None:
            raise RuntimeError("OndoVenue.load() before meta()")
        return self._meta

    def book(self, market: str) -> OrderBook:
        return self._book

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)

    async def place(self, req: OrderRequest) -> str:
        payload = {"market": req.market, "side": req.side, "price": _num(req.px),
                   "size": _num(req.qty), "type": "limit",
                   "timeInForce": "GTC" if req.post_only else "IOC",
                   "postOnly": req.post_only,
                   # Ondo accepts reduceOnly on IOC only (reduce_only_invalid_tif); a resting
                   # unwind quote is sized to the position, so it goes out without the flag
                   "reduceOnly": req.reduce_only and not req.post_only,
                   "clientOrderId": req.coid}
        try:
            await self.rest.create_order(payload)
            return ACCEPTED
        except PostOnlyReject:
            return REJECTED_POST_ONLY
        except RateLimited:
            return RATE_LIMITED
        except LiquidationError:
            self._liquidating = True
            raise
        except OndoError:
            raise
        except VenueError:
            return UNKNOWN  # transport timeout: the order may exist

    async def cancel(self, coid: str) -> bool:
        try:
            await self.rest.cancel_order(coid)
        except (OrderNotFound, AlreadyTerminal):
            pass
        return True

    async def cancel_all(self, market: str) -> None:
        await self.rest.cancel_all(market)

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        try:
            order = await self.rest.get_order(coid) or {}
        except OrderNotFound:
            return None
        if not order:
            return None
        return OrderStatus(coid, _status(str(order.get("status", ""))),
                           float(order.get("filledSize", 0)))

    async def fetch_fills(self, market: str,
                          cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        start_ms = int(cursor[3:]) if cursor and cursor.startswith("ts:") else None
        api_cursor = cursor if cursor and not cursor.startswith("ts:") else None
        if cursor is None:
            # A fresh ledger must not import the account's whole fill history.
            return [], f"ts:{self.rest.clock_ms() - 1000}"
        raws: List[Mapping[str, Any]] = []
        for _ in range(100):  # a bounded walk through the pages newer than the cursor
            data = await self.rest.get_fills(market, cursor=api_cursor, start_ms=start_ms)
            page = data.get("result") or []
            raws.extend(page)
            api_cursor = (data.get("pageInfo") or {}).get("nextCursor")
            if not api_cursor or not page:
                break
        fills = [self._fill(raw) for raw in raws]
        last = max((f.ts for f in fills), default=None)
        next_cursor = f"ts:{int(last * 1000) - 1000}" if last is not None else cursor
        return fills, next_cursor

    async def position(self, market: str) -> float:
        for p in await self.rest.positions():
            if p.get("market") != market:
                continue
            qty = float(p.get("netQuantity", 0))
            if p.get("direction") == "long":
                return qty
            return -qty if p.get("direction") == "short" else 0.0
        return 0.0

    async def margin_ratio(self) -> float:
        b = await self.rest.balance()
        self._liquidating = bool(b.get("underLiquidation"))
        balance = float(b.get("marginBalance", 0) or 0)
        used = float(b.get("usedMargin", 0) or 0)
        return used / balance if balance > 0 else float("inf")

    def disconnected_at(self) -> Optional[float]:
        return self._down_since

    def in_liquidation(self) -> bool:
        return self._liquidating

    # ---- message mapping (WS + tests) ----
    def apply_book(self, data: Sequence[Mapping[str, Any]] | Mapping[str, Any]) -> None:
        for snap in ([data] if isinstance(data, Mapping) else data):
            if snap.get("market") == self.market:
                self._book.apply_ondo(snap)

    def apply_fills(self, data: Sequence[Mapping[str, Any]] | Mapping[str, Any]) -> None:
        for raw in ([data] if isinstance(data, Mapping) else data):
            if raw.get("market") == self.market:
                f = self._fill(raw)
                for cb in self._subs:
                    cb(f)

    def apply_orders(self, data: Sequence[Mapping[str, Any]] | Mapping[str, Any]) -> None:
        """Order pushes are liveness/early-trigger only; fills stay the book of record."""
        for raw in ([data] if isinstance(data, Mapping) else data):
            if raw.get("market") == self.market:
                self._last_order_update = self.clock()

    def _fill(self, raw: Mapping[str, Any]) -> Fill:
        return Fill(str(raw["id"]), str(raw.get("clientOrderId") or raw["orderId"]),
                    str(raw["market"]), str(raw["side"]), float(raw["price"]),
                    float(raw["size"]), _parse_ts(str(raw["time"])),
                    float(raw.get("fee") or 0) - float(raw.get("feeRebate") or 0))

    # ---- WS lifecycle ----
    def start_tasks(self, stop: asyncio.Event,
                    notify: Optional[Callable[[], None]] = None) -> List[asyncio.Task]:
        """Book/fills/orders streams; `notify` is only a wake-up hint for the live loop."""
        def on_book(data: Any) -> None:
            self.apply_book(data)
            if notify is not None:
                notify()

        self._ws = OndoWS(self.rest.creds, self.market, on_book, self.apply_fills,
                          self.apply_orders, self._set_down)
        return [asyncio.create_task(self._ws.run(stop), name=f"ondo-ws-{self.name}")]

    def _set_down(self, ts: Optional[float]) -> None:
        self._down_since = ts


class OndoWS:
    """Reconnect/login/subscribe loop; only early triggers, never the book of record."""

    def __init__(self, creds: OndoCredentials, market: str,
                 on_book: Callable[[Sequence[Mapping[str, Any]]], None],
                 on_fills: Callable[[Sequence[Mapping[str, Any]]], None],
                 on_orders: Callable[[Sequence[Mapping[str, Any]]], None],
                 on_state: Callable[[Optional[float]], None]) -> None:
        self.creds, self.market = creds, market
        self.on_book, self.on_fills = on_book, on_fills
        self.on_orders, self.on_state = on_orders, on_state

    async def run(self, stop: asyncio.Event) -> None:
        try:
            from websockets.asyncio.client import connect  # type: ignore
        except ImportError:
            from websockets import connect  # type: ignore
        backoff = 1.0
        while not stop.is_set():
            self.on_state(time.time())  # down until login + subscriptions succeed
            try:
                async with connect(self.creds.ws_url, max_size=32 * 1024) as ws:
                    await self._login(ws)
                    await self._subscribe(ws)
                    self.on_state(None)
                    hb = asyncio.create_task(self._heartbeat(ws, stop))
                    try:
                        async for raw in ws:
                            self._parse(raw)
                    finally:
                        hb.cancel()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("ondo ws: %r", e)
            finally:
                self.on_state(time.time())  # covers a drop during the backoff sleep
            if stop.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _login(self, ws: Any) -> None:
        ts = str(int(time.time() * 1000))
        await ws.send(json.dumps({"op": "login", "args": {
            "key": self.creds.key_id, "time": ts, "sign": sign_ws(self.creds.secret, int(ts))}}))
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if msg.get("type") == "loggedIn":
                return
            if msg.get("type") == "error":
                raise RuntimeError(f"ondo ws login: {msg}")

    async def _subscribe(self, ws: Any) -> None:
        for msg in (
            {"op": "subscribe", "channel": "depthBooksPerps", "markets": [self.market]},
            {"op": "subscribe", "channel": "fillsPerps", "markets": [self.market]},
            {"op": "subscribe", "channel": "ordersPerps", "markets": [self.market]},
            {"op": "subscribe", "channel": "cancelAllOrdersAfterPerps", "timeout_seconds": 15},
        ):
            await ws.send(json.dumps(msg))

    async def _heartbeat(self, ws: Any, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await asyncio.sleep(5.0)
            await ws.send(json.dumps({"op": "ping"}))  # also resets the dead-man switch

    def _parse(self, raw: str | bytes) -> None:
        msg = json.loads(raw)
        if msg.get("type") != "update":
            return
        channel, data = msg.get("channel"), msg.get("data") or []
        if channel == "depthBooksPerps":
            self.on_book(data)
        elif channel == "fillsPerps":
            self.on_fills(data)
        elif channel == "ordersPerps":
            self.on_orders(data)
