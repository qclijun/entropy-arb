"""Replay gate: shared invariants, coverage, and fault-hook plumbing."""
import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.gate import (Run, Tape, _check_reject, _check_sunday,  # noqa: E402
                                    coverage, integrity)
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.replay import Step  # noqa: E402
from entropy_arb.maker.window import Weekend  # noqa: E402

DAY = datetime.date(2026, 11, 9)
WK = Weekend(open_ts=0.0, close_ts=1000.0, check_ts=1900.0, sunday_ts=900.0,
             trading_open_ts=5000.0, unwind_deadline_ts=6000.0,
             cash_close_ts=7000.0, trading_day=DAY)
CFG = {"window": {"t_end_buffer_sec": 1800.0},
       "sim_hedge": {"min_qty": 0.0035, "min_notional_usd": 10.0}}


def step(ts, *, booked=0.0, venue=None, hedge=0.0, hedge_venue=None, bids=0, asks=0,
         bad=0, mid=1000.0):
    return Step(ts, booked, booked if venue is None else venue, hedge,
                hedge if hedge_venue is None else hedge_venue,
                bids, asks, bad, 0, 0, mid, ())


def run(*steps):
    return Run("test", "", CFG, Ledger(":memory:"), list(steps), [], WK)


def test_integrity_flags_mismatch_doubles_and_position_rule_breaks():
    failures = integrity(run(step(10.0, booked=0.0, venue=0.5, bids=2, bad=1)))
    assert any("ledger/venue mismatch" in f for f in failures)
    assert any("two orders on a side" in f for f in failures)
    assert any("position rules" in f for f in failures)


def test_naked_exposure_is_checked_from_the_sunday_2000_switch():
    before = integrity(run(step(2000.0, booked=1.0)))          # switch is 2800
    assert not any("naked" in f for f in before)
    after = integrity(run(step(3000.0, booked=1.0)))
    assert any("naked exposure" in f for f in after)


def test_weekend_quotes_after_the_close_are_a_failure():
    failures = integrity(run(step(1100.0, bids=1)))
    assert any("after the close" in f for f in failures)


def test_coverage_needs_depth_through_the_close_and_hedge_through_cash_close():
    depth = [(float(t), {}) for t in range(0, 2800, 300)] + [(2800.0, {})]
    full = Tape(depth, [(0.0, 1.0, 1.0, "buy"), (7000.0, 1.0, 1.0, "buy")],
                [(0.0, 1.0, 2.0), (7000.0, 1.0, 2.0)])
    ok, _ = coverage(full, WK, 1800.0)
    assert ok
    short = Tape([(0.0, {}), (900.0, {})], full.trades, full.hedge)
    ok, what = coverage(short, WK, 1800.0)
    assert not ok and "depth" in what
    holed = Tape([(0.0, {}), (2800.0, {})], full.trades, full.hedge)
    ok, what = coverage(holed, WK, 1800.0)
    assert not ok and "gap" in what


def test_sunday_check_requires_flat_legs_through_the_2000_switch():
    led = Ledger(":memory:")
    led.append("window_check", ts=1900.0, market="SNDK", ok=False, live_orders=True)
    led.append("risk_level", ts=1900.0, market="SNDK", trigger="weekend_close", level="L3",
               active=True, value=1.0, threshold=0.0, gate_level="L3")
    flat = [step(float(t), mid=1000.0) for t in range(1960, 2801, 60)]
    assert _check_sunday(Run("x", "", CFG, led, flat, [], WK), at=1900.0) == []
    naked = flat + [step(2500.0, booked=1.0)]
    assert any("not matched" in f for f in
               _check_sunday(Run("x", "", CFG, led, naked, [], WK), at=1900.0))


def test_reject_check_keeps_the_other_side_quoting():
    led = Ledger(":memory:")
    led.append("side_backoff", ts=0.0, market="SNDK", coid="c", side="buy", until=100.0)
    led.append("place_result", ts=0.0, market="SNDK", coid="c", result="rejected_post_only")
    good = [step(float(t), asks=1) for t in range(10, 91, 10)] + [step(110.0, asks=1)]
    assert _check_reject(Run("x", "", CFG, led, good, [], WK)) == []
    bad = [step(10.0), step(110.0, asks=1)]
    assert any("other side" in f for f in _check_reject(Run("x", "", CFG, led, bad, [], WK)))
