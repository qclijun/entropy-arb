"""One market's core loop: pull fills -> ledger -> decide -> lifecycle."""
from __future__ import annotations

import os
import subprocess
from typing import Any, Callable, Dict, Optional

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.lifecycle import Lifecycle
from entropy_arb.maker.strategy import decide
from entropy_arb.maker.venue import Venue


def git_commit() -> str:
    """HEAD of the repo holding this code, suffixed `-dirty` when the tree has edits."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", here, *args], capture_output=True, text=True,
                                  check=True).stdout.strip()
        return git("rev-parse", "HEAD") + ("-dirty" if git("status", "--porcelain") else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def record_run(ledger: Ledger, ts: float, cfg: Dict[str, Any], cfg_hash: str) -> None:
    ledger.append("run", ts=ts, instance=cfg["maker"]["instance"], config_hash=cfg_hash,
                  commit=git_commit())


class Core:
    def __init__(self, venue: Venue, ledger: Ledger, cfg: Dict[str, Any],
                 clock: Callable[[], float]) -> None:
        self.venue, self.ledger, self.cfg = venue, ledger, cfg
        self.market = cfg["maker"]["market"]
        self.lifecycle = Lifecycle(venue, ledger, self.market, cfg["maker"]["instance"], clock)
        # shortcut: cursor lives in memory; ticket 04 restores it on restart
        self._cursor: Optional[str] = None

    async def step(self) -> None:
        fills, self._cursor = await self.venue.fetch_fills(self.market, self._cursor)
        for f in fills:
            if self.ledger.append("fill", ts=f.ts, market=self.market, venue=self.venue.name,
                                  coid=f.coid, fill_id=f.fill_id, side=f.side, px=f.px, qty=f.qty):
                self.lifecycle.on_fill(f)
        book = self.venue.book(self.market)
        await self.lifecycle.apply(decide(book, self.venue.meta(self.market), self.cfg["quote"]))
