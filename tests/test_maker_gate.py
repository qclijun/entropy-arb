"""Replay gate: shared invariants, coverage, and fault-hook plumbing."""
import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.gate import (Run, Tape, _check_reject, _check_sunday,  # noqa: E402
                                    coverage, find_gaps, format_coverage_report,
                                    integrity, load_tape, pick_weekend,
                                    tape_coverage_report)
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.replay import Step  # noqa: E402
from entropy_arb.maker.window import ET, Weekend  # noqa: E402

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


def _et_ts(y, m, d, hh=0, mm=0):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=ET).timestamp()


def test_find_gaps_detects_edge_internal_and_empty_gaps():
    assert find_gaps([350.0, 600.0, 1000.0], 0.0, 1400.0, 300.0) == [
        (0.0, 350.0),
        (600.0, 1000.0),
        (1000.0, 1400.0),
    ]
    assert find_gaps([], 0.0, 600.0, 300.0) == [(0.0, 600.0)]
    assert find_gaps([], 0.0, 200.0, 300.0) == []


def test_tape_coverage_report_splits_weekends_and_weekdays_with_rth_and_gaps():
    wcfg = {
        "start_offset_sec": 300.0,
        "t_end_buffer_sec": 1800.0,
        "t_unwind_deadline_et": "15:30",
        "holidays": [],
    }
    # Span: Thu 2026-11-12 00:00 ET -> Tue 2026-11-17 12:00 ET (ongoing Tue at now_ts=12:00)
    t_start = _et_ts(2026, 11, 12, 0, 0)
    t_now = _et_ts(2026, 11, 17, 12, 0)
    # 1-minute samples, dropping 10 min on Thu RTH (10:01..10:10) to force one weekday gap
    gap_lo, gap_hi = _et_ts(2026, 11, 12, 10, 0), _et_ts(2026, 11, 12, 10, 11)
    times = [float(t) for t in range(int(t_start), int(t_now) + 1, 60)
             if not (gap_lo < t < gap_hi)]
    tape = Tape(
        depth=[(t, {}) for t in times],
        trades=[
            (t_start, 100.0, 10.0, "buy"),
            (_et_ts(2026, 11, 13, 20, 5), 100.0, 10.0, "buy"),
            (_et_ts(2026, 11, 16, 16, 0), 100.0, 10.0, "sell"),
            (t_now, 100.0, 10.0, "sell"),
        ],
        hedge=[(t, 99.9, 100.1) for t in times],
    )
    rep = tape_coverage_report(tape, wcfg, max_gap_sec=300.0, now_ts=t_now)
    assert len(rep["weekends"]) == 1
    assert rep["weekends"][0]["full"] is True
    assert rep["weekends"][0]["depth_gaps"] == []

    by_day = {d["date"]: d for d in rep["weekdays"]}
    assert list(by_day) == ["2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17"]
    # Fri 2026-11-13 ends at 20:00 ET (20:00+ belongs to weekend): 390 RTH min, 810 offhours min
    assert by_day["2026-11-13"]["rth_depth_min"] == 390
    assert by_day["2026-11-13"]["offhours_depth_min"] == 810
    assert by_day["2026-11-13"]["complete"] is True
    # Thu 2026-11-12 records the 11-min RTH gap
    assert len(by_day["2026-11-12"]["depth_gaps"]) == 1
    assert by_day["2026-11-12"]["depth_gaps"][0]["minutes"] == 11.0
    # Ongoing Tue 2026-11-17 stops at now_ts=12:00 ET without flagging future hours as gaps
    assert by_day["2026-11-17"]["depth_gaps"] == []
    assert by_day["2026-11-17"]["rth_depth_min"] == 150  # 09:30..11:59 ET
    assert by_day["2026-11-17"]["status"] == "LIVE"
    text = format_coverage_report(rep)
    assert "[LIVE] 2026-11-17" in text
    assert "Thu 11-12 10:00 ET -> Thu 11-12 10:11 ET" in text


def test_weekend_with_hedge_gaps_is_not_full_and_latest_requires_depth():
    wcfg = {
        "start_offset_sec": 300.0,
        "t_end_buffer_sec": 1800.0,
        "t_unwind_deadline_et": "15:30",
        "holidays": [],
    }
    f_lo, f_hi = _et_ts(2026, 11, 13, 20, 5), _et_ts(2026, 11, 16, 16, 0)
    full_times = [float(t) for t in range(int(f_lo), int(f_hi) + 1, 60)]
    # Drop 2 hours of Lighter hedge samples mid-Saturday
    h_gap_lo, h_gap_hi = _et_ts(2026, 11, 14, 10, 0), _et_ts(2026, 11, 14, 12, 0)
    # Also include trades on a newer weekend that has NO depth rows
    next_wk_ts = _et_ts(2026, 11, 21, 10, 0)
    tape = Tape(
        depth=[(t, {}) for t in full_times],
        trades=[(f_lo, 100.0, 10.0, "buy"), (f_hi, 100.0, 10.0, "sell"), (next_wk_ts, 100.0, 10.0, "buy")],
        hedge=[(t, 99.9, 100.1) for t in full_times if not (h_gap_lo < t < h_gap_hi)] + [(next_wk_ts, 99.9, 100.1)],
    )
    rep = tape_coverage_report(tape, wcfg, max_gap_sec=300.0)
    assert rep["weekends"][0]["full"] is False
    assert len(rep["weekends"][0]["hedge_gaps"]) == 1
    assert pick_weekend(tape, wcfg, "latest").trading_day == datetime.date(2026, 11, 16)


def test_pick_weekend_prefers_latest_full_and_falls_back_to_first_partial():
    wcfg = {
        "start_offset_sec": 300.0,
        "t_end_buffer_sec": 1800.0,
        "t_unwind_deadline_et": "15:30",
        "holidays": [],
    }
    # Weekend 1 (Fri 11-06 20:00 ET): partial (only Sun 05:51..Mon 16:00)
    p_lo, p_hi = _et_ts(2026, 11, 8, 5, 51), _et_ts(2026, 11, 9, 16, 0)
    # Weekend 2 (Fri 11-13 20:00 ET): full
    f_lo, f_hi = _et_ts(2026, 11, 13, 20, 5), _et_ts(2026, 11, 16, 16, 0)
    partial_times = [float(t) for t in range(int(p_lo), int(p_hi) + 1, 60)]
    full_times = [float(t) for t in range(int(f_lo), int(f_hi) + 1, 60)]

    partial_only = Tape(
        depth=[(t, {}) for t in partial_times],
        trades=[(p_lo, 100.0, 10.0, "buy"), (p_hi, 100.0, 10.0, "sell")],
        hedge=[(t, 99.9, 100.1) for t in partial_times],
    )
    assert pick_weekend(partial_only, wcfg, "auto").trading_day == datetime.date(2026, 11, 9)

    both = Tape(
        depth=[(t, {}) for t in partial_times + full_times],
        trades=[
            (p_lo, 100.0, 10.0, "buy"),
            (p_hi, 100.0, 10.0, "sell"),
            (f_lo, 100.0, 10.0, "buy"),
            (f_hi, 100.0, 10.0, "sell"),
        ],
        hedge=[(t, 99.9, 100.1) for t in partial_times + full_times],
    )
    assert pick_weekend(both, wcfg, "auto").trading_day == datetime.date(2026, 11, 16)
    assert pick_weekend(both, wcfg, "first").trading_day == datetime.date(2026, 11, 9)
    assert pick_weekend(both, wcfg, "latest").trading_day == datetime.date(2026, 11, 16)


def test_load_tape_passes_lighter_market_id_for_xbooks_dir(tmp_path):
    depth_csv = tmp_path / "depth.csv"
    depth_csv.write_text("time_utc,market,mid,spread_bps,bid_0_1,bid_1_2,bid_2_3,bid_3_4,bid_4_5,bid_5_10,bid_10_25,ask_0_1,ask_1_2,ask_2_3,ask_3_4,ask_4_5,ask_5_10,ask_10_25\n")
    trades_csv = tmp_path / "trades.csv"
    trades_csv.write_text("ts,price,notional,aggressor\n")
    xdir = tmp_path / "xbooks"
    (xdir / "2026-11-18").mkdir(parents=True)
    (xdir / "2026-11-18" / "lighter.SNDK.csv").write_text("ts,age_ms,bids,asks\n1795000000,10,100.0:1.0,100.2:1.0\n")
    cfg = {
        "maker": {"market": "SNDK-USD.P"},
        "hedge": {"market": "SNDK"},
        "replay": {"depth_csv": str(depth_csv), "trades_csv": str(trades_csv), "hedge_book_csv": str(xdir)},
    }
    tape = load_tape(cfg)
    assert tape.hedge == [(1795000000.0, 100.0, 100.2)]
