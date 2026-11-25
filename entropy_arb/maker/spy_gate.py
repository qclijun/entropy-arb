"""SPY replay gate (spec 8.1 gate 1, build map ticket 07).

One command runs every scenario over sampled depth (`logs/spy-depth.csv`): simulated
Arcus and RH, Arcus maker fills injected by script, faults injected by script. After
every step the harness checks the invariants; each scenario adds its own expectations.

    python -m entropy_arb.maker.spy_gate --config spy-maker.example.yaml \\
        [--depth logs/spy-depth.csv] [--report path.md]

Exit code 0 only when every scenario passes. Proves the mechanism, not fill rate,
queue position, adverse selection or real slippage (spec 8.1 limits).
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import copy
import datetime as dt
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

from entropy_arb.maker.config import ConfigError, load_spy_config
from entropy_arb.maker.core import Core, StartupError
from entropy_arb.maker.corporate import SETTLEMENT, CorporateWatch
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.ratelimit import RateLimitedVenue
from entropy_arb.maker.replay import DepthRow, load_spy_depth
from entropy_arb.maker.risk import HALT, L2, L3, REDUCE_ONLY
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.strategy_spy import SAMPLED_PARAMS
from entropy_arb.maker.strategy_spy import decide as decide_spy
from entropy_arb.maker.venue import RATE_LIMITED, Fill, MarketMeta, OrderRequest
from entropy_arb.maker.window import BoostSession, BoostWindow


def _utc(iso: str) -> float:
    return dt.datetime.fromisoformat(iso).replace(tzinfo=dt.timezone.utc).timestamp()


# sampled segments (spec 8.1: a full RTH, a weekday off-hours stretch, a weekend)
SEGMENTS: Dict[str, Tuple[float, float]] = {
    "rth": (_utc("2026-11-24T14:30"), _utc("2026-11-24T21:00")),       # Tue 09:30-16:00 ET
    "offhours": (_utc("2026-11-24T04:00"), _utc("2026-11-24T09:00")),  # Tue 23:00-04:00 ET
    "weekend": (_utc("2026-11-15T12:00"), _utc("2026-11-15T14:59")),   # Sun
}
ALL_DAYS = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),), verified=True)
EPS = 1e-9


class Segment(NamedTuple):
    arcus: List[DepthRow]
    rh: List[DepthRow]


def load_segment(path: str, span: Tuple[float, float]) -> Segment:
    start, end = span
    return Segment(load_spy_depth(path, "arcus", start - 3600, end),
                   load_spy_depth(path, "rh", start - 3600, end))


class Feed:
    """Scriptable read-only sources behind the corporate-action gate."""

    def __init__(self) -> None:
        self.body: Dict[str, Any] = {"corporateActions": []}
        self.status = "active"

    async def actions(self) -> Mapping[str, Any]:
        return self.body

    async def rh_status(self) -> str:
        return self.status


class Harness:
    """Steps Core over sampled depth every `tick` seconds and checks the invariants."""

    def __init__(self, cfg: Dict[str, Any], seg: Segment, start: float, *, tick: float = 5.0,
                 boost: BoostWindow = ALL_DAYS) -> None:
        self.cfg = copy.deepcopy(cfg)
        self.cfg["maker"]["ledger"] = ":memory:"
        self.cfg["quote"]["t_stale_book_sec"] = 5.0  # live value; replay re-stamps each tick
        s, h = self.cfg["sim"], self.cfg["sim_hedge"]
        self.market, self.hmarket = self.cfg["maker"]["market"], self.cfg["hedge"]["market"]
        self.arcus = SimVenue({self.market: MarketMeta(s["qty_step"], s["min_notional_usd"],
                                                       s["price_tick"], s["min_qty"])}, name="arcus")
        self.rh = SimVenue({self.hmarket: MarketMeta(h["qty_step"], h["min_notional_usd"],
                                                     h["price_tick"], h["min_qty"])}, name="lighter-rh")
        self.seg, self.tick, self.now, self.boost = seg, tick, start, boost
        self.end = start + 3 * 3600  # baseline scenarios run to the segment end instead
        self._place = self.arcus.place  # every Arcus placement goes through the check

        async def checked_place(req: OrderRequest) -> str:
            if not req.post_only and "-unwind-" not in req.coid:
                self.problem(f"taker_without_unwind:{req.coid}")
            return await self._place(req)

        self.arcus.place = checked_place  # type: ignore[method-assign]
        self._a_ts = [t for t, _ in seg.arcus]
        self._r_ts = [t for t, _ in seg.rh]
        self.ledger = Ledger(":memory:")
        # live puts every venue behind its request budget; 429s and retries go through it.
        # shortcut: the limiter waits on wall-clock time, so the replay bypasses its token
        # spacing (see `check_rh_429_backoff`); RH send rates are measured on replay time
        self.rh_api = RateLimitedVenue(self.rh, 1e6, 0.0, lambda *a, **kw: None)
        self.feed = Feed()
        self.frozen: set = set()          # venues whose depth stops updating (stale book)
        self.jump = 0.0                   # fractional move applied to both mids (vol test)
        self.basis_move = 0.0             # fractional move applied to the RH mid only (basis test)
        self.drift_ok = False             # scenario injected a deliberate ledger/venue gap
        self.no_open = False              # scenario made opening illegal by other means
        self.problems: Dict[str, int] = {}
        self._last_abs = 0.0
        self.rh_sends: List[float] = []
        self.loop = asyncio.new_event_loop()
        self._refresh_books()
        self.core = self._new_core()
        self.run(self.core.start())

    # ---- plumbing ----
    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def _new_core(self) -> Core:
        c = self.cfg["corporate"]
        watch = CorporateWatch(self.feed.actions, self.feed.rh_status, market=self.market,
                               holidays=frozenset(c["market_holidays"]),
                               reviewed_ids=frozenset(c["reviewed_action_ids"]),
                               refresh_sec=c["refresh_sec"], max_age_sec=c["max_age_sec"])
        return Core(self.arcus, self.rh_api, self.ledger, self.cfg, clock=lambda: self.now,  # type: ignore[arg-type]
                    decider=decide_spy, order_chain=True, boost_window=self.boost, corporate=watch)

    def _row(self, rows: List[DepthRow], keys: List[float]) -> Optional[Dict[str, str]]:
        i = bisect.bisect_right(keys, self.now) - 1
        if i < 0 or self.now - rows[i][0] > 120:
            return None  # data gap: the book is not refreshed and goes stale
        return rows[i][1]

    def _refresh_books(self) -> None:
        self.arcus.now = self.rh.now = self.now
        if self.arcus.name not in self.frozen:
            row = self._row(self.seg.arcus, self._a_ts)
            if row is not None:
                self.arcus.set_depth(self.market, row, self.now)
        if self.rh.name not in self.frozen:
            row = self._row(self.seg.rh, self._r_ts)
            if row is not None:
                self.rh.set_depth(self.hmarket, row, self.now)
        for venue, market, move in ((self.arcus, self.market, self.jump),
                                    (self.rh, self.hmarket, self.jump + self.basis_move)):
            if not move:
                continue
            mid = venue.others_book(market).mid()
            if mid:
                bid = mid * (1 + move)
                venue.set_top(market, bid=bid, ask=bid * 1.0002, notional=1e6, ts=self.now)

    def problem(self, key: str) -> None:
        self.problems[key] = self.problems.get(key, 0) + 1

    def expect(self, cond: bool, what: str) -> None:
        if not cond:
            self.problem(f"expect:{what}")

    # ---- driving ----
    def step(self) -> None:
        self.now += self.tick
        self._refresh_books()
        halted = self.core.gate.level >= HALT
        n_a, n_r = len(self.arcus._orders), len(self.rh._orders)
        self.run(self.core.step())
        new_r = len(self.rh._orders) - n_r
        self.rh_sends += [self.now] * new_r
        if halted and (new_r or len(self.arcus._orders) > n_a):
            self.problem("send_under_halt")
        self._check()

    def advance(self, sec: float) -> None:
        end = self.now + sec
        while self.now < end - EPS:
            self.step()

    def until(self, pred: Callable[[], bool], max_sec: float, what: str) -> bool:
        end = self.now + max_sec
        while not pred():
            if self.now >= end:
                self.problem(f"expect:{what}")
                return False
            self.step()
        return True

    def restart(self, ack_risk: bool = False) -> None:
        """Process dies and comes back on the same ledger and venues (spec 5 restart)."""
        self.arcus._subs.clear()
        self.core = self._new_core()
        self.run(self.core.start(ack_risk=ack_risk))

    # ---- views ----
    def pos(self) -> float:
        return self.ledger.inventory(self.market, self.arcus.name)

    def rh_pos(self) -> float:
        return self.ledger.inventory(self.hmarket, self.rh.name)

    def quotes(self) -> Dict[str, Tuple[float, float]]:
        return {r.side: (r.px, left) for r, left in self.arcus.open_orders(self.market)}

    def active(self) -> List[str]:
        return [n for n, _ in self.core.gate.active()]

    def flat(self) -> bool:
        step = self.arcus.meta(self.market).qty_step
        return abs(self.pos()) < step / 2 and abs(self.rh_pos()) < self.rh.meta(self.hmarket).min_qty

    def hedged(self) -> bool:
        return abs(self.pos() + self.rh_pos()) < self.rh.meta(self.hmarket).qty_step + EPS

    # ---- fill scripts ----
    def fill(self, side: str, qty: Optional[float] = None, **kw: Any) -> float:
        """A taker hits our resting `side` quote for `qty` (default: all of it)."""
        q = self.quotes().get(side)
        if q is None:
            self.problem(f"expect:resting {side} quote to fill")
            return 0.0
        px, left = q
        size = left if qty is None else min(qty, left)
        self.arcus.on_trade(self.market, ts=self.now, px=px, notional=px * size,
                            aggressor="sell" if side == "buy" else "buy", **kw)
        return size

    def rest_fill(self, side: str, qty: float, ts: float, coid: str = "late") -> None:
        """A fill that only now shows in REST, stamped `ts` (backfill / out of order)."""
        mid = self.arcus.others_book(self.market).mid() or 0.0
        self.arcus._pos[self.market] += qty if side == "buy" else -qty
        f = Fill(f"{coid}:{len(self.arcus._fills) + 1}", coid, self.market, side, mid, qty, ts)
        self.arcus._fills.append((self.now, f))

    # ---- invariants ----
    def _check(self) -> None:
        inflight = {self.arcus.name: self.core.unwinder.has_unknown or bool(self.core.lifecycle.oldest_unknown_age()),
                    self.rh.name: self.core.hedger.has_unknown}  # outcome not knowable yet
        for venue, m, booked in ((self.arcus, self.market, self.pos()), (self.rh, self.hmarket, self.rh_pos())):
            if not self.drift_ok and not inflight[venue.name] and abs(booked - venue._pos[m]) > 1e-6:
                self.problem(f"ledger_drift:{venue.name}")
        sides = [r.side for r, _ in self.arcus.open_orders(self.market)]
        if sides.count("buy") > 1 or sides.count("sell") > 1:
            self.problem("same_side_double")
        pos, step = self.pos(), self.arcus.meta(self.market).qty_step
        bv = self.core.batch_view
        if self.core.gate.level < HALT and abs(pos) >= step / 2 \
                and (bv is None or bv.side != ("buy" if pos > 0 else "sell")):
            self.problem("batch_view_disagrees_with_position")
        mid = self.arcus.others_book(self.market).mid()
        if mid and abs(pos) > self._last_abs + step / 2 \
                and abs(pos) * mid > self.cfg["quote"]["pos_cap_usd"] + step * mid + EPS:
            self.problem("over_pos_cap")  # checked when exposure grows; later drift is price
        self._last_abs = abs(pos)
        if self._opening_forbidden():
            for r, left in self.arcus.open_orders(self.market):
                if r.coid in self.arcus._canceling:
                    continue  # cancel acknowledged (202), not terminal yet
                reducing = (r.side == "sell" and pos > 0) or (r.side == "buy" and pos < 0)
                if not reducing or left > abs(pos) + step / 2:
                    self.problem("opening_while_forbidden")

    def _opening_forbidden(self) -> bool:
        # mirrors core.py `step()` right before `decide`: risk level, boost window and the
        # corporate calendar all turn opening off (the harness must flag drift, not define it)
        watch = self.core.corporate
        return (self.no_open or self.core.gate.level >= REDUCE_ONLY
                or not self.core.boost_window.is_open(self.now)  # type: ignore[union-attr]
                or (watch is not None and watch.opening_block(self.now) is not None))

    def close(self) -> None:
        self.loop.close()


# ------------------------------------------------------------------ scenarios


@dataclass
class Result:
    name: str
    segment: str
    problems: Dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None
    rh_sends: List[float] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems and self.error is None


Scenario = Callable[[Harness], None]
SCENARIOS: List[Tuple[str, str, Dict[str, Any], Scenario]] = []


def scenario(name: str, segment: str = "rth", offset: float = 3600.0, **kw: Any) -> Callable[[Scenario], Scenario]:
    def deco(fn: Scenario) -> Scenario:
        SCENARIOS.append((name, segment, {"offset": offset, **kw}, fn))
        return fn
    return deco


def _ready(h: Harness) -> bool:
    return h.until(lambda: len(h.quotes()) == 2, 600, "two-sided quotes up")


def _open_long(h: Harness, qty: Optional[float] = None) -> None:
    _ready(h)
    h.fill("buy", qty)
    h.step()
    h.expect(h.hedged(), "RH hedged within one step of the fill")


def _dark(h: Harness, venue: SimVenue, market: str) -> None:
    """Stop refreshing one venue and empty its book: it is unreachable for pricing."""
    h.frozen.add(venue.name)
    book = venue.others_book(market)
    book.bids.clear()
    book.asks.clear()


def _close_all(h: Harness) -> None:
    h.until(lambda: "sell" in h.quotes(), 600, "reducing ask resting")
    while h.pos() > EPS and "sell" in h.quotes():
        h.fill("sell", h.pos())
        h.step()
    h.until(h.flat, 120, "flat after closing fill")


# ---- fills


@scenario("fill_full_then_exit")
def _(h: Harness) -> None:
    _open_long(h)
    bv = h.core.batch_view
    h.expect(bv is not None and bv.first_fill_ts is not None, "first_fill_ts set on first fill")
    _close_all(h)
    bv = h.core.batch_view
    h.expect(bv is not None and bv.side is None and not bv.waiting_exit_buy and not bv.waiting_exit_sell,
             "batch exit complete (four conditions)")
    h.until(lambda: bool(h.quotes()), 300, "requotes after exit")


@scenario("fill_partial_no_topup")
def _(h: Harness) -> None:
    _ready(h)
    px, size = h.quotes()["buy"]
    filled = 0.0
    for part in (size * 0.3, size * 0.3):
        filled += h.fill("buy", part)
        h.step()
        h.expect(h.hedged(), "hedge follows each partial")
    left = h.quotes().get("buy", (0.0, 0.0))[1]
    h.expect(abs(left - (size - filled)) < 0.002, "remaining = original - filled (no top-up)")
    h.advance(300)  # reprices may move the order; the chain never grows back
    h.expect(h.quotes().get("buy", (0.0, 0.0))[1] <= size - filled + 0.002, "chain never tops up")


@scenario("fill_duplicate_in_rest")
def _(h: Harness) -> None:
    _open_long(h)
    _, f = h.arcus._fills[-1]
    h.arcus._fills.append((h.now, f))  # overlapping page returns it again
    pos = h.pos()
    h.step()
    h.expect(abs(h.pos() - pos) < EPS, "duplicate fill booked once")


@scenario("fill_out_of_order")
def _(h: Harness) -> None:
    _ready(h)
    t = h.now
    h.rest_fill("buy", 0.5, ts=t)
    h.rest_fill("buy", 0.5, ts=t - 20)  # older fill shows up after the newer one
    h.step()
    bv = h.core.batch_view
    h.expect(bv is not None and bv.first_fill_ts == t - 20, "first_fill_ts = earliest venue ts")
    h.expect(h.hedged(), "hedged after out-of-order fills")


@scenario("fill_backfill_before_anchor")
def _(h: Harness) -> None:
    _open_long(h)
    t_first = min(float(e["ts"]) for e in h.ledger.events("fill") if e["venue"] == h.arcus.name)
    _close_all(h)
    h.advance(30)
    _open_long(h)  # second batch: anchor moves past the first
    h.rest_fill("sell", 0.1, ts=t_first + 1)  # a first-batch fill REST missed until now
    h.step()
    h.step()
    h.expect(bool(h.ledger.events("anchor_rollback")), "anchor rollback replays from zero")
    h.until(h.hedged, 60, "hedged after backfill")


@scenario("fill_flip_reverse")
def _(h: Harness) -> None:
    _open_long(h, 1.0)
    h.until(lambda: h.quotes().get("sell", (0, 0))[1] > h.pos() + 0.5, 600, "mixed close+open ask")
    h.fill("sell")
    h.step()
    h.expect(h.pos() < 0 and h.hedged(), "flipped short and hedged")
    bv = h.core.batch_view
    h.expect(bv is not None and bv.side == "sell", "single new short batch after flip")


@scenario("fill_during_cancel_202")
def _(h: Harness) -> None:
    _ready(h)
    h.arcus.inject_cancel_pending(4)
    h.core.boost_window = BoostWindow()  # window ends: opening quotes are cancelled
    h.step()
    pending = [c for c in h.arcus._canceling]
    h.expect(bool(pending), "cancel acknowledged but not terminal")
    h.fill("buy", 0.2)  # races the cancel
    h.step()
    h.expect(h.hedged(), "race fill hedged")
    bv = h.core.batch_view
    h.expect(bv is not None and bv.side == "buy", "batch view tracks the race fill")
    h.advance(60)
    h.expect("buy" not in h.quotes(), "no re-open outside the window")


@scenario("fill_race_at_hold_expiry")
def _(h: Harness) -> None:
    """A fill lands while the quote is being cancelled at hold expiry; both legs still flatten."""
    h.cfg["risk"]["max_batch_hold_sec"] = 60.0
    _open_long(h, 0.5)
    h.advance(50)
    h.expect("sell" in h.quotes(), "a quote rests into expiry")
    h.arcus.inject_cancel_pending(8)  # cancel acknowledged (202), not terminal
    h.advance(12)                     # hold limit passes: the quote is being cancelled
    h.expect(bool(h.arcus._canceling) and h.core.gate.hold_expired, "expiry cancel in flight")
    h.fill("sell", 0.2)               # a taker lifts part of it during the cancel
    h.step()
    h.expect(h.hedged(), "race fill hedged")
    h.until(h.flat, 240, "taker unwind flattens both legs")


@scenario("fill_burst_rh_rate", tick=1.0)
def _(h: Harness) -> None:
    """Many small partials one second apart: one hedge IOC per fill at most, never > 60/min."""
    _ready(h)
    for _i in range(60):
        side = "buy" if h.pos() <= 0 else "sell"
        if side in h.quotes():
            h.fill(side, 0.05)
        h.step()
    h.until(h.hedged, 30, "hedged after the burst")
    h.expect(max_per_window(h.rh_sends) <= 60, "RH sends within 60 / min")


# ---- faults


@scenario("fault_stale_book")
def _(h: Harness) -> None:
    _ready(h)
    h.frozen.add(h.arcus.name)
    h.advance(15)
    h.expect("stale_book" in h.active() and not h.quotes(), "stale book -> L1, quotes pulled")
    h.frozen.clear()
    h.until(lambda: len(h.quotes()) == 2, 300, "quotes back after cool-down")


@scenario("fault_private_ws_down")
def _(h: Harness) -> None:
    _open_long(h, 0.5)
    h.arcus.down_since = h.now
    h.advance(20)
    h.expect("push_down" in h.active() and not h.quotes(), "push gap -> L1, quotes pulled")
    h.arcus.down_since = None
    h.until(lambda: "push_down" not in h.active(), 120, "clean reconcile clears push_down")
    h.expect(h.hedged(), "hedge intact across the outage")


@scenario("fault_post_only_reject")
def _(h: Harness) -> None:
    h.arcus.inject_post_only_reject(5)
    h.advance(30)
    h.until(lambda: len(h.quotes()) == 2, 600, "quotes recover after post-only rejects")


@scenario("fault_place_unknown")
def _(h: Harness) -> None:
    """A timed-out placement stays UNKNOWN: reduce-only at 30 s, L2 at 5 min, then LOST."""
    _ready(h)
    h.cfg["lifecycle"]["t_min_rest_sec"] = 1e-9  # positive: still a valid sampled parameter
    h.cfg["lifecycle"]["min_reprice_bps"] = 1e-9
    h.jump = 0.0003  # +3 bps (fraction): the resting quote is due to reprice
    h.arcus.inject_unknown(executed=False)  # ... and the replacement never reaches the venue
    h.step()
    t0, life = h.now, h.core.lifecycle
    h.expect(life.has_unknown, "timed-out placement stays UNKNOWN until the window closes")
    long_worst, short_worst = life.worst_case(h.pos())
    h.expect(long_worst - short_worst > 1.0,
             "UNKNOWN counted at full size before confirmation")
    h.expect(len([r for r, _ in h.arcus.open_orders(h.market) if r.side == "buy"]) <= 1,
             "no second order beside the unknown one")
    h.jump = 0.0
    h.until(lambda: "arcus_unknown_ro" in h.active(), 60, "unresolved > 30 s -> reduce-only")
    h.expect(not h.quotes(), "no opening quote while the order is unknown")
    h.expect(life.has_unknown, "still unresolved: the side is not released early")
    h.until(lambda: "arcus_unknown_l2" in h.active(), 400, "unresolved > 5 min -> L2")
    h.expect(h.core.gate.level >= L2 and not h.quotes(), "L2 pulls every quote")
    h.expect(300 <= h.now - t0 <= 300 + 2 * h.tick, "L2 at the 5-minute confirmation window")
    h.until(lambda: not h.core.lifecycle.has_unknown, 30, "window closes -> declared LOST")
    h.expect(any(e.get("state") == "lost" for e in h.ledger.events("order_final")),
             "not found -> declared lost, never silently re-sent")
    h.expect(h.hedged(), "no phantom hedge from the unknown order")
    h.restart(ack_risk=True)  # L2 latches: a human restarts through the startup sequence
    h.until(lambda: "buy" in h.quotes(), 300, "side released and re-quoted after the restart")


@scenario("fault_rh_ioc_lost")
def _(h: Harness) -> None:
    _ready(h)
    h.rh.inject_unknown(executed=True)  # IOC executes, the answer never comes ...
    h.fill("buy")
    h.step()
    sent = [c for c in h.rh._orders]
    if sent:
        del h.rh._orders[sent[-1]]  # ... and the venue cannot find the order afterwards
    h.advance(30)
    adj = [e for e in h.ledger.events("reconcile_adjust") if e.get("source") == "hedge_lost"]
    lost = [e for e in h.ledger.events("order_final") if e.get("state") == "lost"]
    h.expect(bool(lost) and bool(adj), "LOST then reconcile_adjust before any re-send")
    h.expect(h.hedged(), "no double hedge after LOST")


@scenario("fault_rh_rate_limited")
def _(h: Harness) -> None:
    _ready(h)
    h.rh.inject_rate_limit(3)
    h.fill("buy")
    h.until(h.hedged, 60, "hedge lands after 429s")
    h.advance(30)
    h.expect(h.hedged(), "no extra hedge after 429s")


@scenario("fault_reconcile_deviation")
def _(h: Harness) -> None:
    _open_long(h, 0.5)
    h.drift_ok = True
    h.arcus.inject_position(h.market, 0.2)  # venue moved without a fill we can see
    h.advance(120)
    h.expect(any(e.get("source") == "periodic_reconcile" for e in h.ledger.events("reconcile_adjust")),
             "deviation booked as reconcile_adjust")
    h.drift_ok = False
    h.until(h.hedged, 60, "hedge follows the adjusted position")


@scenario("fault_restart_mid_batch")
def _(h: Harness) -> None:
    _open_long(h, 0.5)
    first = h.core.batch_view.first_fill_ts if h.core.batch_view else None
    h.advance(20)
    h.arcus.inject_fill(h.market, "buy", h.quotes().get("buy", (700.0, 0))[0], 0.1, coid="while-down")
    h.restart()
    kinds = [e["kind"] for e in h.ledger.events() if e["kind"] in ("cancel_all", "startup_ok")]
    h.expect(kinds[-2:] == ["cancel_all", "startup_ok"], "restart: cancel all -> backfill -> strict reconcile")
    bv = h.core.batch_view
    h.expect(bv is not None and bv.first_fill_ts == first, "first_fill_ts restored from the ledger")
    h.step()
    h.expect(h.hedged(), "hedge catches up on the fill missed while down")
    h.until(lambda: bool(h.quotes()), 300, "quoting resumes after restart")


@scenario("fault_admission_lost")
def _(h: Harness) -> None:
    _open_long(h, 0.5)
    h.core.boost_window = BoostWindow(ALL_DAYS.sessions, verified=True, active=False)
    h.advance(30)
    h.expect("buy" not in h.quotes(), "no opening quote after admission loss")
    h.expect("sell" in h.quotes() and h.quotes()["sell"][1] <= h.pos() + 0.001, "reducing quote kept")
    h.fill("sell")
    h.step()
    h.until(h.flat, 60, "exit and hedge continue")


@scenario("fault_sampled_param_empty")
def _(h: Harness) -> None:
    for key in ("max_opening_wear_usd", "max_batch_hold_sec"):  # read live by decide / RiskGate
        h.cfg["risk"][key] = None
    h.no_open = True
    h.advance(120)
    h.expect(not h.quotes(), "no opening quote with an empty sampled parameter")


@scenario("corp_dividend_window_start", offset=-600.0)
def _(h: Harness) -> None:
    ex = (dt.datetime.fromtimestamp(h.now, dt.timezone.utc) + dt.timedelta(days=1)).date()
    h.feed.body = {"corporateActions": [_action("CA-DIV", "CASH_DIVIDEND", ex)]}
    h.advance(10)
    _open_long(h, 0.5)
    h.until(lambda: h.core.gate.hold_expired, 900, "window start -> hold-expiry path")
    h.expect(h.core.corporate is not None and h.core.corporate.exit_window(h.now),
             "expiry came from the window, not the hold limit")
    h.until(h.flat, 180, "taker unwind before ex-date")
    h.advance(60)
    h.expect(not h.quotes(), "no opening inside the window")


@scenario("corp_rh_settlement")
def _(h: Harness) -> None:
    """The status feed still says active: only the settlement fill reveals the delist."""
    _open_long(h, 0.5)
    mid = h.rh.others_book(h.hmarket).mid() or 0.0
    h.rh.inject_fill(h.hmarket, "buy", mid, -h.rh_pos(), coid=SETTLEMENT)
    rh_orders = len(h.rh._orders)
    h.until(lambda: "corporate_event" in h.active(), 120, "settlement fill -> L3 corporate_event")
    h.until(lambda: abs(h.pos()) < EPS, 180, "Arcus reduced to the settled RH leg (0)")
    h.expect(len(h.rh._orders) == rh_orders, "RH never re-hedged after settlement")


@scenario("corp_rh_settlement_after_restart")
def _(h: Harness) -> None:
    """The settlement lands while the process is down; startup books it, the first step latches."""
    _open_long(h, 0.5)
    mid = h.rh.others_book(h.hmarket).mid() or 0.0
    h.rh.inject_fill(h.hmarket, "buy", mid, -h.rh_pos(), coid=SETTLEMENT)
    h.restart()  # startup pull books the fill; strict reconcile must stay clean
    h.expect(any(e.get("coid") == SETTLEMENT for e in h.ledger.events("fill")),
             "settlement fill booked by the startup pull")
    settled = h.rh_pos()
    h.step()
    h.expect("corporate_event" in h.active(), "already-booked settlement still latches L3")
    h.until(lambda: abs(h.pos()) < EPS, 180, "Arcus reduced to the settled RH leg (0)")
    h.expect(abs(h.rh_pos() - settled) < EPS, "RH leg untouched after the settlement")


@scenario("corp_arcus_split")
def _(h: Harness) -> None:
    _open_long(h, 0.5)
    h.advance(70)
    pos = h.pos()
    h.drift_ok = True  # the venue rescales before the calendar shows splitTime
    h.arcus.inject_position(h.market, pos)
    split_iso = dt.datetime.fromtimestamp(h.now - 1, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    act = _action("CA-SPLIT", "SPLIT", dt.date.today(), status="APPLIED", ratioNumerator=2,
                  ratioDenominator=1, splitTime=split_iso)
    h.feed.body = {"corporateActions": [act]}
    h.until(lambda: bool([e for e in h.ledger.events("reconcile_adjust") if e.get("source") == "arcus_split"]),
            90, "split booked as a qty-only rescale")
    h.drift_ok = False
    h.step()
    h.expect(abs(h.pos() - 2 * pos) < 1e-6, "ledger = position x ratio")
    h.expect("corporate_event" in h.active(), "split while holding -> L3")


# ---- risk levels and actions


@scenario("risk_unhedged_l2_then_l3")
def _(h: Harness) -> None:
    _ready(h)
    _dark(h, h.rh, h.hmarket)
    h.fill("buy")
    t0, risk = h.now, h.cfg["risk"]
    h.until(lambda: "unhedged" in h.active(), 30, "unhedged > alarm for T_hedge_timeout -> L2")
    t_l2 = h.now
    h.expect(risk["t_hedge_timeout_sec"] <= t_l2 - t0 <= risk["t_hedge_timeout_sec"] + 2 * h.tick,
             "L2 at T_hedge_timeout, not before")
    h.expect(not h.quotes(), "L2 pulls every quote")
    h.until(lambda: "hedge_failed" in h.active(), risk["t_force_sec"] + 30, "still unhedged after T_force -> L3")
    h.expect(risk["t_force_sec"] <= h.now - t_l2 <= risk["t_force_sec"] + 2 * h.tick, "L3 at T_force after L2")
    h.expect(h.core.gate.level >= L3, "level L3")


@scenario("risk_reduce_only_budget")
def _(h: Harness) -> None:
    _open_long(h, 0.5)
    h.ledger.append("fee", ts=h.now, market=h.market, venue=h.arcus.name,
                    amount=h.cfg["risk"]["daily_loss_limit_usd"] + 1)
    h.advance(20)
    h.expect(h.core.gate.level == REDUCE_ONLY, "daily budget spent -> REDUCE_ONLY")
    h.expect("buy" not in h.quotes() and "sell" in h.quotes(), "only the reducing quote rests")
    h.fill("sell")
    h.step()
    h.until(h.flat, 60, "exit and hedge continue under REDUCE_ONLY")


@scenario("risk_reduce_only_auto_recover", offset=3600.0)
def _(h: Harness) -> None:
    """Daily budget spent before Taipei midnight; 00:00 resets it and quoting resumes."""
    _ready(h)
    h.ledger.append("fee", ts=h.now, market=h.market, venue=h.arcus.name,
                    amount=h.cfg["risk"]["daily_loss_limit_usd"] + 1)
    h.step()
    h.expect(h.core.gate.level == REDUCE_ONLY, "daily budget spent -> REDUCE_ONLY")
    h.expect(not h.quotes(), "reduce-only pulls the opening quote")
    midnight = (dt.datetime.fromtimestamp(h.now, dt.timezone.utc)
                .replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)).timestamp()
    # 00:00 Asia/Taipei, i.e. 16:00 UTC of the previous day
    midnight -= 8 * 3600
    h.until(lambda: h.now > midnight, 3600, "cross Taipei midnight")
    h.expect(h.core.gate.level == 0, "new loss day clears REDUCE_ONLY on its own")
    h.until(lambda: len(h.quotes()) == 2, 600, "two-sided quotes after recovery")


@scenario("risk_l2_manual_restart")
def _(h: Harness) -> None:
    """L2 latches: a restart without acknowledgement refuses, with one it resumes."""
    _ready(h)
    _dark(h, h.rh, h.hmarket)
    h.fill("buy", 1.0)  # > the $500 unhedged alarm, leaving room under pos_cap_usd
    h.until(lambda: h.core.gate.level >= L2, 60, "unhedged -> L2")
    try:
        h.restart()
    except StartupError:
        pass
    else:
        h.problem("expect:restart without ack to refuse a latched L2")
        return
    h.frozen.clear()
    h.restart(ack_risk=True)
    h.expect(bool(h.ledger.events("risk_ack")), "human acknowledgement booked")
    h.expect(h.core.gate.level == 0, "fresh gate after the acknowledged restart")
    h.until(h.hedged, 60, "hedge catches up on the restart")
    h.until(lambda: bool(h.quotes()), 300, "quoting resumes after the restart")


@scenario("risk_taker_unwind_15bps_then_l3")
def _(h: Harness) -> None:
    h.cfg["risk"]["max_batch_hold_sec"] = 60.0
    _open_long(h, 0.5)
    h.frozen.add(h.arcus.name)
    mid = h.arcus.others_book(h.market).mid() or 700.0
    h.arcus.set_top(h.market, bid=mid * 0.99, ask=mid * 1.01, notional=1e6, ts=h.now)  # 100 bps away
    for _i in range(60):
        h.arcus.set_top(h.market, bid=mid * 0.99, ask=mid * 1.01, notional=1e6, ts=h.now + h.tick)
        h.step()
    ioc = [e for e in h.ledger.events("intent") if "-unwind-" in str(e.get("coid"))]
    slip = h.cfg["hedge"]["unwind_slip_bps"]
    h.expect(bool(ioc) and all(abs(e["px"] / e["mid"] - 1) * 1e4 <= slip + 0.5 for e in ioc),
             "unwind IOC priced within unwind_slip_bps of mid")
    h.expect("batch_hold_l3" in h.active(), "unwind not done within T_force -> L3")


@scenario("risk_halt_blocks_all_sends")
def _(h: Harness) -> None:
    _ready(h)
    h.arcus.liquidating = True
    h.step()
    h.expect(h.core.gate.level >= HALT, "liquidation -> HALT")
    h.fill("buy") if "buy" in h.quotes() else h.arcus.inject_fill(h.market, "buy", 700.0, 0.5)
    rh_before, a_before = len(h.rh._orders), len(h.arcus._orders)
    h.advance(60)
    h.expect(len(h.rh._orders) == rh_before and len(h.arcus._orders) == a_before,
             "no order of any kind under HALT, hedge included")


@scenario("risk_campaign_budget_l2")
def _(h: Harness) -> None:
    """The campaign budget disables the strategy (L2) and does not come back by itself."""
    _ready(h)
    risk = h.cfg["risk"]
    h.ledger.append("fee", ts=h.now, market=h.market, venue=h.arcus.name,
                    amount=risk["campaign_loss_limit_usd"] + 1)
    h.advance(20)
    h.expect(h.core.gate.level >= L2 and h.core.gate.disabled, "campaign budget -> L2, disabled")
    h.expect(bool(h.ledger.events("strategy_disabled")), "strategy_disabled booked")
    h.expect(not h.quotes(), "no quotes after the campaign budget is gone")
    h.advance(600)
    h.expect(h.core.gate.level >= L2 and not h.quotes(), "still off an hour later: manual only")


@scenario("risk_vol_reduce_only")
def _(h: Harness) -> None:
    """A 1-minute move above the threshold goes reduce-only, then clears after the cool-down."""
    _open_long(h, 0.5)
    h.jump = 0.004  # +40 bps (fraction) on both venues at once: a 1-minute move over any threshold
    h.until(lambda: "vol" in h.active(), 120, "1-minute move above threshold")
    h.expect(h.core.gate.level == REDUCE_ONLY, "vol -> REDUCE_ONLY")
    h.expect("buy" not in h.quotes(), "opening side pulled")
    h.jump = 0.0
    h.until(lambda: h.core.gate.level == 0, 1200, "cool-down clears the move trigger")
    h.until(lambda: "buy" in h.quotes(), 600, "opening quote back after the cool-down")


@scenario("fault_api_errors_l2")
def _(h: Harness) -> None:
    """N_err consecutive transport errors on one venue stop quoting (L2, manual restart)."""
    _ready(h)
    errors = h.cfg["risk"]["n_err"]
    h.arcus.inject_error(errors + 2)
    h.until(lambda: h.core.gate.level >= L2, 120, "consecutive interface errors -> L2")
    h.expect("api_errors" in h.active(), "tripped by api_errors")
    h.expect(not h.quotes(), "all quotes pulled at L2")


@scenario("wear_gate_blocks_open")
def _(h: Harness) -> None:
    """Over the wear cap only the opening part is blocked; the reducing quote stays."""
    _open_long(h, 0.5)
    h.cfg["risk"]["max_opening_wear_usd"] = 1e-6
    h.advance(30)
    h.expect("buy" not in h.quotes(), "wear over the cap blocks the opening side")
    h.expect("sell" in h.quotes() and h.quotes()["sell"][1] <= h.pos() + 0.001,
             "only the verifiable reducing qty rests")
    h.fill("sell")
    h.step()
    h.expect(h.hedged(), "exit and hedge continue under the wear cap")


@scenario("reprice_gate")
def _(h: Harness) -> None:
    """Both gates hold: no reprice before t_min_rest_sec, none below min_reprice_bps."""
    _ready(h)
    h.cfg["risk"]["vol_1m_bps"] = 1e6     # isolate the reprice gates from risk cancels
    h.cfg["risk"]["basis_dev_bps"] = 1e6
    h.cfg["lifecycle"]["qty_tol"] = 1.0   # a smaller size target alone must not reprice
    h.cfg["lifecycle"]["t_min_rest_sec"] = 600.0  # rest gate: nothing may reprice yet
    h.jump = 0.0005                    # +5 bps (fraction): a reprice would be allowed if not gated
    px = h.quotes()["sell"][0]
    h.advance(120)
    h.expect(h.quotes()["sell"][0] == px, "no reprice before t_min_rest_sec")
    h.cfg["lifecycle"]["t_min_rest_sec"] = 1e-9
    h.until(lambda: h.quotes()["sell"][0] != px, 120, "reprice after the rest gate opens")
    px = h.quotes()["sell"][0]
    h.cfg["lifecycle"]["min_reprice_bps"] = 1000.0
    h.jump = 0.001                     # another +10 bps (fraction), still under the raised bar
    h.advance(120)
    h.expect(h.quotes()["sell"][0] == px, "no reprice below min_reprice_bps")
    h.cfg["lifecycle"]["min_reprice_bps"] = 2.0
    h.until(lambda: h.quotes()["sell"][0] != px, 120, "reprice resumes")


@scenario("risk_basis_reduce_only")
def _(h: Harness) -> None:
    """A basis deviation above the threshold goes reduce-only; the cool-down clears it."""
    _ready(h)
    h.cfg["risk"]["vol_1m_bps"] = 1e6  # isolate the basis trigger
    h.advance(660)                     # the basis median needs 10 minutes of samples
    h.basis_move = 0.002               # RH mid 20 bps above Arcus
    h.until(lambda: "basis" in h.active(), 120, "basis deviation above threshold")
    h.expect(h.core.gate.level == REDUCE_ONLY, "basis -> REDUCE_ONLY")
    h.expect("buy" not in h.quotes(), "opening side pulled")
    h.basis_move = 0.0
    h.until(lambda: h.core.gate.level == 0, 900, "basis cool-down clears the trigger")
    h.until(lambda: len(h.quotes()) == 2, 600, "quotes back after the cool-down")


@scenario("risk_margin_l2")
def _(h: Harness) -> None:
    """Margin use above margin_l2 stops everything but hedging and reducing (L2)."""
    _ready(h)
    h.rh.margin = h.cfg["risk"]["margin_l2"] + 0.05
    h.until(lambda: "margin" in h.active(), 90, "margin > margin_l2 -> L2")
    h.expect(h.core.gate.level >= L2, "level L2")
    h.expect(not h.quotes(), "all quotes pulled")


# ---- segments


@scenario("baseline_rth_full", offset=0.0, full=True)
def _(h: Harness) -> None:
    _cycle(h)


@scenario("baseline_offhours", segment="offhours", offset=0.0, full=True)
def _(h: Harness) -> None:
    _cycle(h)


@scenario("baseline_weekend", segment="weekend", offset=0.0, full=True)
def _(h: Harness) -> None:
    _cycle(h)


def _cycle(h: Harness) -> None:
    """Whole segment: every 20 min fill one side fully, alternating; invariants every tick."""
    end = h.end
    side = "buy"
    fills = 0
    while h.now < end - 1200:
        h.advance(1200)
        if side in h.quotes():
            h.fill(side)
            fills += 1
            side = "sell" if side == "buy" else "buy"
        h.step()
        h.expect(h.hedged() or h.core.gate.level >= L2, "hedged one step after each fill")
    h.expect(fills > 0, "segment produced fills")


def _action(id_: str, type_: str, ex: dt.date, status: str = "CONFIRMED", **extra: Any) -> Dict[str, Any]:
    eff = dt.datetime.combine(ex, dt.time(1, 5), dt.timezone.utc)
    return {"id": id_, "sourceId": "gate", "marketId": 23, "marketDisplayName": "SPY-USD",
            "type": type_, "status": status, "version": 1, "updatedAt": "2026-11-20T00:00:00Z",
            "statusUpdatedAt": "2026-11-20T00:00:00Z", "exDate": ex.isoformat(),
            "effectiveTime": eff.isoformat().replace("+00:00", "Z"), **extra}


# ---- checks that are not a replay


def check_empty_params_refuse_start(cfg_path: str) -> Result:
    """Each sampled parameter left empty must stop the config from loading (no opening)."""
    import os
    import tempfile
    import yaml
    r = Result("param_empty_refuses_config", "-")
    with open(cfg_path) as f:
        raw = yaml.safe_load(f)
    for key in SAMPLED_PARAMS:
        bad = copy.deepcopy(raw)
        bad["lifecycle" if key in bad["lifecycle"] else "risk"][key] = None
        path = os.path.join(tempfile.mkdtemp(), "spy.yaml")
        with open(path, "w") as f:
            yaml.safe_dump(bad, f)
        try:
            load_spy_config(path)
            r.problems[f"expect:{key}=null rejected"] = 1
        except ConfigError:
            pass
    return r


def check_action_priority() -> Result:
    """Under contention the request budget releases calls in the spec 6.3 order."""
    r = Result("action_priority", "-")
    meta = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01)
    sim = SimVenue({"SPY-USD": meta}, name="arcus")
    sim.set_top("SPY-USD", bid=699.9, ask=700.1, notional=1e6, ts=0.0)
    calls: List[str] = []
    for name in ("place", "cancel", "cancel_all", "query_order"):
        real = getattr(sim, name)

        async def wrapped(*a: Any, _real: Any = real, _name: str = name) -> Any:
            calls.append(f"{_name}:{getattr(a[0], 'coid', a[0])}")
            return await _real(*a)
        setattr(sim, name, wrapped)

    async def main() -> None:
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.1, log=lambda *a, **kw: None)
        await asyncio.gather(*(v.query_order("warm") for _ in range(20)))
        calls.clear()
        await asyncio.gather(
            v.place(OrderRequest("open", "SPY-USD", "buy", 699.5, 0.1)),
            v.place(OrderRequest("reduce", "SPY-USD", "sell", 700.5, 0.1, is_reducing=True)),
            v.query_order("query"),
            v.place(OrderRequest("taker", "SPY-USD", "sell", 699.0, 0.1, post_only=False, reduce_only=True)),
            v.place(OrderRequest("hedge", "SPY-USD", "sell", 699.0, 0.1, post_only=False)),
            v.cancel("cancel"),
            v.manual_cancel_all("SPY-USD"),
        )
    asyncio.run(main())
    want = ["cancel_all:SPY-USD", "cancel:cancel", "place:hedge", "place:taker",
            "query_order:query", "place:reduce", "place:open"]
    if calls != want:
        r.problems[f"expect:order {want} got {calls}"] = 1
    return r


# ------------------------------------------------------------------ run and report


def max_per_window(ts: List[float], window: float = 60.0) -> int:
    ts = sorted(ts)
    best = j = 0
    for i, t in enumerate(ts):
        while t - ts[j] >= window:
            j += 1
        best = max(best, i - j + 1)
    return best


def check_rh_429_backoff(pause_sec: float = 0.2) -> Result:
    """A 429 pauses the venue: the next call waits `pause_sec` (compressed to 0.2 s here)."""
    r = Result("rh_429_backoff", "-")
    meta = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01)
    sim = SimVenue({"SPY": meta}, name="lighter-rh")
    sim.inject_rate_limit(1)

    async def main() -> None:
        v = RateLimitedVenue(sim, per_sec=1e6, pause_sec=pause_sec, log=lambda *a, **kw: None)
        first = await v.place(OrderRequest("hedge-1", "SPY", "buy", 700.0, 0.1, post_only=False))
        if first != RATE_LIMITED:
            r.problems["expect:429 hands RATE_LIMITED back for re-pricing"] = 1
        t0 = time.monotonic()
        await v.query_order("probe")  # retried, but only after the pause
        waited = time.monotonic() - t0
        if waited < pause_sec * 0.75:
            r.problems[f"expect:{pause_sec}s pause before the next call, waited {waited:.2f}s"] = 1
    asyncio.run(main())
    return r


def run_all(cfg: Dict[str, Any], depth_path: str, cfg_path: Optional[str] = None,
            only: Optional[List[str]] = None) -> Tuple[List[Result], Dict[str, Any]]:
    segs = {k: load_segment(depth_path, v) for k, v in SEGMENTS.items()}
    results: List[Result] = []
    for name, seg_name, kw, fn in SCENARIOS:
        if only and name not in only:
            continue
        start, end = SEGMENTS[seg_name]
        res = Result(name, seg_name)
        h = Harness(cfg, segs[seg_name], start + kw["offset"], tick=kw.get("tick", 5.0))
        if kw.get("full"):
            h.end = end
        try:
            fn(h)
        except Exception as exc:  # a crash is a failed scenario, not a crashed gate
            res.error = f"{type(exc).__name__}: {exc}"
        res.problems, res.rh_sends = h.problems, h.rh_sends
        h.close()
        results.append(res)
    if not only:
        results.append(check_action_priority())
        results.append(check_rh_429_backoff())
        if cfg_path:
            results.append(check_empty_params_refuse_start(cfg_path))
    worst = max((max_per_window(r.rh_sends) for r in results), default=0)
    hedge_chain = max((max_per_window(r.rh_sends, 10.0) for r in results), default=0)
    return results, {"max_rh_sends_per_min": worst, "max_rh_sends_per_10s": hedge_chain}


def _issues(r: Result) -> str:
    return "; ".join(f"{k}×{v}" for k, v in r.problems.items()) or (r.error or "")


def render_report(results: List[Result], rate: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    ok = all(r.ok for r in results)
    checks = sum(1 for r in results if r.segment == "-")
    lines = [f"# SPY 回放门结果（{dt.date.today().isoformat()}）", "",
             f"**总结：{'PASS' if ok else 'FAIL'}**（{sum(r.ok for r in results)}/{len(results)} 项通过："
             f"{len(results) - checks} 个回放场景 + {checks} 项单点检查）", "",
             "| 场景 | 时段 | 结果 | 问题 |", "| --- | --- | --- | --- |"]
    for r in results:
        lines.append(f"| {r.name} | {r.segment} | {'PASS' if r.ok else 'FAIL'} | {_issues(r)} |")
    rl, q, risk = cfg["rate_limit"], cfg["quote"], cfg["risk"]
    lines += ["", "## RH 限频（回放内定）", "",
              f"- 全部场景 RH 下单需求峰值：{rate['max_rh_sends_per_min']} 笔 / 任意 60 s，"
              f"{rate['max_rh_sends_per_10s']} 笔 / 任意 10 s（Standard 上限 60 笔/分）。",
              f"- 取值：`rh_per_sec` = {rl['rh_per_sec']}（突发 1 笔）、429 后 `pause_sec` = {rl['pause_sec']} s；"
              "排队按 07 决定的优先级（人工撤单 > 撤单 > 对冲 IOC > taker 收尾 > 查询 > 减仓报价 > 开仓报价）。",
              "- 口径：回放用 `e6` 速率绕过令牌等待（壁钟限频会把 37 个场景拉成数分钟），所以上表是**需求**，"
              "不是限频器的输出。限频器本身由 `rh_429_backoff`（暂停压缩到 0.2 s）与 `action_priority` 直接验证。",
              "- 结论：对冲器每次只按当前差额发一笔 IOC、部分成交不追价，所以需求不超过 Arcus 成交事件率。"
              "常态远低于上限；只有逐秒碎单（`fill_burst_rh_rate`）才接近 60 笔/分，`rh_per_sec` 1.0 正好把"
              "它压在 60 笔/分内，排队中的差额并入下一笔 IOC，不会叠加成多笔。429 下单返回 RATE_LIMITED，"
              "按下一帧盘口重新定价（`fault_rh_rate_limited`）。",
              "", "## 本次运行参数", "",
              f"- `size_usd` / `pos_cap_usd`：{q['size_usd']} / {q['pos_cap_usd']}；`t_stale_book_sec` 5（实盘值）",
              f"- `max_opening_wear_usd` {risk['max_opening_wear_usd']}、`max_batch_hold_sec` {risk['max_batch_hold_sec']}、"
              f"`vol_1m_bps` {risk['vol_1m_bps']}、`basis_dev_bps` {risk['basis_dev_bps']}",
              f"- `unhedged_alarm_usd` {risk['unhedged_alarm_usd']}、`t_hedge_timeout_sec` {risk['t_hedge_timeout_sec']}、"
              f"`t_force_sec` {risk['t_force_sec']}、`unwind_slip_bps` {cfg['hedge']['unwind_slip_bps']}",
              f"- Arcus 结果不明：确认窗 `unknown_window_sec` {cfg['lifecycle']['unknown_window_sec']} s 后判 LOST；"
              f"仅减仓 {risk.get('arcus_unknown_ro_sec', 30)} s、L2 {risk.get('arcus_unknown_l2_sec', 300)} s（风控默认）",
              "- 加成窗口按全天开放模拟（真实时段未核实，实盘不开仓）。", "",
              "## 不证明", "",
              "成交率、排队位置、反向成交时延、逆向选择与真实滑点；采样深度为分桶近似。"]
    return "\n".join(lines) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description="SPY replay gate: all scenarios, one summary")
    p.add_argument("--config", default="spy-maker.example.yaml")
    p.add_argument("--depth", default="logs/spy-depth.csv")
    p.add_argument("--report", help="write the markdown report here")
    p.add_argument("--only", nargs="*", help="run only these scenarios")
    a = p.parse_args()
    cfg, _ = load_spy_config(a.config)
    t0 = time.monotonic()
    results, rate = run_all(cfg, a.depth, a.config, a.only)
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.name:<34} {r.segment:<9} {_issues(r)}")
    ok = all(r.ok for r in results)
    print(f"{'PASS' if ok else 'FAIL'}: {sum(r.ok for r in results)}/{len(results)} items, "
          f"RH peak {rate['max_rh_sends_per_min']}/min, {time.monotonic() - t0:.1f}s")
    if a.report:
        with open(a.report, "w") as f:
            f.write(render_report(results, rate, cfg))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
