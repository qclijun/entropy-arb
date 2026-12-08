"""Centralised-exchange USDT perps: what is listed, and a live top-5 view of each book.
Public data only; no credentials. Facts behind every choice here (endpoints, limits,
fees, reachability; checked 2026-12-08): .scratch/anomaly-spread-capture/assets/
01-venue-public-api-facts.md.

Sizes are in each venue's own unit. `Market.ct` converts them to the unit its price
is quoted in: OKX / Gate / MEXC count contracts, Binance / Bybit count the base.

Only asked for explicitly (`discover(only=...)` naming these venues), so collectors
that predate them keep their universe.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Optional

import aiohttp
from websockets.asyncio.client import connect as ws_connect

from .symbols import Market

log = logging.getLogger("cex")

VENUES = ("binance", "bybit", "okx", "gate", "mexc")
TOP = 5
WS_ARGS: dict[str, Any] = dict(max_size=2**24, open_timeout=10, ping_interval=15, ping_timeout=15)
# Bybit REST answers 403 from this machine's region; the Clash "JA" group listener gets through.
BYBIT_PROXY = os.environ.get("BYBIT_PROXY", "http://127.0.0.1:7899")

Levels = list[tuple[str, str]]


# ---------------------------------------------------------------- discovery

async def _get(session: aiohttp.ClientSession, url: str, **kw) -> dict:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=30), **kw) as r:
        r.raise_for_status()
        return await r.json(content_type=None)


async def discover_binance(session) -> list[Market]:
    raw = await _get(session, "https://fapi.binance.com/fapi/v1/exchangeInfo")
    # TRADIFI_PERPETUAL is kept: equity / metal perps are a separate category in the analysis.
    return [Market("binance", s["baseAsset"], s["symbol"], 5.0) for s in raw["symbols"]
            if s["contractType"] in ("PERPETUAL", "TRADIFI_PERPETUAL")
            and s["status"] == "TRADING" and s["marginAsset"] == "USDT" and s["quoteAsset"] == "USDT"]


async def discover_bybit(session) -> list[Market]:
    out, cursor = [], ""
    while True:
        raw = await _get(session, "https://api.bybit.com/v5/market/instruments-info",
                         params={"category": "linear", "limit": "1000", "cursor": cursor},
                         proxy=BYBIT_PROXY)
        out += [Market("bybit", s["baseCoin"], s["symbol"], 5.5) for s in raw["result"]["list"]
                if s["contractType"] == "LinearPerpetual" and s["status"] == "Trading"
                and s["settleCoin"] == "USDT" and s["quoteCoin"] == "USDT"]
        cursor = raw["result"].get("nextPageCursor") or ""
        if not cursor:
            return out


async def discover_okx(session) -> list[Market]:
    raw = await _get(session, "https://www.okx.com/api/v5/public/instruments", params={"instType": "SWAP"})
    return [Market("okx", s["ctValCcy"], s["instId"], 5.0, float(s["ctVal"]) * float(s["ctMult"]))
            for s in raw["data"]
            if s["settleCcy"] == "USDT" and s["ctType"] == "linear" and s["state"] == "live"]


async def discover_gate(session) -> list[Market]:
    raw = await _get(session, "https://api.gateio.ws/api/v4/futures/usdt/contracts")
    # Fee from the endpoint (7.5 bp), not the 5 bp announcement: ticket 01 picked the endpoint.
    return [Market("gate", s["name"].rsplit("_", 1)[0], s["name"], float(s["taker_fee_rate"]) * 1e4,
                   float(s["quanto_multiplier"]))
            for s in raw if s.get("status") == "trading" and not s.get("in_delisting")
            and not s.get("is_pre_market")]


async def discover_mexc(session) -> list[Market]:
    raw = await _get(session, "https://contract.mexc.com/api/v1/contract/detail")
    # 8 bp: MEXC's API-order taker rate since 2026-06-01, above the 4 bp web rate (ticket 01).
    return [Market("mexc", s["baseCoin"], s["symbol"], 8.0, float(s["contractSize"]))
            for s in raw["data"]
            if s.get("state") == 0 and s.get("settleCoin") == "USDT" and s.get("quoteCoin") == "USDT"
            and s.get("apiAllowed", True) and not s.get("isHidden")]


DISCOVER = {"binance": discover_binance, "bybit": discover_bybit, "okx": discover_okx,
            "gate": discover_gate, "mexc": discover_mexc}


# -------------------------------------------------------------------- feeds

class TopFeed:
    """Top-of-book snapshots for one venue, `PER_SOCKET` markets per websocket.

    Frames come far faster than the 1 s sampling, so each is filed by market as raw text
    (a substring check and two regexes) and parsed only when sampled: parsing every frame
    pinned a core with ~4000 markets. Subclasses give the frame marker, the market and
    venue-time patterns, how to read levels, and how to subscribe and keep alive."""
    URL = ""
    PER_SOCKET = 100
    PING: Optional[str] = None          # app-level keepalive text, if the venue wants one
    PING_EVERY = 15.0
    MARK = ""                           # substring only book frames carry
    KEY = re.compile("")                # group 1: the market, as subscribed
    TS = re.compile("")                 # group 1: venue time in ms

    def __init__(self, markets: list[Market]) -> None:
        natives = [m.native for m in markets]
        self.chunks = [natives[i:i + self.PER_SOCKET] for i in range(0, len(natives), self.PER_SOCKET)]
        self.socket_of = {s: n for n, chunk in enumerate(self.chunks) for s in chunk}
        from .venues import SocketClock     # venues imports this module
        self.clocks = [SocketClock() for _ in self.chunks]
        self.latest: dict[str, str] = {}    # market -> its newest raw book frame

    @property
    def name(self) -> str:
        return type(self).__name__.removesuffix("Feed").lower()

    async def run(self) -> None:
        from .venues import _forever
        await asyncio.gather(*(_forever(f"{self.name}#{n}", lambda n=n: self._stream(n))
                               for n in range(len(self.chunks))))

    async def _stream(self, n: int) -> None:
        natives = self.chunks[n]
        async with ws_connect(self.URL, **WS_ARGS) as ws:
            self.reset(natives)               # whatever the old socket left is stale
            chores = [asyncio.create_task(self.subscribe(ws, natives)),
                      asyncio.create_task(self._keepalive(ws))]
            try:
                async for raw in ws:
                    now = time.time()
                    venue_ts = self.on_raw(raw if isinstance(raw, str) else raw.decode())
                    self.clocks[n].saw(now, venue_ts)
            finally:
                for c in chores:
                    c.cancel()

    async def _keepalive(self, ws) -> None:
        while self.PING:
            await asyncio.sleep(self.PING_EVERY)
            await ws.send(self.PING)

    def reset(self, natives: list[str]) -> None:
        for s in natives:
            self.latest.pop(s, None)

    async def subscribe(self, ws, natives: list[str]) -> None:
        raise NotImplementedError

    def on_raw(self, raw: str) -> Optional[float]:
        """File one frame; return the venue's time in seconds when it is a book frame."""
        if self.MARK not in raw:
            return None
        key = self.KEY.search(raw)
        if not key:
            return None
        self.latest[key.group(1)] = raw
        ts = self.TS.search(raw)
        return int(ts.group(1)) / 1e3 if ts else None

    def levels(self, raw: str) -> tuple[Levels, Levels]:
        raise NotImplementedError

    def snapshot(self, m: Market, now: float):
        raw = self.latest.get(m.native)
        if raw is None:
            return None
        bids, asks = self.levels(raw)
        return self.clocks[self.socket_of[m.native]].age_ms(now), bids, asks


def _pairs(levels) -> Levels:
    return [(str(lv[0]), str(lv[1])) for lv in levels[:TOP]]


class BinanceFeed(TopFeed):
    URL = "wss://fstream.binance.com/public/ws"
    PER_SOCKET = 200                     # 1024 streams per connection allowed
    MARK = '"e":"depthUpdate"'
    KEY = re.compile(r'"s":"([^"]+)"')
    TS = re.compile(r'"T":(\d+)')

    async def subscribe(self, ws, natives):
        for i in range(0, len(natives), 100):     # 10 inbound messages/s per connection
            params = [f"{s.lower()}@depth5@500ms" for s in natives[i:i + 100]]
            await ws.send(json.dumps({"method": "SUBSCRIBE", "params": params, "id": i + 1}))
            await asyncio.sleep(0.5)

    def levels(self, raw):
        msg = json.loads(raw)
        return _pairs(msg["b"]), _pairs(msg["a"])


class BybitFeed(TopFeed):
    """orderbook.200 is snapshot + delta (no 5-level channel on linear), so books are kept
    here; sorting waits for the sample. 200 levels push every 100 ms; the 50-level channel's
    20 ms deltas were ~4000 frames/s across Bybit and the collector's busiest load."""
    URL = "wss://stream.bybit.com/v5/public/linear"
    PER_SOCKET = 100
    PING = '{"op":"ping"}'
    PING_EVERY = 20.0

    def __init__(self, markets):
        super().__init__(markets)
        self.books: dict[str, tuple[dict, dict]] = {}

    def reset(self, natives):
        for s in natives:
            self.books.pop(s, None)

    async def subscribe(self, ws, natives):
        for i in range(0, len(natives), 50):      # args total under 21000 chars
            await ws.send(json.dumps({"op": "subscribe",
                                      "args": [f"orderbook.200.{s}" for s in natives[i:i + 50]]}))
            await asyncio.sleep(0.2)

    def on_raw(self, raw):
        if '"topic":"orderbook.' not in raw:
            return None
        msg = json.loads(raw)
        d = msg["data"]
        s = d["s"]
        if msg["type"] == "snapshot" or d.get("u") == 1:     # u == 1: service restart, treat as snapshot
            self.books[s] = ({}, {})
        book = self.books.get(s)
        if book is not None:                  # deltas before the snapshot are dropped
            for side, levels in zip(book, (d["b"], d["a"])):
                for px, sz in levels:
                    if float(sz) == 0:
                        side.pop(px, None)
                    else:
                        side[px] = sz
        return msg["ts"] / 1e3

    def snapshot(self, m, now):
        book = self.books.get(m.native)
        if book is None:
            return None
        bids = sorted(book[0].items(), key=lambda lv: -float(lv[0]))[:TOP]
        asks = sorted(book[1].items(), key=lambda lv: float(lv[0]))[:TOP]
        return self.clocks[self.socket_of[m.native]].age_ms(now), bids, asks


class OkxFeed(TopFeed):
    URL = "wss://ws.okx.com/ws/v5/public"
    PER_SOCKET = 200                     # one subscribe message: 480 subscribes/hour per connection
    PING = "ping"
    PING_EVERY = 20.0                    # dropped after 30 s without traffic
    MARK = '"data":[{"asks"'              # the subscribe ack has no data
    KEY = re.compile(r'"instId":"([^"]+)"')
    TS = re.compile(r'"ts":"(\d+)"')

    async def subscribe(self, ws, natives):
        await ws.send(json.dumps({"op": "subscribe",
                                  "args": [{"channel": "books5", "instId": s} for s in natives]}))

    def levels(self, raw):
        d = json.loads(raw)["data"][0]
        return _pairs(d["bids"]), _pairs(d["asks"])


class GateFeed(TopFeed):
    URL = "wss://fx-ws.gateio.ws/v4/ws/usdt"
    PER_SOCKET = 100                     # per-connection cap undocumented
    PING_EVERY = 15.0
    MARK = '"channel":"futures.order_book","event":"all"'
    KEY = re.compile(r'"contract":"([^"]+)"')
    TS = re.compile(r'"result":\{"t":(\d+)')

    @property
    def PING(self):                      # type: ignore[override]
        return json.dumps({"time": int(time.time()), "channel": "futures.ping"})

    async def subscribe(self, ws, natives):
        for s in natives:
            await ws.send(json.dumps({"time": int(time.time()), "channel": "futures.order_book",
                                      "event": "subscribe", "payload": [s, str(TOP), "0"]}))
            await asyncio.sleep(0.01)

    def levels(self, raw):
        r = json.loads(raw)["result"]
        side = lambda levels: [(str(lv["p"]), str(lv["s"])) for lv in levels[:TOP]]  # noqa: E731
        return side(r["bids"]), side(r["asks"])


class MexcFeed(TopFeed):
    URL = "wss://contract.mexc.com/edge"
    PER_SOCKET = 100                     # per-connection cap undocumented
    PING = '{"method":"ping"}'
    PING_EVERY = 15.0                    # dropped after 60 s without a ping
    MARK = '"channel":"push.depth.full"'
    KEY = re.compile(r'"symbol":"([^"]+)"')
    TS = re.compile(r'"cts":(\d+)')

    async def subscribe(self, ws, natives):
        for s in natives:
            await ws.send(json.dumps({"method": "sub.depth.full", "param": {"symbol": s, "limit": TOP}}))
            await asyncio.sleep(0.02)

    def levels(self, raw):
        d = json.loads(raw)["data"]
        return _pairs(d["bids"]), _pairs(d["asks"])


FEEDS = {"binance": BinanceFeed, "bybit": BybitFeed, "okx": OkxFeed, "gate": GateFeed, "mexc": MexcFeed}
