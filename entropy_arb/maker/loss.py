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

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.window import friday_open

BPS = 1e4
Key = Tuple[str, str]


@dataclass(frozen=True)
class Leg:
    venue: str
    market: str
    exit_bps: float  # taker fee + slip to flatten this leg


@dataclass(frozen=True)
class NetValue:
    net_value: float
    cash: float
    mark: float
    fees: float
    funding: float
    exit_cost: float


@dataclass(frozen=True)
class Loss:
    current: NetValue
    anchor: float
    week_start: float

    @property
    def total_loss(self) -> float:
        return max(0.0, -self.current.net_value)

    @property
    def weekly_loss(self) -> float:
        return max(0.0, self.anchor - self.current.net_value)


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

    def __init__(self, exit_bps: Mapping[Key, float]) -> None:
        self.exit_bps = dict(exit_bps)
        self.positions: Dict[Key, float] = {k: 0.0 for k in self.exit_bps}
        self.cash = self.fees = self.funding = 0.0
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
                self.cash -= qty * float(e["px"])
                self.fees += float(e.get("fee") or 0.0)
                self.last_px[key] = float(e["px"])
        elif kind == "fee":
            self.fees += float(e["amount"])
        elif kind == "funding":
            self.funding += float(e["amount"])

    def value(self, marks: Mapping[Key, Optional[float]]) -> NetValue:
        mark = exit_cost = 0.0
        for key, qty in self.positions.items():
            px = marks.get(key) or self.last_px.get(key)
            if px is None:
                continue  # never traded and no mark: nothing to value
            mark += qty * px
            exit_cost += abs(qty) * px * self.exit_bps[key] / BPS
        return NetValue(self.cash + mark - self.fees - self.funding - exit_cost,
                        self.cash, mark, self.fees, self.funding, exit_cost)


def _exit_bps(legs: Iterable[Leg]) -> Dict[Key, float]:
    return {(leg.venue, leg.market): leg.exit_bps for leg in legs}


def net_value(ledger: Ledger, marks: Mapping[Key, Optional[float]],
              legs: Iterable[Leg], before: Optional[float] = None) -> NetValue:
    """Exit-marked P&L from the ledger, optionally only events before `before`."""
    legs = list(legs)
    state = _State(_exit_bps(legs))
    for e in ledger.events():
        if before is None or e["ts"] < before:
            state.apply(e)
    return state.value(marks)


class LossTracker:
    """Incremental net value plus the current week's anchor, from the ledger.

    The anchor is written once per natural week with the value at the Friday
    open, so a restart keeps the same budget. Only week boundaries rescan the
    ledger; the normal path applies each new event once.
    """

    def __init__(self, ledger: Ledger, legs: Iterable[Leg], week_offset_sec: float = 0.0) -> None:
        self.ledger, self.week_offset_sec = ledger, week_offset_sec
        self._legs = list(legs)
        self._state = _State(_exit_bps(self._legs))
        self._seq = 0
        self._anchors: Dict[float, float] = {
            e["week_start"]: float(e["net_value"]) for e in ledger.events("loss_anchor")}
        self.sync()

    def sync(self) -> Optional[float]:
        """Apply events added since the last call; return their oldest timestamp."""
        oldest = None
        for e in self.ledger.events(since_seq=self._seq):
            self._state.apply(e)
            self._seq = e["seq"]
            oldest = e["ts"] if oldest is None else min(oldest, e["ts"])
        return oldest

    def snapshot(self, now: float, marks: Mapping[Key, Optional[float]]) -> Loss:
        old = self.sync()
        start = week_start(now, self.week_offset_sec)
        # A backfilled fill older than the anchor changes last week's value too.
        if start not in self._anchors or (old is not None and old < start):
            base = net_value(self.ledger, marks, self._legs, before=start)
            self.ledger.append("loss_anchor", ts=now, week_start=start, net_value=base.net_value)
            self._anchors[start] = base.net_value
        return Loss(self._state.value(marks), self._anchors[start], start)
