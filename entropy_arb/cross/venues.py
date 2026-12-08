"""Public market data per venue: what is listed, and a live view of its books.
Read-only; no credentials.

Venue limits that shape this module (checked 2026-11-17):

  Hyperliquid  10 websocket connections and 1000 subscriptions per IP, so two
               sockets carry every coin of every dex. The `fast` l2Book stream
               is ~0.5s fresh but 5 levels deep; the default stream has 20
               levels but arrives only every ~10s. Top of book comes from the
               first, depth past level 5 from the second.
  Lighter      500 subscriptions per connection; snapshot + diffs, so books
               are kept in memory.
  Arcus        100 subscriptions per socket; every `l2Orderbook` frame is a
               full snapshot. (REST polling would drain its 1500/min weight.)

Snapshot streams push several frames a second per market while a tick needs
one every 10s, so their frames are kept as raw text and parsed only when
sampled.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import re
import time
from typing import Callable, Optional

import aiohttp
from websockets.asyncio.client import connect as ws_connect

from ..book import OrderBook
from ..config import LIGHTER_PROFILES
from . import cex
from .symbols import Market

log = logging.getLogger("venues")

HL_API = "https://api.hyperliquid.xyz/info"
HL_WS = "wss://api.hyperliquid.xyz/ws"
ARCUS_API = "https://api.arcus.xyz/v1"
ARCUS_WS = "wss://api.arcus.xyz/v1/ws"

HL_TAKER_BPS = 4.5      # base tier
HL_FAST_LEVELS = 5
LEVELS = 20             # deepest any venue is asked for
WS_ARGS = dict(max_size=2**24, open_timeout=10, ping_interval=15, ping_timeout=15)

Levels = list[tuple[str, str]]
Snapshot = Optional[tuple[int, Levels, Levels]]      # age_ms, bids, asks

_SAFE = re.compile(r"[A-Za-z0-9_.-]+")               # tickers become file names
_HL_COIN = re.compile(r'\{"channel":"l2Book","data":\{"coin":"([^"]+)"')
_ARCUS_BOOK = re.compile(r'\{"type":"(?:channel_data|subscribed)","channel":"l2Orderbook","id":"([^"]+)"')
_ARCUS_TIME = re.compile(r'"timestamp":(\d+)')     # us, inside contents
_HL_TIME = re.compile(r'"time":(\d+)')             # ms, inside data


class SocketClock:
    """Newest venue time seen on one socket. Frames on a socket arrive in order, so every
    book on it is confirmed up to this time: a quiet market stays fresh while the socket
    moves, and a backlog ages every book on it however promptly frames seem to arrive.
    Until the venue stamps a frame, the arrival time of the last frame stands in. Callers may
    also pass a local time (arcus pong: its ping's send time); local clock skew then biases age."""

    def __init__(self) -> None:
        self.venue = 0.0
        self.heard = 0.0

    def saw(self, arrived: float, venue_time: Optional[float]) -> None:
        self.heard = arrived
        if venue_time is not None and venue_time > self.venue:
            self.venue = venue_time

    def age_ms(self, now: float) -> int:
        return max(0, int((now - (self.venue or self.heard)) * 1000))


def _stamp(pattern: re.Pattern, raw: str, per_second: float) -> Optional[float]:
    hit = pattern.search(raw)
    return int(hit.group(1)) / per_second if hit else None


# ---------------------------------------------------------------- discovery

async def _json(request) -> dict:
    async with request as r:
        r.raise_for_status()
        return await r.json()


def _timeout() -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=20)


async def discover_hl(session: aiohttp.ClientSession) -> list[Market]:
    dexs = await _json(session.post(HL_API, json={"type": "perpDexs"}, timeout=_timeout()))
    out = []
    for dex in [""] + [d["name"] for d in dexs if d]:
        meta = await _json(session.post(HL_API, json={"type": "meta", "dex": dex}, timeout=_timeout()))
        for asset in meta["universe"]:
            if asset.get("isDelisted"):
                continue
            # Base tier: builder dexes add the deployer's share, growth mode
            # cuts 90% (gives io's verified 0.9 bps). Account discounts: record/fees.yaml.
            fee = HL_TAKER_BPS * (1 + float(asset.get("deployerFeeScale", 0)) if dex else 1)
            if asset.get("growthMode") == "enabled":
                fee *= 0.1
            out.append(Market(f"hl-{dex}" if dex else "hl", asset["name"].split(":")[-1],
                              asset["name"], round(fee, 4)))
    return out


async def discover_lighter(session: aiohttp.ClientSession, venue: str) -> list[Market]:
    raw = await _json(session.get(LIGHTER_PROFILES[venue].api_url + "/api/v1/orderBooks",
                                  timeout=_timeout()))
    return [Market(venue, b["symbol"], str(b["market_id"]), float(b["taker_fee"]) * 100)  # percent
            for b in raw["order_books"]
            if b.get("status") == "active" and b.get("market_type", "perp") == "perp"]


async def discover_arcus(session: aiohttp.ClientSession) -> list[Market]:
    raw = await _json(session.get(ARCUS_API + "/markets", timeout=_timeout()))
    return [Market("arcus", m["baseAsset"], m["marketDisplayName"], m["effectiveTakerFeePpm"] / 100)
            for m in raw["markets"] if m.get("status") == "ONLINE"]


async def discover(session: aiohttp.ClientSession, only: Optional[set[str]] = None) -> list[Market]:
    """Every live perp on every venue (or only on the `only` venues; "hl" covers the hl dexes).
    The centralised exchanges (cex.VENUES) are included only when `only` names them.
    Raises if any asked venue fails to answer: a partial universe would silently drop pairs."""
    asks = [discover_hl(session)] if only is None or "hl" in only else []
    asks += [discover_arcus(session)] if only is None or "arcus" in only else []
    asks += [discover_lighter(session, v) for v in LIGHTER_PROFILES if only is None or v in only]
    asks += [cex.DISCOVER[v](session) for v in cex.VENUES if only is not None and v in only]
    found = await asyncio.gather(*asks)
    return [m for part in found for m in part if _SAFE.fullmatch(m.base)]


# -------------------------------------------------------------------- feeds

async def _forever(name: str, stream: Callable) -> None:
    """Run one websocket session after another, backing off while it keeps failing."""
    backoff = 1.0
    while True:
        started = time.time()
        try:
            await stream()
            log.warning("[%s] closed — reconnecting", name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("[%s] %r — reconnect in %.0fs", name, e, backoff)
        backoff = 1.0 if time.time() - started > 60 else min(backoff * 2, 30.0)
        await asyncio.sleep(backoff)


def deeper(fast: Levels, deep: Levels, sign: int) -> Levels:
    """Fast levels, then the slower stream's levels strictly beyond them.
    sign: -1 for bids (deeper is lower), +1 for asks."""
    if len(fast) < HL_FAST_LEVELS:
        return fast                     # the fast stream already shows the whole side
    edge = float(fast[-1][0])
    return fast + [lv for lv in deep if (float(lv[0]) - edge) * sign > 0]


def _hl_levels(raw: str) -> tuple[Levels, Levels]:
    bids, asks = json.loads(raw)["data"]["levels"]
    return [(lv["px"], lv["sz"]) for lv in bids], [(lv["px"], lv["sz"]) for lv in asks]


class HLFeed:
    """Every Hyperliquid coin (all dexes) over one fast and one deep socket."""

    def __init__(self, markets: list[Market], deep: bool = True) -> None:
        self.coins = [m.native for m in markets]
        self.with_deep = deep            # the deep socket only adds levels past HL_FAST_LEVELS
        self.fast: dict[str, tuple[float, str]] = {}    # coin -> (received, raw frame)
        self.deep: dict[str, tuple[float, str]] = {}
        self.clock = SocketClock()                       # the fast socket

    async def run(self) -> None:
        await asyncio.gather(_forever("hl-fast", lambda: self._stream(True, self.fast)),
                             *([_forever("hl-deep", lambda: self._stream(False, self.deep))]
                               if self.with_deep else []))

    async def _stream(self, fast: bool, sink: dict) -> None:
        async with ws_connect(HL_WS, **WS_ARGS) as ws:
            subscribing = asyncio.create_task(self._subscribe(ws, fast))
            try:
                async for raw in ws:
                    hit = _HL_COIN.match(raw)
                    if hit:
                        now = time.time()
                        sink[hit.group(1)] = (now, raw)
                        if fast:
                            self.clock.saw(now, _stamp(_HL_TIME, raw, 1e3))
            finally:
                subscribing.cancel()

    async def _subscribe(self, ws, fast: bool) -> None:
        for coin in self.coins:
            sub = {"type": "l2Book", "coin": coin, **({"fast": True} if fast else {})}
            await ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
            await asyncio.sleep(0.1)    # two sockets = 1200 messages/min; the IP limit is 2000
        while True:                     # the server drops sockets that never speak
            await asyncio.sleep(30)
            await ws.send('{"method":"ping"}')

    def snapshot(self, m: Market, now: float) -> Snapshot:
        fast = self.fast.get(m.native)
        if not fast:
            return None
        bids, asks = _hl_levels(fast[1])
        deep = self.deep.get(m.native)
        if deep:
            deep_bids, deep_asks = _hl_levels(deep[1])
            bids, asks = deeper(bids, deep_bids, -1), deeper(asks, deep_asks, +1)
        return self.clock.age_ms(now), bids, asks


class LighterFeed:
    """One zkLighter deployment: books rebuilt from snapshot + diffs."""
    PER_SOCKET = 100

    def __init__(self, venue: str, markets: list[Market]) -> None:
        self.venue = venue
        self.ws_url = LIGHTER_PROFILES[venue].ws_url
        ids = [int(m.native) for m in markets]
        self.chunks = [ids[i:i + self.PER_SOCKET] for i in range(0, len(ids), self.PER_SOCKET)]
        self.socket_of = {i: n for n, chunk in enumerate(self.chunks) for i in chunk}
        self.clocks = [SocketClock() for _ in self.chunks]   # diffs only come on change
        self.books = {i: OrderBook() for i in ids}
        self.nonce: dict[int, int] = {}

    async def run(self) -> None:
        await asyncio.gather(*(_forever(f"{self.venue}#{n}", lambda n=n: self._stream(n))
                               for n in range(len(self.chunks))))

    async def _stream(self, n: int) -> None:
        ids = self.chunks[n]
        async with ws_connect(self.ws_url, **WS_ARGS) as ws:
            for i in ids:
                self.books[i].clear()
                self.nonce.pop(i, None)
            subscribing = asyncio.create_task(self._subscribe(ws, ids))
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    stamp = msg.get("timestamp")
                    self.clocks[n].saw(time.time(), stamp / 1e3 if isinstance(stamp, (int, float)) else None)
                    kind = msg.get("type")
                    if kind == "ping":
                        await ws.send('{"type":"pong"}')
                    elif kind in ("subscribed/order_book", "update/order_book"):
                        lost = self.on_book(msg, snapshot=kind.startswith("subscribed"))
                        if lost is not None:
                            log.warning("[%s] market %d missed a diff — resubscribing", self.venue, lost)
                            for verb in ("unsubscribe", "subscribe"):
                                await ws.send(json.dumps({"type": verb, "channel": f"order_book/{lost}"}))
            finally:
                subscribing.cancel()

    async def _subscribe(self, ws, ids: list[int]) -> None:
        for i in ids:
            await ws.send(json.dumps({"type": "subscribe", "channel": f"order_book/{i}"}))
            await asyncio.sleep(0.02)

    def on_book(self, msg: dict, snapshot: bool) -> Optional[int]:
        """Apply one order-book frame. Returns the market id to resubscribe when
        a diff was skipped — a book missing an update is fiction."""
        market_id = int(msg["channel"].replace("/", ":").rpartition(":")[2])
        book = self.books.get(market_id)
        if book is None:
            return None
        ob = msg["order_book"]
        if snapshot:
            book.apply_lighter(ob, snapshot=True)
            self.nonce[market_id] = ob.get("nonce")
            return None
        if not book.ready:
            return None                 # diffs before the snapshot
        prev, begin = self.nonce.get(market_id), ob.get("begin_nonce")
        if prev is not None and begin is not None and begin > prev + 1:
            book.clear()
            self.nonce.pop(market_id, None)
            return market_id
        if ob.get("nonce") is not None:
            self.nonce[market_id] = ob["nonce"]
        book.apply_lighter(ob, snapshot=False)
        return None

    def snapshot(self, m: Market, now: float) -> Snapshot:
        market_id = int(m.native)
        book = self.books[market_id]
        if not book.ready:
            return None
        text = lambda levels: [(repr(px), repr(sz)) for px, sz in levels]  # noqa: E731
        return (self.clocks[self.socket_of[market_id]].age_ms(now),
                text(heapq.nlargest(LEVELS, book.bids.items())),
                text(heapq.nsmallest(LEVELS, book.asks.items())))


class ArcusFeed:
    # One market per socket: in the evening shared arcus sockets back up for seconds and drop on
    # keepalive; only one market per socket kept pace with a lone control socket (ticket 08).
    PER_SOCKET = 1
    # A quiet market sends nothing, so its socket clock would stall. An app-level pong queues
    # behind book frames (backlogged socket: pong and frame lag moved together, ticket 11), so it
    # confirms the socket up to its ping's send time. Pings share a per-IP message limit with
    # subscribes (68/s drew "Message rate limit exceeded"; two processes at 2/s plus a 2/s probe
    # did not), so each process pings at most PINGS_PER_SEC, only sockets PING_AFTER_MS behind,
    # one ping in flight per socket.
    PINGS_PER_SEC = 2
    PING_AFTER_MS = 500

    def __init__(self, markets: list[Market]) -> None:
        tickers = [m.native for m in markets]
        self.chunks = [tickers[i:i + self.PER_SOCKET] for i in range(0, len(tickers), self.PER_SOCKET)]
        self.latest: dict[str, tuple[float, str]] = {}   # ticker -> (received, raw frame)
        self.socket_of = {t: n for n, chunk in enumerate(self.chunks) for t in chunk}
        self.clocks = [SocketClock() for _ in self.chunks]
        self.sockets: list = [None] * len(self.chunks)           # open websocket per chunk
        self.pinged: list[Optional[float]] = [None] * len(self.chunks)  # send time of the ping in flight

    async def run(self) -> None:
        await asyncio.gather(_forever("arcus-ping", self._ping_loop),
                             *(_forever(f"arcus#{n}", lambda n=n: self._stream(n))
                               for n in range(len(self.chunks))))

    async def _stream(self, n: int) -> None:
        tickers = self.chunks[n]
        async with ws_connect(ARCUS_WS, **WS_ARGS) as ws:
            retries: set[asyncio.Task] = set()
            self.pinged[n] = None                 # a pong owed by the old socket never comes
            for ticker in tickers:                # the gap's updates are lost: no book until a snapshot
                self.latest.pop(ticker, None)
            self.sockets[n] = ws
            subscribing = asyncio.create_task(self._subscribe(ws, tickers))
            try:
                async for raw in ws:
                    if self.on_raw(n, raw, time.time()):
                        continue
                    if raw.startswith('{"type":"degraded"'):   # no snapshot yet: ask again later
                        msg = json.loads(raw)
                        log.warning("[arcus] %s degraded: %s", msg.get("id"), msg.get("reason"))
                        retry = asyncio.create_task(self._subscribe(
                            ws, [msg["id"]], msg.get("retryAfterMs", 5000) / 1000))
                        retries.add(retry)
                        retry.add_done_callback(retries.discard)
            finally:
                self.sockets[n] = None
                for task in (subscribing, *retries):
                    task.cancel()

    def on_raw(self, n: int, raw: str, now: float) -> bool:
        """Apply a book frame, pong or rate-limit refusal from socket n; False for anything else.
        Each ping gets exactly one of pong / refusal back."""
        hit = _ARCUS_BOOK.match(raw)
        if hit:
            self.latest[hit.group(1)] = (now, raw)
            self.clocks[n].saw(now, _stamp(_ARCUS_TIME, raw, 1e6))
        elif raw.startswith('{"type":"pong"'):
            self.clocks[n].saw(now, self.pinged[n])
            self.pinged[n] = None
        elif raw.startswith('{"type":"error","message":"Message rate limit'):
            log.warning("[arcus#%d] message rate limit exceeded", n)
            # shortcut: a refused subscribe also clears the ping, whose late pong then confirms a newer
            # ping's send time (overstates by one ping gap); add ping ids if refusals become routine
            self.pinged[n] = None
        else:
            return False
        return True

    def ping_target(self, now: float) -> Optional[int]:
        """The open socket furthest behind past PING_AFTER_MS with no ping in flight."""
        due = [(self.clocks[n].age_ms(now), n) for n, ws in enumerate(self.sockets)
               if ws is not None and self.pinged[n] is None]
        age, n = max(due, default=(0, None))
        return n if age > self.PING_AFTER_MS else None

    async def _ping_loop(self) -> None:
        while True:
            await asyncio.sleep(1 / self.PINGS_PER_SEC)
            n = self.ping_target(time.time())
            if n is None:
                continue
            self.pinged[n] = time.time()
            try:
                await self.sockets[n].send('{"type":"ping"}')
            except Exception:                 # closing socket: its stream reconnects
                self.pinged[n] = None

    async def _subscribe(self, ws, tickers: list[str], delay: float = 0.0) -> None:
        await asyncio.sleep(delay)
        for ticker in tickers:
            await ws.send(json.dumps({"type": "subscribe", "channel": "l2Orderbook",
                                      "id": ticker, "nLevels": LEVELS}))
            await asyncio.sleep(0.02)

    def snapshot(self, m: Market, now: float) -> Snapshot:
        got = self.latest.get(m.native)
        if not got:
            return None
        book = json.loads(got[1])["contents"]
        return (self.clocks[self.socket_of[m.native]].age_ms(now),
                [(px, sz) for px, sz in book["bids"]], [(px, sz) for px, sz in book["asks"]])


def feeds_for(markets: list[Market], hl_deep: bool = True) -> dict[str, object]:
    """market id -> the feed that serves it. hl_deep=False skips HL's 20-level socket,
    halving its share of the per-IP subscription limit when 5 levels are enough."""
    by_venue: dict[str, list[Market]] = {}
    for m in markets:
        by_venue.setdefault("hl" if m.venue.startswith("hl") else m.venue, []).append(m)
    out: dict[str, object] = {}
    for venue, ms in by_venue.items():
        feed = (HLFeed(ms, hl_deep) if venue == "hl" else ArcusFeed(ms) if venue == "arcus"
                else cex.FEEDS[venue](ms) if venue in cex.FEEDS else LighterFeed(venue, ms))
        out.update({m.id: feed for m in ms})
    return out
