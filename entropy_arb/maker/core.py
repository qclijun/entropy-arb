"""One market's core loop: fills -> ledger -> hedge -> decide -> lifecycle.

Inventory is only what the REST pull booked. A pushed fill counts toward the
hedge target at once as unconfirmed; it leaves that set when REST books it.
After `push_confirm_sec` without it, the order is queried: if the venue's
filled quantity exceeds what is booked, REST is just slow and we keep waiting;
otherwise the push is dropped and the target falls back to REST (REST wins).
"""
from __future__ import annotations

import os
import subprocess
from typing import Any, Callable, Dict, Optional, Tuple

from entropy_arb.maker.hedge import Hedger
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.lifecycle import Lifecycle
from entropy_arb.maker.strategy import Snapshot, decide
from entropy_arb.maker.venue import Fill, Venue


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
    def __init__(self, venue: Venue, hedge_venue: Venue, ledger: Ledger, cfg: Dict[str, Any],
                 clock: Callable[[], float]) -> None:
        self.venue, self.ledger, self.cfg, self.clock = venue, ledger, cfg, clock
        self.market = cfg["maker"]["market"]
        instance = cfg["maker"]["instance"]
        self.lifecycle = Lifecycle(venue, ledger, self.market, instance, clock, cfg["lifecycle"])
        self.hedger = Hedger(hedge_venue, ledger, cfg["hedge"]["market"], instance, clock,
                             cfg["hedge"]["slip_bps"])
        # shortcut: cursor lives in memory; ticket 04 restores it on restart
        self._cursor: Optional[str] = None
        self._unconfirmed: Dict[str, Tuple[Fill, float]] = {}  # fill id -> (pushed fill, received)
        venue.subscribe_fills(self._on_push)

    def _on_push(self, f: Fill) -> None:
        # shortcut: replay steps after every event; a live loop must also wake on this push
        if f.market == self.market and not self.ledger.has_fill(self.venue.name, f.fill_id):
            self._unconfirmed[f.fill_id] = (f, self.clock())
            self.ledger.append("fill_push", ts=self.clock(), market=self.market,
                               venue=self.venue.name, coid=f.coid, push_fill_id=f.fill_id,
                               side=f.side, qty=f.qty)

    async def _expire_pushes(self) -> None:
        now, window = self.clock(), self.cfg["hedge"]["push_confirm_sec"]
        for fid, (f, seen) in list(self._unconfirmed.items()):
            if now - seen <= window:
                continue
            st = await self.venue.query_order(f.coid)
            unbooked = (st.filled_qty if st else 0.0) - self.ledger.filled(self.venue.name, f.coid) \
                - sum(g.qty for gid, (g, _) in self._unconfirmed.items() if g.coid == f.coid and gid != fid)
            if unbooked >= f.qty - self.venue.meta(self.market).qty_step / 2:
                self._unconfirmed[fid] = (f, now)  # venue confirms the fill; REST lags
                continue
            del self._unconfirmed[fid]
            self.ledger.append("push_dropped", ts=now, market=self.market, venue=self.venue.name,
                               coid=f.coid, push_fill_id=fid)

    async def step(self) -> None:
        fills, self._cursor = await self.venue.fetch_fills(self.market, self._cursor)
        for f in fills:
            self._unconfirmed.pop(f.fill_id, None)
            if self.ledger.book_fill(self.venue.name, f):
                self.lifecycle.on_fill(f)
        await self._expire_pushes()
        exposure = self.ledger.inventory(self.market, self.venue.name) + sum(
            f.signed_qty for f, _ in self._unconfirmed.values())
        note = {"unconfirmed_fills": sorted(self._unconfirmed)} if self._unconfirmed else {}
        await self.hedger.step(-exposure, **note)
        snap = Snapshot(book=self.venue.book(self.market), meta=self.venue.meta(self.market),
                        now=self.clock(), position=self.ledger.inventory(self.market, self.venue.name),
                        resting=self.lifecycle.resting())
        await self.lifecycle.apply(decide(snap, self.cfg["quote"]))
