"""zkLighter venue adapter (Lighter mainnet / Lighter Robinhood chain).

Market data and account state come from Lighter's public REST + websocket
APIs via plain aiohttp/websockets, so --record-only data collection works
without the SDK. Trading lazily imports the official `lighter` SDK
(https://github.com/elliottech/lighter-python) for transaction signing only.

Market orders carry mandatory avg-execution-price protection and settle
asynchronously on the authenticated account_orders websocket; send_taker()
hides that behind the same result shape the HL venue returns:
{status, filled_base, avg_px, err, unresolved}.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import re
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

import aiohttp

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:
    from websockets import connect as ws_connect  # type: ignore

from .book import OrderBook
from .config import VenueConf
from .feeds import LighterBookFeed

log = logging.getLogger("lighter")

OPEN_STATUSES = {"in-progress", "pending", "open"}
AUTH_REFRESH_SEC = 8 * 60
TRADE_TAIL_SEC = 2.0  # an order's trade frame trails its status frame: no auth refresh in between
REST_TIMEOUT = 10.0


def is_rate_limited(*, exc: Optional[BaseException] = None,
                    code: Optional[int] = None, msg: str = "") -> bool:
    if getattr(exc, "status", None) == 429 or code in (429, 23000):
        return True
    text = f"{exc or ''} {msg}"
    lower = text.lower()
    return ("(429)" in text or "status=429" in lower or "code=429" in lower
            or "code=23000" in lower or "rate limit" in lower
            or "too many requests" in lower)


_DIAG_HEADERS = ("Server", "Via", "X-Cache", "X-Amz-Cf-Pop", "X-Amz-Cf-Id", "Retry-After",
                 "Content-Type")


async def _log_http_error(path: str, r: Any) -> None:
    """Log status, edge headers and a body prefix of a failed REST call (never raises)."""
    try:
        body = (await r.text())[:200]
    except Exception as e:  # diagnostics only
        body = f"<unreadable: {e}>"
    hdrs = {h: r.headers.get(h) for h in _DIAG_HEADERS if r.headers.get(h)}
    log.warning("REST %s -> %s %s headers=%s body=%r", path, r.status, r.reason, hdrs, body)


def _sec(ts: float) -> Optional[float]:
    return (ts / 1000.0 if ts > 1e12 else ts) if ts > 0 else None


def _parse_ts(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return _sec(float(val))
    text = str(val).strip()
    if text.isdigit():
        return _sec(float(text))
    try:
        clean = text.replace("Z", "+00:00")
        clean = re.sub(r"\.(\d{6})\d+", r".\1", clean)
        return dt.datetime.fromisoformat(clean).timestamp()
    except ValueError:
        return None


def _notif_ts(notif: dict) -> Optional[float]:
    content = notif.get("content")
    if isinstance(content, dict):
        ts = _parse_ts(content.get("timestamp"))
        if ts is not None:
            return ts
    for key in ("created_at", "updated_at"):
        ts = _parse_ts(notif.get(key))
        if ts is not None:
            return ts
    return None


class AccountOrdersFeed:
    """Authenticated stream of our own order updates and account notifications."""

    def __init__(self, name: str, ws_url: str, market_id: int,
                 account_index: int, signer: Any,
                 notify: Optional[Callable[[], None]] = None,
                 clock: Callable[[], float] = time.time,
                 proxy: Optional[str] = None) -> None:
        self.name = name
        self.ws_url = ws_url
        self.market_id = market_id
        self.account_index = account_index
        self.signer = signer
        self.notify = notify
        self.clock = clock
        self.proxy = proxy or None
        self._started_at = clock()
        self.ready = asyncio.Event()
        self.down_since: Optional[float] = None
        self.liquidating = False
        self._pending: dict[int, asyncio.Future] = {}
        self._terminal: OrderedDict[int, dict] = OrderedDict()
        self.on_trades: Optional[Callable[[list], None]] = None  # raw Trade dicts of this market
        self._resolved_at = float("-inf")

    def _mark_down(self) -> None:
        if self.down_since is None:
            self.down_since = self.clock()

    def _trip_liquidation(self) -> None:
        self.liquidating = True
        if self.notify is not None:
            self.notify()

    def watch(self, coi: int) -> asyncio.Future:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        if coi in self._terminal:
            fut.set_result(self._terminal[coi])
            return fut
        self._pending[coi] = fut
        return fut

    def unwatch(self, coi: int) -> None:
        fut = self._pending.pop(coi, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def _resolve(self, coi: int, info: dict) -> None:
        self._resolved_at = self.clock()
        self._terminal[coi] = info
        while len(self._terminal) > 512:
            self._terminal.popitem(last=False)
        fut = self._pending.pop(coi, None)
        if fut is not None and not fut.done():
            fut.set_result(info)

    def _handle_orders(self, msg: dict) -> None:
        for lst in (msg.get("orders") or {}).values():
            for o in lst or []:
                status = str(o.get("status", ""))
                if "liquidation" in status.lower():
                    self._trip_liquidation()
                if status in OPEN_STATUSES:
                    continue
                try:
                    coi = int(o.get("client_order_index"))
                except (TypeError, ValueError):
                    continue
                fb = float(o.get("filled_base_amount") or 0.0)
                fq = float(o.get("filled_quote_amount") or 0.0)
                self._resolve(coi, {"status": status, "filled_base": fb,
                                    "filled_quote": fq,
                                    "avg_px": (fq / fb) if fb > 0 else None})

    def _handle_trades(self, msg: dict) -> None:
        trades = msg.get("trades")
        mine = trades.get(str(self.market_id)) if isinstance(trades, dict) else None
        if mine and self.on_trades is not None:
            self.on_trades(list(mine))
            if self.notify is not None:
                self.notify()

    def _handle_notifications(self, msg: dict, *, snapshot: bool) -> None:
        for notif in msg.get("notifs") or []:
            if not isinstance(notif, dict):
                continue
            if str(notif.get("kind") or "").lower() != "liquidation":
                continue
            if snapshot:
                ts = _notif_ts(notif)
                if ts is None or ts < self._started_at:
                    continue
            log.warning("[%s] liquidation notification received: %s", self.name, notif.get("id"))
            self._trip_liquidation()

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            self._mark_down()  # preserve the earliest drop timestamp until resubscribed
            try:
                auth, err = self.signer.create_auth_token_with_expiry()
                if err is not None:
                    raise RuntimeError(f"auth token: {err}")
                connected_at = self.clock()
                ws_kwargs: dict[str, Any] = {
                    "max_size": 2**23,
                    "open_timeout": 10,
                    "ping_interval": 15,
                    "ping_timeout": 15,
                }
                if self.proxy is not None:
                    ws_kwargs["proxy"] = self.proxy
                async with ws_connect(self.ws_url, **ws_kwargs) as ws:
                    async for raw in ws:
                        backoff = 1.0
                        msg = json.loads(raw)
                        t = msg.get("type")
                        if t in ("subscribed/account_orders", "update/account_orders"):
                            if t.startswith("subscribed"):
                                log.info("[%s] account orders stream ready", self.name)
                                self.down_since = None
                            self.ready.set()
                            self._handle_orders(msg)
                        elif t == "update/account_all_trades":  # the snapshot is history: REST owns it
                            self._handle_trades(msg)
                        elif t in ("subscribed/notification", "update/notification"):
                            self._handle_notifications(
                                msg, snapshot=(t == "subscribed/notification"))
                        elif t == "connected":
                            for channel in (
                                f"account_orders/{self.market_id}/{self.account_index}",
                                f"notification/{self.account_index}",
                                f"account_all_trades/{self.account_index}",
                            ):
                                await ws.send(json.dumps({
                                    "type": "subscribe", "channel": channel, "auth": auth}))
                        elif t == "ping":
                            await ws.send(json.dumps({"type": "pong"}))
                        if stop.is_set():
                            break
                        if (self.clock() - connected_at > AUTH_REFRESH_SEC
                                and not self._pending
                                and self.clock() - self._resolved_at > TRADE_TAIL_SEC):
                            log.info("[%s] refreshing account ws auth", self.name)
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("[%s] account ws error: %s — retry in %.0fs",
                            self.name, e, backoff)
                self.ready.clear()
                self._mark_down()
                if stop.is_set():
                    break
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            self.ready.clear()
            self._mark_down()


class LighterVenue:
    kind = "lighter"

    def __init__(self, conf: VenueConf, session: aiohttp.ClientSession,
                 settle_timeout_sec: float, proxy: Optional[str] = None) -> None:
        assert conf.lighter_profile is not None
        self.conf = conf
        self.key = conf.key
        self.name = conf.label
        self.session = session
        self.settle_timeout = settle_timeout_sec
        self.proxy = proxy or None
        self.profile = conf.lighter_profile
        self.book = OrderBook()
        self.position = 0.0
        self.cash = 0.0
        self.volume_usd = 0.0     # cumulative filled notional this session
        self.equity = None
        self.free = None
        self.start_equity = None
        self.fee_bps = conf.fee_bps
        self.cap_usd = conf.cap_usd
        self.orders_per_min = conf.orders_per_min
        self.last_traded_ts = 0.0
        self.last_tx_ack: Optional[float] = None
        self.market_id = -1
        self.price_decimals = 2
        self.size_decimals = 4
        self.min_base = 0.0
        self.min_quote = 10.0
        self.signer: Any = None
        self.orders_feed: Optional[AccountOrdersFeed] = None
        self.book_feed: Optional[LighterBookFeed] = None
        self._coi = int(time.time() * 1000)

    # ------------------------------------------------------------------ REST

    async def _get(self, path: str, params: Optional[dict] = None,
                   headers: Optional[dict] = None):
        kwargs: dict[str, Any] = {
            "params": params,
            "headers": headers,
            "timeout": aiohttp.ClientTimeout(total=REST_TIMEOUT),
        }
        if self.proxy is not None:
            kwargs["proxy"] = self.proxy
        async with self.session.get(self.profile.api_url + path, **kwargs) as r:
            if r.status >= 400:  # live 2026-12-13: bare 405s; keep what tells edge from origin
                await _log_http_error(path, r)
            r.raise_for_status()
            return await r.json()

    # ------------------------------------------------------------- lifecycle

    async def load_market(self) -> None:
        data = await self._get("/api/v1/orderBooks")
        for ob in data.get("order_books") or []:
            if ob.get("symbol") != self.conf.symbol:
                continue
            if ob.get("status") != "active":
                raise RuntimeError(f"[{self.name}] market status={ob.get('status')}")
            self.market_id = int(ob["market_id"])
            self.price_decimals = int(ob["supported_price_decimals"])
            self.size_decimals = int(ob["supported_size_decimals"])
            self.min_base = float(ob["min_base_amount"])
            self.min_quote = float(ob["min_quote_amount"])
            log.info("[%s] %s market_id=%d px_dec=%d sz_dec=%d min_base=%s "
                     "min_quote=%s taker_fee=%s", self.name, ob["symbol"],
                     self.market_id, self.price_decimals, self.size_decimals,
                     ob["min_base_amount"], ob["min_quote_amount"],
                     ob.get("taker_fee"))
            return
        raise RuntimeError(f"[{self.name}] {self.conf.symbol} not found on "
                           f"{self.profile.name}")

    def init_signer(self) -> None:
        c = self.conf.lighter_creds
        assert (c is not None and c.account_index is not None and c.api_key_index is not None
                and c.api_private_key), f"[{self.name}] missing credentials"
        try:
            from lighter import SignerClient
        except ImportError as e:
            raise RuntimeError(
                "live trading on Lighter needs the official SDK — "
                "pip install -r requirements-live.txt "
                "(git+https://github.com/elliottech/lighter-python.git)") from e
        signer = SignerClient(
            url=self.profile.api_url,
            account_index=c.account_index,
            api_private_keys={c.api_key_index: c.api_private_key},
            chain_id=self.profile.chain_id,
        )
        if self.proxy is not None:
            signer.api_client.configuration.proxy = self.proxy
            signer.api_client.rest_client.proxy = self.proxy
        err = signer.check_client()
        if err is not None:
            raise RuntimeError(f"[{self.name}] API key check failed: {err}")
        self.signer = signer
        log.info("[%s] signer ready (account %d)", self.name, c.account_index)

    def start_tasks(self, stop: asyncio.Event, notify, live: bool) -> list:
        self.book_feed = LighterBookFeed(self.name, self.profile.ws_url, self.market_id,
                                         self.book, notify, proxy=self.proxy)
        tasks = [asyncio.create_task(self.book_feed.run(stop),
                                     name=f"book-{self.key}")]
        if live:
            c = self.conf.lighter_creds
            assert c is not None and c.account_index is not None, \
                f"[{self.name}] missing account_index"
            self.orders_feed = AccountOrdersFeed(
                self.name, self.profile.ws_url, self.market_id,
                c.account_index, self.signer, notify=notify, proxy=self.proxy)
            tasks.append(asyncio.create_task(self.orders_feed.run(stop),
                                             name=f"acct-{self.key}"))
        return tasks

    def ready_to_trade(self) -> bool:
        return self.orders_feed is not None and self.orders_feed.ready.is_set()

    async def warm_http(self) -> None:
        """Keep the order-path HTTPS connections warm (a cold TLS handshake
        adds 10-15ms to the first order after an idle spell)."""
        try:
            await self._get("/")  # 200; /api/v1/status answers 403
        except Exception as e:
            log.debug("[%s] keepalive ping failed: %r", self.name, e)
        await self.warm_signer()

    async def warm_signer(self) -> None:
        """Touch the SDK pool sendTx uses: aiohttp drops a connection idle for 15 s, and a
        cold TLS handshake put 0.8-1.3 s on each hedge after a quiet spell (live 2026-12-05)."""
        if self.signer is None:
            return
        try:
            sess = self.signer.api_client.rest_client.pool_manager
            kwargs: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=5)}
            if self.proxy is not None:
                kwargs["proxy"] = self.proxy
            async with sess.get(self.profile.api_url + "/", **kwargs) as r:  # 200; /api/v1/status answers 403
                await r.read()
        except Exception as e:
            log.debug("[%s] signer keepalive failed: %r", self.name, e)

    # ------------------------------------------------------------ price grid

    def px_round(self, px: float, round_up: bool) -> float:
        f = 10 ** self.price_decimals
        v = math.ceil(px * f - 1e-9) / f if round_up else math.floor(px * f + 1e-9) / f
        return round(v, 8)

    # ------------------------------------------------------------- execution

    def _next_coi(self) -> int:
        self._coi += 1
        return self._coi

    async def send_taker(self, *, is_buy: bool, qty: float, limit_px: float,
                         reduce_only: bool = False,
                         client_order_index: Optional[int] = None) -> dict:
        """Market order with avg-price protection; settle via account ws."""
        assert self.signer is not None
        from lighter import SignerClient
        coi = client_order_index if client_order_index is not None else self._next_coi()
        feed = self.orders_feed
        fut = feed.watch(coi) if feed is not None else None
        base_amount = int(round(qty * 10 ** self.size_decimals))
        price = int(round(limit_px * 10 ** self.price_decimals))
        try:
            _tx, resp, err = await self.signer.create_order(
                market_index=self.market_id,
                client_order_index=coi,
                base_amount=base_amount,
                price=price,
                is_ask=not is_buy,
                order_type=SignerClient.ORDER_TYPE_MARKET,
                time_in_force=SignerClient.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
                reduce_only=reduce_only,
                order_expiry=SignerClient.DEFAULT_IOC_EXPIRY,
            )
            self.last_tx_ack = time.time()  # signed and sendTx answered (latency chain)
        except Exception as e:
            if feed is not None:
                feed.unwatch(coi)
            msg = f"{type(e).__name__}: {e}"
            if is_rate_limited(exc=e, msg=msg):
                msg = "RATE_LIMITED: " + msg
            return {"status": "send-failed", "filled_base": 0.0, "avg_px": None,
                    "err": msg, "unresolved": False}
        code = getattr(resp, "code", 200) or 200
        if err is not None or code != 200:
            if feed is not None:
                feed.unwatch(coi)
            msg = str(err) if err is not None else \
                f"tx rejected code={resp.code} msg={getattr(resp, 'message', None)}"
            if is_rate_limited(code=code, msg=msg):
                msg = "RATE_LIMITED: " + msg
            # a returned err is a signing failure or HTTP 400 (the SDK swallows only
            # BadRequestException), a code != 200 a sequencer refusal: never executed either way;
            # transport errors raise and take the except branch above (may have gone out)
            return {"status": "send-failed", "filled_base": 0.0, "avg_px": None,
                    "err": msg, "unresolved": False, "rejected": True}
        if feed is None or fut is None:
            return {"status": "sent-unconfirmed", "filled_base": 0.0,
                    "avg_px": None, "err": None, "unresolved": True}
        try:
            info = await asyncio.wait_for(fut, timeout=self.settle_timeout)
            return {"status": info["status"], "filled_base": info["filled_base"],
                    "avg_px": info.get("avg_px"), "err": None, "unresolved": False}
        except asyncio.TimeoutError:
            feed.unwatch(coi)
            log.warning("[%s] no settle confirmation for coi %d in %.1fs",
                        self.name, coi, self.settle_timeout)
            return {"status": "timeout", "filled_base": 0.0, "avg_px": None,
                    "err": None, "unresolved": True}

    # -------------------------------------------------------------- accounts

    async def _account(self) -> Optional[dict]:
        c = self.conf.lighter_creds
        if c is None or c.account_index is None:
            return None
        data = await self._get("/api/v1/account",
                               params={"by": "index",
                                       "value": str(c.account_index)})
        code = int(data.get("code", 200) or 200)
        if code != 200:
            raise RuntimeError(f"[{self.name}] account REST code={code} msg={data.get('message')}")
        for acct in data.get("accounts") or []:
            return acct
        return None

    async def fetch_equity(self):
        acct = await self._account()
        if acct is None:
            return None
        return (float(acct.get("total_asset_value") or 0.0),
                float(acct.get("available_balance") or 0.0))

    async def fetch_position(self) -> float:
        acct = await self._account()
        if acct is None:
            raise RuntimeError(f"[{self.name}] account not found")
        for p in acct.get("positions") or []:
            if int(p.get("market_id", -1)) == self.market_id:
                return float(p.get("sign") or 1.0) * float(p.get("position") or 0.0)
        return 0.0

    async def close(self) -> None:
        if self.signer is not None:
            try:
                await self.signer.api_client.close()
            except Exception:
                pass
