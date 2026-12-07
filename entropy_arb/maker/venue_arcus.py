"""Arcus Perps venue adapter (REST signing, order placement, WS feeds & dead-man switch).

Implements the existing `Venue` protocol (`entropy_arb/maker/venue.py`) for Arcus:
- Venue identity: `arcus:<env>:<address>:<account_index>`.
- v1 does not provide order modification (`supports_modify = False`); repricing uses
  cancel -> wait terminal -> re-place on remaining open-chain quantity.
- Asynchronous `place()` classifies 200 definitive states, 202 + short `orders` WS
  confirmation window (`ACCEPTED` / `REJECTED_POST_ONLY`), and unconfirmed timeouts as
  `UNKNOWN` for Lifecycle probing.
- `cancel()` treats 202 `CANCEL_ACKNOWLEDGED` as non-terminal until `query_order()`
  observes a terminal state, resolving `clientId -> orderId` locally with fallbacks to
  `/v1/openOrders` and `/v1/orders`.
- `fetch_fills()` walks `/v1/fills` in microsecond windows with overlapping cursor bounds
  and deduplicates by `fill_id = f"{orderId}:{tradeId}"`.
- Decoded base quantities are returned everywhere; economic multipliers live in Core.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Mapping, NoReturn, Optional, Sequence, Tuple

import aiohttp
from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

from entropy_arb.book import OrderBook
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED,
                                     REJECTED, REJECTED_POST_ONLY, UNKNOWN, Fill, MarketMeta,
                                     OrderRequest, OrderStatus, RateLimited, VenueError,
                                     VenueRejected)

Transport = Callable[[str, str, Mapping[str, str], bytes], Awaitable[Tuple[int, Dict[str, Any]]]]

TESTNET_BASE = "https://api.testnet.arcus.xyz"
TESTNET_WS = "wss://api.testnet.arcus.xyz/v1/ws"
MAINNET_BASE = "https://api.arcus.xyz"
MAINNET_WS = "wss://api.arcus.xyz/v1/ws"

OP_PLACE = 1
OP_CANCEL = 2
SIDE_MAP = {"buy": 0, "sell": 1}
TIF_MAP = {"GTT": 0, "FOK": 1, "IOC": 2, "ALO": 3}

_ETH_ADDR_RE = re.compile(r"^(0x|0X)?[0-9a-fA-F]{40}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,36}$")
_GTT_MIN_AHEAD_US = 40 * 86_400 * 1_000_000  # >= 1 month required by Arcus placeOrder
_DEADMAN_MIN_SEC = 5.0
_DEADMAN_MAX_SEC = 300.0
_MAX_CACHE_ITEMS = 10_000
_DEFAULT_ACK_STATUSES = frozenset({"", "ACK", "CANCEL_ACKNOWLEDGED", "CANCEL_PENDING", "PENDING"})
_NON_TERMINAL_STATES = frozenset({"OPEN", "PENDING", "UNTRIGGERED", "ACK", "CANCEL_ACKNOWLEDGED", "CANCEL_PENDING"})
_TERMINAL_CANCEL_CODES = frozenset({
    "ORDER_ALREADY_FILLED",
    "ORDER_ALREADY_CANCELED",
    "ORDER_ALREADY_CANCELLED",
    "ORDER_NOT_IN_CANCELLABLE_STATE",
    "ORDER_NOT_IN_CANCELABLE_STATE",
})

log = logging.getLogger(__name__)


class ArcusError(VenueRejected):  # a 4xx answer or a local refusal; 5xx and transport stay VenueError
    def __init__(self, code: str, message: str = "", status: int = 0) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.status = code, status


class PostOnlyReject(ArcusError):
    pass


class OrderNotFound(ArcusError):
    pass


class AlreadyTerminal(ArcusError):
    pass


class LiquidationError(ArcusError):
    pass


def _strip_0x(text: str) -> str:
    return text[2:] if text.lower().startswith("0x") else text


def _normalize_eth_address(addr: str) -> str:
    raw = addr.strip()
    if not _ETH_ADDR_RE.match(raw):
        raise ValueError(f"invalid Ethereum address: {addr!r}")
    return "0x" + _strip_0x(raw).lower()


def _parse_ed25519_seed(private_key_hex: str) -> bytes:
    clean = _strip_0x(private_key_hex.strip()).lower()
    if len(clean) != 64:
        raise ValueError("Arcus Ed25519 private key must be 32-byte hex (64 hex chars)")
    return bytes.fromhex(clean)


def derive_ed25519_public_hex(private_key_hex: str) -> str:
    """Return 64 lowercase hex chars of the Ed25519 public key from a 32-byte seed."""
    key = ECC.construct(curve="ed25519", seed=_parse_ed25519_seed(private_key_hex))  # type: ignore[arg-type]
    return bytes(key.public_key().export_key(format="raw")).hex()


def ed25519_sign_hex(private_key_hex: str, message: bytes) -> str:
    """Sign `message` using RFC 8032 Ed25519 and return 128 lowercase hex chars."""
    key = ECC.construct(curve="ed25519", seed=_parse_ed25519_seed(private_key_hex))  # type: ignore[arg-type]
    signer = eddsa.new(key, "rfc8032")
    return signer.sign(message).hex()


def canonical_json(obj: Mapping[str, Any]) -> str:
    """Compact key-sorted JSON serialization required by Arcus signing."""
    return json.dumps(obj, separators=(",", ":"), sort_keys=True)


def _decimal_str(d: Decimal) -> str:
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def to_engine_int(value: Decimal | str | float, unit: Decimal | str) -> int:
    """Convert decimal value to exact positive integer ticks/quantums."""
    try:
        dec_val = Decimal(str(value))
        dec_unit = Decimal(str(unit))
    except InvalidOperation as exc:
        raise ValueError(f"invalid numeric value {value!r} / unit {unit!r}") from exc
    if dec_unit <= 0 or dec_val <= 0:
        raise ValueError(f"value ({value}) and unit ({unit}) must be positive")
    ratio = dec_val / dec_unit
    if ratio != ratio.to_integral_value():
        raise ValueError(f"{value} is not an exact multiple of {unit}")
    return int(ratio)


def build_place_sign_payload(
    *,
    address: str,
    account_index: int,
    market_id: int,
    side: str,
    tif: str,
    price_ticks: int,
    qty_quantums: int,
    timestamp_ns: int,
    good_til_us: int,
    reduce_only: bool = False,
    client_id: Optional[str] = None,
) -> str:
    """Build Scheme 1 canonical typed payload (`op=1`) for `POST /v1/placeOrder`."""
    payload: Dict[str, Any] = {
        "ad": address.lower(),
        "ai": int(account_index),
        "ct": int(timestamp_ns),
        "g": int(good_til_us) * 1000,
        "m": int(market_id),
        "op": OP_PLACE,
        "p": int(price_ticks),
        "q": int(qty_quantums),
        "r": 1 if reduce_only else 0,
        "s": SIDE_MAP[side],
        "t": TIF_MAP[tif],
        "v": 1,
    }
    if client_id:
        payload["c"] = client_id
    return canonical_json(payload)


def build_cancel_sign_payload(
    *,
    address: str,
    account_index: int,
    market_id: int,
    timestamp_ns: int,
    order_id: Optional[str] = None,
    client_id: Optional[str] = None,
) -> str:
    """Build Scheme 1 canonical typed payload (`op=2`) for `POST /v1/cancelOrder`."""
    if bool(order_id) == bool(client_id):
        raise ValueError("cancel signing requires exactly one of order_id or client_id")
    payload: Dict[str, Any] = {
        "ad": address.lower(),
        "ai": int(account_index),
        "ct": int(timestamp_ns),
        "m": int(market_id),
        "op": OP_CANCEL,
        "v": 1,
    }
    if order_id:
        payload["id"] = order_id
    else:
        payload["c"] = client_id
    return canonical_json(payload)


def sign_legacy_message(
    private_key_hex: str,
    timestamp_ns: int,
    action: str,
    body: Optional[Mapping[str, Any]] = None,
) -> str:
    """Build and sign Scheme 2 message (`timestamp + action + canonical_json(body)`)."""
    suffix = canonical_json(body) if body is not None else ""
    msg = f"{int(timestamp_ns)}{action}{suffix}".encode()
    return ed25519_sign_hex(private_key_hex, msg)


def _default_ws_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.startswith("https://"):
        return "wss://" + clean[len("https://"):] + "/v1/ws"
    if clean.startswith("http://"):
        return "ws://" + clean[len("http://"):] + "/v1/ws"
    raise RuntimeError(f"unsupported Arcus base_url scheme: {base_url!r}")


def _check_url_pair(base: str, ws: str) -> None:
    if ("testnet" in base.lower()) != ("testnet" in ws.lower()):
        raise RuntimeError(f"mismatched Arcus REST and WS environments: {base} vs {ws}")


@dataclass(frozen=True)
class ArcusCredentials:
    address: str
    account_index: int
    private_key_hex: str
    public_key_hex: str
    base_url: str = TESTNET_BASE
    ws_url: str = TESTNET_WS

    @property
    def env_name(self) -> str:
        return "testnet" if "testnet" in self.base_url.lower() else "mainnet"

    @property
    def venue_name(self) -> str:
        return f"arcus:{self.env_name}:{self.address}:{self.account_index}"

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        testnet: Optional[bool] = None,
    ) -> "ArcusCredentials":
        """Load Arcus credentials from environment variables, verifying public key derivation."""
        e = os.environ if env is None else env
        raw_addr = (e.get("ARCUS_ACCOUNT_ADDRESS") or "").strip()
        raw_priv = (e.get("ARCUS_API_PRIVATE_KEY") or "").strip()
        raw_pub = _strip_0x((e.get("ARCUS_API_PUBLIC_KEY") or "").strip()).lower()
        raw_idx = (e.get("ARCUS_ACCOUNT_INDEX") or "0").strip()
        if not raw_addr or not raw_priv:
            raise RuntimeError("missing ARCUS_ACCOUNT_ADDRESS or ARCUS_API_PRIVATE_KEY")
        try:
            address = _normalize_eth_address(raw_addr)
            account_index = int(raw_idx)
            if not (0 <= account_index <= 9):
                raise ValueError("account index out of range 0..9")
            derived_pub = derive_ed25519_public_hex(raw_priv)
        except ValueError as exc:
            raise RuntimeError(f"invalid Arcus credentials: {exc}") from exc
        if raw_pub and raw_pub != derived_pub:
            raise RuntimeError("ARCUS_API_PUBLIC_KEY does not match ARCUS_API_PRIVATE_KEY")
        priv_hex = _strip_0x(raw_priv).lower()

        if testnet is True:
            base = (e.get("ARCUS_TESTNET_BASE_URL") or TESTNET_BASE).strip()
            ws = (e.get("ARCUS_TESTNET_WS_URL") or "").strip() or _default_ws_url(base)
            if "testnet" not in base.lower() or "testnet" not in ws.lower():
                raise RuntimeError(f"refusing non-testnet Arcus URLs in testnet mode: {base} / {ws}")
        elif testnet is False:
            base = (e.get("ARCUS_BASE_URL") or MAINNET_BASE).strip()
            ws = (e.get("ARCUS_WS_URL") or "").strip() or _default_ws_url(base)
            if "testnet" in base.lower() or "testnet" in ws.lower():
                raise RuntimeError(f"refusing testnet Arcus URLs in mainnet mode: {base} / {ws}")
        else:
            base = (e.get("ARCUS_BASE_URL") or TESTNET_BASE).strip()
            ws = (e.get("ARCUS_WS_URL") or "").strip() or _default_ws_url(base)
        _check_url_pair(base, ws)
        return cls(address, account_index, priv_hex, derived_pub, base, ws)


class AiohttpTransport:
    def __init__(self, session: Any, base_url: str, timeout: float = 5.0) -> None:
        self.session, self.base_url, self.timeout = session, base_url.rstrip("/"), timeout

    async def __call__(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Tuple[int, Dict[str, Any]]:
        async with self.session.request(
            method,
            self.base_url + path,
            headers=headers,
            data=body or None,
            timeout=aiohttp.ClientTimeout(total=self.timeout),
        ) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = {}
            return r.status, data if isinstance(data, dict) else {}


class ArcusRest:
    def __init__(
        self,
        creds: ArcusCredentials,
        *,
        transport: Optional[Transport] = None,
        session: Any = None,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.creds, self.clock_ns = creds, clock_ns
        if transport is None and session is None:
            raise ValueError("ArcusRest needs a transport or an aiohttp session")
        self.transport: Transport = transport or AiohttpTransport(session, creds.base_url)

    def _query(self, params: Mapping[str, Any]) -> str:
        clean = {k: str(v) for k, v in params.items() if v is not None}
        return urllib.parse.urlencode(clean)

    async def _request(
        self,
        method: str,
        path: str,
        body: Optional[Mapping[str, Any]] = None,
        *,
        signed_headers: Optional[Mapping[str, str]] = None,
        allow_404: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        payload = canonical_json(body).encode() if body is not None else b""
        headers: Dict[str, str] = {"Content-Type": "application/json"} if body is not None else {}
        if signed_headers:
            headers.update(signed_headers)
        try:
            status, data = await self.transport(method, path, headers, payload)
        except asyncio.TimeoutError as exc:
            raise VenueError(f"arcus timeout {method} {path}") from exc
        except Exception as exc:
            if isinstance(exc, (RateLimited, VenueError)):
                raise
            raise VenueError(f"arcus transport {method} {path}: {exc}") from exc

        if status == 429:
            raise RateLimited("arcus")
        if status >= 500:
            raise VenueError(f"arcus {status} {method} {path}")
        if status == 404:
            if allow_404:
                return 404, data
            raise OrderNotFound("ORDER_NOT_FOUND", str(data.get("error") or ""), status)
        if status >= 400:
            code = str(data.get("rejectionReason") or data.get("errorType") or data.get("code") or "bad_request")
            msg = str(data.get("error") or "")
            joined = f"{code} {msg}".lower()
            if "post_only_would_cross" in joined or "market_post_only" in joined:
                raise PostOnlyReject(code, msg, status)
            if "order_not_found" in joined:
                raise OrderNotFound(code, msg, status)
            if code.upper() in _TERMINAL_CANCEL_CODES or any(c.lower() in joined for c in _TERMINAL_CANCEL_CODES):
                raise AlreadyTerminal(code, msg, status)
            if "liquidation" in joined or "inwinddown" in joined:
                raise LiquidationError(code, msg, status)
            raise ArcusError(code, msg, status)
        return status, data

    def _auth_headers(self, ts_ns: int, sig: str) -> Dict[str, str]:
        return {
            "X-API-Key": self.creds.public_key_hex,
            "X-Timestamp": str(int(ts_ns)),
            "X-Signature": sig,
        }

    async def _post_signed(self, endpoint: str, body: Mapping[str, Any], ts_ns: int, sig: str) -> Tuple[int, Dict[str, Any]]:
        q = self._query({"address": self.creds.address})
        return await self._request("POST", f"{endpoint}?{q}", body,
                                   signed_headers=self._auth_headers(ts_ns, sig))

    async def _get_windowed(
        self,
        endpoint: str,
        market: Optional[str] = None,
        *,
        from_us: Optional[int] = None,
        to_us: Optional[int] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        q = self._query({
            "address": self.creds.address,
            "accountIndex": self.creds.account_index,
            "market": market,
            "from": from_us,
            "to": to_us,
            "limit": limit,
        })
        _, data = await self._request("GET", f"{endpoint}?{q}")
        return data

    async def markets(self, market: Optional[str] = None) -> Dict[str, Any]:
        q = self._query({"market": market})
        path = "/v1/markets" + (f"?{q}" if q else "")
        _, data = await self._request("GET", path)
        return data

    async def corporate_actions(self, market: str) -> Dict[str, Any]:
        """Public, read-only: the market's splits and dividends (refreshed by Arcus each minute)."""
        _, data = await self._request("GET", f"/v1/corporateActions/{urllib.parse.quote(market)}")
        return data

    async def place_order(self, body: Mapping[str, Any], ts_ns: int, sig: str) -> Tuple[int, Dict[str, Any]]:
        return await self._post_signed("/v1/placeOrder", body, ts_ns, sig)

    async def cancel_order(self, body: Mapping[str, Any], ts_ns: int, sig: str) -> Tuple[int, Dict[str, Any]]:
        return await self._post_signed("/v1/cancelOrder", body, ts_ns, sig)

    async def cancel_all(self, body: Mapping[str, Any], ts_ns: int, sig: str) -> Tuple[int, Dict[str, Any]]:
        return await self._post_signed("/v1/cancelAllOrders", body, ts_ns, sig)

    async def schedule_cancel(self, body: Mapping[str, Any], ts_ns: int, sig: str) -> Tuple[int, Dict[str, Any]]:
        return await self._post_signed("/v1/scheduleCancel", body, ts_ns, sig)

    async def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        q = self._query({"address": self.creds.address, "accountIndex": self.creds.account_index})
        encoded_id = urllib.parse.quote(order_id, safe="")
        status, data = await self._request("GET", f"/v1/order/{encoded_id}?{q}", allow_404=True)
        return None if status == 404 or not data else data

    async def get_open_orders(
        self,
        market: Optional[str] = None,
        *,
        from_us: Optional[int] = None,
        to_us: Optional[int] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        return await self._get_windowed("/v1/openOrders", market, from_us=from_us, to_us=to_us, limit=limit)

    async def get_order_history(
        self,
        market: Optional[str] = None,
        *,
        from_us: Optional[int] = None,
        to_us: Optional[int] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        return await self._get_windowed("/v1/orders", market, from_us=from_us, to_us=to_us, limit=limit)

    async def get_fills(
        self,
        market: Optional[str] = None,
        *,
        from_us: Optional[int] = None,
        to_us: Optional[int] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        return await self._get_windowed("/v1/fills", market, from_us=from_us, to_us=to_us, limit=limit)

    async def get_positions(self) -> Dict[str, Any]:
        q = self._query({"address": self.creds.address, "accountIndex": self.creds.account_index})
        _, data = await self._request("GET", f"/v1/positions?{q}")
        return data

    async def get_account(self) -> Optional[Dict[str, Any]]:
        q = self._query({"address": self.creds.address, "accountIndex": self.creds.account_index})
        status, data = await self._request("GET", f"/v1/account?{q}", allow_404=True)
        return None if status == 404 or not data else data

    async def get_rate_limit(self) -> Dict[str, Any]:
        """Read-only account order/cancel pool usage (`GET /v1/rateLimit`)."""
        q = self._query({"address": self.creds.address, "accountIndex": self.creds.account_index})
        _, data = await self._request("GET", f"/v1/rateLimit?{q}")
        return data


def _raw_status(raw: Mapping[str, Any]) -> str:
    return str(raw.get("status") or raw.get("state") or "").upper()


def _is_liquidating(raw: Mapping[str, Any]) -> bool:
    status = _raw_status(raw)
    reason = str(raw.get("rejectionReason") or "").upper()
    return status in ("LIQUIDATED", "ADL") or "LIQUIDAT" in reason


def _map_order_status(raw: Mapping[str, Any], liquidation_cb: Callable[[], None]) -> str:
    """Map an Arcus REST/WS order payload onto `OPEN`/`FILLED`/`CANCELED`/`REJECTED`."""
    status = _raw_status(raw)
    reason = str(raw.get("rejectionReason") or "").upper()
    tif = str(raw.get("timeInForce") or "").upper()
    if _is_liquidating(raw):
        liquidation_cb()
        return CANCELED
    if status == "FILLED":
        return FILLED
    if status == "PARTIALLY_FILLED":
        return CANCELED if tif == "IOC" else OPEN
    if status in _NON_TERMINAL_STATES:
        return OPEN
    if status in ("CANCELED", "MARGIN_CANCELED", "TPSL_CANCELED"):
        return CANCELED
    if status == "REJECTED":
        return CANCELED if reason == "IOC_CANCELED" else REJECTED
    return REJECTED


class ArcusVenue:
    kind = "arcus"
    supports_modify = False

    def __init__(
        self,
        rest: ArcusRest,
        market: str = "SPY-USD",
        *,
        name: Optional[str] = None,
        clock: Callable[[], float] = time.time,
        place_confirm_sec: float = 0.5,
        fill_overlap_us: int = 1_000_000,
        fills_page_limit: int = 1000,
        dead_man_timeout_sec: float = 15.0,
        dead_man_interval_sec: float = 5.0,
        ws_runner: Optional[Callable[[asyncio.Event], Coroutine[Any, Any, None]]] = None,
    ) -> None:
        if dead_man_interval_sec <= 0:
            raise ValueError(f"dead_man_interval_sec must be positive, got {dead_man_interval_sec}")
        self.rest, self.market = rest, market
        self.name = name or rest.creds.venue_name
        self.clock = clock
        self.place_confirm_sec = place_confirm_sec
        self.fill_overlap_us = fill_overlap_us
        self.fills_page_limit = fills_page_limit
        self.dead_man_timeout_sec = max(_DEADMAN_MIN_SEC, min(_DEADMAN_MAX_SEC, dead_man_timeout_sec))
        self.dead_man_interval_sec = dead_man_interval_sec
        self._ws_runner = ws_runner

        self._book = OrderBook()
        self.info: Dict[str, Any] = {}
        self.market_id: Optional[int] = None
        self._tick_size: Optional[Decimal] = None
        self._step_size: Optional[Decimal] = None
        self._meta: Optional[MarketMeta] = None

        self._subs: List[Callable[[Fill], None]] = []
        self._down_since: Optional[float] = None
        self._await_snapshot = False   # degraded: only the resubscribe's snapshot rebuilds the book
        self._liquidating = False

        self._coid_to_oid: Dict[str, str] = {}
        self._oid_to_coid: Dict[str, str] = {}
        self._order_cache: Dict[str, Dict[str, Any]] = {}
        self._waiters: Dict[str, asyncio.Event] = {}

        self._channel_seq: Dict[str, int] = {}
        self._seen_ws_fills: set[str] = set()
        self._seen_ws_fill_order: deque[str] = deque()
        self._ws: Optional["ArcusWS"] = None

    @classmethod
    def from_env(
        cls,
        market: str,
        session: Any,
        *,
        testnet: Optional[bool] = None,
        env: Optional[Mapping[str, str]] = None,
        **kw: Any,
    ) -> "ArcusVenue":
        creds = ArcusCredentials.from_env(env, testnet=testnet)
        return cls(ArcusRest(creds, session=session), market, **kw)

    async def load(self) -> None:
        data = await self.rest.markets(self.market)
        markets = data.get("markets") or []
        pair = next((m for m in markets if str(m.get("marketDisplayName", "")).upper() == self.market.upper()), None)
        if pair is None:
            raise RuntimeError(f"{self.market} not listed in Arcus /v1/markets")
        self.info = dict(pair)
        self.market_id = int(pair["marketId"])
        self._tick_size = Decimal(str(pair["tickSize"]))
        self._step_size = Decimal(str(pair["stepSize"]))
        self._meta = MarketMeta(
            qty_step=float(self._step_size),
            min_notional=float(pair["minOrderNotional"]),
            price_tick=float(self._tick_size),
            min_qty=float(pair["minOrderSize"]),
        )

    async def modify_order(self, *args: Any, **kwargs: Any) -> NoReturn:
        """v1 intentionally disables order modification (cancel-then-place contract)."""
        raise NotImplementedError("ArcusVenue v1 does not support order modification; cancel and re-place")

    # ---- venue contract ----
    def meta(self, market: str) -> MarketMeta:
        if self._meta is None:
            raise RuntimeError("ArcusVenue.load() before meta()")
        return self._meta

    def book(self, market: str) -> OrderBook:
        return self._book

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)

    def _trim_cache(self, d: Dict[str, Any]) -> None:
        while len(d) > _MAX_CACHE_ITEMS:
            d.pop(next(iter(d)))

    def _record_order_ids(self, raw: Mapping[str, Any]) -> None:
        oid = str(raw.get("orderId") or "")
        cid = str(raw.get("clientId") or "")
        if oid and cid:
            self._coid_to_oid[cid] = oid
            self._oid_to_coid[oid] = cid
            self._trim_cache(self._coid_to_oid)
            self._trim_cache(self._oid_to_coid)
        target_cid = cid or (self._oid_to_coid.get(oid) if oid else None)
        if target_cid:
            existing = self._order_cache.get(target_cid)
            incoming_st = _raw_status(raw)
            existing_st = _raw_status(existing) if existing else ""
            # Never let a delayed HTTP 202 ACK overwrite an already-received definitive WS state.
            if existing and existing_st not in _DEFAULT_ACK_STATUSES and incoming_st in _DEFAULT_ACK_STATUSES:
                return
            self._order_cache[target_cid] = dict(raw)
            self._trim_cache(self._order_cache)

    def _mark_liquidating(self) -> None:
        self._liquidating = True

    def _classify_observed(self, raw: Mapping[str, Any]) -> str:
        status = _raw_status(raw)
        reason = str(raw.get("rejectionReason") or "").upper()
        if reason in ("POST_ONLY_WOULD_CROSS", "MARKET_POST_ONLY"):
            return REJECTED_POST_ONLY
        if _is_liquidating(raw):
            self._liquidating = True
            raise LiquidationError(reason or status, str(raw.get("error") or ""))
        if status == "REJECTED":
            if reason == "IOC_CANCELED":
                return ACCEPTED
            raise ArcusError(reason or "REJECTED", str(raw.get("error") or ""), 400)
        if status in ("OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "MARGIN_CANCELED"):
            return ACCEPTED
        return UNKNOWN

    def _build_place_payload(self, req: OrderRequest) -> Tuple[Dict[str, Any], int, str]:
        if self.market_id is None or self._tick_size is None or self._step_size is None:
            raise RuntimeError("ArcusVenue.load() before place()")
        if req.side not in SIDE_MAP:
            raise ArcusError("InvalidRequest", f"unsupported side {req.side!r}")
        if not _CLIENT_ID_RE.match(req.coid):
            raise ArcusError("InvalidRequest", f"invalid clientId {req.coid!r}")
        try:
            ticks = to_engine_int(req.px, self._tick_size)
            quantums = to_engine_int(req.qty, self._step_size)
        except ValueError as exc:
            raise ArcusError("Tick", str(exc)) from exc

        px_str = _decimal_str(Decimal(ticks) * self._tick_size)
        qty_str = _decimal_str(Decimal(quantums) * self._step_size)
        tif = "ALO" if req.post_only else "IOC"
        ts_ns = int(self.rest.clock_ns())
        good_til_us = ts_ns // 1000 + _GTT_MIN_AHEAD_US

        sign_payload = build_place_sign_payload(
            address=self.rest.creds.address,
            account_index=self.rest.creds.account_index,
            market_id=self.market_id,
            side=req.side,
            tif=tif,
            price_ticks=ticks,
            qty_quantums=quantums,
            timestamp_ns=ts_ns,
            good_til_us=good_til_us,
            reduce_only=req.reduce_only,
            client_id=req.coid,
        )
        sig = ed25519_sign_hex(self.rest.creds.private_key_hex, sign_payload.encode())
        body: Dict[str, Any] = {
            "address": self.rest.creds.address,
            "accountIndex": self.rest.creds.account_index,
            "marketId": self.market_id,
            "orderSide": req.side.upper(),
            "orderType": "LIMIT",
            "quantity": qty_str,
            "price": px_str,
            "timeInForce": tif,
            "goodTilTime": str(good_til_us),
            "clientId": req.coid,
            "reduceOnly": bool(req.reduce_only),
            "timestamp": ts_ns,
        }
        return body, ts_ns, sig

    async def _await_place_confirmation(self, coid: str, waiter: asyncio.Event) -> str:
        cached = self._order_cache.get(coid)
        if cached and _raw_status(cached) not in _DEFAULT_ACK_STATUSES:
            res = self._classify_observed(cached)
            if res != UNKNOWN:
                return res
        if self.place_confirm_sec > 0:
            try:
                await asyncio.wait_for(waiter.wait(), timeout=self.place_confirm_sec)
            except asyncio.TimeoutError:
                pass
            cached = self._order_cache.get(coid)
            if cached and _raw_status(cached) not in _DEFAULT_ACK_STATUSES:
                return self._classify_observed(cached)
        return UNKNOWN

    async def place(self, req: OrderRequest) -> str:
        body, ts_ns, sig = self._build_place_payload(req)
        waiter = asyncio.Event()
        self._waiters[req.coid] = waiter
        try:
            http_status, data = await self.rest.place_order(body, ts_ns, sig)
            self._record_order_ids({**data, "clientId": data.get("clientId") or req.coid})
            if http_status == 200:
                res = self._classify_observed(data)
                if res != UNKNOWN:
                    return res
            return await self._await_place_confirmation(req.coid, waiter)
        except PostOnlyReject:
            return REJECTED_POST_ONLY
        except RateLimited:
            return RATE_LIMITED
        except LiquidationError:
            self._liquidating = True
            raise
        except ArcusError:
            raise
        except VenueError:
            return UNKNOWN
        finally:
            self._waiters.pop(req.coid, None)

    async def cancel(self, coid: str) -> bool:
        if self.market_id is None:
            raise RuntimeError("ArcusVenue.load() before cancel()")
        oid = self._coid_to_oid.get(coid)
        ts_ns = int(self.rest.clock_ns())
        sign_payload = build_cancel_sign_payload(
            address=self.rest.creds.address,
            account_index=self.rest.creds.account_index,
            market_id=self.market_id,
            timestamp_ns=ts_ns,
            order_id=oid,
            client_id=None if oid else coid,
        )
        sig = ed25519_sign_hex(self.rest.creds.private_key_hex, sign_payload.encode())
        body: Dict[str, Any] = {
            "address": self.rest.creds.address,
            "accountIndex": self.rest.creds.account_index,
            "marketId": self.market_id,
            "timestamp": ts_ns,
        }
        if oid:
            body["kind"] = "orderId"
            body["orderId"] = oid
        else:
            body["kind"] = "clientId"
            body["clientId"] = coid
        try:
            http_status, data = await self.rest.cancel_order(body, ts_ns, sig)
            if http_status == 200 and data:
                self._record_order_ids({**data, "clientId": data.get("clientId") or coid})
        except (OrderNotFound, AlreadyTerminal):
            pass
        return True

    async def cancel_all(self, market: str) -> None:
        ts_ns = int(self.rest.clock_ns())
        body: Dict[str, Any] = {
            "address": self.rest.creds.address,
            "accountIndex": self.rest.creds.account_index,
        }
        if self.market_id is not None and market.upper() == self.market.upper():
            body["marketId"] = self.market_id
        sig = sign_legacy_message(self.rest.creds.private_key_hex, ts_ns, "cancelAllOrders", body)
        await self.rest.cancel_all(body, ts_ns, sig)

    def _find_matching_order(
        self,
        orders: Sequence[Mapping[str, Any]],
        coid: str,
        oid: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        for raw in orders:
            cid_match = str(raw.get("clientId") or "") == coid
            oid_match = (oid is not None and str(raw.get("orderId") or "") == oid) or str(raw.get("orderId") or "") == coid
            if cid_match or oid_match:
                return dict(raw)
        return None

    def _filled_qty(self, raw: Mapping[str, Any]) -> float:
        if raw.get("filledSize") is not None:
            return float(raw["filledSize"])
        orig = float(raw.get("originalSize") or 0.0)
        rem = float(raw.get("remainingSize") or 0.0)
        return max(0.0, orig - rem)

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        oid = self._coid_to_oid.get(coid)
        found: Optional[Dict[str, Any]] = None
        if oid:
            try:
                found = await self.rest.get_order(oid)
            except OrderNotFound:
                found = None
        if found is None:
            open_resp = await self.rest.get_open_orders(self.market)
            found = self._find_matching_order(open_resp.get("orders") or [], coid, oid)
        if found is None:
            hist_resp = await self.rest.get_order_history(self.market)
            found = self._find_matching_order(hist_resp.get("orders") or [], coid, oid)
        if found is None:
            return None
        self._record_order_ids({**found, "clientId": found.get("clientId") or coid})
        state = _map_order_status(found, self._mark_liquidating)
        avg = found.get("avgFillPrice")       # None until something fills
        return OrderStatus(coid, state, self._filled_qty(found), float(avg) if avg else None)

    async def fetch_fills(
        self,
        market: str,
        cursor: Optional[str],
    ) -> Tuple[List[Fill], Optional[str]]:
        if cursor is None:
            now_us = int(self.clock() * 1_000_000)
            return [], f"us:{max(0, now_us - self.fill_overlap_us)}"
        if not cursor.startswith("us:"):
            raise VenueError(f"arcus fetch_fills: invalid cursor {cursor!r}")
        from_us = int(cursor[3:])
        to_us: Optional[int] = None
        seen: Dict[str, Tuple[int, Fill]] = {}

        for _ in range(100):  # bounded microsecond-window walk from newest to `from_us`
            data = await self.rest.get_fills(
                market,
                from_us=from_us,
                to_us=to_us,
                limit=self.fills_page_limit,
            )
            page = data.get("fills") or []
            if not page:
                break
            oldest_us: Optional[int] = None
            for raw in page:
                created_us = int(raw["createdAt"])
                if oldest_us is None or created_us < oldest_us:
                    oldest_us = created_us
                mkt = raw.get("marketDisplayName")
                if mkt and str(mkt).upper() != market.upper():
                    continue
                f = self._parse_fill(raw)
                seen[f.fill_id] = (created_us, f)
            if len(page) < self.fills_page_limit or oldest_us is None or oldest_us <= from_us:
                break
            if to_us is not None and oldest_us >= to_us:
                raise VenueError("arcus fetch_fills: pagination did not advance past overlapping timestamp")
            to_us = oldest_us
        else:
            raise VenueError("arcus fetch_fills: exceeded page limit before cursor")

        items = sorted(seen.values(), key=lambda pair: (pair[1].ts, pair[1].fill_id))
        fills = [pair[1] for pair in items]
        max_us = max((pair[0] for pair in items), default=None)
        next_cursor = f"us:{max(from_us, max_us - self.fill_overlap_us)}" if max_us is not None else cursor
        return fills, next_cursor

    async def position(self, market: str) -> float:
        data = await self.rest.get_positions()
        positions = data.get("positions") or {}
        entries = positions.values() if isinstance(positions, Mapping) else positions
        for p in entries:
            name_match = str(p.get("marketDisplayName") or "").upper() == market.upper()
            raw_mid = p.get("marketId")
            id_match = self.market_id is not None and raw_mid is not None and int(raw_mid) == self.market_id
            if not (name_match or id_match):
                continue
            size = float(p.get("size") or 0.0)
            if size < 0.0:
                return size
            side = str(p.get("side") or "").upper()
            return -abs(size) if side == "SHORT" else abs(size)
        return 0.0

    async def corporate_actions(self) -> Dict[str, Any]:
        return await self.rest.corporate_actions(self.market)

    async def rate_limit(self) -> Dict[str, Any]:
        """Read-only account order/cancel rate-limit pools."""
        return await self.rest.get_rate_limit()

    async def equity(self) -> Optional[Tuple[float, float]]:
        """Return (equity, freeCollateral) in USDG, or None if account is uninitialized (404)."""
        acc = await self.rest.get_account()
        if not acc:
            return None
        if str(acc.get("marginState") or "") == "inWindDown":
            self._liquidating = True
        return float(acc.get("equity") or 0.0), float(acc.get("freeCollateral") or 0.0)

    async def margin_ratio(self) -> float:
        eq_pair = await self.equity()
        if not eq_pair or eq_pair[0] <= 0:
            return 1.0  # 404 uninitialized / unreadable account must never appear healthy
        eq, free = eq_pair
        return max(0.0, min(1.0, (eq - free) / eq))

    def disconnected_at(self) -> Optional[float]:
        return self._down_since

    def in_liquidation(self) -> bool:
        return self._liquidating

    # ---- message mapping & sequence dedup ----
    def _parse_fill(self, raw: Mapping[str, Any]) -> Fill:
        order_id = str(raw["orderId"])
        trade_id = str(raw["tradeId"])
        cid = str(raw.get("clientId") or self._oid_to_coid.get(order_id) or order_id)
        if raw.get("clientId"):
            self._coid_to_oid[cid] = order_id
            self._oid_to_coid[order_id] = cid
        side = str(raw.get("side") or "").lower()
        return Fill(
            fill_id=f"{order_id}:{trade_id}",
            coid=cid,
            market=str(raw.get("marketDisplayName") or self.market),
            side=side,
            px=float(raw["price"]),
            qty=float(raw["size"]),
            ts=int(raw["createdAt"]) / 1_000_000.0,
            fee=float(raw.get("fee") or 0.0),
        )

    def _matches_scope(self, frame: Mapping[str, Any]) -> bool:
        idx = frame.get("accountIndex")
        if idx is not None and int(idx) != self.rest.creds.account_index:
            return False
        mkt = frame.get("market") or frame.get("id")
        # Account channels put address in `id` and ticker in `market`; only check `market` when given.
        if frame.get("market") is not None and str(frame["market"]).upper() != self.market.upper():
            return False
        if frame.get("channel") == "l2Orderbook" and mkt is not None and str(mkt).upper() != self.market.upper():
            return False
        return True

    def reset_ws_sequence(self) -> None:
        """Reset per-connection channel sequence tracking on WS reconnect."""
        self._channel_seq.clear()

    def _accept_channel_seq(self, channel: str, ftype: str, seq: Any) -> bool:
        if seq is None:
            return True
        n = int(seq)
        if ftype == "subscribed":
            self._channel_seq[channel] = max(self._channel_seq.get(channel, -1), n)
            return True
        prev_ch = self._channel_seq.get(channel, -1)
        if n <= prev_ch:
            return False
        self._channel_seq[channel] = n
        return True

    def _extract_channel_items(
        self,
        channel: str,
        frame: Mapping[str, Any],
        *keys: str,
    ) -> Optional[List[Mapping[str, Any]]]:
        if not self._matches_scope(frame):
            return None
        ftype = str(frame.get("type") or "channel_data")
        contents = frame.get("contents") if "contents" in frame else frame
        seq = frame.get("sequenceNumber")
        if seq is None and isinstance(contents, Mapping):
            seq = contents.get("sequenceNumber")
        if not self._accept_channel_seq(channel, ftype, seq):
            return None
        if isinstance(contents, list):
            return [x for x in contents if isinstance(x, Mapping)]
        if isinstance(contents, Mapping):
            for k in keys:
                sub = contents.get(k)
                if isinstance(sub, list):
                    return [x for x in sub if isinstance(x, Mapping)]
            return [contents]
        return []

    def apply_book(self, frame: Mapping[str, Any]) -> None:
        if not self._matches_scope(frame):
            return
        contents = frame.get("contents") if "contents" in frame else frame
        if not isinstance(contents, Mapping):
            return
        if self._await_snapshot:
            if frame.get("type") != "subscribed":
                return
            self._await_snapshot = False
        self._book.apply_ondo(contents)
        now = self.clock()
        self._book.last_update_ts = now
        self._book.alive_ts = now

    def apply_orders(self, frame: Mapping[str, Any]) -> None:
        """Process WS `orders` snapshot/update, deduplicating stale `sequenceNumber` frames."""
        items = self._extract_channel_items("orders", frame, "orders", "openOrders", "recentClosedOrders")
        if items is None:
            return
        for item in items:
            if item.get("marketDisplayName") and str(item["marketDisplayName"]).upper() != self.market.upper():
                continue
            self._record_order_ids(item)
            cid = str(item.get("clientId") or self._oid_to_coid.get(str(item.get("orderId") or "")) or "")
            status = _raw_status(item)
            if _is_liquidating(item):
                self._liquidating = True
            if cid and status not in _DEFAULT_ACK_STATUSES:
                ev = self._waiters.get(cid)
                if ev is not None:
                    ev.set()

    def apply_user_fills(self, frame: Mapping[str, Any]) -> None:
        """Process WS `userFills` snapshot/update with per-channel sequence & fill_id dedup."""
        items = self._extract_channel_items("userFills", frame, "fills")
        if items is None:
            return
        for item in items:
            if item.get("marketDisplayName") and str(item["marketDisplayName"]).upper() != self.market.upper():
                continue
            if "tradeId" not in item or "orderId" not in item:
                continue
            f = self._parse_fill(item)
            if f.fill_id in self._seen_ws_fills:
                continue
            self._seen_ws_fills.add(f.fill_id)
            self._seen_ws_fill_order.append(f.fill_id)
            while len(self._seen_ws_fill_order) > _MAX_CACHE_ITEMS:
                self._seen_ws_fills.discard(self._seen_ws_fill_order.popleft())
            for cb in self._subs:
                cb(f)

    def apply_account(self, frame: Mapping[str, Any]) -> None:
        items = self._extract_channel_items("account", frame)
        if not items:
            return
        for item in items:
            if str(item.get("marginState") or "") == "inWindDown":
                self._liquidating = True

    # ---- WS + dead-man switch tasks ----
    async def refresh_dead_man(self, *, disarm: bool = False) -> None:
        """Arm, refresh, or disarm Arcus server-side `POST /v1/scheduleCancel`."""
        ts_ns = int(self.rest.clock_ns())
        body: Dict[str, Any] = {
            "address": self.rest.creds.address,
            "accountIndex": self.rest.creds.account_index,
        }
        if self.market_id is not None:
            body["marketId"] = self.market_id
        if not disarm:
            deadline_us = int((self.clock() + self.dead_man_timeout_sec) * 1_000_000)
            body["time"] = deadline_us
        sig = sign_legacy_message(self.rest.creds.private_key_hex, ts_ns, "scheduleCancel", body)
        await self.rest.schedule_cancel(body, ts_ns, sig)

    async def _deadman_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.refresh_dead_man()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("arcus deadman refresh failed: %r", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.dead_man_interval_sec)
            except asyncio.TimeoutError:
                pass
        try:
            await self.refresh_dead_man(disarm=True)
        except Exception as exc:
            log.warning("arcus deadman disarm failed: %r", exc)

    def start_tasks(
        self,
        stop: asyncio.Event,
        notify: Optional[Callable[[], None]] = None,
    ) -> List[asyncio.Task[Any]]:
        """Start WS streams + dead-man `scheduleCancel` heartbeat."""
        def on_book(frame: Mapping[str, Any]) -> None:
            self.apply_book(frame)
            if notify is not None:
                notify()

        def on_fill_or_order(frame: Mapping[str, Any], channel: str) -> None:
            if channel == "orders":
                self.apply_orders(frame)
            elif channel == "userFills":
                self.apply_user_fills(frame)
            elif channel == "account":
                self.apply_account(frame)
            if notify is not None:
                notify()

        ws_task: asyncio.Task[Any]
        if self._ws_runner is not None:
            ws_task = asyncio.create_task(self._ws_runner(stop), name=f"arcus-ws-{self.name}")
        else:
            self._ws = ArcusWS(
                self.rest.creds,
                self.market,
                on_book,
                on_fill_or_order,
                self._set_down,
                clock=self.clock,
                on_connect=self.reset_ws_sequence,
                on_degraded=self._book_degraded,
            )
            ws_task = asyncio.create_task(self._ws.run(stop), name=f"arcus-ws-{self.name}")
        deadman_task = asyncio.create_task(self._deadman_loop(stop), name=f"arcus-deadman-{self.name}")
        return [ws_task, deadman_task]

    def _book_degraded(self) -> None:
        self._await_snapshot = True
        self._book.clear()

    def _set_down(self, ts: Optional[float]) -> None:
        self._down_since = ts
        if ts is not None:
            self._book.clear()   # a dead feed's last book is not a quote; the next snapshot restores it


class ArcusWS:
    """Arcus WS feed wrapper for l2Orderbook, orders, userFills and account channels."""

    def __init__(
        self,
        creds: ArcusCredentials,
        market: str,
        on_book: Callable[[Mapping[str, Any]], None],
        on_account_frame: Callable[[Mapping[str, Any], str], None],
        on_state: Callable[[Optional[float]], None],
        *,
        clock: Callable[[], float] = time.time,
        on_connect: Optional[Callable[[], None]] = None,
        on_degraded: Optional[Callable[[], None]] = None,
    ) -> None:
        self.creds, self.market = creds, market
        self.on_book, self.on_account_frame, self.on_state = on_book, on_account_frame, on_state
        self.clock, self.on_connect, self.on_degraded = clock, on_connect, on_degraded

    async def run(self, stop: asyncio.Event) -> None:
        try:
            from websockets.asyncio.client import connect  # type: ignore
        except ImportError:
            from websockets import connect  # type: ignore
        backoff = 1.0
        while not stop.is_set():
            self.on_state(self.clock())
            try:
                async with connect(self.creds.ws_url, max_size=256 * 1024) as ws:
                    if self.on_connect is not None:
                        self.on_connect()
                    await self._subscribe(ws)
                    self.on_state(None)
                    retries: set[asyncio.Task[Any]] = set()
                    hb = asyncio.create_task(self._heartbeat(ws, stop))
                    try:
                        async for raw in ws:
                            self._parse(raw, ws=ws, retries=retries, stop=stop)
                    finally:
                        hb.cancel()
                        for r in retries:
                            r.cancel()
                        await asyncio.gather(hb, *retries, return_exceptions=True)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("arcus ws: %r", exc)
            finally:
                self.on_state(self.clock())
            if stop.is_set():
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 30.0)

    def _subscription_messages(self) -> Tuple[Dict[str, Any], ...]:
        addr, idx = self.creds.address, self.creds.account_index
        return (
            {"type": "subscribe", "channel": "l2Orderbook", "id": self.market, "nLevels": 100},
            {"type": "subscribe", "channel": "orders", "id": addr, "accountIndex": idx, "market": self.market},
            {"type": "subscribe", "channel": "userFills", "id": addr, "accountIndex": idx, "market": self.market},
            {"type": "subscribe", "channel": "account", "id": addr, "accountIndex": idx},
        )

    async def _subscribe(self, ws: Any) -> None:
        for msg in self._subscription_messages():
            await ws.send(json.dumps(msg))

    async def _resubscribe_book(self, ws: Any, stop: asyncio.Event, delay_sec: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.0, delay_sec))
        except asyncio.TimeoutError:
            if not stop.is_set():
                await ws.send(json.dumps({"type": "subscribe", "channel": "l2Orderbook", "id": self.market, "nLevels": 100}))

    async def _heartbeat(self, ws: Any, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                if not stop.is_set():
                    try:
                        await ws.send(json.dumps({"type": "ping"}))
                    except Exception as exc:
                        log.warning("arcus ws ping failed: %r", exc)
                        return

    def _parse(
        self,
        raw: str | bytes,
        *,
        ws: Any = None,
        retries: Optional[set[asyncio.Task[Any]]] = None,
        stop: Optional[asyncio.Event] = None,
    ) -> None:
        msg = json.loads(raw)
        mtype = msg.get("type")
        ch = str(msg.get("channel") or "")
        if mtype == "degraded" and ch == "l2Orderbook":
            if self.on_degraded is not None:
                self.on_degraded()   # no snapshot behind the book until the resubscribe lands
            if ws is not None and retries is not None and stop is not None:
                delay = float(msg.get("retryAfterMs") or 5000) / 1000.0
                task = asyncio.create_task(self._resubscribe_book(ws, stop, delay))
                retries.add(task)
                task.add_done_callback(retries.discard)
            return
        if mtype not in ("subscribed", "channel_data"):
            return
        if ch == "l2Orderbook":
            self.on_book(msg)
        elif ch in ("orders", "userFills", "account"):
            self.on_account_frame(msg, ch)
