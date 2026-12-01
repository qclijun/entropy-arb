"""On-disk format for sampled order books — the one contract between the
collector (writes) and the backtest (reads).

    <root>/<YYYY-MM-DD>/           one directory per UTC day
        markets.json               what was collected that day, and how
        <venue>.<base>.csv         today: plain text, append-only
        <venue>.<base>.csv.gz      past days: the same text, gzipped

One file per market, not per pair: N markets serve every pair among them, and
a pair is two files joined on `ts`. One row per tick:

    ts,age_ms,bids,asks
    1794869640,212,156.04:7.25|156.03:86.551,156.06:12.1|156.07:40

ts         tick time, epoch seconds UTC, a multiple of the sampling interval;
           identical across markets, so legs join on equality.
age_ms     ms since the venue last confirmed this book: sampling time minus the
           newest venue timestamp received on the book's socket (frames arrive
           in order, so the whole socket is confirmed up to it). The book's own
           time is therefore ts - age_ms/1000. Before 2026-12-01 it was the time
           since a frame *arrived* (lighter: any frame on the socket), which hid
           backlogs of tens of seconds; those files cannot be corrected.
           -1 with empty sides means the collector was running but had no book
           (feed down or not yet synced); a missing row means it was not running.
bids/asks  price:size levels, best first, cut where the side's cumulative
           notional passes the collector's depth cap. Prices and sizes are the
           venue's own decimals, never rounded. An empty side is an empty side.

Nothing derived is stored: best bid/ask is the first level, the fill price of
any notional is a walk over the levels, and spread statistics belong to the
backtest. Hyperliquid caveat: levels past the fifth come from its slower
20-level stream and may be ~10s older than `age_ms` says.
"""
from __future__ import annotations

import gzip
import json
import shutil
import time
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from .symbols import Market

HEADER = "ts,age_ms,bids,asks\n"
MANIFEST = "markets.json"

Levels = list[tuple[str, str]]


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def trim(levels: Levels, depth_usd: float, max_levels: int) -> Levels:
    """Best-first levels up to and including the one that crosses depth_usd."""
    out, got = [], 0.0
    for px, sz in levels[:max_levels]:
        out.append((px, sz))
        got += float(px) * float(sz)
        if got >= depth_usd:
            break
    return out


def encode(levels: Levels) -> str:
    return "|".join(f"{px}:{sz}" for px, sz in levels)


def decode(text: str) -> list[tuple[float, float]]:
    return [(float(px), float(sz)) for px, _, sz in
            (level.partition(":") for level in text.split("|"))] if text else []


def append(root: Path, tick: int, rows: list[tuple[str, int, Levels, Levels]]) -> None:
    day = root / day_of(tick)
    day.mkdir(parents=True, exist_ok=True)
    for market_id, age_ms, bids, asks in rows:
        path = day / f"{market_id}.csv"
        new = not path.exists()
        with path.open("a") as f:      # one small write per open: a crash loses at most this row
            f.write((HEADER if new else "") + f"{tick},{age_ms},{encode(bids)},{encode(asks)}\n")


def write_manifest(root: Path, day: str, markets: list[Market], params: dict) -> None:
    """Record the day's markets; a restart mid-day adds to what is already there."""
    path = root / day / MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    known = json.loads(path.read_text())["markets"] if path.exists() else {}
    known.update({m.id: asdict(m) for m in markets})
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"params": params, "markets": known}, indent=1))
    tmp.replace(path)


def read_manifest(root: Path, day: str) -> tuple[dict, list[Market]]:
    raw = json.loads((root / day / MANIFEST).read_text())
    return raw["params"], [Market(**m) for m in raw["markets"].values()]


def days(root: Path) -> list[str]:
    return sorted(p.parent.name for p in root.glob(f"*/{MANIFEST}"))


def compress_past(root: Path, today: str) -> int:
    """Gzip every finished day's CSVs; safe to re-run after a crash."""
    done = 0
    for path in sorted(root.glob("*/*.csv")):
        if path.parent.name >= today:
            continue
        tmp = path.with_suffix(".csv.gz.tmp")
        with path.open("rb") as src, gzip.open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        tmp.replace(path.with_suffix(".csv.gz"))
        path.unlink()
        done += 1
    return done


def read(root: Path, day: str, market_id: str) -> Iterator[tuple[int, int, str, str]]:
    """Rows of one market for one day as (ts, age_ms, bids, asks); nothing if absent."""
    plain = root / day / f"{market_id}.csv"
    packed = plain.with_suffix(".csv.gz")
    if plain.exists():
        f = plain.open()
    elif packed.exists():
        f = gzip.open(packed, "rt")
    else:
        return
    with f:
        for line in f:
            parts = line.rstrip("\n").split(",")
            if len(parts) == 4 and parts[0].isdigit():   # skips the header and a torn last row
                yield int(parts[0]), int(parts[1]), parts[2], parts[3]
