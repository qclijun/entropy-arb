"""Raw market-data recorder for the hedge-cost study (phase 0), public data only.

Per UTC day under `<out>/<YYYY-MM-DD>/`:
- `<venue>.raw.tsv.gz`: every websocket frame, `wall_ms<TAB>mono_ns<TAB>frame` (Lighter
  order_book + trade channels, Ondo depthBooksPerps + tradesPerps, Arcus bbo + trades +
  oraclePrices); `hl-fast.raw.tsv.gz` / `hl-deep.raw.tsv.gz` for Hyperliquid (fast l2Book +
  trades / default l2Book); exchange stamps stay inside the frame.
- `<venue>.<SYMBOL>.csv`: one row per top-of-book change, `recv_ms,srv_ms,bid,bid_sz,ask,ask_sz`
  (srv_ms = Lighter frame timestamp / Ondo book time / Arcus bbo engine time).
- `clock.csv`: chrony tracking once a minute (offset of this clock against NTP).
- `rtt.csv`: once a minute, HTTPS round trip to each venue through the default route
  (Mihomo TUN, what the live runner uses) and through the DIRECT port 7898, on a fresh
  connection (TCP+TLS) and then reused.

    .venv/bin/python tools/tickrec.py --symbols SNDK --ondo-market SNDK-USD.P
    .venv/bin/python tools/tickrec.py --symbols ANT --ondo-market '' --arcus-market ANT-USD --out logs/ticks-ant
    .venv/bin/python tools/tickrec.py --symbols DRAM,EWY,NBIS,PRL,SNDK,XIAOMI --ondo-market '' \
        --hl-coins io:DRAM,io:EWY,io:NBIS,io:PRL,io:SNDK,io:XIAOMI,xyz:DRAM,xyz:EWY,xyz:NBIS,xyz:SNDK --out logs/ticks-f1
"""
from __future__ import annotations

import argparse
import asyncio
import calendar
import gzip
import json
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, TextIO

import aiohttp
from websockets.asyncio.client import connect as ws_connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.venues import ARCUS_API, ARCUS_WS, HL_WS, WS_ARGS, LighterFeed, _forever, discover_hl, discover_lighter  # noqa: E402

log = logging.getLogger("tickrec")
ONDO_WS = "wss://api.ondoperps.xyz/ws"
PROBES = (("lighter", "https://mainnet.zklighter.elliot.ai/"), ("ondo", "https://api.ondoperps.xyz/status"),
          ("arcus", "https://api.arcus.xyz/"))
PATHS = (("tun", None), ("direct7898", "http://127.0.0.1:7898"))
TOP_HEADER = "recv_ms,srv_ms,bid,bid_sz,ask,ask_sz"


class DayFile:
    """Append-only file that rolls over at UTC midnight; `.gz` names are gzip members."""

    def __init__(self, out: Path, name: str, header: Optional[str] = None) -> None:
        self.out, self.name, self.header = out, name, header
        self.day: Optional[str] = None
        self.f: Optional[TextIO] = None

    def write(self, line: str, wall_ms: int) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(wall_ms / 1000))
        if day != self.day or self.f is None:
            self.close()
            path = self.out / day / self.name
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            self.f = gzip.open(path, "at") if self.name.endswith(".gz") \
                else path.open("a", buffering=1)  # type: ignore[assignment]
            if new and self.header:
                self.f.write(self.header + "\n")
            self.day = day
        self.f.write(line)

    def flush(self) -> None:
        if self.f is not None:
            self.f.flush()

    def close(self) -> None:
        if self.f is not None:
            self.f.close()
            self.f = None


def raw_line(raw: str | bytes) -> tuple[str, int]:
    wall_ms = int(time.time() * 1000)
    text = raw.decode() if isinstance(raw, bytes) else raw
    return f"{wall_ms}\t{time.monotonic_ns()}\t{text.strip()}\n", wall_ms


def top_line(recv_ms: int, srv_ms: Optional[int], top: tuple) -> str:
    cells = ["" if v is None else repr(v) for v in top]
    return f"{recv_ms},{'' if srv_ms is None else srv_ms},{','.join(cells)}\n"


def iso_ms(s: Any) -> Optional[int]:
    """RFC 3339 with nanoseconds ('...T06:23:54.525148193Z') -> unix ms."""
    if not isinstance(s, str) or not s.endswith("Z"):
        return None
    head, _, frac = s[:-1].partition(".")
    t = time.strptime(head, "%Y-%m-%dT%H:%M:%S")
    return calendar.timegm(t) * 1000 + int((frac + "000")[:3])


def ondo_tops(msg: dict, default_market: str = "") -> list[tuple[str, Optional[int], tuple]]:
    """Per-book `(market, time_ms, (bid, bid_sz, ask, ask_sz))` from a depthBooksPerps update."""
    if msg.get("type") != "update" or msg.get("channel") != "depthBooksPerps":
        return []
    out: list[tuple[str, Optional[int], tuple]] = []
    for book in msg.get("data") or []:
        bids = [(float(p), float(q)) for p, q in book.get("bids") or []]
        asks = [(float(p), float(q)) for p, q in book.get("asks") or []]
        bid = max(bids) if bids else (None, None)
        ask = min(asks) if asks else (None, None)
        out.append((str(book.get("market") or default_market),
                    iso_ms(book.get("time")),
                    (bid[0], bid[1], ask[0], ask[1])))
    return out


def ondo_top(msg: dict) -> Optional[tuple[Optional[int], tuple]]:
    """(book time ms, (bid, bid_sz, ask, ask_sz)) of a depthBooksPerps update."""
    got = ondo_tops(msg)
    return (got[0][1], got[0][2]) if got else None


class TickFeed(LighterFeed):
    def __init__(self, venue: str, markets: list, out: Path) -> None:
        super().__init__(venue, markets)
        self.names = {int(m.native): m.base for m in markets}
        self.last: dict[int, tuple] = {}
        self.tops = {i: DayFile(out, f"{venue}.{n}.csv", TOP_HEADER) for i, n in self.names.items()}
        self.raw = DayFile(out, f"{venue}.raw.tsv.gz")
        self.gaps = DayFile(out, f"{venue}.l2gaps.csv", "wall_ms,market,expected,got")

    async def _stream(self, n: int) -> None:  # LighterFeed._stream plus the raw tap and trades
        ids = self.chunks[n]
        async with ws_connect(self.ws_url, **WS_ARGS) as ws:
            for i in ids:
                self.books[i].clear()
                self.nonce.pop(i, None)
            for i in ids:
                for ch in (f"order_book/{i}", f"trade/{i}"):
                    await ws.send(json.dumps({"type": "subscribe", "channel": ch}))
            async for raw in ws:
                self.raw.write(*raw_line(raw))
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "ping":
                    await ws.send('{"type":"pong"}')
                elif kind in ("subscribed/order_book", "update/order_book"):
                    lost = self.on_book(msg, snapshot=kind.startswith("subscribed"))
                    if lost is not None:
                        log.warning("[%s] market %d missed a diff — resubscribing", self.venue, lost)
                        for verb in ("unsubscribe", "subscribe"):
                            await ws.send(json.dumps({"type": verb, "channel": f"order_book/{lost}"}))

    def on_book(self, msg: dict, snapshot: bool) -> Optional[int]:
        market_id = int(msg["channel"].replace("/", ":").rpartition(":")[2])
        if not snapshot:
            prev, begin = self.nonce.get(market_id), (msg.get("order_book") or {}).get("begin_nonce")
            if prev is not None and begin is not None and int(begin) > prev + 1:
                now = int(time.time() * 1000)
                self.gaps.write(f"{now},{market_id},{prev + 1},{begin}\n", now)
        lost = super().on_book(msg, snapshot)
        book = self.books.get(market_id)
        if lost is None and book is not None and book.ready:
            bid, ask = book.best_bid(), book.best_ask()
            top = (bid, book.bids.get(bid) if bid else None, ask, book.asks.get(ask) if ask else None)
            if top != self.last.get(market_id):
                self.last[market_id] = top
                stamp = msg.get("timestamp")
                recv_ms = int(time.time() * 1000)
                self.tops[market_id].write(
                    top_line(recv_ms, int(stamp) if isinstance(stamp, (int, float)) else None, top), recv_ms)
        return lost


class OndoFeed:
    def __init__(self, market: str | Sequence[str], out: Path) -> None:
        raw_mkts = market.split(",") if isinstance(market, str) else market
        mkts = list(dict.fromkeys(m.strip() for m in raw_mkts if m.strip()))
        if not mkts:
            raise ValueError("at least one Ondo market is required")
        self.markets: list[str] = mkts
        self.market: str = mkts[0]
        self.raw = DayFile(out, "ondo.raw.tsv.gz")
        self.tops: dict[str, DayFile] = {
            m: DayFile(out, f"ondo.{m.split('-')[0]}.csv", TOP_HEADER) for m in mkts
        }
        self.top: DayFile = self.tops[self.market]
        self.last: dict[str, tuple] = {}

    def on_frame(self, raw: str | bytes) -> None:
        line, wall_ms = raw_line(raw)
        self.raw.write(line, wall_ms)
        for mkt, srv_ms, top in ondo_tops(json.loads(raw), default_market=self.market):
            file_top = self.tops.get(mkt)
            if file_top is not None and top != self.last.get(mkt):
                self.last[mkt] = top
                file_top.write(top_line(wall_ms, srv_ms, top), wall_ms)

    async def stream(self) -> None:
        async with ws_connect(ONDO_WS, max_size=2**20, open_timeout=10) as ws:
            for ch in ("depthBooksPerps", "tradesPerps"):
                await ws.send(json.dumps({"op": "subscribe", "channel": ch, "markets": self.markets}))
            pinger = asyncio.create_task(self._ping(ws))
            try:
                async for raw in ws:
                    self.on_frame(raw)
            finally:
                pinger.cancel()

    @staticmethod
    async def _ping(ws: Any) -> None:
        while True:  # the server drops connections idle for 180 s
            await asyncio.sleep(30)
            await ws.send('{"op":"ping"}')


class ArcusTick:
    """Arcus bbo / trades / oraclePrices for a few markets on one socket (~25 frames/s for ANT),
    plus, with `l2`, l2OrderbookUpdates at L2_LEVELS (~150 frames/s for ANT). Deltas carry absolute
    level sizes and `lastSequenceId` steps by exactly 1; on a gap between consecutive frames (the
    subscribe snapshot often lags) the gap goes to `arcus.l2gaps.csv` and a REST snapshot new
    enough to bridge it (seq >= first delta after the gap - 1) is written into the raw file as a
    `{"type":"rest_snapshot",...}` frame. The book is rebuilt offline from snapshots + later deltas."""
    CHANNELS = ("bbo", "trades", "oraclePrices")
    L2_LEVELS = 100

    def __init__(self, markets: Sequence[str], out: Path, l2: bool = False) -> None:
        self.markets = list(markets)
        self.l2 = l2
        self.raw = DayFile(out, "arcus.raw.tsv.gz")
        self.gaps = DayFile(out, "arcus.l2gaps.csv", "wall_ms,market,expected,got")
        self.tops = {m: DayFile(out, f"arcus.{m.split('-')[0]}.csv", TOP_HEADER) for m in self.markets}
        self.last: dict[str, tuple] = {}
        self.seq: dict[str, Optional[int]] = {}

    def record_snapshot(self, market: str, contents: dict) -> None:
        frame = json.dumps({"type": "rest_snapshot", "channel": "l2OrderbookUpdates", "id": market,
                            "contents": contents}, separators=(",", ":"))
        line, wall_ms = raw_line(frame)
        self.raw.write(line, wall_ms)          # a baseline for the offline rebuild; live gap checks ignore it

    def on_frame(self, raw: str | bytes) -> Optional[str]:
        """Records the frame; returns the market whose L2 needs a resync, if any."""
        line, wall_ms = raw_line(raw)
        self.raw.write(line, wall_ms)
        msg = json.loads(raw)
        if msg.get("channel") == "l2OrderbookUpdates":
            mkt, got = msg.get("id"), (msg.get("contents") or {}).get("lastSequenceId")
            if msg.get("type") == "subscribed" or not isinstance(got, int):
                self.seq[mkt] = got
                return None
            want = self.seq.get(mkt)
            self.seq[mkt] = got
            if want is not None and got != want + 1:
                self.gaps.write(f"{wall_ms},{mkt},{want + 1},{got}\n", wall_ms)
                return mkt
            return None
        if msg.get("channel") != "bbo" or msg.get("id") not in self.tops:
            return None
        c = msg.get("contents") or {}
        bid, ask = c.get("bestBid") or {}, c.get("bestAsk") or {}
        top = tuple(None if v is None else float(v)
                    for v in (bid.get("price"), bid.get("size"), ask.get("price"), ask.get("size")))
        if top != self.last.get(msg["id"]):
            self.last[msg["id"]] = top
            stamp = c.get("timestamp")                # engine time, us
            self.tops[msg["id"]].write(top_line(wall_ms, stamp // 1000 if isinstance(stamp, int) else None, top),
                                       wall_ms)
        return None

    async def _resync(self, session: aiohttp.ClientSession, market: str, first_after_gap: int) -> None:
        url = f"{ARCUS_API}/l2OrderBook/{market}?nLevels={self.L2_LEVELS}"
        for _ in range(3):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    snap = await r.json()
                self.record_snapshot(market, snap)
                if (snap.get("lastSequenceId") or 0) >= first_after_gap - 1:
                    return
            except Exception as e:  # noqa: BLE001 - the gap row already marks the hole; the next gap retries
                log.warning("arcus l2 resync %s: %r", market, e)
            await asyncio.sleep(0.5)          # snapshot older than the stream: it cannot bridge the gap yet
        log.warning("arcus l2 resync %s: no snapshot bridged seq %d", market, first_after_gap)

    async def stream(self) -> None:
        self.seq.clear()                              # no continuity across reconnects
        pending: dict[str, asyncio.Task] = {}
        async with aiohttp.ClientSession() as session, ws_connect(ARCUS_WS, **WS_ARGS) as ws:
            for m in self.markets:
                for ch in self.CHANNELS + (("l2OrderbookUpdates",) if self.l2 else ()):
                    sub = {"type": "subscribe", "channel": ch, "id": m}
                    if ch == "l2OrderbookUpdates":
                        sub["nLevels"] = self.L2_LEVELS
                    await ws.send(json.dumps(sub))
                    await asyncio.sleep(0.1)          # subscribes share arcus' per-IP message limit
            async for raw in ws:
                mkt = self.on_frame(raw)
                if mkt and (mkt not in pending or pending[mkt].done()):   # one REST snapshot in flight per market
                    pending[mkt] = asyncio.create_task(self._resync(session, mkt, self.seq[mkt] or 0))


class HLTick:
    """Hyperliquid coins (e.g. io:SNDK, xyz:SNDK) on two sockets, like HLFeed: `fast` l2Book
    (5 levels, ~0.5 s) + trades (with buyer/seller addresses), and the default 20-level l2Book.
    HL pushes whole-book snapshots stamped with `time` (ms); there are no sequenced diffs."""

    def __init__(self, coins: Sequence[str], out: Path) -> None:
        self.coins = list(coins)
        self.raw = {fast: DayFile(out, f"hl-{'fast' if fast else 'deep'}.raw.tsv.gz") for fast in (True, False)}
        self.tops = {c: DayFile(out, f"hl-{c.replace(':', '.')}.csv", TOP_HEADER) for c in self.coins}
        self.last: dict[str, tuple] = {}

    def on_frame(self, raw: str | bytes, fast: bool) -> None:
        line, wall_ms = raw_line(raw)
        self.raw[fast].write(line, wall_ms)
        if not fast:
            return
        msg = json.loads(raw)
        data = msg.get("data") or {}
        if msg.get("channel") != "l2Book" or data.get("coin") not in self.tops:
            return
        bids, asks = data.get("levels") or ([], [])
        top = (float(bids[0]["px"]) if bids else None, float(bids[0]["sz"]) if bids else None,
               float(asks[0]["px"]) if asks else None, float(asks[0]["sz"]) if asks else None)
        if top != self.last.get(data["coin"]):
            self.last[data["coin"]] = top
            self.tops[data["coin"]].write(top_line(wall_ms, data.get("time"), top), wall_ms)

    async def stream(self, fast: bool) -> None:
        async with ws_connect(HL_WS, **WS_ARGS) as ws:
            for c in self.coins:
                subs = [{"type": "l2Book", "coin": c, "fast": True}, {"type": "trades", "coin": c}] if fast \
                    else [{"type": "l2Book", "coin": c}]
                for sub in subs:
                    await ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
                    await asyncio.sleep(0.1)          # HL caps messages per IP
            pinger = asyncio.create_task(self._ping(ws))
            try:
                async for raw in ws:
                    self.on_frame(raw, fast)
            finally:
                pinger.cancel()

    @staticmethod
    async def _ping(ws: Any) -> None:
        while True:                                   # the server drops sockets that never speak
            await asyncio.sleep(30)
            await ws.send('{"method":"ping"}')


async def _rtt(url: str, proxy: Optional[str]) -> tuple[Optional[float], Optional[float], str]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            times = []
            for _ in range(2):  # first: TCP + TLS + request; second: request on the kept connection
                t0 = time.perf_counter()
                async with s.get(url, proxy=proxy) as r:
                    await r.read()
                times.append((time.perf_counter() - t0) * 1000)
            return round(times[0], 1), round(times[1], 1), ""
    except Exception as e:  # noqa: BLE001 - a failed probe is a data point, not a crash
        return None, None, type(e).__name__


async def probe_loop(out: Path, period: float = 60.0) -> None:
    clock = DayFile(out, "clock.csv",
                    "wall_ms,mono_ns,ref_time,system_time_s,last_offset_s,rms_offset_s,freq_ppm")
    rtt = DayFile(out, "rtt.csv", "wall_ms,venue,path,fresh_ms,reused_ms,err")
    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                "chronyc", "-c", "tracking", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            f = (await proc.communicate())[0].decode().strip().split(",")
            if len(f) >= 8:
                now = int(time.time() * 1000)
                clock.write(f"{now},{time.monotonic_ns()},{f[3]},{f[4]},{f[5]},{f[6]},{f[7]}\n", now)
        except OSError as e:
            log.warning("chronyc: %r", e)
        for venue, url in PROBES:
            for path, proxy in PATHS:
                fresh, reused, err = await _rtt(url, proxy)
                now = int(time.time() * 1000)
                rtt.write(f"{now},{venue},{path},{'' if fresh is None else fresh},"
                          f"{'' if reused is None else reused},{err}\n", now)
        await asyncio.sleep(period)


async def flush_loop(flush: Callable[[], None], period: float = 5.0) -> None:
    while True:  # a sync point every few seconds: a crash loses at most this much of the .gz
        await asyncio.sleep(period)
        flush()


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--venue", default="lighter")
    ap.add_argument("--symbols", default="SNDK", help="comma-separated Lighter tickers")
    ap.add_argument("--ondo-market", default="SNDK-USD.P", help="comma-separated Ondo markets, or '' to skip Ondo")
    ap.add_argument("--arcus-market", default="", help="comma-separated Arcus markets, e.g. ANT-USD; '' skips Arcus")
    ap.add_argument("--arcus-l2", action="store_true", help="also record Arcus l2OrderbookUpdates (100 levels)")
    ap.add_argument("--hl-coins", default="", help="comma-separated Hyperliquid coins, e.g. io:SNDK,xyz:SNDK")
    ap.add_argument("--out", type=Path, default=ROOT / "logs" / "ticks")
    args = ap.parse_args()
    want = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
    async with aiohttp.ClientSession() as session:
        markets = [m for m in await discover_lighter(session, args.venue) if m.base in want]
        hl_coins = [c.strip() for c in args.hl_coins.split(",") if c.strip()]
        hl_missing = set(hl_coins) - {m.native for m in await discover_hl(session)} if hl_coins else set()
    if hl_missing:
        raise SystemExit(f"not listed on Hyperliquid: {sorted(hl_missing)}")
    missing = want - {m.base for m in markets}
    if missing:
        raise SystemExit(f"not active on {args.venue}: {sorted(missing)}")
    lighter = TickFeed(args.venue, markets, args.out)
    ondo = OndoFeed(args.ondo_market, args.out) if args.ondo_market.strip() else None
    arcus_mkts = [m.strip() for m in args.arcus_market.split(",") if m.strip()]
    arcus = ArcusTick(arcus_mkts, args.out, l2=args.arcus_l2) if arcus_mkts else None
    hl = HLTick(hl_coins, args.out) if hl_coins else None
    files = [lighter.raw, lighter.gaps, *lighter.tops.values()] + ([ondo.raw, *ondo.tops.values()] if ondo else []) \
        + ([arcus.raw, arcus.gaps, *arcus.tops.values()] if arcus else []) \
        + ([*hl.raw.values(), *hl.tops.values()] if hl else [])
    log.info("recording %s on %s, ondo %s -> %s", sorted(want), args.venue, ondo.markets if ondo else [], args.out)
    def flush_all() -> None:
        for f in files:
            f.flush()

    jobs = [lighter.run(), probe_loop(args.out), flush_loop(flush_all)]
    if ondo is not None:
        jobs.append(_forever("ondo", ondo.stream))
    if arcus is not None:
        jobs.append(_forever("arcus", arcus.stream))
    if hl is not None:
        jobs += [_forever("hl-fast", lambda: hl.stream(True)), _forever("hl-deep", lambda: hl.stream(False))]
    task = asyncio.gather(*jobs)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        for f in files:
            f.close()  # completes the gzip member so the day file reads to the end


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
