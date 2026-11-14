"""Weekend window times in ET (across DST), trading-day roll-forward, eligibility."""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.window import eligibility, weekly_budget, weekend_for  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "ondo-rewards-schedule-2026-11-13.json")
CFG = {"start_offset_sec": 300.0, "t_end_buffer_sec": 1800.0, "min_weekly_budget_usd": 2500.0,
       "eligible_markets": ["SNDK"], "eligible_count": 20, "holidays": ["2027-01-18"],
       "t_unwind_deadline_et": "15:30"}


def utc(s):
    return dt.datetime.fromisoformat(s).timestamp()


def test_window_times_in_eastern_standard_time():
    w = weekend_for(utc("2026-11-11T12:00:00+00:00"), CFG)  # a Wednesday: the coming weekend
    assert w.open_ts == utc("2026-11-14T01:05:00+00:00")     # Fri 20:05 EST
    assert w.close_ts == utc("2026-11-16T00:30:00+00:00")    # Sun 19:30 EST
    assert w.check_ts == utc("2026-11-16T00:45:00+00:00")    # Sun 19:45 EST
    assert w.sunday_ts == utc("2026-11-15T05:00:00+00:00")
    assert w.trading_open_ts == utc("2026-11-16T14:30:00+00:00")  # Mon 09:30 EST
    assert w.unwind_deadline_ts == utc("2026-11-16T20:30:00+00:00")  # Mon 15:30 EST
    assert w.cash_close_ts == utc("2026-11-16T21:00:00+00:00")     # Mon 16:00 EST
    assert w.trading_day == dt.date(2026, 11, 16)


def test_dst_start_weekend_opens_in_est_and_switches_in_edt():
    w = weekend_for(utc("2026-03-06T12:00:00+00:00"), CFG)  # Friday morning
    assert w.open_ts == utc("2026-03-07T01:05:00+00:00")
    assert w.check_ts == utc("2026-03-08T23:45:00+00:00")   # Sun 19:45 EDT


def test_dst_end_weekend_opens_in_edt_and_switches_in_est():
    w = weekend_for(utc("2026-10-30T12:00:00+00:00"), CFG)
    assert w.open_ts == utc("2026-10-31T00:05:00+00:00")
    assert w.check_ts == utc("2026-11-02T00:45:00+00:00")   # Sun 19:45 EST


def test_a_weekend_lasts_until_the_next_trading_day_closes():
    this = utc("2026-11-16T00:45:00+00:00")
    assert weekend_for(utc("2026-11-14T15:00:00+00:00"), CFG).check_ts == this
    assert weekend_for(utc("2026-11-16T03:00:00+00:00"), CFG).check_ts == this   # Sun 22:00: restart
    assert weekend_for(utc("2026-11-16T20:59:00+00:00"), CFG).check_ts == this   # Monday unwind
    assert weekend_for(utc("2026-11-16T21:00:00+00:00"), CFG).check_ts == utc("2026-11-23T00:45:00+00:00")


def test_monday_holiday_rolls_the_trading_day_forward():
    w = weekend_for(utc("2027-01-15T12:00:00+00:00"), CFG)
    assert w.trading_day == dt.date(2027, 1, 19)
    assert w.trading_open_ts == utc("2027-01-19T14:30:00+00:00")       # Tuesday 09:30 EST
    assert weekend_for(utc("2027-01-18T15:00:00+00:00"), CFG) == w      # holiday Monday: same weekend


def test_eligibility_from_the_recorded_schedule():
    with open(FIXTURE) as f:
        sched = json.load(f)
    w3 = weekend_for(utc("2026-11-11T12:00:00+00:00"), CFG)  # W3 maker pool 125k / 20 markets
    assert eligibility(sched, "SNDK", w3, CFG) == (None, 6250.0)
    assert eligibility(sched, "DRAM", w3, CFG)[0] == "DRAM not in eligible_markets"
    reason, budget = eligibility(sched, "SNDK", w3, {**CFG, "min_weekly_budget_usd": 7000.0})
    assert budget == 6250.0 and "below" in reason
    w4 = weekend_for(utc("2026-11-18T12:00:00+00:00"), CFG)  # not scheduled yet
    assert "no reward week" in eligibility(sched, "SNDK", w4, CFG)[0]


def test_weekly_budget_is_none_outside_a_scheduled_week():
    with open(FIXTURE) as f:
        sched = json.load(f)
    assert weekly_budget(sched, utc("2026-11-11T12:00:00+00:00"), 20) == 6250.0
    assert weekly_budget(sched, utc("2026-11-18T12:00:00+00:00"), 20) is None
