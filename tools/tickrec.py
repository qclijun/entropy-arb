"""Record every Lighter top-of-book change with millisecond stamps.

The 1 s collector cannot show what happens inside the first second after an Ondo
fill (hedge-cost review 2026-12-05). This keeps one row per change of best
bid/ask price or size: `recv_ms,srv_ms,bid,bid_sz,ask,ask_sz` (srv_ms = Lighter
frame timestamp, empty if absent), one file per UTC day:
`<out>/<YYYY-MM-DD>/<venue>.<SYMBOL>.csv`.

    .venv/bin/python tools/tickrec.py --symbols SNDK
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import Optional, TextIO

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.venues import LighterFeed, discover_lighter  # noqa: E402

log = logging.getLogger("tickrec")


class TickFeed(LighterFeed):
    def __init__(self, venue: str, markets: list, out: Path) -> None:
        super().__init__(venue, markets)
        self.out = out
        self.names = {int(m.native): m.base for m in markets}
        self.last: dict[int, tuple] = {}
        self.files: dict[int, tuple[str, TextIO]] = {}

    def on_book(self, msg: dict, snapshot: bool) -> Optional[int]:
        lost = super().on_book(msg, snapshot)
        market_id = int(msg["channel"].replace("/", ":").rpartition(":")[2])
        book = self.books.get(market_id)
        if lost is None and book is not None and book.ready:
            bid, ask = book.best_bid(), book.best_ask()
            top = (bid, book.bids.get(bid) if bid else None, ask, book.asks.get(ask) if ask else None)
            if top != self.last.get(market_id):
                self.last[market_id] = top
                stamp = msg.get("timestamp")
                self.write(market_id, int(time.time() * 1000),
                           int(stamp) if isinstance(stamp, (int, float)) else None, top)
        return lost

    def write(self, market_id: int, recv_ms: int, srv_ms: Optional[int], top: tuple) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(recv_ms / 1000))
        cur = self.files.get(market_id)
        if cur is None or cur[0] != day:
            if cur is not None:
                cur[1].close()
            path = self.out / day / f"{self.venue}.{self.names[market_id]}.csv"
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            f = path.open("a", buffering=1)  # line-buffered: a crash loses at most one row
            if new:
                f.write("recv_ms,srv_ms,bid,bid_sz,ask,ask_sz\n")
            cur = self.files[market_id] = (day, f)
        cells = ["" if v is None else repr(v) for v in top]
        cur[1].write(f"{recv_ms},{'' if srv_ms is None else srv_ms},{','.join(cells)}\n")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--venue", default="lighter")
    ap.add_argument("--symbols", default="SNDK", help="comma-separated Lighter tickers")
    ap.add_argument("--out", type=Path, default=ROOT / "logs" / "ticks")
    args = ap.parse_args()
    want = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
    async with aiohttp.ClientSession() as session:
        markets = [m for m in await discover_lighter(session, args.venue) if m.base in want]
    missing = want - {m.base for m in markets}
    if missing:
        raise SystemExit(f"not active on {args.venue}: {sorted(missing)}")
    log.info("recording %s on %s -> %s", sorted(want), args.venue, args.out)
    await TickFeed(args.venue, markets, args.out).run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
