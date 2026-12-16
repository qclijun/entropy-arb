"""Near-real-time view of the collector's output: read-only tails and a hot zone.

Tails today's append-only CSVs by (inode, byte offset) without touching
`tools/xcollect.py`, keeps today's quotes plus `window` seconds of yesterday at
default params in memory, and advances one `sim.RollingCenter` per pair. A pair
only advances to the oldest tick both legs have already written past, so its
center matches `sim.spreads` over the same quotes bit for bit even when one leg
lands a scan later. No virtual position or stop cool-down is tracked here.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Optional

from entropy_arb.cross import sim, store
from entropy_arb.cross.backtest import FEES_PATH, load_fee_discounts, resolve_fees
from entropy_arb.cross.quotes import cache_dir_for, day_start_ts, load_day_quotes
from entropy_arb.cross.symbols import Market, groups, load_aliases, pairs

from .health import Today

log = logging.getLogger(__name__)

LIVE_ENTRY = 15.0     # entry threshold (bps) the overview flags against; xbacktest's first default tier
STALL_S = 30          # no tick on any market for longer than this is a collector stall
FIRST_SCAN_S = 1      # scan this long after each grid tick ...
RESCAN_S = 3          # ... and once more here if an active market has not written it yet


Row = tuple[int, int, str, str]


@dataclass
class Tail:
    """Byte offset into one append-only CSV; a torn last line is left for the next read."""
    path: Path
    inode: int = -1
    offset: int = 0

    def read(self) -> list[Row]:
        try:
            with self.path.open("rb") as f:
                stat = os.fstat(f.fileno())
                if stat.st_ino != self.inode or stat.st_size < self.offset:
                    # new inode, or same inode reused by a shorter replacement file
                    self.inode, self.offset = stat.st_ino, 0
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return []
        end = data.rfind(b"\n") + 1
        self.offset += end
        rows: list[Row] = []
        for line in data[:end].decode().splitlines():
            parts = line.split(",")
            if len(parts) == 4 and parts[0].isdigit():   # skips the header
                rows.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
        return rows


@dataclass
class PairState:
    symbol: str
    a: str
    b: str
    fee_rt: float
    center: sim.RollingCenter
    upto: int = -1                                  # ticks <= this are already pushed or skipped
    cur: Optional[tuple[int, float, float, float, Optional[float]]] = None   # t, mid, sell, buy, center


@dataclass
class Live:
    root: Path
    p: sim.Params = field(default_factory=sim.Params)
    entry: float = LIVE_ENTRY
    fees_path: Path = FEES_PATH

    def __post_init__(self) -> None:
        self.lock = threading.Lock()
        self.ready = False
        self.day: Optional[str] = None
        self.tails: dict[str, Tail] = {}
        self.quotes: dict[str, dict[int, sim.Quote]] = {}
        self.ts: dict[str, list[int]] = {}           # each market's quote ticks, ascending
        self.seen: dict[str, int] = {}               # last tick written per market, valid or not
        self.last_row: dict[str, Row] = {}
        self.markets: dict[str, Market] = {}
        self.pairs: dict[str, PairState] = {}
        self.manifest_mtime: Optional[int] = None
        self.latest_tick: Optional[int] = None
        self.health: Optional[Today] = None

    # ---- ingestion (call under no lock; takes it)

    def _ingest(self, market: str, rows: list[Row]) -> bool:
        q, ts = self.quotes.setdefault(market, {}), self.ts.setdefault(market, [])
        for t, age, bids, asks in rows:
            if t <= self.seen.get(market, -1):
                continue                             # an already-read tick (e.g. a .gz re-read)
            self.seen[market], self.last_row[market] = t, (t, age, bids, asks)
            self.latest_tick = max(self.latest_tick or t, t)
            quote_ok: Optional[bool] = None
            if 0 <= age <= self.p.max_age_ms:
                quote = sim.quote(store.decode(bids), store.decode(asks), self.p.notional)
                quote_ok = quote is not None
                if quote is not None:
                    q[t] = quote
                    ts.append(t)
            if self.health is not None and t >= self.health.start:
                self.health.add(market, t, age, bool(bids) and bool(asks), quote_ok)
        return bool(rows)

    def _load_manifest(self) -> bool:
        """(Re)read today's markets.json when its mtime moved; new markets tail from offset 0."""
        assert self.day is not None
        path = self.root / self.day / store.MANIFEST
        try:
            mtime = path.stat().st_mtime_ns
        except FileNotFoundError:
            return False
        if mtime == self.manifest_mtime:
            return False
        params, listed = store.read_manifest(self.root, self.day)
        self.manifest_mtime = mtime
        if "interval" in params and int(params["interval"]) != self.p.interval:
            self.p = replace(self.p, interval=int(params["interval"]))
        self.markets.update({m.id: m for m in listed})
        for m in listed:
            self.tails.setdefault(m.id, Tail(self.root / self.day / f"{m.id}.csv"))
        fees = resolve_fees(self.markets.values(), load_fee_discounts(self.fees_path))
        for symbol, ms in groups(list(self.markets.values()), load_aliases()).items():
            for a, b in pairs(ms):
                pid = f"{a.id}~{b.id}"
                if pid not in self.pairs:
                    self.pairs[pid] = PairState(symbol, a.id, b.id, 2 * (fees[a.id] + fees[b.id]),
                                                sim.RollingCenter(self.p))
        return True

    def _roll(self, day: str) -> None:
        """Switch to `day`: finish yesterday's tail (from .csv.gz if already compressed), keep only
        the last `window` seconds of it, and start today's files from offset 0."""
        old = self.day
        if old is not None:
            for m, tail in self.tails.items():
                if tail.path.exists():
                    self._ingest(m, tail.read())
                else:
                    self._ingest(m, list(store.read(self.root, old, m)))   # compress_past moved it
            lo = day_start_ts(day) - self.p.window
            for m, q in self.quotes.items():
                ts = self.ts[m]
                cut = bisect_left(ts, lo)
                for t in ts[:cut]:
                    del q[t]
                del ts[:cut]
        self.day, self.tails, self.manifest_mtime = day, {}, None
        self._load_manifest()
        self.health = Today(day, self.p.interval)

    def _warm_yesterday(self) -> None:
        """Cold start: yesterday's last `window` seconds from disk (Parquet cache when compressed)."""
        assert self.day is not None
        start = day_start_ts(self.day)
        yday = store.day_of(start - 1)
        for m in self.markets:
            got = load_day_quotes(self.root, yday, m, self.p, cache_dir=cache_dir_for(self.root))
            ts = sorted(t for t in got if t >= start - self.p.window)
            self.quotes[m] = {t: got[t] for t in ts}
            self.ts[m] = ts
            if ts:
                self.seen[m] = ts[-1]

    def _advance(self, ps: PairState) -> None:
        upto = min(self.seen.get(ps.a, -1), self.seen.get(ps.b, -1))
        ta, qa, qb = self.ts.get(ps.a, []), self.quotes.get(ps.a, {}), self.quotes.get(ps.b, {})
        for t in ta[bisect_right(ta, ps.upto):bisect_right(ta, upto)]:
            if t in qb:
                mid, sell, buy = sim.tick_spreads(qa[t], qb[t])
                ps.cur = (t, mid, sell, buy, ps.center.push(t, mid))
        ps.upto = max(ps.upto, upto)

    def scan(self, now: float) -> bool:
        """Read whatever was appended since the last scan; True if any row arrived."""
        day = store.day_of(now)
        with self.lock:
            first = self.day is None
            if day != self.day:
                self._roll(day)
                if first:
                    self._warm_yesterday()
            else:
                self._load_manifest()
            new = False
            for m, tail in self.tails.items():
                new |= self._ingest(m, tail.read())
            for ps in self.pairs.values():
                self._advance(ps)
            return new

    def cold_load(self, now: float) -> None:
        self.scan(now)
        self.ready = True

    # ---- reading (thread-safe copies)

    def missing(self, tick: int) -> bool:
        """An active market (it wrote the previous tick) has not written `tick` yet."""
        with self.lock:
            return any(tick - self.p.interval <= s < tick for s in self.seen.values())

    def stalled(self, now: float) -> bool:
        return self.latest_tick is None or now - self.latest_tick > STALL_S

    def health_summary(self, now: float, window: str) -> dict[str, Any]:
        """Today's health from the tail's own counters (no disk reads)."""
        with self.lock:
            assert self.health is not None
            return self.health.summary(now, window)

    def usable_for(self, root: Path, p: sim.Params) -> bool:
        """Whether a replay at `p` over `root` may take today's quotes from the hot zone."""
        return (self.ready and root.resolve() == self.root.resolve() and p.interval == self.p.interval
                and p.notional == self.p.notional
                and p.max_age_ms == self.p.max_age_ms)

    def leg_quotes(self, market: str, since: int) -> dict[int, sim.Quote]:
        with self.lock:
            q, ts = self.quotes.get(market, {}), self.ts.get(market, [])
            return {t: q[t] for t in ts[bisect_left(ts, since):]}

    def _leg(self, m: str) -> dict[str, Any]:
        row = self.last_row.get(m)
        if row is None:
            return {"id": m, "state": "none"}
        t, age, bids, asks = row
        lb, la = store.decode(bids), store.decode(asks)
        state = ("empty" if age < 0 or not lb or not la else "stale" if age > self.p.max_age_ms
                 else "ok" if t in self.quotes.get(m, {}) else "shallow")
        return {"id": m, "t": t, "age_ms": age, "bid": lb[0][0] if lb else None,
                "ask": la[0][0] if la else None, "state": state}

    def snapshot(self, now: float) -> dict[str, Any]:
        if not self.ready:
            return {"status": "warming_up"}
        with self.lock:
            rows = []
            for pid, ps in self.pairs.items():
                if ps.a not in self.tails or ps.b not in self.tails:
                    continue                         # not listed today
                row: dict[str, Any] = {"id": pid, "symbol": ps.symbol, "a": ps.a, "b": ps.b, "fee_rt": ps.fee_rt,
                                       "legs": [self._leg(ps.a), self._leg(ps.b)]}
                if ps.cur is not None:
                    t, mid, sell, buy, c = ps.cur
                    cross = buy - sell
                    dev = None if c is None else mid - c
                    net = None if dev is None else abs(dev) - cross - ps.fee_rt
                    row.update({"t": t, "mid": mid, "sell": sell, "buy": buy, "center": c, "dev": dev,
                                "cross": cross, "net": net, "side": None if dev is None else (-1 if dev > 0 else 1),
                                "entry_ok": net is not None and net >= self.entry})
                rows.append(row)
            rows.sort(key=lambda r: (-r["net"] if r.get("net") is not None else math.inf, r["id"]))
            return {"status": "ready", "day": self.day, "tick": self.latest_tick, "now": now,
                    "stalled": self.stalled(now), "entry": self.entry, "params": asdict(self.p),
                    "markets": len(self.markets), "pairs": rows}

    # ---- the 10 s loop

    async def run(self, publish: Callable[[str, dict[str, Any]], None]) -> None:
        await asyncio.to_thread(self.cold_load, time.time())
        publish("live", self.snapshot(time.time()))
        was_stalled = self.stalled(time.time())
        step = self.p.interval
        while True:
            now = time.time()
            tick = int(now // step) * step
            if now >= tick + FIRST_SCAN_S:
                tick += step
            await asyncio.sleep(tick + FIRST_SCAN_S - now)
            try:
                new = await asyncio.to_thread(self.scan, time.time())
                if self.missing(tick):
                    await asyncio.sleep(max(0.0, tick + RESCAN_S - time.time()))
                    new |= await asyncio.to_thread(self.scan, time.time())
            except Exception:
                log.exception("live scan failed")
                continue
            now = time.time()
            if new or self.stalled(now) != was_stalled:
                publish("live", self.snapshot(now))
            was_stalled = self.stalled(now)
