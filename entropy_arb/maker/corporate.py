"""Corporate-action gate (spec §7, decision map 12): event calendar and no-open windows.

Input is Arcus's public `corporateActions` for the passive market plus the RH market
status. Missing, stale or unparseable calendars block opening the same way an empty
config does; existing risk keeps being hedged and reduced.

- Ordinary cash dividend: no opening from 09:30 ET on the trading day before `exDate`
  to 10:00 ET on `exDate`.
- Split / reverse split / stock dividend (value per share changes): no opening from
  the first listing until a human reviews it (`reviewed_ids`, after the new RH market
  id passed admission).
- Either window also forces the open batch out (the core treats it as hold expiry).
- Cross-event (RH status not `active`, or an action's `version` moving while we hold)
  is reported for the core to latch L3.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SETTLEMENT = "market-settlement"  # coid of an RH fill booked when a delisted market settles
CASH_DIVIDEND = "CASH_DIVIDEND"
VALUE_TYPES = frozenset({"SPLIT", "REVERSE_SPLIT", "STOCK_DIVIDEND"})
TYPES = VALUE_TYPES | {CASH_DIVIDEND}
STATUSES = frozenset({"ANNOUNCED", "CONFIRMED", "APPLIED", "CANCELLED"})
WINDOW_OPEN_ET = dt.time(9, 30)
WINDOW_CLOSE_ET = dt.time(10, 0)


@dataclass(frozen=True)
class CorporateAction:
    id: str
    type: str
    status: str
    version: int
    ex_date: dt.date
    ratio: Optional[float]  # new shares per old share; None when not published
    split_ts: Optional[float]  # when Arcus actually rescaled positions


def _ts(text: str) -> float:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def parse_actions(body: Mapping[str, Any], market: str) -> Tuple[CorporateAction, ...]:
    """Parse a `/v1/corporateActions/{market}` body; ValueError on anything off-schema."""
    raw = body.get("corporateActions") if isinstance(body, Mapping) else None
    if not isinstance(raw, list):
        raise ValueError("corporateActions missing or not a list")
    out = []
    for a in raw:
        try:
            if str(a["marketDisplayName"]).upper() != market.upper():
                raise ValueError(f"action for {a['marketDisplayName']} in {market} calendar")
            if a["type"] not in TYPES or a["status"] not in STATUSES:
                raise ValueError(f"unknown type/status {a['type']}/{a['status']}")
            version = a["version"]
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise ValueError(f"bad version {version!r}")
            num, den = a.get("ratioNumerator"), a.get("ratioDenominator")
            ratio = None
            if num is not None or den is not None:
                ratio = float(num) / float(den)
                if not math.isfinite(ratio) or ratio <= 0:
                    raise ValueError(f"bad ratio {num}/{den}")
            out.append(CorporateAction(
                id=str(a["id"]), type=a["type"], status=a["status"], version=version,
                ex_date=dt.date.fromisoformat(a["exDate"]), ratio=ratio,
                split_ts=_ts(a["splitTime"]) if a.get("splitTime") else None))
            _ts(a["effectiveTime"])  # required by the schema; reject if malformed
        except (KeyError, TypeError, ZeroDivisionError) as exc:
            raise ValueError(f"malformed corporate action {a!r}: {exc}") from exc
    return tuple(out)


def prev_trading_day(day: dt.date, holidays: FrozenSet[str]) -> dt.date:
    d = day - dt.timedelta(days=1)
    while d.weekday() >= 5 or d.isoformat() in holidays:
        d -= dt.timedelta(days=1)
    return d


def dividend_window(ex_date: dt.date, holidays: FrozenSet[str]) -> Tuple[float, float]:
    """[start, end) epoch seconds of the no-open window around an ordinary ex-dividend date."""
    start = dt.datetime.combine(prev_trading_day(ex_date, holidays), WINDOW_OPEN_ET, ET)
    end = dt.datetime.combine(ex_date, WINDOW_CLOSE_ET, ET)
    return start.timestamp(), end.timestamp()


class CorporateWatch:
    """Polls the calendar and RH status; answers the core's gate questions."""

    def __init__(self, fetch_actions: Callable[[], Awaitable[Mapping[str, Any]]],
                 fetch_rh_status: Callable[[], Awaitable[str]], *, market: str,
                 holidays: FrozenSet[str], reviewed_ids: FrozenSet[str],
                 refresh_sec: float, max_age_sec: float) -> None:
        self._fetch_actions, self._fetch_rh_status = fetch_actions, fetch_rh_status
        self.market, self.holidays, self.reviewed_ids = market, holidays, reviewed_ids
        self.refresh_sec, self.max_age_sec = refresh_sec, max_age_sec
        self.actions: Optional[Tuple[CorporateAction, ...]] = None
        self.fetched_at: Optional[float] = None
        self.invalid = False
        self.rh_status: Optional[str] = None
        self.rh_status_at: Optional[float] = None
        self._tried_at: Optional[float] = None
        self._started_at: Optional[float] = None  # first good fetch: older splits are history
        self._baseline: Dict[str, int] = {}
        self._version_change: Optional[str] = None
        self._split_seen: set = set()

    @classmethod
    def static(cls, market: str = "SPY-USD", body: Optional[Mapping[str, Any]] = None,
               rh_status: str = "active") -> "CorporateWatch":
        """Always-fresh fixed calendar for simulation and replay."""
        async def actions() -> Mapping[str, Any]:
            return body if body is not None else {"corporateActions": []}

        async def status() -> str:
            return rh_status
        return cls(actions, status, market=market, holidays=frozenset(), reviewed_ids=frozenset(),
                   refresh_sec=0.0, max_age_sec=math.inf)

    async def refresh(self, now: float) -> None:
        if self._tried_at is not None and now - self._tried_at < self.refresh_sec:
            return
        self._tried_at = now
        try:
            self.rh_status, self.rh_status_at = str(await self._fetch_rh_status()), now
        except Exception:  # keep the last answer; it ages into "unknown" like the calendar
            pass
        try:
            body = await self._fetch_actions()
        except Exception:
            return  # the calendar ages toward stale
        try:
            actions = parse_actions(body, self.market)
        except ValueError:
            self.invalid = True
            return
        self.invalid = False
        self.actions, self.fetched_at = actions, now
        if self._started_at is None:
            self._started_at = now
            self._split_seen = {a.id for a in actions if a.split_ts is not None}
        ids = {a.id for a in actions}
        for gone in sorted(set(self._baseline) - ids):  # withdrawn or re-issued under a new id
            self._version_change = self._version_change or f"arcus_removed:{gone}"
        for a in actions:
            old = self._baseline.get(a.id)
            if old is not None and old != a.version:
                self._version_change = self._version_change or f"arcus_version:{a.id}:{old}->{a.version}"
        self._baseline = {a.id: a.version for a in actions}

    def opening_block(self, now: float) -> Optional[str]:
        """Why new opening is refused now, or None."""
        if self.invalid:
            return "calendar_invalid"
        if self.actions is None or self.fetched_at is None:
            return "calendar_missing"
        if now - self.fetched_at > self.max_age_sec:
            return "calendar_stale"
        if self.rh_status_at is None or now - self.rh_status_at > self.max_age_sec:
            return "rh_status_unknown"
        if self.rh_status != "active":
            return f"rh_status:{self.rh_status}"
        return self._window(now)

    def exit_window(self, now: float) -> bool:
        """An event window is open: the held batch must leave (hold-expiry path)."""
        return self.actions is not None and self._window(now) is not None

    def _window(self, now: float) -> Optional[str]:
        for a in self.actions or ():
            if a.status == "CANCELLED":
                continue
            if a.type in VALUE_TYPES and a.id not in self.reviewed_ids:
                return f"value_event:{a.id}"
            if a.type == CASH_DIVIDEND:
                start, end = dividend_window(a.ex_date, self.holidays)
                if start <= now < end:
                    return f"dividend_window:{a.id}:{a.ex_date.isoformat()}"
        return None

    def cross_event(self, has_position: bool) -> Optional[str]:
        """Reason to latch L3 while holding (RH no longer active, or the calendar moved).

        Flat, the same facts only block opening (`opening_block`); nothing to latch.
        """
        change, self._version_change = self._version_change, None
        if not has_position:
            return None
        if self.rh_status is not None and self.rh_status != "active":
            return f"rh_status:{self.rh_status}"
        return change

    def new_splits(self, now: float) -> List[CorporateAction]:
        """Splits Arcus applied (splitTime passed) since we started watching, each once."""
        out = [a for a in self.actions or ()
               if a.split_ts is not None and a.split_ts <= now and a.ratio is not None
               and a.status != "CANCELLED" and a.id not in self._split_seen]
        self._split_seen.update(a.id for a in out)
        return out
