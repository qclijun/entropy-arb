"""Dividend scanner: every __post_init__ validator pins its invariant (review).

Mutation-proof backfill per CODING_STANDARDS.md: each parametrised case below
constructs exactly one invalid object, so disabling that one raise (one-line
mutation) turns exactly its case red. One test function per __post_init__ site
(11 sites across the five dividend modules).
"""
import datetime as dt
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

from entropy_arb.cross.dividend_books import LegQuote  # noqa: E402
from entropy_arb.cross.dividend_events import (  # noqa: E402
    ComponentAmount,
    DividendConfig,
    EventRevision,
    LegRule,
)
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    FundingPoint,
    RoundTripInputs,
    SpecialFundingEntry,
    StressAssumptions,
)
from entropy_arb.cross.dividend_recording import RecordingConfig, UtcInterval  # noqa: E402

EX = dt.date(2026, 12, 18)


def _rule(**kw):
    base = dict(event_id="EWY01:CASH_DISTRIBUTION:2026Q4", venue="binance",
                native_id="binance.EWY", compensation="FULL",
                eligibility_snapshot_ts=40, eligibility_verified=True,
                exclusion_verified=True, basis="VERIFIED",
                evidence_expires_ts=10_000, verified_ts=50, source_ref="rule:1")
    base.update(kw)
    return LegRule(**base)


def _rt_inputs(**kw):
    base = dict(
        long_entry_vwap=100.0, short_entry_vwap=99.0,
        long_exit_vwap=98.0, short_exit_vwap=97.0,
        long_open_fee=0.01, short_open_fee=0.01,
        long_exit_fee=0.01, short_exit_fee=0.01,
        other_incremental_costs=0.0, distribution_amount_per_share=1.0,
        long_rule=_rule(), short_rule=_rule(venue="hl-io", native_id="hl-io.EWY"),
        as_of_ts=100)
    base.update(kw)
    return RoundTripInputs(**base)


# --- dividend_events: DividendConfig --------------------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(priority_floor_pct=-1.0), id="priority_floor_negative"),
    pytest.param(dict(scan_tiers_usd=()), id="scan_tiers_empty"),
    pytest.param(dict(scan_tiers_usd=(500.0, 500.0)), id="scan_tiers_duplicate"),
    pytest.param(dict(scan_tiers_usd=(0.0,)), id="scan_tiers_nonpositive"),
    pytest.param(dict(max_quote_age_ms=-1), id="quote_age_negative"),
    pytest.param(dict(max_leg_skew_ms=-1), id="leg_skew_negative"),
    pytest.param(dict(min_base_yield=-0.1), id="min_base_yield_negative"),
    pytest.param(dict(alert_cadence_sec=0), id="alert_cadence_zero"),
    pytest.param(dict(alert_confirm_samples=0), id="alert_samples_zero"),
    pytest.param(dict(safety_margin_sec=-1), id="safety_margin_negative"),
    pytest.param(dict(min_stress_per_share=math.nan), id="min_stress_nonfinite"),
], ids=lambda v: "")  # ids come from param()
def test_config_validator(kw):
    with pytest.raises(ValueError):
        DividendConfig(**kw)


# --- dividend_events: ComponentAmount --------------------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(kind="BOGUS"), id="bad_kind"),
    pytest.param(dict(status="BOGUS"), id="bad_status"),
    pytest.param(dict(amount_low=-1.0), id="negative_low"),
    pytest.param(dict(amount_low=None, amount_high=-1.0), id="negative_high"),
    pytest.param(dict(amount_low=3.0, amount_high=2.0), id="low_gt_high"),
    pytest.param(dict(status="ZERO_CONFIRMED", amount_low=1.0, amount_high=1.0),
                 id="zero_confirmed_nonzero"),
    pytest.param(dict(status="UNKNOWN", amount_low=1.0, amount_high=1.0),
                 id="unknown_with_amount"),
])
def test_component_amount_validator(kw):
    base = dict(kind="ORDINARY", status="FINAL", amount_low=1.0,
                amount_high=1.0, currency="USD")
    base.update(kw)
    with pytest.raises(ValueError):
        ComponentAmount(**base)


# --- dividend_events: EventRevision ------------------------------------------------

def _revision(**kw):
    base = dict(revision_id="r1", security_id="EWY01",
                action_type="CASH_DISTRIBUTION", batch="2026Q4", scope="ISSUER",
                ex_date=EX, received_ts=100, received_seq=1, source_ref="issuer")
    base.update(kw)
    return EventRevision(**base)


@pytest.mark.parametrize("kw", [
    pytest.param(dict(scope="BOGUS"), id="bad_scope"),
    pytest.param(dict(announcement_status="BOGUS"), id="bad_announcement_status"),
    pytest.param(dict(security_id=" "), id="blank_security"),
    pytest.param(dict(batch=" "), id="blank_batch"),
])
def test_event_revision_validator(kw):
    with pytest.raises(ValueError):
        _revision(**kw)


# --- dividend_events: LegRule -------------------------------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(compensation="BOGUS"), id="bad_compensation"),
    pytest.param(dict(basis="BOGUS"), id="bad_basis"),
    pytest.param(dict(compensation="PARTIAL", compensation_fraction=None),
                 id="partial_no_fraction"),
    pytest.param(dict(compensation="PARTIAL", compensation_fraction=1.0),
                 id="partial_fraction_at_one"),
    pytest.param(dict(compensation="PARTIAL", compensation_fraction=0.0),
                 id="partial_fraction_zero"),
])
def test_leg_rule_validator(kw):
    with pytest.raises(ValueError):
        _rule(**kw)


# --- dividend_books: LegQuote --------------------------------------------------------

def _quote(**kw):
    base = dict(market_id="binance.EWY", received_seq=1, received_ts_ms=1000,
                bids=((99.0, 1.0),), asks=((100.0, 1.0),), age_ms=10)
    base.update(kw)
    return LegQuote(**base)


@pytest.mark.parametrize("kw", [
    pytest.param(dict(asks=((0.0, 1.0),)), id="zero_price"),
    pytest.param(dict(asks=((math.nan, 1.0),)), id="nonfinite_price"),
    pytest.param(dict(bids=((99.0, -1.0),)), id="negative_qty"),
    pytest.param(dict(bids=((99.0, math.nan),)), id="nonfinite_qty"),
    pytest.param(dict(fast_levels=-1), id="negative_fast_levels"),
])
def test_leg_quote_validator(kw):
    with pytest.raises(ValueError):
        _quote(**kw)


# --- dividend_funding: FundingPoint ---------------------------------------------------

def _point(**kw):
    base = dict(venue="binance", market_id="binance.EWY", settlement_ts=1500,
                side=+1, rate=0.001, mark_price=100.0)
    base.update(kw)
    return FundingPoint(**base)


@pytest.mark.parametrize("kw", [
    pytest.param(dict(side=0), id="bad_side"),
    pytest.param(dict(rate=math.nan), id="nonfinite_rate"),
    pytest.param(dict(mark_price=0.0), id="zero_mark"),
    pytest.param(dict(mark_price=-1.0), id="negative_mark"),
    pytest.param(dict(fx_to_quote=math.nan), id="nonfinite_fx"),
    pytest.param(dict(fx_to_quote=0.0), id="nonpositive_fx"),
])
def test_funding_point_validator(kw):
    with pytest.raises(ValueError):
        _point(**kw)


# --- dividend_funding: SpecialFundingEntry ----------------------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(kind="REGULAR"), id="bad_kind"),
    pytest.param(dict(settlement_id="  "), id="blank_settlement_id"),
    pytest.param(dict(amount_per_share=math.inf), id="nonfinite_amount"),
])
def test_special_funding_entry_validator(kw):
    base = dict(venue="binance", settlement_id="sp-1", amount_per_share=1.0)
    base.update(kw)
    with pytest.raises(ValueError):
        SpecialFundingEntry(**base)


# --- dividend_funding: StressAssumptions ---------------------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(comp_shortfall_per_share=-1.0), id="negative_comp_shortfall"),
    pytest.param(dict(short_overcharge_per_share=-1.0), id="negative_short_overcharge"),
    pytest.param(dict(exit_spread_worsening_per_share=-1.0), id="negative_exit_worsening"),
])
def test_stress_assumptions_validator(kw):
    with pytest.raises(ValueError):
        StressAssumptions(**kw)


# --- dividend_funding: RoundTripInputs ---------------------------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(long_entry_vwap=0.0), id="bad_long_entry_vwap"),
    pytest.param(dict(short_entry_vwap=-1.0), id="bad_short_entry_vwap"),
    pytest.param(dict(long_exit_vwap=-1.0), id="bad_long_exit_vwap"),
    pytest.param(dict(short_exit_vwap=math.nan), id="bad_short_exit_vwap"),
    pytest.param(dict(long_open_fee=-1.0), id="negative_open_fee"),
    pytest.param(dict(other_incremental_costs=-1.0), id="negative_other_costs"),
    pytest.param(dict(distribution_amount_per_share=math.nan),
                 id="nonfinite_distribution"),
])
def test_round_trip_inputs_validator(kw):
    with pytest.raises(ValueError):
        _rt_inputs(**kw)


# --- dividend_recording: UtcInterval + RecordingConfig ----------------------------------

@pytest.mark.parametrize("kw", [
    pytest.param(dict(start_ts=10, end_ts=9), id="end_before_start"),
])
def test_utc_interval_validator(kw):
    with pytest.raises(ValueError):
        UtcInterval(**kw)


@pytest.mark.parametrize("kw", [
    pytest.param(dict(pre_record_sec=-1), id="negative_pre_record"),
    pytest.param(dict(unlock_timeout_sec=-1), id="negative_unlock_timeout"),
])
def test_recording_config_validator(kw):
    with pytest.raises(ValueError):
        RecordingConfig(**kw)
