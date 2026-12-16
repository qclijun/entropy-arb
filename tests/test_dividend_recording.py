"""Dividend scanner ticket 03: per-leg clocks, effective deadlines, recording plan.

Acceptance: spec Testing T04 (CEX-only discovery reports both missing HL legs;
subscription completion confirmed only at first valid two-sided quote; late
discovery, hot-update failure, shared-subscription refcount/last-exit) and T05
(UTC; EWY 00:00:44 final arrival / 00:30 reduce-only / 01:00 settlement gives
at most 1756s at zero margin; arrival at 00:31 gives zero openable prompts;
OKX 00:58 halt; DST spring-forward; post-reopen eligibility lost).
"""
import datetime as dt
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.dividend_recording import (  # noqa: E402
    LegClock,
    RecordingConfig,
    RecordingRequest,
    UtcInterval,
    build_recording_plan,
    check_required_markets,
    effective_deadline,
    first_path_required_market_ids,
    handoff_status,
    interval_from_local,
    local_midnight_ts,
    openable_intervals,
    subscription_refcount_at,
    active_subscriptions,
)

UTC = dt.timezone.utc
ET = ZoneInfo("America/New_York")


def ts(hour=0, minute=0, sec=0, day=16):
    return int(dt.datetime(2026, 12, day, hour, minute, sec, tzinfo=UTC).timestamp())


def iv(start, end, tz_name="UTC"):
    return UtcInterval(start_ts=start, end_ts=end, tz_name=tz_name)


ELIGIBLE = (iv(ts(day=15), ts(1, 0)),)  # eligible until 01:00 settlement on the 16th


def leg(market, venue, banned=(), halted=(), eligible=ELIGIBLE, **kw):
    base = dict(increase_banned=tuple(banned), halted=tuple(halted),
                eligible=tuple(eligible), eligibility_snapshot_ts=ts(day=14),
                eligibility_verified=True,
                regular_settlement_ts=(ts(1, 0),), special_settlement_ts=ts(1, 0))
    base.update(kw)
    return LegClock(event_id="EWY01:CASH_DISTRIBUTION:2026Q4",
                    market_id=market, venue=venue, **base)


def ewy_legs():
    """EWY fixture: one leg goes reduce-only at 00:30, settlement at 01:00."""
    return (leg("binance.EWY", "binance"),
            leg("hl-io.EWY", "hl-io", banned=[iv(ts(0, 30), ts(1, 0))]))


H0, H1 = ts(day=15), ts(2, 0)  # horizon covering both fixture days


# --- T05 ---------------------------------------------------------------------

def test_t05_ewy_zero_margin_window_at_most_1756_seconds():
    a, b = ewy_legs()
    out = effective_deadline(a, b, evaluated_ts=ts(0, 0, 44),
                             horizon_start=H0, horizon_end=H1)
    assert out.openable is True
    assert out.original_deadline_ts == ts(0, 30)
    assert out.effective_deadline_ts == ts(0, 30)  # zero margin
    assert out.seconds_after_arrival == 1756
    assert out.seconds_left == 1756


def test_t05_late_final_arrival_at_0031_gives_zero_prompts():
    a, b = ewy_legs()
    at_arrival = effective_deadline(a, b, evaluated_ts=ts(0, 31),
                                    horizon_start=H0, horizon_end=H1)
    assert at_arrival.openable is False
    assert at_arrival.seconds_left == 0
    assert at_arrival.seconds_after_arrival == 0
    # The arrival gate itself: evaluating the fixture moment with a final that
    # only arrives at 00:31 must still promise zero openable seconds after it.
    gated = effective_deadline(a, b, evaluated_ts=ts(0, 0, 44),
                               final_arrival_ts=ts(0, 31),
                               horizon_start=H0, horizon_end=H1)
    assert gated.openable is False
    assert gated.seconds_after_arrival == 0


def test_t05_margin_shifts_effective_deadline_and_display_keeps_original():
    a, b = ewy_legs()
    out = effective_deadline(a, b, evaluated_ts=ts(0, 0, 44), safety_margin_sec=60,
                             horizon_start=H0, horizon_end=H1)
    assert out.original_deadline_ts == ts(0, 30)
    assert out.effective_deadline_ts == ts(0, 29)
    assert out.safety_margin_sec == 60
    assert out.seconds_left == 1696
    assert out.seconds_after_arrival == 1696


def test_t05_at_exact_deadline_stops_immediately():
    a, b = ewy_legs()
    just_before = effective_deadline(a, b, evaluated_ts=ts(0, 29, 59),
                                     horizon_start=H0, horizon_end=H1)
    assert just_before.openable is True and just_before.seconds_left == 1
    at = effective_deadline(a, b, evaluated_ts=ts(0, 30, 0),
                            horizon_start=H0, horizon_end=H1)
    assert at.openable is False and at.seconds_left == 0  # [start, end)


def test_t05_okx_0058_halt_is_deadline_and_no_restore_after_reopen_without_eligibility():
    okx = leg("okx.EWY", "okx", halted=[iv(ts(0, 58), ts(2, 0))],
              eligible=(iv(ts(day=15), ts(1, 0)),))
    other = leg("binance.EWY", "binance")
    out = effective_deadline(okx, other, evaluated_ts=ts(0, 57),
                             horizon_start=H0, horizon_end=ts(3, 0))
    assert out.openable is True
    assert out.original_deadline_ts == ts(0, 58)
    # After the 02:00 reopen the halt is over but eligibility ended at the
    # 01:00 settlement: increase-allowed alone must not restore prompts.
    after = effective_deadline(okx, other, evaluated_ts=ts(2, 30),
                               horizon_start=H0, horizon_end=ts(3, 0))
    assert okx.increase_allowed_at(ts(2, 30)) is True
    assert after.openable is False
    assert after.seconds_left == 0
    assert after.seconds_after_arrival == 0


def test_t05_dst_spring_forward_uses_zoneinfo_not_fixed_offset():
    start = dt.datetime(2026, 3, 8, 1, 30, tzinfo=ET)   # EST before the jump
    end = dt.datetime(2026, 3, 8, 3, 30, tzinfo=ET)     # EDT after the jump
    got = interval_from_local(start, end)
    assert got.start_ts == int(dt.datetime(2026, 3, 8, 6, 30, tzinfo=UTC).timestamp())
    assert got.end_ts == int(dt.datetime(2026, 3, 8, 7, 30, tzinfo=UTC).timestamp())
    assert got.end_ts - got.start_ts == 3600  # 2 wall hours, 1 real hour
    assert got.tz_name == "America/New_York"  # original tz retained
    # Local-midnight spacing across the jump is a 23h day, not 24h.
    assert local_midnight_ts(dt.date(2026, 3, 9), "America/New_York") \
        - local_midnight_ts(dt.date(2026, 3, 8), "America/New_York") == 23 * 3600


def test_t05_ex_us_open_and_settlement_are_separate_not_a_unified_countdown():
    a = leg("binance.EWY", "binance", ex_ts=ts(14, 30), us_open_ts=ts(14, 30))
    b = leg("hl-io.EWY", "hl-io", banned=[iv(ts(0, 30), ts(1, 0))],
            ex_ts=ts(14, 30), us_open_ts=ts(14, 30))
    out = effective_deadline(a, b, evaluated_ts=ts(0, 0, 44),
                             horizon_start=H0, horizon_end=H1)
    assert a.ex_ts == a.us_open_ts == ts(14, 30)
    assert a.regular_settlement_ts == (ts(1, 0),)
    assert out.original_deadline_ts == ts(0, 30)  # venue ban, not the US open
    assert out.original_deadline_ts != a.us_open_ts


def test_t05_unverified_eligibility_blocks_and_intersection_splits_on_ban():
    a, b = ewy_legs()
    unverified = leg("hl-io.EWY", "hl-io", eligibility_verified=False)
    out = effective_deadline(a, unverified, evaluated_ts=ts(0, 0, 44),
                             horizon_start=H0, horizon_end=H1)
    assert out.openable is False
    assert "eligibility_unknown" in out.reason
    # A mid-window ban splits the continuous interval into two windows.
    split = leg("hl-io.EWY", "hl-io", banned=[iv(ts(0, 10), ts(0, 20))])
    windows = openable_intervals(a, split, horizon_start=H0, horizon_end=H1)
    assert [(w.start_ts, w.end_ts) for w in windows] == [
        (ts(day=15), ts(0, 10)), (ts(0, 20), ts(1, 0))]


# --- T04 ---------------------------------------------------------------------

def req(market, venue, end, event="EWY01:CASH_DISTRIBUTION:2026Q4", **kw):
    base = dict(event_id=event, market_id=market, venue=venue,
                event_instant_ts=ts(0, 30, day=18), end_ts=end,
                discovered_ts=ts(day=14))
    base.update(kw)
    return RecordingRequest(**base)


REQUIRED = first_path_required_market_ids("EWY")


def test_t04_cex_only_discovery_reports_both_missing_hl_legs():
    assert REQUIRED == ("binance.EWY", "hl-io.EWY", "hl-xyz.EWY")
    assert check_required_markets(("binance.EWY",), REQUIRED) == ("hl-io.EWY", "hl-xyz.EWY")
    plan = build_recording_plan(
        [req("binance.EWY", "binance", ts(2, 0, day=18)),
         req("hl-io.EWY", "hl-io", ts(2, 0, day=18)),
         req("hl-xyz.EWY", "hl-xyz", ts(2, 0, day=18))],
        discovered_market_ids=("binance.EWY",), required_market_ids=REQUIRED,
        now_ts=ts(day=14))
    assert plan.missing_market_ids == ("hl-io.EWY", "hl-xyz.EWY")
    missing_gaps = [g for g in plan.gaps if g.kind == "MISSING_MARKET"]
    assert {g.market_id for g in missing_gaps} == {"hl-io.EWY", "hl-xyz.EWY"}


def _full_plan():
    return build_recording_plan(
        [req("binance.EWY", "binance", ts(2, 0, day=18)),
         req("hl-io.EWY", "hl-io", ts(2, 0, day=18)),
         req("hl-xyz.EWY", "hl-xyz", ts(2, 0, day=18))],
        discovered_market_ids=REQUIRED, required_market_ids=REQUIRED,
        now_ts=ts(day=14))


def test_t04_subscription_confirmed_only_at_first_valid_two_sided_quote():
    plan = _full_plan()
    loaded_only = handoff_status(
        plan, loaded_version=plan.version, acked_ts=ts(day=14, hour=1),
        actual_subscriptions=REQUIRED, first_valid_quotes={},
        evaluated_ts=ts(day=14, hour=2))
    assert loaded_only.confirmed is False
    assert loaded_only.status == "AWAITING_FIRST_VALID_QUOTE"
    assert all(not c.confirmed for c in loaded_only.confirmations)

    with_quotes = handoff_status(
        plan, loaded_version=plan.version, acked_ts=ts(day=14, hour=1),
        actual_subscriptions=REQUIRED,
        first_valid_quotes={m: ts(day=14, hour=1, minute=30) for m in REQUIRED},
        evaluated_ts=ts(day=14, hour=2))
    assert with_quotes.confirmed is True
    assert with_quotes.status == "CONFIRMED"
    assert all(c.confirmed for c in with_quotes.confirmations)


def test_t04_late_discovery_starts_immediately_and_marks_gap():
    ideal = ts(0, 30, day=18) - 72 * 3600
    late = ts(day=16)
    plan = build_recording_plan(
        [req("binance.EWY", "binance", ts(2, 0, day=18), discovered_ts=late)],
        discovered_market_ids=("binance.EWY",), required_market_ids=("binance.EWY",),
        now_ts=late)
    (need,) = plan.needs
    assert need.ideal_start_ts == ideal
    assert need.start_ts == late
    assert need.late_discovered is True
    gaps = [g for g in plan.gaps if g.kind == "LATE_DISCOVERY"]
    assert [(g.start_ts, g.end_ts) for g in gaps] == [(ideal, late)]


def test_t04_72h_prerecord_default_and_unknown_instant_falls_back_to_ex_midnight():
    known = req("binance.EWY", "binance", ts(2, 0, day=18))
    plan = build_recording_plan([known], discovered_market_ids=("binance.EWY",),
                                required_market_ids=("binance.EWY",), now_ts=ts(day=14))
    assert plan.needs[0].start_ts == ts(0, 30, day=18) - 72 * 3600
    assert plan.needs[0].late_discovered is False
    assert plan.gaps == ()

    unknown = req("binance.EWY", "binance", ts(2, 0, day=19), event_instant_ts=None,
                  ex_date=dt.date(2026, 12, 18), tz_name="America/New_York",
                  discovered_ts=ts(day=10))
    plan2 = build_recording_plan([unknown], discovered_market_ids=("binance.EWY",),
                                 required_market_ids=("binance.EWY",), now_ts=ts(day=10))
    assert plan2.needs[0].start_ts == local_midnight_ts(dt.date(2026, 12, 18),
                                                        "America/New_York")


def test_t04_hot_update_failure_old_version_never_confirms():
    plan = _full_plan()
    stale = handoff_status(
        plan, loaded_version="old-plan-version", acked_ts=ts(day=14, hour=1),
        actual_subscriptions=("binance.EWY",),  # recorder never picked up the HL legs
        first_valid_quotes={m: ts(day=14, hour=1) for m in REQUIRED},
        evaluated_ts=ts(day=14, hour=2))
    assert stale.confirmed is False
    assert stale.status == "HOT_UPDATE_FAILED"
    assert stale.missing_subscriptions == ("hl-io.EWY", "hl-xyz.EWY")
    # Adding a need changes the plan version, so the stale ack stays visible.
    bigger = build_recording_plan(
        [req("binance.EWY", "binance", ts(2, 0, day=18)),
         req("hl-io.EWY", "hl-io", ts(2, 0, day=18)),
         req("hl-xyz.EWY", "hl-xyz", ts(2, 0, day=18)),
         req("okx.EWY", "okx", ts(2, 0, day=18))],
        discovered_market_ids=REQUIRED + ("okx.EWY",),
        required_market_ids=REQUIRED, now_ts=ts(day=14))
    assert bigger.version != plan.version
    assert _full_plan().version == plan.version  # deterministic


def test_t04_shared_subscription_refcount_until_last_need_ends():
    first_end, last_end = ts(10, 0, day=18), ts(12, 0, day=18)
    plan = build_recording_plan(
        [req("hl-io.EWY", "hl-io", first_end, event="E1"),
         req("hl-io.EWY", "hl-io", last_end, event="E2"),
         req("binance.EWY", "binance", first_end, event="E1")],
        discovered_market_ids=("hl-io.EWY", "binance.EWY"),
        required_market_ids=("hl-io.EWY", "binance.EWY"), now_ts=ts(day=14))
    (shared,) = [s for s in plan.subscriptions if s.market_id == "hl-io.EWY"]
    assert shared.start_ts == ts(0, 30, day=18) - 72 * 3600
    assert shared.end_ts == last_end  # last need wins, not the first exit
    assert shared.event_ids == ("E1", "E2")
    assert subscription_refcount_at(plan, "hl-io.EWY", ts(9, 0, day=18)) == 2
    assert subscription_refcount_at(plan, "hl-io.EWY", ts(11, 0, day=18)) == 1
    assert subscription_refcount_at(plan, "hl-io.EWY", ts(12, 0, day=18)) == 0
    assert [s.market_id for s in active_subscriptions(plan, ts(11, 0, day=18))] \
        == ["hl-io.EWY"]


def test_t04_timeout_gap_when_unlock_never_observed():
    cfg = RecordingConfig(unlock_timeout_sec=3600)
    expected, now = ts(2, 0, day=18), ts(5, 0, day=18)
    plan = build_recording_plan(
        [req("binance.EWY", "binance", ts(3, 0, day=18),
             expected_unlock_ts=expected, observed_unlock_ts=None)],
        discovered_market_ids=("binance.EWY",), required_market_ids=("binance.EWY",),
        now_ts=now, cfg=cfg)
    gaps = [g for g in plan.gaps if g.kind == "TIMEOUT_UNLOCK"]
    assert [(g.start_ts, g.end_ts) for g in gaps] == [(ts(3, 0, day=18), now)]
    assert plan.needs[0].end_ts == now  # recording stays on while unlocked-out
    # Observed within the timeout: no gap.
    ok = build_recording_plan(
        [req("binance.EWY", "binance", ts(3, 0, day=18),
             expected_unlock_ts=expected, observed_unlock_ts=ts(2, 30, day=18))],
        discovered_market_ids=("binance.EWY",), required_market_ids=("binance.EWY",),
        now_ts=now, cfg=cfg)
    assert [g for g in ok.gaps if g.kind == "TIMEOUT_UNLOCK"] == []


# --- Review P2-7: recording plan -> xcollect --symbols text (spec §1/§3) -------

def test_review_recording_plan_symbols_text_loadable_by_xcollect(tmp_path):
    import sys as _sys
    _sys.path.insert(0, "tools")
    from xcollect import load_symbols  # noqa: E402
    from entropy_arb.cross.dividend_recording import recording_plan_symbols_text
    plan = build_recording_plan(
        [req("binance.EWY", "binance", ts(2, 0, day=18)),
         req("hl-io.EWY", "hl-io", ts(2, 0, day=18)),
         req("hl-xyz.EWY", "hl-xyz", ts(2, 0, day=18)),
         req("binance.SNDQ", "binance", ts(2, 0, day=18))],
        discovered_market_ids=REQUIRED + ("binance.SNDQ",),
        required_market_ids=REQUIRED, now_ts=ts(day=14))
    text = recording_plan_symbols_text(plan)
    assert text == "EWY\nSNDQ\n"  # one canonical symbol per line, deduped, sorted
    p = tmp_path / "symbols.txt"
    p.write_text(text)
    assert load_symbols(p) == {"EWY", "SNDQ"}
