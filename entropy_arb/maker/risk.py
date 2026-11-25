"""Risk gate, spec 6.3: map observed conditions to L1 / L2 / L3 / HALT.

L1 (pause the market: cancel its quotes, place none) clears on its own once the
condition has been absent for its cool-down; a push outage clears once both
streams are back and a clean reconcile ran after the outage. L2 (cancel every
quote on the account) and HALT (send nothing at all) latch until a human
restarts through the startup sequence. L3 (L2 plus a forced unwind) follows
when exposure is still unhedged above the alarm `t_force_sec` after L2 was
entered, and latches the same way. The gate never blocks hedging below
HALT; acting on the level is the core's job.

"1-minute move" is the max-min range of each venue's mid over the trailing
60 s (stricter than an endpoint change). The basis median needs 10 minutes of
samples before it can trigger; a missing mid leaves vol/basis state unchanged.
"""
from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Mapping, Optional, Tuple

L0, L1, L2, L3, HALT = 0, 1, 2, 3, 4
VOL_WINDOW_SEC = 60.0
BASIS_SAMPLE_SEC = 1.0
BASIS_WARMUP_SEC = 600.0
NAMES = {L0: "L0", L1: "L1", L2: "L2", L3: "L3", HALT: "HALT"}


@dataclass(frozen=True)
class Observation:
    now: float
    ondo_book_ts: float                 # last message on the Ondo book stream
    ondo_mid: Optional[float]
    hedge_mid: Optional[float]
    ondo_down_since: Optional[float]    # private stream disconnected since, else None
    hedge_down_since: Optional[float]   # hedge book/account stream disconnected since
    reconciled_at: Optional[float]      # last reconcile with no deviation on either venue
    errors: Mapping[str, int]           # venue -> consecutive place/cancel failures
    unhedged_usd: float
    margin: Mapping[str, float]         # venue -> used / balance
    liquidating: bool
    weekly_loss: float = 0.0            # spec 6.3 loss period: Fri window open -> Thu
    total_loss: float = 0.0             # since the ledger started


@dataclass(frozen=True)
class Change:
    trigger: str
    level: int
    active: bool
    value: float
    threshold: float
    ts: float


class _Trigger:
    def __init__(self, level: int, cool_sec: float) -> None:
        self.level, self.cool_sec = level, cool_sec
        self.active = False
        self.clean_since: Optional[float] = None


class RiskGate:
    def __init__(self, cfg: Mapping[str, Any], t_stale_book_sec: float) -> None:
        self.cfg, self.t_stale_book_sec = cfg, t_stale_book_sec
        self._streams_up = True
        self._t = {
            "stale_book": _Trigger(L1, cfg["t_cool_sec"]),
            "push_down": _Trigger(L1, 0.0),
            "vol": _Trigger(L1, cfg["vol_cool_sec"]),
            "basis": _Trigger(L1, cfg["basis_cool_sec"]),
            "api_errors": _Trigger(L2, float("inf")),
            "unhedged": _Trigger(L2, float("inf")),
            "margin": _Trigger(L2, float("inf")),
            "hedge_failed": _Trigger(L3, float("inf")),
            "liquidation": _Trigger(HALT, float("inf")),
            "startup_reconcile": _Trigger(HALT, float("inf")),
            "weekend_close": _Trigger(L3, float("inf")),
            "weekly_loss": _Trigger(L2, float("inf")),
            "total_loss": _Trigger(L2, float("inf")),
            "batch_mismatch": _Trigger(L2, float("inf")),
        }
        self._mids: Dict[str, Deque[Tuple[float, float]]] = {"ondo": deque(), "hedge": deque()}
        self._basis: Deque[Tuple[float, float]] = deque()
        self._last_down: Optional[float] = None
        self._unhedged_since: Optional[float] = None
        self._l2_since: Optional[float] = None

    @property
    def level(self) -> int:
        return max((t.level for t in self._t.values() if t.active), default=L0)

    @property
    def disabled(self) -> bool:
        """The cumulative loss limit was hit: disable the strategy, not the hedge."""
        return self._t["total_loss"].active

    @property
    def wants_reconcile(self) -> bool:
        """A push outage is over; a clean reconcile is what clears it."""
        return self._t["push_down"].active and self._streams_up

    def active(self) -> List[Tuple[str, int]]:
        return [(name, t.level) for name, t in self._t.items() if t.active]

    def trip(self, trigger: str, value: float, threshold: float, now: float) -> Change:
        """Latch a condition the core detected itself (failed startup reconcile,
        the Sunday 19:45 check)."""
        t = self._t[trigger]
        t.active = True
        return Change(trigger, t.level, True, value, threshold, now)

    def _set(self, name: str, hit: bool, value: float, threshold: float, now: float,
             out: List[Change]) -> None:
        t = self._t[name]
        if hit:
            t.clean_since = None
            if not t.active:
                t.active = True
                out.append(Change(name, t.level, True, value, threshold, now))
        elif t.active:
            if t.clean_since is None:
                t.clean_since = now
            if now - t.clean_since >= t.cool_sec:
                t.active, t.clean_since = False, None
                out.append(Change(name, t.level, False, value, threshold, now))

    def _move_bps(self, venue: str, mid: Optional[float], now: float) -> float:
        win = self._mids[venue]
        if mid is not None:
            win.append((now, mid))
        while win and now - win[0][0] > VOL_WINDOW_SEC:
            win.popleft()
        if not win:
            return 0.0
        lo, hi = min(m for _, m in win), max(m for _, m in win)
        return (hi - lo) / lo * 1e4

    def _basis_dev(self, o: Observation) -> Optional[float]:
        """Deviation from the rolling median; None when it cannot be judged."""
        if not (o.ondo_mid and o.hedge_mid):
            return None
        b = (o.ondo_mid / o.hedge_mid - 1) * 1e4
        while self._basis and o.now - self._basis[0][0] > self.cfg["basis_window_sec"]:
            self._basis.popleft()
        warm = bool(self._basis) and o.now - self._basis[0][0] >= BASIS_WARMUP_SEC
        dev = abs(b - statistics.median(v for _, v in self._basis)) if warm else 0.0
        if not self._basis or o.now - self._basis[-1][0] >= BASIS_SAMPLE_SEC:
            self._basis.append((o.now, b))
        return dev

    def evaluate(self, o: Observation) -> List[Change]:
        c, now = self.cfg, o.now
        out: List[Change] = []
        age = now - o.ondo_book_ts
        self._set("stale_book", age > self.t_stale_book_sec, age, self.t_stale_book_sec, now, out)

        gap_key = "arcus_push_gap_sec" if "arcus_push_gap_sec" in c else "ondo_push_gap_sec"
        gaps = [(now - d, g) for d, g in ((o.ondo_down_since, c[gap_key]),
                                           (o.hedge_down_since, c["hedge_push_gap_sec"])) if d is not None]
        down = [(gap, g) for gap, g in gaps if gap > g]
        self._streams_up = not gaps
        if down:
            self._last_down = now
        recovering = self._last_down is not None and (
            bool(gaps) or o.reconciled_at is None or o.reconciled_at <= self._last_down)
        value, threshold = max(down) if down else (0.0, 0.0)
        self._set("push_down", bool(down) or recovering, value, threshold, now, out)
        if not self._t["push_down"].active:
            self._last_down = None

        move = max(self._move_bps("ondo", o.ondo_mid, now), self._move_bps("hedge", o.hedge_mid, now))
        if o.ondo_mid and o.hedge_mid:
            self._set("vol", move > c["vol_1m_bps"], move, c["vol_1m_bps"], now, out)
        dev = self._basis_dev(o)
        if dev is not None:
            self._set("basis", dev > c["basis_dev_bps"], dev, c["basis_dev_bps"], now, out)

        errs = max(o.errors.values(), default=0)
        self._set("api_errors", errs >= c["n_err"], errs, c["n_err"], now, out)
        if o.unhedged_usd > c["unhedged_alarm_usd"]:
            self._unhedged_since = now if self._unhedged_since is None else self._unhedged_since
        else:
            self._unhedged_since = None
        late = self._unhedged_since is not None and now - self._unhedged_since >= c["t_hedge_timeout_sec"]
        self._set("unhedged", late, o.unhedged_usd, c["unhedged_alarm_usd"], now, out)
        margin = max(o.margin.values(), default=0.0)
        self._set("margin", margin > c["margin_l2"], margin, c["margin_l2"], now, out)
        if self._l2_since is None and self.level >= L2:
            self._l2_since = now
        stuck = self._l2_since is not None and now - self._l2_since >= c["t_force_sec"] \
            and o.unhedged_usd > c["unhedged_alarm_usd"]
        self._set("hedge_failed", stuck, o.unhedged_usd, c["unhedged_alarm_usd"], now, out)
        self._set("liquidation", o.liquidating, float(o.liquidating), 0.0, now, out)
        # shortcut: Ticket 03 replaces Friday-open anchor with Taipei-day loss period
        daily_lim = float(c["daily_loss_limit_usd"] if "daily_loss_limit_usd" in c else c["weekly_loss_usd"])
        camp_lim = float(c["campaign_loss_limit_usd"] if "campaign_loss_limit_usd" in c else c["total_loss_usd"])
        self._set("weekly_loss", o.weekly_loss > daily_lim, o.weekly_loss, daily_lim, now, out)
        self._set("total_loss", o.total_loss > camp_lim, o.total_loss, camp_lim, now, out)
        return out
