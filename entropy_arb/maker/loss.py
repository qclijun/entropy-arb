"""Net trading loss, spec 6.3: what exiting both legs now would have cost.

The ledger is the only source: a fill's cash flow (negative for a buy, positive
for a sell), its fee, funding settlements (+ paid) and any explicit fee events,
with each leg's booked position marked at that venue's current mid. The exit
cost assumes the position is flattened at the configured taker fee plus slip,
so an open position counts at its exit value, not its paper value.

Profits reduce the loss (`max(0, -net_value)`); rewards are never events this
module reads, so they cannot mask a loss. A natural week runs from the Friday
window open to the next Friday window open (spec: Friday through Thursday),
and the loss is measured against an anchor appended to the ledger when that
week is first seen, so a restart or a carried position does not reset it.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.window import friday_open

BPS = 1e4
Key = Tuple[str, str]
TAIPEI = ZoneInfo("Asia/Taipei")


@dataclass(frozen=True)
class Leg:
    venue: str
    market: str
    exit_bps: float  # taker fee + slip to flatten this leg
    multiplier: float = 1.0


@dataclass(frozen=True)
class LegValue:
    """One leg at one instant: cash in, net position, the mark used, exit cost."""
    cash: float
    qty: float
    mark_px: Optional[float]
    exit_cost: float

    @property
    def trading_pnl(self) -> float:
        """Cash plus the open position at the mark; fees/funding/exit are separate."""
        return self.cash + self.qty * (self.mark_px or 0.0)


@dataclass(frozen=True)
class NetValue:
    net_value: float
    cash: float
    mark: float
    fees: float
    funding: float
    exit_cost: float
    legs: Mapping[Key, LegValue]
    fees_by_venue: Mapping[str, float]
    funding_by_venue: Mapping[str, float]


@dataclass(frozen=True)
class Loss:
    current: NetValue
    anchor: float
    week_start: float
    campaign_anchor: float = 0.0
    valuation_known: bool = True

    @property
    def total_loss(self) -> float:
        return max(0.0, -self.current.net_value)

    @property
    def weekly_loss(self) -> float:
        return max(0.0, self.anchor - self.current.net_value)

    @property
    def daily_loss(self) -> float:
        return self.weekly_loss

    @property
    def campaign_loss(self) -> float:
        return max(0.0, self.campaign_anchor - self.current.net_value)


def taipei_day_start(now: float) -> float:
    """Epoch timestamp of 00:00:00 Asia/Taipei on the calendar day containing `now`."""
    local = dt.datetime.fromtimestamp(now, TAIPEI)
    return dt.datetime.combine(local.date(), dt.time(0, 0), TAIPEI).timestamp()


def week_start(now: float, offset_sec: float = 0.0) -> float:
    """Start of the natural loss week containing `now`: Friday window open ET.

    Friday before the window still belongs to the previous week.
    """
    start = friday_open(now) + offset_sec
    if now < start:
        start = friday_open(now, weeks_back=1) + offset_sec  # Friday before the open
    return start


class _State:
    """Cumulative components, advanced one ledger event at a time."""

    def __init__(self, exit_bps: Mapping[Key, float],
                 multipliers: Optional[Mapping[Key, float]] = None) -> None:
        self.exit_bps = dict(exit_bps)
        self.mult = {k: (multipliers or {}).get(k, 1.0) for k in self.exit_bps}
        self.positions: Dict[Key, float] = {k: 0.0 for k in self.exit_bps}
        self.cash_by: Dict[Key, float] = {k: 0.0 for k in self.exit_bps}
        self.fees_by: Dict[str, float] = {}
        self.funding_by: Dict[str, float] = {}
        self.last_px: Dict[Key, float] = {}

    def apply(self, e: Mapping[str, Any]) -> None:
        key = (e.get("venue"), e.get("market"))
        if key not in self.exit_bps:
            return
        kind = e["kind"]
        if kind in ("fill", "reconcile_adjust"):
            qty = float(e["qty"]) * (1 if e["side"] == "buy" else -1)
            self.positions[key] += qty
            if kind == "fill":
                self.cash_by[key] -= qty * float(e["px"]) * self.mult[key]
                venue = key[0]
                self.fees_by[venue] = self.fees_by.get(venue, 0.0) + float(e.get("fee") or 0.0)
                self.last_px[key] = float(e["px"])
        elif kind == "fee":
            self.fees_by[key[0]] = self.fees_by.get(key[0], 0.0) + float(e["amount"])
        elif kind == "funding":
            self.funding_by[key[0]] = self.funding_by.get(key[0], 0.0) + float(e["amount"])

    def value(self, marks: Mapping[Key, Optional[float]]) -> NetValue:
        mark = exit_cost = 0.0
        legs: Dict[Key, LegValue] = {}
        for key, qty in self.positions.items():
            px = marks.get(key) or self.last_px.get(key)
            econ_qty = qty * self.mult[key]
            leg_exit = abs(econ_qty) * px * self.exit_bps[key] / BPS if px is not None else 0.0
            legs[key] = LegValue(self.cash_by[key], qty, px, leg_exit)
            if px is None:
                continue  # never traded and no mark: nothing to value
            mark += econ_qty * px
            exit_cost += leg_exit
        cash = sum(self.cash_by.values())
        fees = sum(self.fees_by.values())
        funding = sum(self.funding_by.values())
        return NetValue(cash + mark - fees - funding - exit_cost, cash, mark, fees, funding,
                        exit_cost, legs, dict(self.fees_by), dict(self.funding_by))


def _exit_bps(legs: Iterable[Leg]) -> Dict[Key, float]:
    return {(leg.venue, leg.market): leg.exit_bps for leg in legs}


def _multipliers(legs: Iterable[Leg]) -> Dict[Key, float]:
    return {(leg.venue, leg.market): leg.multiplier for leg in legs}


def last_prices(ledger: Ledger, legs: Iterable[Leg],
                before: Optional[float] = None) -> Dict[Key, Optional[float]]:
    """Last fill price per leg before `before` (or anywhere), for marking a position."""
    out: Dict[Key, Optional[float]] = {(leg.venue, leg.market): None for leg in legs}
    for e in ledger.events("fill"):
        key = (e.get("venue"), e.get("market"))
        if key in out and (before is None or float(e["ts"]) < before):
            out[key] = float(e["px"])
    return out


def net_value(ledger: Ledger, marks: Mapping[Key, Optional[float]],
              legs: Iterable[Leg], before: Optional[float] = None) -> NetValue:
    """Exit-marked P&L from the ledger, optionally only events before `before`."""
    legs = list(legs)
    state = _State(_exit_bps(legs), _multipliers(legs))
    for e in ledger.events():
        if before is None or e["ts"] < before:
            state.apply(e)
    return state.value(marks)


class LossTracker:
    """Incremental net value plus the current period's anchor, from the ledger."""

    def __init__(self, ledger: Ledger, legs: Iterable[Leg], week_offset_sec: float = 0.0,
                 *, period: str = "weekly", campaign_id: Optional[str] = None) -> None:
        if period not in ("weekly", "taipei_daily"):
            raise ValueError(f"unknown loss period {period!r}")
        self.ledger, self.week_offset_sec = ledger, week_offset_sec
        self.period, self.campaign_id = period, campaign_id
        self._legs = list(legs)
        self._state = _State(_exit_bps(self._legs), _multipliers(self._legs))
        self._seq = 0
        self._anchors: Dict[float, float] = {
            e["week_start"]: float(e["net_value"])
            for e in ledger.events("loss_anchor")
            if e.get("period", "weekly") == period
        }
        self._campaign_anchor: Optional[float] = None
        if campaign_id is not None:
            for e in ledger.events("campaign_anchor"):
                if e.get("campaign_id") == campaign_id:
                    self._campaign_anchor = float(e["net_value"])
                    break
        self.sync()

    def sync(self) -> Optional[float]:
        """Apply events added since the last call; return their oldest timestamp."""
        oldest = None
        for e in self.ledger.events(since_seq=self._seq):
            self._state.apply(e)
            self._seq = e["seq"]
            oldest = e["ts"] if oldest is None else min(oldest, e["ts"])
        return oldest

    def _period_start(self, now: float) -> float:
        if self.period == "taipei_daily":
            return taipei_day_start(now)
        return week_start(now, self.week_offset_sec)

    def _valuation_known(self, marks: Mapping[Key, Optional[float]]) -> bool:
        if self.period != "taipei_daily":
            return True
        for key, qty in self._state.positions.items():
            if abs(qty) <= 1e-9:
                continue
            px = marks.get(key)
            if px is None or not math.isfinite(px) or px <= 0:
                return False
        return True

    def snapshot(self, now: float, marks: Mapping[Key, Optional[float]]) -> Loss:
        old = self.sync()
        start = self._period_start(now)
        if start not in self._anchors or (old is not None and old < start):
            base = net_value(self.ledger, marks, self._legs, before=start)
            self.ledger.append("loss_anchor", ts=now, week_start=start,
                               period=self.period, net_value=base.net_value)
            self._anchors[start] = base.net_value
        current = self._state.value(marks)
        if self.campaign_id is not None and self._campaign_anchor is None:
            self._campaign_anchor = current.net_value
            self.ledger.append("campaign_anchor", ts=now, campaign_id=self.campaign_id,
                               net_value=self._campaign_anchor)
        camp_anchor = self._campaign_anchor if self._campaign_anchor is not None else 0.0
        return Loss(current, self._anchors[start], start,
                    campaign_anchor=camp_anchor, valuation_known=self._valuation_known(marks))
