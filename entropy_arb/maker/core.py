"""One market's core loop: fills -> ledger -> hedge -> decide -> lifecycle.

Inventory is only what the REST pull booked. A pushed fill counts toward the
hedge target at once as unconfirmed; it leaves that set when REST books it.
After `push_confirm_sec` without it, the order is queried: if the venue's
filled quantity exceeds what is booked, REST is just slow and we keep waiting;
otherwise the push is dropped and the target falls back to REST (REST wins).

Every `reconcile_sec` both venues' positions are compared with the ledger. A
deviation beyond `reconcile_tol` seen on two checks in a row (skipped while that
venue has unknown orders or unconfirmed pushes) is booked as an explicit
`reconcile_adjust` event with an alert; that step quotes nothing and the hedge
target follows the venue's real position.

Startup: cancel every resting order on the passive venue, backfill fills from
the cursors saved in the ledger, then reconcile strictly; any deviation
refuses to start (and is a HALT). An L2 or HALT from an earlier run also
refuses to start until a human acknowledges it (`start(ack_risk=True)`).

Risk (spec 6.3): each step the gate sees books, streams, errors, unhedged
exposure, margin (polled with the reconcile) and liquidation flags. L1 quotes
nothing on this market; L2 cancels the account once and quotes nothing; both
keep hedging. L3 adds a close target for the passive venue, worked by a
reduce-only IOC executor before the hedge, which then follows it: 0 when the
hedge venue is tradable, else -(hedge venue booked position) so the hedged part
never turns into a naked reverse position. HALT cancels once and then sends
nothing, hedges included. Level changes go to the ledger with their trigger value; L2 and above are alerted.
"""
from __future__ import annotations

import os
import subprocess
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from entropy_arb.maker.hedge import Hedger
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.lifecycle import Lifecycle
from entropy_arb.maker.risk import HALT, L1, L2, L3, NAMES, Change, Observation, RiskGate
from entropy_arb.maker.strategy import Desired, Snapshot, decide
from entropy_arb.maker.venue import Fill, Venue, VenueError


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


class StartupError(RuntimeError):
    def __init__(self, msg: str, deviation: float = 0.0) -> None:
        super().__init__(msg)
        self.deviation = deviation


def record_run(ledger: Ledger, ts: float, cfg: Dict[str, Any], cfg_hash: str) -> None:
    ledger.append("run", ts=ts, instance=cfg["maker"]["instance"], config_hash=cfg_hash,
                  commit=git_commit())


class Core:
    def __init__(self, venue: Venue, hedge_venue: Venue, ledger: Ledger, cfg: Dict[str, Any],
                 clock: Callable[[], float],
                 alert: Optional[Callable[[str], Awaitable[None]]] = None) -> None:
        self.venue, self.hedge_venue = venue, hedge_venue
        self.ledger, self.cfg, self.clock = ledger, cfg, clock
        self.market = cfg["maker"]["market"]
        instance = cfg["maker"]["instance"]
        self.lifecycle = Lifecycle(venue, ledger, self.market, instance, clock, cfg["lifecycle"])
        self.hedger = Hedger(hedge_venue, ledger, cfg["hedge"]["market"], instance, clock,
                             cfg["hedge"]["slip_bps"], cfg["lifecycle"]["unknown_window_sec"])
        self.unwinder = Hedger(venue, ledger, self.market, instance, clock,
                               cfg["hedge"]["unwind_slip_bps"], cfg["lifecycle"]["unknown_window_sec"],
                               reduce_only=True, tag="unwind", pull_fills=self._pull_fills)
        self._close_target: Optional[float] = None
        self._cursor = ledger.last_cursor(venue.name, self.market)
        self._last_check: Optional[float] = None
        self._pending_deviation: Dict[str, float] = {}  # venue name -> deviation at the last check
        self._started = False
        self.gate = RiskGate(cfg["risk"], cfg["quote"]["t_stale_book_sec"])
        self._alert = alert
        self._reconciled_at: Optional[float] = None
        self._margin: Dict[str, float] = {}
        self._cancelled_at_level = 0  # highest level whose account-wide cancel was sent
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

    async def _pull_fills(self) -> None:
        fills, cursor = await self.venue.fetch_fills(self.market, self._cursor)
        for f in fills:
            self._unconfirmed.pop(f.fill_id, None)
            if self.ledger.book_fill(self.venue.name, f):
                self.lifecycle.on_fill(f)
        if cursor != self._cursor:
            self.ledger.save_cursor(self.clock(), self.venue.name, self.market, cursor)
            self._cursor = cursor

    async def _reconcile(self, strict: bool) -> bool:
        """Compare venue positions with the ledger; True if an adjustment was booked."""
        tol, now, adjusted, clean = self.cfg["core"]["reconcile_tol"], self.clock(), False, True
        legs = ((self.venue, self.market, self.lifecycle.has_unknown or self.unwinder.has_unknown
                 or bool(self._unconfirmed)),
                (self.hedge_venue, self.hedger.market, self.hedger.has_unknown))
        for venue, market, busy in legs:
            booked = self.ledger.inventory(market, venue.name)
            held = await venue.position(market)
            dev = held - booked
            if not strict:
                self._margin[venue.name] = await venue.margin_ratio()
            if abs(dev) <= tol or (busy and not strict):
                self._pending_deviation.pop(venue.name, None)
                clean = clean and abs(dev) <= tol
                continue
            clean = False
            if strict:
                self.ledger.append("startup_refused", ts=now, market=market, venue=venue.name,
                                   booked=booked, venue_position=held)
                raise StartupError(f"{venue.name} {market}: ledger {booked} vs venue {held}", dev)
            if venue.name not in self._pending_deviation:  # first sighting: may be REST lag
                self._pending_deviation[venue.name] = dev
                continue
            del self._pending_deviation[venue.name]
            self.ledger.append("reconcile_adjust", ts=now, market=market, venue=venue.name,
                               side="buy" if dev > 0 else "sell", qty=abs(dev),
                               booked=booked, venue_position=held)
            self.ledger.append("alert", ts=now, market=market, venue=venue.name,
                               reason="reconcile_adjust", deviation=dev)
            adjusted = True
        if clean:
            self._reconciled_at = now
        return adjusted

    def _latched(self) -> List[Dict[str, Any]]:
        """L2 / L3 / HALT entries after the last human acknowledgement."""
        out: List[Dict[str, Any]] = []
        for e in self.ledger.events():
            if e["kind"] == "risk_ack":
                out = []
            elif e["kind"] == "risk_level" and e["active"] and e["level"] in (NAMES[L2], NAMES[L3], NAMES[HALT]):
                out.append(e)
        return out

    async def start(self, ack_risk: bool = False) -> None:
        """Startup sequence; raises StartupError if the ledger disagrees with a venue,
        or if an earlier L2 / L3 / HALT has not been acknowledged by a human."""
        latched = self._latched()
        if latched and not ack_risk:
            raise StartupError("unacknowledged " + ", ".join(
                f"{e['level']} {e['trigger']}" for e in latched))
        if latched:
            self.ledger.append("risk_ack", ts=self.clock(), market=self.market,
                               cleared=[e["trigger"] for e in latched])
        # shortcut: assumes cancel_all is final on return; a real adapter must
        # confirm terminal states before quoting (ticket 12)
        await self.venue.cancel_all(self.market)
        self.ledger.append("cancel_all", ts=self.clock(), market=self.market, venue=self.venue.name)
        await self._pull_fills()
        await self.hedger.sync_fills()
        try:
            await self._reconcile(strict=True)
        except StartupError as e:
            await self._report([self.gate.halt("startup_reconcile", abs(e.deviation),
                                               self.cfg["core"]["reconcile_tol"], self.clock())])
            raise
        self.ledger.append("startup_ok", ts=self.clock(), market=self.market, venue=self.venue.name)
        self._started = True

    async def step(self) -> None:
        if not self._started:
            raise StartupError("step() before a successful start()")
        await self._pull_fills()  # booking only: never an order
        if self.gate.level >= HALT:
            return
        await self._expire_pushes()
        adjusted = False
        now = self.clock()
        if self._last_check is None or self.gate.wants_reconcile \
                or now - self._last_check >= self.cfg["core"]["reconcile_sec"]:
            self._last_check = now
            adjusted = await self._reconcile(strict=False)
        exposure = self._exposure()
        await self._report(self.gate.evaluate(self._observe(exposure)))
        level = self.gate.level
        if level >= L2 and self._cancelled_at_level < level:
            try:
                await self.venue.cancel_all(self.market)
                self._cancelled_at_level = level
                self.ledger.append("cancel_all", ts=now, market=self.market, venue=self.venue.name,
                                   level=NAMES[level])
            except VenueError as e:  # retried next step; per-order cancels still run below
                self.ledger.append("venue_error", ts=now, market=self.market, venue=self.venue.name,
                                   call="cancel_all", error=str(e))
        if level >= HALT:
            return
        if level >= L3:
            await self._unwind()
            exposure = self._exposure()
        note = {"unconfirmed_fills": sorted(self._unconfirmed)} if self._unconfirmed else {}
        await self.hedger.step(-exposure, **note)
        snap = Snapshot(book=self.venue.book(self.market), meta=self.venue.meta(self.market),
                        now=self.clock(), position=self.ledger.inventory(self.market, self.venue.name),
                        resting=self.lifecycle.resting())
        quiet = adjusted or level >= L1
        await self.lifecycle.apply(Desired() if quiet else decide(snap, self.cfg["quote"]))

    def _exposure(self) -> float:
        """Passive-venue position the hedge must offset: booked plus unconfirmed pushes."""
        return self.ledger.inventory(self.market, self.venue.name) + sum(
            f.signed_qty for f, _ in self._unconfirmed.values())

    async def _unwind(self) -> None:
        """Work the passive venue toward its close target; never past flat."""
        if self._unconfirmed or "stale_book" in dict(self.gate.active()):
            return  # booked position or mid is not to be trusted yet: wait a step
        tradable = self.hedger.tradable
        target = 0.0 if tradable else -self.ledger.inventory(self.hedger.market, self.hedge_venue.name)
        pos = self.ledger.inventory(self.market, self.venue.name)
        target = min(max(target, min(0.0, pos)), max(0.0, pos))  # only ever reduce
        if target != self._close_target:
            self._close_target = target
            self.ledger.append("close_target", ts=self.clock(), market=self.market,
                               venue=self.venue.name, target=target, position=pos,
                               hedge_tradable=tradable)
        await self.unwinder.step(target, close_target=target)

    def _observe(self, exposure: float) -> Observation:
        ondo_book, hedge_book = self.venue.book(self.market), self.hedge_venue.book(self.hedger.market)
        ondo_mid, hedge_mid = ondo_book.mid(), hedge_book.mid()
        px = hedge_mid or ondo_mid or 0.0
        unhedged = abs(exposure + self.ledger.inventory(self.hedger.market, self.hedge_venue.name))
        return Observation(
            now=self.clock(), ondo_book_ts=ondo_book.alive_ts, ondo_mid=ondo_mid, hedge_mid=hedge_mid,
            ondo_down_since=self.venue.disconnected_at(),
            hedge_down_since=self.hedge_venue.disconnected_at(),
            reconciled_at=self._reconciled_at,
            errors={self.venue.name: max(self.lifecycle.errors, self.unwinder.errors),
                    self.hedge_venue.name: self.hedger.errors},
            unhedged_usd=unhedged * px, margin=dict(self._margin),
            liquidating=self.venue.in_liquidation() or self.hedge_venue.in_liquidation())

    async def _report(self, changes: List[Change]) -> None:
        for c in changes:
            self.ledger.append("risk_level", ts=c.ts, market=self.market, trigger=c.trigger,
                               level=NAMES[c.level], active=c.active, value=c.value,
                               threshold=c.threshold, gate_level=NAMES[self.gate.level])
            if c.active and c.level >= L2 and self._alert:
                text = (f"[{NAMES[c.level]}] {self.cfg['maker']['instance']} {self.market}: "
                        f"{c.trigger} = {c.value:g} (limit {c.threshold:g})")
                try:
                    await self._alert(text)
                except Exception as e:  # an alert outage must never stop trading
                    self.ledger.append("alert_failed", ts=c.ts, market=self.market, error=str(e))
