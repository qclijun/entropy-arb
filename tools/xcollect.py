#!/usr/bin/env python3
"""Record raw order books for every contract listed on two or more venues.

Public data only: no credentials, no orders. Every `--interval` seconds, on
the wall-clock grid, one row per market goes to `--out` in the format
described in entropy_arb/cross/store.py. Markets come from live discovery
plus record/aliases.yaml and are re-checked every `--rediscover` seconds.

    .venv/bin/python tools/xcollect.py               # collect until stopped
    .venv/bin/python tools/xcollect.py --discover    # print the universe and exit

Add `--symbols FILE` to record only a subset. Each Lighter/Arcus book
subscription is a continuous stream, so the market count — not `--interval` —
is what the monthly data quota pays for.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import logging
import signal
import sys
import time
from collections import Counter
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entropy_arb.cross import store, venues  # noqa: E402
from entropy_arb.cross.symbols import Market, groups, load_aliases, pairs, symbol  # noqa: E402

log = logging.getLogger("xcollect")
FRESH_MS = 5000


def load_symbols(path: Path) -> set[str]:
    """Canonical symbols from a one-per-line allowlist ('#' comments, blanks ignored)."""
    names = {line.split("#", 1)[0].strip().upper()
             for line in Path(path).read_text().splitlines()}
    return {n for n in names if n}


async def universe(session: aiohttp.ClientSession, only: set[str] | None = None,
                   skip: frozenset[str] = frozenset(),
                   on: set[str] | None = None,
                   record: set[str] | None = None) -> tuple[list[Market], dict, list[Market]]:
    """(markets worth recording, their groups, every listing found on `on` venues
    (None: the default set) outside `skip` venues). `record` keeps only markets on those
    venues while pairing against all of them, so one universe can be split over processes."""
    found = [m for m in await venues.discover(session, on) if m.venue not in skip]
    by_symbol = groups(found, load_aliases(), only)   # re-read: aliases can change while running
    missing = sorted((only or set()) - set(by_symbol))
    if missing:  # a typo or a one-venue symbol would otherwise drop out silently
        log.warning("--symbols entries matching no multi-venue symbol: %s", " ".join(missing))
    return [m for ms in by_symbol.values() for m in ms if record is None or _family(m.venue) in record], \
        by_symbol, found


def _family(venue: str) -> str:
    return "hl" if venue.startswith("hl") else venue


def print_universe(markets: list[Market], by_symbol: dict, found: list[Market]) -> None:
    aliases = load_aliases()
    multi = groups(found, aliases)  # unfiltered: the alias check must not see the --symbols cut
    listed, kept = Counter(m.venue for m in found), Counter(m.venue for m in markets)
    paired = Counter(m.venue for ms in multi.values() for m in ms)
    print(f"recording {len(by_symbol)} of {len(multi)} symbols on 2+ venues, {len(markets)} markets, "
          f"{sum(len(pairs(ms)) for ms in by_symbol.values())} pairs")
    for venue in sorted(listed):
        print(f"  {venue:12s} {kept[venue]:4d} recorded, {paired[venue]:4d} of {listed[venue]:4d} "
              f"listings have a counterpart")
    alone = sorted({symbol(m.venue, m.base, aliases) for m in found} - set(multi))
    print(f"\n{len(alone)} symbols on one venue only (a missing alias would be here):")
    print("  " + " ".join(alone))


async def sample(session, markets: list[Market], feed_of: dict, args, stop: asyncio.Event) -> None:
    """Write one row per market per tick until stopped or the universe changes."""
    ids = {m.id for m in markets}
    params = {"interval": args.interval, "depth_usd": args.depth_usd, "max_levels": args.max_levels}
    day, recheck, chores = None, time.time() + args.rediscover, set()
    while not stop.is_set():
        now = time.time()
        tick = (int(now) // args.interval + 1) * args.interval
        try:
            await asyncio.wait_for(stop.wait(), tick - now)
            return
        except asyncio.TimeoutError:
            pass
        rows, live = [], Counter()
        for n, m in enumerate(markets):
            got = feed_of[m.id].snapshot(m, time.time())
            if got is None:
                rows.append((m.id, -1, [], []))
            else:
                age, bids, asks = got
                cap = args.depth_usd / m.ct      # px * size counts contracts on okx / gate / mexc
                rows.append((m.id, age, store.trim(bids, cap, args.max_levels),
                             store.trim(asks, cap, args.max_levels)))
                live[m.venue] += bool(bids and asks and age < FRESH_MS)
            if n % 50 == 49:
                await asyncio.sleep(0)   # keep the sockets draining while we walk books
        today = store.day_of(tick)
        if today != day:
            store.write_manifest(args.out, today, markets, params)
            chore = asyncio.create_task(asyncio.to_thread(store.compress_past, args.out, today))
            chores.add(chore)
            chore.add_done_callback(chores.discard)
            day = today
        await asyncio.to_thread(store.append, args.out, tick, rows)
        if tick % 60 == 0:
            total = Counter(m.venue for m in markets)
            log.info("two-sided fresh books: %s", "  ".join(
                f"{v} {live[v]}/{total[v]}" for v in sorted(total)))
        if time.time() >= recheck:
            recheck = time.time() + args.rediscover
            try:
                fresh, _, _ = await universe(session, args.only, args.skip, args.venues, args.record)
            except Exception as e:      # keep what we have; a venue's API blip is not a delisting
                log.warning("rediscovery failed, keeping the current universe: %r", e)
                continue
            if {m.id for m in fresh} != ids:
                log.info("universe changed (%d -> %d markets) — restarting feeds", len(ids), len(fresh))
                return


async def collect(args) -> None:
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    async with aiohttp.ClientSession(trust_env=True) as session:
        while not stop.is_set():
            try:
                markets, by_symbol, _ = await universe(session, args.only, args.skip, args.venues, args.record)
            except Exception as e:
                # shortcut: one venue's API being down blocks startup, switch to
                # per-venue degradation if that ever lasts longer than a blip.
                log.warning("discovery failed, retrying in 30s: %r", e)
                await asyncio.wait([asyncio.create_task(stop.wait())], timeout=30)
                continue
            log.info("recording %d markets, %d symbols, %d pairs%s", len(markets), len(by_symbol),
                     sum(len(pairs(ms)) for ms in by_symbol.values()),
                     f" (--symbols lists {len(args.only)})" if args.only else "")
            feed_of = venues.feeds_for(markets, hl_deep=args.max_levels > venues.HL_FAST_LEVELS)
            running = [asyncio.create_task(f.run()) for f in set(feed_of.values())]
            try:
                await sample(session, markets, feed_of, args, stop)
            finally:
                for task in running:
                    task.cancel()
                await asyncio.gather(*running, return_exceptions=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=ROOT / "logs" / "xbooks")
    ap.add_argument("--interval", type=int, default=10, help="seconds between samples")
    ap.add_argument("--depth-usd", type=float, default=25000,
                    help="keep levels until a side holds this much notional")
    ap.add_argument("--max-levels", type=int, default=venues.LEVELS)
    ap.add_argument("--rediscover", type=int, default=3600, help="seconds between universe checks")
    ap.add_argument("--symbols", type=Path, default=None,
                    help="only record these canonical symbols (one per line, '#' comments); "
                         "each lighter/arcus subscription costs quota, so this is the traffic dial")
    ap.add_argument("--skip-venues", default="",
                    help="comma-separated venues to leave out entirely, e.g. hl,hl-para; "
                         "a symbol then needs two other venues to be recorded")
    ap.add_argument("--venues", default="",
                    help="comma-separated venues to discover instead of the default set; the only way "
                         "to include binance,bybit,okx,gate,mexc (hl covers every hl dex)")
    ap.add_argument("--record-venues", default="",
                    help="comma-separated venues to record, pairing still against every discovered venue; "
                         "splits one universe over several processes (each with its own --out)")
    ap.add_argument("--discover", action="store_true", help="print the universe and exit")
    args = ap.parse_args()
    args.skip = frozenset(v for v in args.skip_venues.split(",") if v)
    args.venues = {v for v in args.venues.split(",") if v} or None
    args.record = {v for v in args.record_venues.split(",") if v} or None
    args.only = None
    if args.symbols is not None:
        if not args.symbols.is_file():
            ap.error(f"--symbols file not found: {args.symbols}")
        args.only = load_symbols(args.symbols)
        if not args.only:
            ap.error(f"--symbols file is empty: {args.symbols}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.discover:
        async def show() -> None:
            async with aiohttp.ClientSession(trust_env=True) as session:
                print_universe(*await universe(session, args.only, args.skip, args.venues, args.record))
        asyncio.run(show())
        return

    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another collector is already writing to {args.out}")
        asyncio.run(collect(args))


if __name__ == "__main__":
    main()
