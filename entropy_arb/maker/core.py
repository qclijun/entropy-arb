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
nothing, hedges included. Level changes go to the ledger with their trigger value; L2 and above are alerted,
L1 activations too (at most once per trigger per 10 min).

Weekend window (spec 4), when given: quote only between its open and close.
At the close cancel everything, then confirm all orders terminal, a clean
reconcile after the close and net exposure inside the hedge dead zone. At
the Sunday 19:45 check, net exposure above the alarm, an unknown price, or
any non-terminal order (quote, hedge or unwind IOC) is L3. From Sunday 00:00
ET to the next trading day's open the close target always matches the hedge
leg: no Ondo taker close of hedged inventory on a thin Sunday book. An
ineligible weekend never opens.

Monday unwind (spec 6.2) on the weekend's trading day: from 09:30 ET one
reduce-only post-only order for the whole position on the reducing side
(paused under L1+, like any quote); from `t_unwind_deadline` the close target
is 0 and the reduce-only IOC executor works it whatever the level below HALT;
at the 16:00 ET close what is left is a `carry_over` event plus an alert, and
it counts toward the next weekend's position cap through the ledger.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Set, Tuple

from entropy_arb.book import OrderBook
from entropy_arb.maker.batch_view import BatchView, BatchViewTracker, OrderState
from entropy_arb.maker.hedge import Hedger
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.lifecycle import CANCEL_PENDING, LIVE, PARTIAL, Lifecycle
from entropy_arb.maker.loss import Leg, Loss, LossTracker
from entropy_arb.maker.risk import HALT, L1, L2, L3, NAMES, Change, Observation, RiskGate

L1_ALERT_GAP_SEC = 600.0
from entropy_arb.maker.strategy import Desired, Snapshot, _others, book_stale, decide, decide_unwind
from entropy_arb.maker.venue import Fill, Venue, VenueError
from entropy_arb.maker.corporate import SETTLEMENT, CorporateWatch
from entropy_arb.maker.window import BoostWindow, Weekend

log = logging.getLogger("maker.core")


def _book_microprice(book: OrderBook) -> Optional[float]:
    bid, ask = book.best_bid(), book.best_ask()
    if bid is None or ask is None:
        return None
    bsz, asz = book.bids.get(bid, 0.0), book.asks.get(ask, 0.0)
    tot = bsz + asz
    return (bid * asz + ask * bsz) / tot if tot > 0 else (bid + ask) / 2.0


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
    def __init__(self, msg: str, deviation: float = 0.0, tol: float = 0.0) -> None:
        super().__init__(msg)
        self.deviation = deviation
        self.tol = tol


def record_run(ledger: Ledger, ts: float, cfg: Dict[str, Any], cfg_hash: str) -> None:
    ledger.append("run", ts=ts, instance=cfg["maker"]["instance"], config_hash=cfg_hash,
                  commit=git_commit())


def latched_risk(ledger: Ledger) -> List[Dict[str, Any]]:
    """L2 / L3 / HALT entries after the last human acknowledgement."""
    out: List[Dict[str, Any]] = []
    for e in ledger.events():
        if e["kind"] == "risk_ack":
            out = []
        elif e["kind"] == "risk_level" and e["active"] and e["level"] in (NAMES[L2], NAMES[L3], NAMES[HALT]):
            out.append(e)
    return out


class Core:
    def __init__(self, venue: Venue, hedge_venue: Venue, ledger: Ledger, cfg: Dict[str, Any],
                 clock: Callable[[], float],
                 alert: Optional[Callable[[str], Awaitable[None]]] = None,
                 weekend: Optional[Weekend] = None,
                 decider: Callable[[Snapshot, Mapping[str, Any]], Desired] = decide,
                 order_chain: bool = False,
                 boost_window: Optional[BoostWindow] = None,
                 loss_period: Optional[str] = None,
                 campaign_id: Optional[str] = None,
                 reduce_only_mode: Optional[bool] = None,
                 corporate: Optional[CorporateWatch] = None,
                 passive_pull_sec: float = 0.0) -> None:
        self.venue, self.hedge_venue = venue, hedge_venue
        self.ledger, self.cfg, self.clock = ledger, cfg, clock
        self.market = cfg["maker"]["market"]
        self._decider = decider
        self._order_chain = order_chain
        self._reduce_only_mode = order_chain if reduce_only_mode is None else reduce_only_mode
        self.boost_window = boost_window
        self.corporate = corporate  # SPY: no calendar -> no opening
        self._corp_block: Optional[str] = None  # last logged opening block
        self._hedge_pulled = False  # the corporate check already pulled RH fills this step
        self._passive_mult = float(cfg["core"].get("passive_multiplier", 1.0))
        self._hedge_mult = float(cfg["core"].get("hedge_multiplier", 1.0))
        instance = cfg["maker"]["instance"]
        self.lifecycle = Lifecycle(venue, ledger, self.market, instance, clock, cfg["lifecycle"],
                                   order_chain=order_chain)
        hedge_unknown_sec = float(cfg["hedge"].get("unknown_settle_sec", cfg["lifecycle"]["unknown_window_sec"]))
        self.hedger = Hedger(
            hedge_venue, ledger, cfg["hedge"]["market"], instance, clock,
            cfg["hedge"]["slip_bps"], hedge_unknown_sec,
            reconcile_on_lost=self._reduce_only_mode,
            dynamic_reduce_only=self._reduce_only_mode,
            max_slip_bps=cfg["hedge"].get("max_slip_bps"),  # SPY schema has none: mid +/- slip
            idle_sync_sec=float(cfg["hedge"].get("idle_sync_sec", 0.0)),
            book_pushes=bool(cfg["hedge"].get("book_ws_fills", False)),
            band_usd=float(cfg["hedge"].get("band_usd", 0.0)),
        )
        self._direct_push_hedge = bool(cfg["hedge"].get("direct_push_hedge", False))
        self._hedge_lock = asyncio.Lock()
        self._push_hedge_task: Optional[asyncio.Task[None]] = None
        self._push_hedge_dirty = False
        self._on_urgent: Optional[Callable[[], None]] = None
        self.unwinder = Hedger(venue, ledger, self.market, instance, clock,
                               cfg["hedge"]["unwind_slip_bps"], cfg["lifecycle"]["unknown_window_sec"],
                               reduce_only=True, tag="unwind", pull_fills=self._pull_fills)
        self._close_target: Optional[float] = None
        self.weekend = weekend
        self._window_refused = False
        self._closed_at: Optional[float] = None  # window close cancel went out
        self._close_ok = False
        self._check_done = False
        self._carry_done = False
        if weekend is not None:
            self._restore_window(weekend)
        self._cursor = ledger.last_cursor(venue.name, self.market)
        # step() pulls passive fills only on an unconfirmed push or this often; a pull every
        # step drew Ondo 429s once steps ran on every push (live 2026-12-05 15:03)
        self.passive_pull_sec = passive_pull_sec
        self._pulled_at = float("-inf")
        self._last_check: Optional[float] = None
        self._pending_deviation: Dict[str, float] = {}  # venue name -> deviation at the last check
        self._started = False
        self.gate = RiskGate(cfg["risk"], cfg["quote"]["t_stale_book_sec"],
                             reduce_only_mode=self._reduce_only_mode)
        exit_bps = cfg["loss"].get("arcus_exit_bps", cfg["loss"].get("ondo_exit_bps", 0.0))
        start_offset = cfg.get("window", {}).get("start_offset_sec", 0.0)
        eff_period = loss_period or ("taipei_daily" if self._reduce_only_mode else "weekly")
        eff_campaign = campaign_id or (instance if self._reduce_only_mode else None)
        self.loss = LossTracker(ledger, (
            Leg(venue.name, self.market, exit_bps, multiplier=self._passive_mult),
            Leg(hedge_venue.name, self.hedger.market, cfg["loss"]["hedge_exit_bps"],
                multiplier=self._hedge_mult),
        ), start_offset, period=eff_period, campaign_id=eff_campaign)
        self._disabled_logged = bool(ledger.events("strategy_disabled"))
        self._alert = alert
        self._l1_sent_at: Dict[str, float] = {}   # trigger -> last L1 push ts
        self._fast_tasks: Set[asyncio.Task] = set()  # fast_cancel sends in flight
        self._reconciled_at: Optional[float] = None
        self._margin: Dict[str, float] = {}
        self._cancelled_at_level = 0  # highest level whose account-wide cancel was sent
        self._unconfirmed: Dict[str, Tuple[Fill, float]] = {}  # fill id -> (pushed fill, received)
        self._seen_adjusts = len(ledger.events("reconcile_adjust"))
        self.batch_view: Optional[BatchView] = None
        self.batch_tracker: Optional[BatchViewTracker] = (
            BatchViewTracker(
                ledger, self.market, venue.name, hedge_venue.name, self.hedger.market, clock,
                multiplier=self._passive_mult,
                qty_tol=venue.meta(self.market).qty_step / 2,
                verify_every=int(cfg["core"].get("batch_verify_every", 10)),
            ) if order_chain else None
        )
        venue.subscribe_fills(self._on_push)

    def _order_state(self) -> OrderState:
        hedge_meta = self.hedge_venue.meta(self.hedger.market)
        return OrderState(
            passive_orders=self.lifecycle.order_states(),
            open_chain_sides=self.lifecycle.open_chain_sides(),
            passive_unconfirmed=bool(self._unconfirmed),
            passive_unwind_inflight=self.unwinder.has_unknown,
            hedge_inflight=self.hedger.has_unknown,
            hedge_position=self._hedge_pos(),
            hedge_min_qty=max(hedge_meta.min_qty, hedge_meta.qty_step / 2),
        )

    def _current_batch_id(self) -> Optional[str]:
        if self.batch_view is not None and self.batch_view.batch_id is not None:
            return self.batch_view.batch_id
        return self.lifecycle.active_batch_id()

    async def _cancel_for_level(self, level: int, now: float) -> None:
        if level >= L2 and self._cancelled_at_level < level \
                and await self._cancel_all(now, level=NAMES[level]):
            self._cancelled_at_level = level

    def set_urgent_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_urgent = cb

    def _can_hedge_now(self) -> bool:
        return (
            self._started
            and not self._corporate_tripped
            and self.gate.level < HALT
            and not (self.venue.in_liquidation() or self.hedge_venue.in_liquidation())
        )

    def _force_hedge(self, now: Optional[float] = None) -> bool:
        if self.gate.level >= L2:
            return True
        wk = self.weekend
        if wk is None:
            return False
        t = self.clock() if now is None else now
        return t >= wk.close_ts or wk.monday_ioc(t) or wk.monday_quotes(t)

    def _hedge_note(self) -> Dict[str, Any]:
        note: Dict[str, Any] = {}
        if self._unconfirmed:
            note["unconfirmed_fills"] = sorted(self._unconfirmed)
        if self.batch_tracker is not None:
            batch_id = self._current_batch_id()
            if batch_id is not None:
                note["batch_id"] = batch_id
        return note

    def _hedge_target(self) -> Optional[float]:
        if self._corporate_tripped:
            return None  # the RH leg is settling or gone: book only, never re-hedge it
        return -self._exposure() * (self._passive_mult / self._hedge_mult)

    async def _hedge_step_locked(self, target: Optional[float] = None, *, sync: bool,
                                 force: bool,
                                 target_fn: Optional[Callable[[], Optional[float]]] = None,
                                 **note: Any) -> None:
        async with self._hedge_lock:
            eff_target = target_fn() if target_fn is not None else target
            await self.hedger.step(eff_target, sync=sync, force=force, **note)

    async def _run_push_hedge(self) -> None:
        try:
            while self._push_hedge_dirty:
                self._push_hedge_dirty = False
                if not self._can_hedge_now():
                    return
                await self._hedge_step_locked(
                    sync=False, force=self._force_hedge(), target_fn=self._hedge_target,
                    **self._hedge_note(),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("direct push hedge failed; main step will retry")

    async def _run_fast_cancel(self, send: Awaitable[None]) -> None:
        try:
            await send
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("fast cancel failed; main step will retry")

    async def close_tasks(self) -> None:
        task = self._push_hedge_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._push_hedge_task = None
        for task in list(self._fast_tasks):
            task.cancel()
        await asyncio.gather(*self._fast_tasks, return_exceptions=True)

    def needs_urgent_step(self) -> bool:
        """True when a fill or book move demands action before min_step_sec elapses."""
        if self._unconfirmed or self.hedger.has_pushed_fills:
            return True
        if not (self._started and self.lifecycle.live and self.gate.level < L1):
            return False
        now = self.clock()
        if not self._in_window(now):
            return False
        qcfg = self.cfg["quote"]
        book = self.venue.book(self.market)
        if book_stale(book, now, qcfg):
            return False
        rest = self.lifecycle.resting()
        bids = _others(book.bids, rest.bid)
        asks = _others(book.asks, rest.ask)
        if bids and asks and max(bids) >= min(asks):
            return True
        no_fair, drops = self._drops_now(book)
        return no_fair or bool(drops)

    def _drops_now(self, book: OrderBook) -> Tuple[bool, List[Tuple[str, str, Dict[str, Any]]]]:
        """(fair needed but missing, [(side, 'touch' | 'guard', telemetry)]): live quotes the
        strategy drops at once, judged on the current books without waiting for a step."""
        qcfg = self.cfg["quote"]
        rest = self.lifecycle.resting()
        bids = _others(book.bids, rest.bid)
        asks = _others(book.asks, rest.ask)
        guard = qcfg.get("guard_cancel_bps") is not None
        fair_center = bool(qcfg.get("fair_center", False))
        hedge_book = self.hedge_venue.book(self.hedger.market)
        fair = self._fair(hedge_book) if (guard or fair_center) else None
        guard_cancel = float(qcfg.get("guard_cancel_bps") or 0.0)
        no_fair, drops = False, []
        for side, order in self.lifecycle.live.items():
            if order.state not in (LIVE, PARTIAL):
                continue
            buy = side == "buy"
            same = bids if buy else asks
            if not same:
                continue
            touch = max(same) if buy else min(same)
            if not (order.px < touch if buy else order.px > touch):
                drops.append((side, "touch", {"touch": touch, "book_ts": book.last_update_ts}))
                continue
            if guard or fair_center:
                if not fair:
                    no_fair = True
                    continue
                gap = (-1 if buy else 1) * (order.px - fair) / fair * 1e4
                if guard and gap < guard_cancel - 1e-9:
                    drops.append((side, "guard", {"fair": fair, "gap_bps": gap,
                                                  "book_ts": hedge_book.last_update_ts}))
        return no_fair, drops

    def fast_cancel(self) -> None:
        """Send the cancels the strategy would issue at once (guard, touch) straight from a book
        push, so they never queue behind the serial step's REST calls; the step finalises them."""
        if not (self._started and self.lifecycle.live and self.gate.level < HALT):
            return
        book = self.venue.book(self.market)
        if book_stale(book, self.clock(), self.cfg["quote"]):
            return
        for side, why, note in self._drops_now(book)[1]:
            send = self.lifecycle.fast_cancel(side, f"{why}_fast", **note)
            if send is not None:
                task = asyncio.get_running_loop().create_task(self._run_fast_cancel(send))
                self._fast_tasks.add(task)
                task.add_done_callback(self._fast_tasks.discard)

    def _on_push(self, f: Fill) -> None:
        # shortcut: replay steps after every event; a live loop must also wake on this push
        if f.market == self.market and not self.ledger.has_fill(self.venue.name, f.fill_id):
            self._unconfirmed[f.fill_id] = (f, self.clock())
            hedge_book = self.hedge_venue.book(self.hedger.market)
            self.ledger.append("fill_push", ts=self.clock(), market=self.market,
                               venue=self.venue.name, coid=f.coid, push_fill_id=f.fill_id,
                               side=f.side, qty=f.qty, px=f.px,  # hedge context: was it picked off?
                               ondo_mid=self.venue.book(self.market).mid(),
                               hedge_mid=hedge_book.mid(), fair=self._fair(hedge_book))
            if self._on_urgent is not None:
                self._on_urgent()
            if self._direct_push_hedge and self._can_hedge_now():
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return
                self._push_hedge_dirty = True
                if self._push_hedge_task is None or self._push_hedge_task.done():
                    self._push_hedge_task = loop.create_task(self._run_push_hedge())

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
            if self.ledger.book_fill(self.venue.name, f, **self.lifecycle.peek_fill_batch(f)):
                self.lifecycle.on_fill(f)
        if cursor != self._cursor:
            self.ledger.save_cursor(self.clock(), self.venue.name, self.market, cursor)
            self._cursor = cursor

    async def _reconcile(self, strict: bool) -> bool:
        """Compare venue positions with the ledger; True if an adjustment was booked."""
        default_tol = float(self.cfg["core"]["reconcile_tol"])
        tol_passive = float(self.cfg["core"].get("reconcile_tol_passive", default_tol))
        tol_hedge = float(self.cfg["core"].get("reconcile_tol_hedge", default_tol))
        strict_hedge = "reconcile_tol_hedge" in self.cfg["core"]
        now, adjusted, clean = self.clock(), False, True
        legs = ((self.venue, self.market, self.lifecycle.has_unknown or self.unwinder.has_unknown
                 or bool(self._unconfirmed), tol_passive, False),
                (self.hedge_venue, self.hedger.market, self.hedger.has_unknown, tol_hedge, strict_hedge))
        for venue, market, busy, tol, lt_only in legs:
            booked = self.ledger.inventory(market, venue.name)
            held = await venue.position(market)
            dev = held - booked
            if not strict:
                self._margin[venue.name] = await venue.margin_ratio()
            ok = abs(dev) < tol if lt_only else abs(dev) <= tol
            if ok or (busy and not strict):
                self._pending_deviation.pop(venue.name, None)
                clean = clean and ok
                continue
            clean = False
            if strict:
                self.ledger.append("startup_refused", ts=now, market=market, venue=venue.name,
                                   booked=booked, venue_position=held)
                raise StartupError(f"{venue.name} {market}: ledger {booked} vs venue {held}", dev, tol)
            if venue.name not in self._pending_deviation:  # first sighting: may be REST lag
                self._pending_deviation[venue.name] = dev
                continue
            del self._pending_deviation[venue.name]
            self.ledger.append("reconcile_adjust", ts=now, market=market, venue=venue.name,
                               source="periodic_reconcile", side="buy" if dev > 0 else "sell",
                               qty=abs(dev), deviation=dev, booked=booked, venue_position=held)
            self.ledger.append("alert", ts=now, market=market, venue=venue.name,
                               reason="reconcile_adjust", deviation=dev)
            if self._reduce_only_mode:
                await self._send(
                    f"[reconcile] {self.cfg['maker']['instance']} {venue.name} {market}: "
                    f"deviation {dev:+g} (booked {booked:g}, venue {held:g})",
                    now,
                )
            adjusted = True
        if clean:
            self._reconciled_at = now
            self.lifecycle.on_clean_reconcile()
        return adjusted

    def _latched(self) -> List[Dict[str, Any]]:
        """L2 / L3 / HALT entries after the last human acknowledgement."""
        return latched_risk(self.ledger)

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
        requested_ts = self.clock()
        await self.venue.cancel_all(self.market)
        self.ledger.book_cancel_all(market=self.market, venue=self.venue.name,
                                    requested_ts=requested_ts, ack_ts=self.clock())
        await self._pull_fills()
        await self.hedger.sync_fills()
        try:
            await self._reconcile(strict=True)
        except StartupError as e:
            tol = e.tol or self.cfg["core"]["reconcile_tol"]
            await self._report([self.gate.trip("startup_reconcile", abs(e.deviation), tol, self.clock())])
            raise
        if self.batch_tracker is not None:
            self.batch_view, _ = self.batch_tracker.refresh(self._order_state())
        self._seen_adjusts = len(self.ledger.events("reconcile_adjust"))
        self.ledger.append("startup_ok", ts=self.clock(), market=self.market, venue=self.venue.name)
        self._started = True

    async def step(self) -> None:
        if not self._started:
            raise StartupError("step() before a successful start()")
        if self._direct_push_hedge and self._unconfirmed and self._can_hedge_now():
            await self._hedge_step_locked(
                sync=False, force=self._force_hedge(), target_fn=self._hedge_target,
                **self._hedge_note(),
            )
        if self._unconfirmed or self.clock() - self._pulled_at >= self.passive_pull_sec:
            await self._pull_fills()  # booking only: never an order
            self._pulled_at = self.clock()
        if self.gate.level >= HALT:
            return
        await self._expire_pushes()
        adjusted = False
        now, wk = self.clock(), self.weekend
        if self.corporate is not None:
            await self._corporate_check(now)
        closing = wk is not None and now >= wk.close_ts
        forced = wk is not None and wk.monday_ioc(now)
        confirming = closing and not self._close_ok and wk is not None and now < wk.check_ts
        if self._last_check is None or self.gate.wants_reconcile or confirming \
                or now - self._last_check >= self.cfg["core"]["reconcile_sec"]:
            self._last_check = now
            adjusted = await self._reconcile(strict=False)
        exposure = self._exposure()
        ondo_book, hedge_book = self.venue.book(self.market), self.hedge_venue.book(self.hedger.market)
        loss = self.loss.snapshot(self.clock(), {
            (self.venue.name, self.market): ondo_book.mid(),
            (self.hedge_venue.name, self.hedger.market): hedge_book.mid()})
        await self._report(self.gate.evaluate(self._observe(exposure, loss, ondo_book, hedge_book)))
        if self.gate.disabled and not self._disabled_logged:
            self._disabled_logged = True
            self.ledger.append("strategy_disabled", ts=now, market=self.market,
                               total_loss=loss.total_loss,
                               limit=self.cfg["risk"].get("campaign_loss_limit_usd",
                                                          self.cfg["risk"].get("total_loss_usd")))
        level = self.gate.level
        await self._cancel_for_level(level, now)
        if closing and self._closed_at is None and await self._cancel_all(now, reason="window_close"):
            self._closed_at = now
            self.ledger.append("window_close", ts=now, market=self.market)
        if level >= HALT:
            return
        hold_unwind = self._reduce_only_mode and self.gate.hold_expired
        if (forced or hold_unwind) and self.lifecycle.live:
            await self.lifecycle.apply(Desired())  # the post-only quote gives way to the IOC
        if level >= L3 or forced or hold_unwind:
            await self._unwind()
            exposure = self._exposure()
        mismatch = False
        if self.batch_tracker is not None:
            self.batch_view, mismatch = self.batch_tracker.refresh(self._order_state())
            if mismatch:
                await self._report([self.gate.trip("batch_mismatch", 1.0, 0.0, now)])
                level = self.gate.level
                await self._cancel_for_level(level, now)
                adjusted = await self._reconcile(strict=False) or adjusted
                exposure = self._exposure()
        note = self._hedge_note()
        hedge_target = self._hedge_target()
        await self._hedge_step_locked(hedge_target, sync=not self._hedge_pulled,
                                      force=self._force_hedge(now), **note)
        self._hedge_pulled = False
        await self._alert_new_hedge_adjusts(now)
        pos = self.ledger.inventory(self.market, self.venue.name)
        if self.batch_tracker is not None:
            self.batch_view = self.batch_tracker.with_order_state(self._order_state())
            self.lifecycle.release_exited_chains(
                self.batch_view.side is None
                and not self.batch_view.waiting_exit_buy
                and not self.batch_view.waiting_exit_sell
            )
        boost_open = (self.boost_window.is_open(now) if self.boost_window is not None
                      else (None if self._reduce_only_mode else True))
        if self._reduce_only_mode:
            block = self.corporate.opening_block(now) if self.corporate is not None else "calendar_missing"
            if block != self._corp_block:
                self._corp_block = block
                self.ledger.append("corporate_block", ts=now, market=self.market, reason=block)
            if block is not None:
                boost_open = False  # same path as an empty sampled parameter: reduce only
        daily_lim = float(self.cfg["risk"].get("daily_loss_limit_usd",
                                               self.cfg["risk"].get("weekly_loss_usd", 0.0)))
        camp_lim = float(self.cfg["risk"].get("campaign_loss_limit_usd",
                                              self.cfg["risk"].get("total_loss_usd", 0.0)))
        snap = Snapshot(
            book=self.venue.book(self.market), meta=self.venue.meta(self.market),
            now=self.clock(), position=pos, resting=self.lifecycle.resting(),
            chain_remaining=self.lifecycle.chain_remainings() if self._order_chain else None,
            batch_view=self.batch_view,
            hedge_book=hedge_book if self._reduce_only_mode else None,
            hedge_meta=self.hedge_venue.meta(self.hedger.market) if self._reduce_only_mode else None,
            risk_level=level,
            daily_budget_left=max(0.0, daily_lim - loss.daily_loss) if self._reduce_only_mode else None,
            campaign_budget_left=max(0.0, camp_lim - loss.campaign_loss) if self._reduce_only_mode else None,
            boost_window_open=boost_open,
            valuation_known=loss.valuation_known,
            fair=self._fair(hedge_book),
        )
        await self.lifecycle.apply(
            Desired() if (adjusted or mismatch or hold_unwind) else self._desired(snap, level, now)
        )
        if self._closed_at is not None and not self._close_ok:
            self._confirm_close(now)
        if wk is not None and now >= wk.check_ts and not self._check_done:
            await self._window_check(now)  # after this step's cancels; L3 acts from the next step
        if wk is not None and now >= wk.cash_close_ts and not self._carry_done:
            await self._carry_over(now)

    def _fair(self, hedge_book: OrderBook) -> Optional[float]:
        """The leading hedge-venue mid moved onto the passive venue's level (basis median)."""
        basis = self.gate.basis_median()
        if basis is None or book_stale(hedge_book, self.clock(), self.cfg["quote"]):
            return None
        if self.cfg["quote"].get("fair_source") == "microprice":
            ref = _book_microprice(hedge_book)
        else:
            ref = hedge_book.mid()
        return ref * (1 + basis / 1e4) if ref else None

    def _strategy_cfg(self) -> Dict[str, Any]:
        if not self._reduce_only_mode:
            return {**self.cfg["quote"], "t_min_rest_sec": self.cfg["lifecycle"]["t_min_rest_sec"]}
        r, l = self.cfg["risk"], self.cfg["loss"]
        return {
            **self.cfg["quote"],
            "max_opening_wear_usd": r.get("max_opening_wear_usd"),
            "max_batch_hold_sec": r.get("max_batch_hold_sec"),
            "vol_1m_bps": r.get("vol_1m_bps"),
            "basis_dev_bps": r.get("basis_dev_bps"),
            "min_reprice_bps": self.cfg["lifecycle"].get("min_reprice_bps"),
            "t_min_rest_sec": self.cfg["lifecycle"].get("t_min_rest_sec"),
            "arcus_maker_fee_bps": l.get("arcus_maker_fee_bps"),
            "arcus_taker_fee_bps": l.get("arcus_exit_bps"),
            "rh_taker_fee_bps": l.get("hedge_exit_bps"),
            "passive_multiplier": self._passive_mult,
            "hedge_multiplier": self._hedge_mult,
        }

    def _desired(self, snap: Snapshot, level: int, now: float) -> Desired:
        wk = self.weekend
        if level >= L1 or self.disabled:
            why = f"risk_{NAMES[level]}" if level >= L1 else "disabled"
            return Desired(why={"buy": why, "sell": why})
        if self._in_window(now):
            return self._decider(snap, self._strategy_cfg())
        if wk is not None and wk.monday_quotes(now) and self.hedger.tradable:
            return decide_unwind(snap, self.cfg["quote"])  # Lighter must be able to follow
        return Desired()

    async def manual_cancel_all(self, reason: str = "manual") -> bool:
        """Operator-initiated cancel-all; runs even under HALT and outranks all other calls."""
        now = self.clock()
        try:
            manual = getattr(self.venue, "manual_cancel_all", None)
            if manual is not None:
                await manual(self.market)
            else:
                await self.venue.cancel_all(self.market)
        except VenueError as e:
            self.ledger.append("venue_error", ts=now, market=self.market, venue=self.venue.name,
                               call="manual_cancel_all", error=str(e))
            return False
        self.ledger.book_cancel_all(market=self.market, venue=self.venue.name,
                                    requested_ts=now, ack_ts=self.clock(), manual=True, reason=reason)
        return True

    def _restore_window(self, wk: Weekend) -> None:
        """A restart mid-weekend picks up what this weekend already did."""
        for e in self.ledger.events():
            if e["ts"] < wk.close_ts:
                continue
            if e["kind"] == "window_close":
                self._closed_at = e["ts"]
            elif e["kind"] == "window_closed_ok":
                self._close_ok = True
            elif e["kind"] == "window_check":
                self._check_done = True
            elif e["kind"] == "carry_over":
                self._carry_done = True

    async def _carry_over(self, now: float) -> None:
        """Monday close: whatever the unwind left stays (still hedged) until next weekend."""
        if self.unwinder.has_unknown:
            return  # the last IOC's outcome decides what is left
        self._carry_done = True
        pos, meta = self.ledger.inventory(self.market, self.venue.name), self.venue.meta(self.market)
        px = self.venue.book(self.market).mid() or self._hedge_mid()
        if abs(pos) < meta.qty_step / 2 or (px is not None and abs(pos) * px < meta.min_notional):
            return  # flat, or dust below the minimum order that nothing could close
        hedge = self._hedge_pos()
        self.ledger.append("carry_over", ts=now, market=self.market, position=round(pos, 9),
                           hedge_position=round(hedge, 9))
        await self._send(f"[carry] {self.cfg['maker']['instance']} {self.market}: {pos:g} left after "
                         f"the Monday unwind, carried to next weekend (hedge {hedge:g})", now)

    async def _cancel_all(self, now: float, **data: Any) -> bool:
        """Account-wide cancel; False (retried next step) if it did not go out."""
        requested_ts = self.clock()
        try:
            await self.venue.cancel_all(self.market)
        except VenueError as e:  # per-order cancels still run in apply()
            self.ledger.append("venue_error", ts=now, market=self.market, venue=self.venue.name,
                               call="cancel_all", error=str(e))
            return False
        self.ledger.book_cancel_all(market=self.market, venue=self.venue.name,
                                    requested_ts=requested_ts, ack_ts=self.clock(), **data)
        return True

    def _in_window(self, now: float) -> bool:
        wk = self.weekend
        return not self._window_refused and (wk is None or wk.open_ts <= now < wk.close_ts)

    async def refuse_window(self, reason: str) -> None:
        """This weekend stays closed (eligibility failed): log, alert, never quote."""
        self._window_refused = True
        now = self.clock()
        self.ledger.append("window_refused", ts=now, market=self.market, reason=reason)
        await self._send(f"[window] {self.cfg['maker']['instance']} {self.market}: "
                         f"weekend not opened: {reason}", now)

    @property
    def _corporate_tripped(self) -> bool:
        return ("corporate_event", L3) in self.gate.active()

    def _held(self) -> bool:
        return (abs(self.ledger.inventory(self.market, self.venue.name))
                >= self.venue.meta(self.market).qty_step / 2
                or abs(self._hedge_pos()) >= self.hedge_venue.meta(self.hedger.market).qty_step / 2)

    def _settled_this_batch(self) -> bool:
        """A settlement fill stamped inside the current batch (it may predate this step)."""
        first = self.batch_view.first_fill_ts if self.batch_view is not None else None
        if first is None:
            return False
        return any(e.get("venue") == self.hedge_venue.name
                   and e.get("market") == self.hedger.market
                   and e.get("coid") == SETTLEMENT
                   and float(e["ts"]) >= first - 1e-6
                   for e in self.ledger.events("fill"))

    async def _corporate_check(self, now: float) -> None:
        """Refresh the calendar, rescale Arcus splits, latch L3 on a cross-event."""
        assert self.corporate is not None
        await self.hedger.sync_fills()  # a settlement fill must be seen before the hedger acts
        self._hedge_pulled = True
        await self.corporate.refresh(now)
        reason = None
        for a in self.corporate.new_splits(now):
            assert a.ratio is not None and a.split_ts is not None
            pre, post_fills = self._split_basis(a.split_ts)
            if abs(pre) < self.venue.meta(self.market).qty_step / 2:
                continue
            reason = f"arcus_split:{a.id}"  # applied while holding: a cross-event by itself
            pos = self.ledger.inventory(self.market, self.venue.name)
            # target = old shares x ratio + fills since (already new units); a periodic
            # reconcile may have absorbed part of the jump, so book only what is left
            delta = pre * a.ratio + post_fills - pos
            # qty-only event: no cash flow, so no PnL (price / ratio comes with the venue's mark)
            self.ledger.append("reconcile_adjust", ts=now, market=self.market, venue=self.venue.name,
                               source="arcus_split", action_id=a.id, version=a.version,
                               ratio=a.ratio, side="buy" if delta >= 0 else "sell", qty=abs(delta),
                               deviation=delta, booked=pos, venue_position=pos * a.ratio,
                               hedge_market=self.hedger.market)
        reason = self.corporate.cross_event(self._held()) or reason
        if reason is None and self._held() and self._settled_this_batch():
            # RH settled under us; the status poll lags, and after a restart the fill is
            # already booked by the startup pull, so the fill itself is what we look for.
            reason = "rh_settlement_fill"
        if reason is not None and not self._corporate_tripped:
            await self._report([self.gate.trip("corporate_event", 1.0, 0.0, now)])
            self.ledger.append("corporate_event", ts=now, market=self.market, reason=reason,
                               rh_status=self.corporate.rh_status)

    def _split_basis(self, split_ts: float) -> Tuple[float, float]:
        """(position booked before the split, fills booked since) on the passive venue."""
        pre = post = 0.0
        for e in self.ledger.events():
            if e["kind"] not in ("fill", "reconcile_adjust") or e.get("venue") != self.venue.name \
                    or e.get("market") != self.market:
                continue
            q = float(e["qty"]) * (1 if e["side"] == "buy" else -1)
            if float(e["ts"]) < split_ts:
                pre += q
            elif e["kind"] == "fill":
                post += q
        return pre, post

    def _split_factor(self) -> float:
        """Arcus shares per RH share from splits booked while this RH market held a leg."""
        # shortcut: keyed on the hedge market name; a reviewed new RH market id must get a new
        # name in config (decision 12), otherwise old split factors would carry over
        factor = 1.0
        for e in self.ledger.events("reconcile_adjust"):
            if e.get("source") == "arcus_split" and e.get("hedge_market") == self.hedger.market:
                factor *= float(e["ratio"])
        return factor

    def _hedge_pos(self) -> float:
        return self.ledger.inventory(self.hedger.market, self.hedge_venue.name)

    def _net_qty(self) -> float:
        return self._exposure() + self._hedge_pos()

    def _hedge_mid(self) -> Optional[float]:
        return self.hedge_venue.book(self.hedger.market).mid()

    def _live_orders(self) -> bool:
        """Any order not yet terminal: a quote, or a hedge / unwind IOC still unknown."""
        return bool(self.lifecycle.live) or self.hedger.has_unknown or self.unwinder.has_unknown

    def _confirm_close(self, now: float) -> None:
        """Window closed cleanly: nothing live, REST-confirmed after the close, flat."""
        net, meta, mid = self._net_qty(), self.hedge_venue.meta(self.hedger.market), self._hedge_mid()
        flat = mid is not None and (abs(net) < meta.min_qty or abs(net) * mid < meta.min_notional)
        confirmed = self._reconciled_at is not None and self._closed_at is not None \
            and self._reconciled_at > self._closed_at
        if flat and not self._live_orders() and confirmed:
            self._close_ok = True
            self.ledger.append("window_closed_ok", ts=now, market=self.market, net_qty=net)

    async def _window_check(self, now: float) -> None:
        """Sunday 19:45 ET: net exposure above the alarm or a live order -> L3."""
        self._check_done = True
        px = self._hedge_mid() or self.venue.book(self.market).mid()
        net_usd = abs(self._net_qty()) * px if px else float("inf")  # no price: cannot pass
        live = self._live_orders()
        limit = self.cfg["risk"]["unhedged_alarm_usd"]
        ok = self._close_ok or not (net_usd > limit or live)
        self.ledger.append("window_check", ts=now, market=self.market, ok=ok, net_usd=net_usd,
                           live_orders=live, closed_ok=self._close_ok)
        if not ok:
            await self._report([self.gate.trip("weekend_close", net_usd, limit, now)])

    def _exposure(self) -> float:
        """Passive-venue position the hedge must offset: booked plus unconfirmed pushes."""
        return self.ledger.inventory(self.market, self.venue.name) + sum(
            f.signed_qty for f, _ in self._unconfirmed.values())

    async def _unwind(self) -> None:
        """Work the passive venue toward its close target; never past flat."""
        # the book's own age, not the gate's L1 (still cooling after the book is fresh again)
        if self._unconfirmed or self.lifecycle.live \
                or book_stale(self.venue.book(self.market), self.clock(), self.cfg["quote"]):
            return  # position, mid or a resting quote not settled yet: wait a step
        tradable = self.hedger.tradable
        sunday = self.weekend is not None and self.weekend.no_sunday_taker(self.clock())
        corp = self._corporate_tripped
        keep_hedged = sunday or not tradable or corp  # only shed the unhedged excess
        target = -self._hedge_pos() * (self._hedge_mult / self._passive_mult) if keep_hedged else 0.0
        if corp:
            target *= self._split_factor()  # Arcus shares were rescaled, the RH leg was not
        pos = self.ledger.inventory(self.market, self.venue.name)
        target = min(max(target, min(0.0, pos)), max(0.0, pos))  # only ever reduce
        if target != self._close_target:
            self._close_target = target
            self.ledger.append("close_target", ts=self.clock(), market=self.market,
                               venue=self.venue.name, target=target, position=pos,
                               hedge_tradable=tradable, keep_hedged=keep_hedged)
        await self.unwinder.step(target, close_target=target)

    @property
    def disabled(self) -> bool:
        """Cumulative loss limit hit: no new quotes; hedging and the unwind still run."""
        return self.gate.disabled

    def _observe(self, exposure: float, loss: Loss, ondo_book: OrderBook,
                 hedge_book: OrderBook) -> Observation:
        ondo_mid, hedge_mid = ondo_book.mid(), hedge_book.mid()
        px = hedge_mid or ondo_mid or 0.0
        unhedged = abs(exposure * self._passive_mult + self._hedge_pos() * self._hedge_mult)
        now = self.clock()
        hold_sec = (max(0.0, now - self.batch_view.first_fill_ts)
                    if (self.batch_view and self.batch_view.first_fill_ts is not None) else 0.0)
        has_pos = abs(self.ledger.inventory(self.market, self.venue.name)) >= self.venue.meta(self.market).qty_step / 2
        # an event window opening is treated as reaching max_batch_hold_sec (decision 12)
        force_exit = has_pos and self.corporate is not None and self.corporate.exit_window(now)
        return Observation(
            now=now, ondo_book_ts=ondo_book.alive_ts, ondo_mid=ondo_mid, hedge_mid=hedge_mid,
            ondo_down_since=self.venue.disconnected_at(),
            hedge_down_since=self.hedge_venue.disconnected_at(),
            reconciled_at=self._reconciled_at,
            errors={self.venue.name: max(self.lifecycle.errors, self.unwinder.errors),
                    self.hedge_venue.name: self.hedger.errors},
            unhedged_usd=unhedged * px, margin=dict(self._margin),
            liquidating=self.venue.in_liquidation() or self.hedge_venue.in_liquidation(),
            weekly_loss=loss.daily_loss if self._reduce_only_mode else loss.weekly_loss,
            total_loss=loss.campaign_loss if self._reduce_only_mode else loss.total_loss,
            passive_unknown_sec=self.lifecycle.oldest_unknown_age(),
            batch_hold_sec=hold_sec,
            has_position=has_pos,
            force_exit=force_exit)

    async def _alert_new_hedge_adjusts(self, now: float) -> None:
        if not self._reduce_only_mode:
            return
        adjusts = self.ledger.events("reconcile_adjust")
        new = adjusts[self._seen_adjusts:]
        self._seen_adjusts = len(adjusts)
        tol = float(self.cfg["core"].get("reconcile_tol_hedge", self.cfg["core"]["reconcile_tol"]))
        for e in new:
            if e.get("source") != "hedge_lost":
                continue
            dev = float(e.get("deviation") or 0.0)
            if abs(dev) < tol:
                continue
            self.ledger.append("alert", ts=now, market=self.hedger.market, venue=self.hedge_venue.name,
                               reason="reconcile_adjust", source="hedge_lost",
                               coid=e.get("coid"), deviation=dev)
            await self._send(
                f"[reconcile] {self.cfg['maker']['instance']} {self.hedge_venue.name} "
                f"{self.hedger.market}: hedge_lost deviation {dev:+g} "
                f"(booked {float(e.get('booked') or 0.0):g}, venue {float(e.get('venue_position') or 0.0):g})",
                now,
            )

    async def _report(self, changes: List[Change]) -> None:
        for c in changes:
            self.ledger.append("risk_level", ts=c.ts, market=self.market, trigger=c.trigger,
                               level=NAMES[c.level], active=c.active, value=c.value,
                               threshold=c.threshold, gate_level=NAMES[self.gate.level])
            # L1 (vol/basis) can flap: push its activation at most once per trigger per L1_ALERT_GAP_SEC
            l1 = c.active and c.level == L1 and c.ts - self._l1_sent_at.get(c.trigger, -1e18) >= L1_ALERT_GAP_SEC
            if l1:
                self._l1_sent_at[c.trigger] = c.ts
            if l1 or c.active and (c.level >= L2 or (self._reduce_only_mode and c.trigger == "weekly_loss")):
                await self._send(f"[{NAMES[c.level]}] {self.cfg['maker']['instance']} {self.market}: "
                                 f"{c.trigger} = {c.value:g} (limit {c.threshold:g})", c.ts)

    async def _send(self, text: str, ts: float) -> None:
        if not self._alert:
            return
        try:
            await self._alert(text)
        except Exception as e:  # an alert outage must never stop trading
            self.ledger.append("alert_failed", ts=ts, market=self.market, error=str(e))
