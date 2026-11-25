"""Weekend window (spec section 4): when to quote, close and check, in ET.

Fixed by the venue: Ondo's internal oracle runs Fri 20:00 ET to Sun 20:00 ET;
the risk check is Sun 19:45 ET. Configurable: the start offset after the open,
`t_end_buffer` before the switch, and the eligibility inputs. The next regular
trading day (ticket 09) skips weekends and the configured exchange holidays.
The weekend's Monday unwind (ticket 09) runs on that day: post-only from the
09:30 ET open, IOC from `t_unwind_deadline_et`, residual carried over at the
16:00 ET close. A weekend lasts until that close, so a restart on Sunday night
or Monday still sees the weekend it is in.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, FrozenSet, Iterable, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
OPEN, CHECK, SWITCH = dt.time(20, 0), dt.time(19, 45), dt.time(20, 0)  # Fri / Sun / Sun, ET
CASH_OPEN, CASH_CLOSE = dt.time(9, 30), dt.time(16, 0)
CHECK_BEFORE_SWITCH_SEC = (SWITCH.hour * 60 + SWITCH.minute - CHECK.hour * 60 - CHECK.minute) * 60


@dataclass(frozen=True)
class Weekend:
    open_ts: float     # Fri 20:00 ET + start offset: quoting may begin
    close_ts: float    # Sun 20:00 ET - t_end_buffer: cancel everything
    check_ts: float    # Sun 19:45 ET: still exposed or not terminal -> L3
    sunday_ts: float   # Sun 00:00 ET: from here no Ondo taker close of hedged inventory
    trading_open_ts: float  # next regular trading day 09:30 ET: reduce-only post-only unwind
    unwind_deadline_ts: float  # same day t_unwind_deadline: reduce-only IOC for the rest
    cash_close_ts: float  # same day 16:00 ET: carry what is left over; the weekend ends
    trading_day: dt.date

    def no_sunday_taker(self, ts: float) -> bool:
        return self.sunday_ts <= ts < self.trading_open_ts

    def monday_quotes(self, ts: float) -> bool:
        return self.trading_open_ts <= ts < self.unwind_deadline_ts

    def monday_ioc(self, ts: float) -> bool:
        return self.unwind_deadline_ts <= ts < self.cash_close_ts


def parse_hhmm(text: str) -> dt.time:
    """Strict HH:MM (ValueError otherwise)."""
    return dt.datetime.strptime(text, "%H:%M").time()


def _at(day: dt.date, t: dt.time) -> float:
    return dt.datetime.combine(day, t, ET).timestamp()


def friday_of(ts: float) -> dt.date:
    """The Friday whose weekend contains (or starts after) `ts` in ET."""
    local = dt.datetime.fromtimestamp(ts, ET)
    return local.date() - dt.timedelta(days=(local.weekday() - 4) % 7)


def friday_open(ts: float, weeks_back: int = 0) -> float:
    """Friday 20:00 ET of `ts`'s weekend: the fixed venue open, no start offset."""
    day = friday_of(ts) - dt.timedelta(days=7 * weeks_back)
    return _at(day, OPEN)


def next_trading_day(after: dt.date, holidays: Iterable[str]) -> dt.date:
    day, closed = after + dt.timedelta(days=1), {dt.date.fromisoformat(h) for h in holidays}
    while day.weekday() >= 5 or day in closed:
        day += dt.timedelta(days=1)
    return day


def weekend_for(ts: float, cfg: Mapping[str, Any]) -> Weekend:
    """The weekend in progress at `ts` (until its trading day's close), else the next one."""
    friday = friday_of(ts)
    while True:
        sunday = friday + dt.timedelta(days=2)
        day = next_trading_day(sunday, cfg["holidays"])
        if ts < _at(day, CASH_CLOSE):
            break
        friday += dt.timedelta(days=7)
    return Weekend(open_ts=_at(friday, OPEN) + cfg["start_offset_sec"],
                   close_ts=_at(sunday, SWITCH) - cfg["t_end_buffer_sec"],
                   check_ts=_at(sunday, CHECK), sunday_ts=_at(sunday, dt.time(0, 0)),
                   trading_open_ts=_at(day, CASH_OPEN),
                   unwind_deadline_ts=_at(day, parse_hhmm(cfg["t_unwind_deadline_et"])),
                   cash_close_ts=_at(day, CASH_CLOSE), trading_day=day)


def weekly_budget(schedule: Mapping[str, Any], ts: float, eligible_count: int
                  ) -> Optional[float]:
    """This market's maker budget in USDC for the reward week covering `ts`.

    `None` when no week in the public schedule (`/v1/rewards/v2/schedule`)
    covers that instant. The API lists pools, not markets, so the pool is split
    evenly across `eligible_count`.
    """
    week = next((w for w in (schedule.get("result") or {}).get("weeks") or []
                 if w["weekStartUnix"] <= ts < w["weekEndUnix"]), None)
    return None if week is None else float(week["makerPoolUSDC"]) / eligible_count


def eligibility(schedule: Mapping[str, Any], symbol: str, weekend: Weekend,
                cfg: Mapping[str, Any]) -> Tuple[Optional[str], float]:
    """(reason to stay closed or None, this market's maker budget in USDC) from the
    public rewards schedule (`/v1/rewards/v2/schedule`)."""
    # shortcut: the API lists pools, not markets, so the market list is kept by hand and the
    # pool is assumed split evenly; switch if the schedule ever lists markets or weights
    if symbol not in cfg["eligible_markets"]:
        return f"{symbol} not in eligible_markets", 0.0
    budget = weekly_budget(schedule, weekend.open_ts, cfg["eligible_count"])
    if budget is None:
        return "no reward week in the schedule covers this weekend", 0.0
    if budget < cfg["min_weekly_budget_usd"]:
        return f"maker budget {budget:g} below min_weekly_budget {cfg['min_weekly_budget_usd']:g}", budget
    return None, budget


@dataclass(frozen=True)
class BoostSession:
    """One recurring boost-window session evaluated in its exchange timezone (DST-aware)."""

    tz: str
    start_hhmm: str
    end_hhmm: str
    weekdays: FrozenSet[int] = frozenset({0, 1, 2, 3, 4})
    holidays: FrozenSet[str] = frozenset()

    def contains(self, ts: float) -> bool:
        local = dt.datetime.fromtimestamp(ts, ZoneInfo(self.tz))
        start_t = parse_hhmm(self.start_hhmm)
        end_t = dt.time(23, 59, 59, 999999) if self.end_hhmm == "24:00" else parse_hhmm(self.end_hhmm)
        cur_t = local.time()
        if start_t < end_t:
            return (
                local.weekday() in self.weekdays
                and local.date().isoformat() not in self.holidays
                and start_t <= cur_t < end_t
            )
        if local.weekday() in self.weekdays and local.date().isoformat() not in self.holidays and cur_t >= start_t:
            return True
        prev_day = local.date() - dt.timedelta(days=1)
        return prev_day.weekday() in self.weekdays and prev_day.isoformat() not in self.holidays and cur_t < end_t


@dataclass(frozen=True)
class BoostWindow:
    """Verified boost-window calendar; fails closed when unverified, inactive, or empty."""

    sessions: Tuple[BoostSession, ...] = ()
    verified: bool = False
    active: bool = True

    def is_open(self, ts: float) -> bool:
        if not self.verified or not self.active or not self.sessions:
            return False
        return any(s.contains(ts) for s in self.sessions)
