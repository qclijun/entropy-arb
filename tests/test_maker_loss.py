"""Net trading loss (spec 6.3): both legs, fees, funding, exit cost; weekly and total.

Hand calculations in this file are the reference for the ledger-derived figure.
Profits reduce a loss; rewards are never part of it.
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.loss import Leg, LossTracker, net_value, week_start  # noqa: E402
from entropy_arb.maker.venue import Fill  # noqa: E402
from entropy_arb.maker.window import ET  # noqa: E402

ONDO, HEDGE = "SNDK-USD.P", "SNDK"
MARKS = {("ondo", ONDO): 950.0, ("lighter", HEDGE): 945.0}


def ts(year, month, day, hour, minute=0):
    return datetime.datetime(year, month, day, hour, minute, tzinfo=ET).timestamp()


def legs():
    return (Leg("ondo", ONDO, 15.0), Leg("lighter", HEDGE, 5.0))


def fill(led, at, venue, market, side, px, qty, fee=0.0, fill_id=None):
    led.append("fill", ts=at, venue=venue, market=market, coid="c",
               fill_id=fill_id or f"{venue}-{at}-{side}", side=side, px=px, qty=qty, fee=fee)


def funding(led, at, venue, market, amount, settlement_id):
    led.book_funding(venue, settlement_id, ts=at, market=market, amount=amount)


def test_hand_computed_value_includes_fees_funding_and_exit_cost():
    led = Ledger(":memory:")
    at = ts(2026, 11, 13, 21, 0)
    fill(led, at, "ondo", ONDO, "buy", 1000.0, 1.0, fee=0.5)
    fill(led, at, "lighter", HEDGE, "sell", 990.0, 1.0)
    funding(led, at, "ondo", ONDO, 1.25, "f1")       # paid
    funding(led, at, "lighter", HEDGE, -0.25, "f2")  # received

    v = net_value(led, MARKS, legs())
    # cash -10.00 + mark 5.00 = -5.00; fees 0.50; funding 1.25 - 0.25 = 1.00
    # exit 950 * 15 bps + 945 * 5 bps = 1.425 + 0.4725 = 1.8975
    assert (v.cash, v.mark, v.fees, v.funding, v.exit_cost) == (-10.0, 5.0, 0.5, 1.0, 1.8975)
    assert round(v.net_value, 6) == -8.3975


def test_week_boundary_is_the_friday_window_open():
    offset = 300.0
    this_week, last_week = ts(2026, 11, 13, 20, 5), ts(2026, 11, 6, 20, 5)
    assert week_start(ts(2026, 11, 12, 23, 59), offset) == last_week
    assert week_start(ts(2026, 11, 13, 20, 4), offset) == last_week
    assert week_start(ts(2026, 11, 13, 20, 5), offset) == this_week
    assert week_start(ts(2026, 11, 19, 23, 59), offset) == this_week
    assert week_start(ts(2026, 11, 20, 20, 4), offset) == this_week
    assert week_start(ts(2026, 11, 20, 20, 5), offset) == ts(2026, 11, 20, 20, 5)
    # Friday 00:30 after the spring DST change still points at the previous Friday.
    assert week_start(ts(2026, 3, 13, 0, 30), offset) == ts(2026, 3, 6, 20, 5)


def test_weekly_loss_restarts_at_the_friday_open_and_reads_both_venues():
    led = Ledger(":memory:")
    tracker = LossTracker(led, legs(), week_offset_sec=300.0)
    assert tracker.snapshot(ts(2026, 11, 13, 12, 0), MARKS).weekly_loss == 0.0

    thursday = ts(2026, 11, 13, 13, 0)                # Friday 20:05 ET has not arrived
    fill(led, thursday, "ondo", ONDO, "buy", 1000.0, 1.0)
    fill(led, thursday, "ondo", ONDO, "sell", 900.0, 1.0)
    before = tracker.snapshot(ts(2026, 11, 13, 14, 0), MARKS)
    assert round(before.weekly_loss, 6) == 100.0      # realized loss, flat
    assert round(before.total_loss, 6) == 100.0

    friday = ts(2026, 11, 13, 20, 6)                  # the new natural week
    fill(led, friday, "ondo", ONDO, "buy", 1000.0, 1.0)
    after = tracker.snapshot(ts(2026, 11, 13, 21, 0), MARKS)
    # new week: buy 1000 marked 950 = -50, exit 950 * 15 bps = 1.425
    assert round(after.weekly_loss, 6) == 51.425
    assert round(after.total_loss, 6) == 151.425


def test_funding_on_each_venue_is_charged_and_deduplicated():
    led = Ledger(":memory:")
    at = ts(2026, 11, 13, 21, 0)
    funding(led, at, "ondo", ONDO, 2.0, "same-id")
    funding(led, at, "ondo", ONDO, 2.0, "same-id")    # settlement replayed
    funding(led, at, "lighter", HEDGE, -0.5, "same-id")
    v = net_value(led, MARKS, legs())
    assert (v.fees, v.funding) == (0.0, 1.5)          # 2.0 paid - 0.5 received


def test_profits_offset_total_loss_and_rewards_are_ignored():
    led = Ledger(":memory:")
    at = ts(2026, 11, 13, 21, 0)
    fill(led, at, "ondo", ONDO, "buy", 900.0, 1.0)
    fill(led, at, "ondo", ONDO, "sell", 1000.0, 1.0)   # +100 realized
    fill(led, at + 1, "ondo", ONDO, "buy", 1000.0, 1.0)
    fill(led, at + 1, "ondo", ONDO, "sell", 900.0, 1.0)  # -100 realized
    led.append("reward", ts=at, market=ONDO, venue="ondo", amount=50.0)
    v = net_value(led, MARKS, legs())
    assert v.net_value == 0.0                        # profit offsets the later loss
    tracker = LossTracker(led, legs(), week_offset_sec=300.0)
    assert tracker.snapshot(ts(2026, 11, 13, 22, 0), MARKS).total_loss == 0.0

    fill(led, at + 2, "ondo", ONDO, "buy", 1000.0, 1.0)
    fill(led, at + 2, "ondo", ONDO, "sell", 800.0, 1.0)  # -200 realized
    assert round(net_value(led, MARKS, legs()).net_value, 6) == -200.0


def test_legs_without_a_mark_fall_back_to_the_last_fill_price():
    led = Ledger(":memory:")
    at = ts(2026, 11, 13, 21, 0)
    fill(led, at, "ondo", ONDO, "buy", 1000.0, 1.0)
    v = net_value(led, {}, legs())
    assert v.mark == 1000.0 and v.exit_cost == 1.5


def test_a_venue_fill_fee_reaches_the_loss():
    led = Ledger(":memory:")
    at = ts(2026, 11, 13, 21, 0)
    led.book_fill("ondo", Fill("f1", "c", ONDO, "buy", 1000.0, 1.0, at, fee=0.7))
    v = net_value(led, MARKS, legs())
    assert v.fees == 0.7 and v.cash == -1000.0


def test_restart_reuses_the_weeks_anchor():
    led = Ledger(":memory:")
    start = ts(2026, 11, 13, 20, 5)
    tracker = LossTracker(led, legs(), week_offset_sec=300.0)
    tracker.snapshot(start, MARKS)
    fill(led, start + 60, "ondo", ONDO, "buy", 1000.0, 1.0)
    fill(led, start + 60, "ondo", ONDO, "sell", 950.0, 1.0)   # -50 realized
    assert round(tracker.snapshot(start + 120, MARKS).weekly_loss, 6) == 50.0

    restarted = LossTracker(led, legs(), week_offset_sec=300.0)
    assert round(restarted.snapshot(start + 180, MARKS).weekly_loss, 6) == 50.0


def test_late_pre_week_fill_recomputes_the_anchor():
    led = Ledger(":memory:")
    start = ts(2026, 11, 13, 20, 5)
    tracker = LossTracker(led, legs(), week_offset_sec=300.0)
    assert tracker.snapshot(start + 60, MARKS).weekly_loss == 0.0

    # REST backfills a Thursday round trip only after the new week's anchor exists.
    fill(led, ts(2026, 11, 13, 19, 0), "ondo", ONDO, "buy", 1000.0, 1.0)
    fill(led, ts(2026, 11, 13, 19, 1), "ondo", ONDO, "sell", 900.0, 1.0)
    state = tracker.snapshot(start + 120, MARKS)
    assert round(state.weekly_loss, 6) == 0.0        # last week's loss, not this week's
    assert round(state.total_loss, 6) == 100.0
