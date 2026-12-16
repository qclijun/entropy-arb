"""Dividend scanner ticket 04 (funding): round-trip cashflows + stress (T07/T08).

T07 exact arithmetic (per share): entry long 139.69 / short 128.69, exit long
120.86 / short 121.08, long special compensation 16.0816, long regular funding
income +0.02777, short regular funding expense -0.695, four fees totalling
0.24267, other costs explicitly 0 -> net 3.95170 (+/-1e-5). A duplicated
special-funding ledger row must not change the result.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.dividend_events import LegRule  # noqa: E402
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    ExitEvidence,
    FundingPoint,
    MarginPressureInput,
    RoundTripInputs,
    SpecialFundingEntry,
    StressAssumptions,
    dedupe_special,
    extra_funding_between,
    regular_funding_net,
    round_trip_breakdown,
)

ENTRY, EXIT = 1000, 2000
DELAYED_EXIT = 3000


def rule(venue, native, kind="FULL"):
    return LegRule(event_id="EWY01:CASH_DISTRIBUTION:2026Q4", venue=venue,
                   native_id=native, compensation=kind,
                   eligibility_snapshot_ts=40, eligibility_verified=True,
                   exclusion_verified=True, basis="VERIFIED",
                   evidence_expires_ts=10_000, verified_ts=50, source_ref="rule:1")


LONG_RULE = rule("binance", "binance.EWY")
SHORT_RULE = rule("hl-io", "hl-io.EWY")


def cash_point(venue, market, side, cash, ts=1500, settlement_id="reg-1", price=100.0):
    """A REGULAR point whose signed per-share cashflow is exactly `cash`."""
    rate = -cash / (side * price)
    return FundingPoint(venue=venue, market_id=market, settlement_ts=ts, side=side,
                        rate=rate, mark_price=price, kind="REGULAR",
                        settlement_id=settlement_id, source_ref="pred:1")


def specials(*rows):
    return tuple(SpecialFundingEntry(venue="binance", kind="SPECIAL",
                                     settlement_id=sid, amount_per_share=amt)
                 for sid, amt in rows)


def inputs(**kw):
    base = dict(
        long_entry_vwap=139.69, short_entry_vwap=128.69,
        long_exit_vwap=120.86, short_exit_vwap=121.08,
        long_open_fee=0.07, short_open_fee=0.05,
        long_exit_fee=0.07, short_exit_fee=0.05267,
        other_incremental_costs=0.0,
        distribution_amount_per_share=16.0816,
        long_rule=LONG_RULE, short_rule=SHORT_RULE, as_of_ts=900,
        long_specials=specials(("sp-1", 16.0816)),
        short_specials=(),
        long_funding_points=(cash_point("binance", "binance.EWY", +1, 0.02777),),
        short_funding_points=(cash_point("hl-io", "hl-io.EWY", -1, -0.695, settlement_id="reg-2"),),
        entry_ts=ENTRY, expected_exit_ts=EXIT, delayed_exit_ts=2500,
        exit_evidence=ExitEvidence(expected_exit_ts=EXIT, basis="SAME_SCALE_EXIT_BOOK",
                                   reliable=True, source_ref="book:exit"),
        tier_usd=500.0, matched_qty=3.57,
        stress=StressAssumptions(comp_shortfall_per_share=0.0,
                                 short_overcharge_per_share=0.0,
                                 exit_spread_worsening_per_share=0.0),
    )
    base.update(kw)
    return RoundTripInputs(**base)


# --- T07 -----------------------------------------------------------------------

def test_t07_exact_round_trip_arithmetic():
    b = round_trip_breakdown(inputs())
    for got, want in ((b.open_net_spread, -11.12), (b.net_compensation, 16.0816),
                      (b.regular_funding_net, -0.66723), (b.long_regular_funding, 0.02777),
                      (b.short_regular_funding, -0.695), (b.expected_exit_spread, -0.34267),
                      (b.fees_total, 0.24267), (b.other_costs, 0.0)):
        assert abs(got - want) <= 1e-9, (got, want)
    assert abs(b.round_trip_per_share - 3.95170) <= 1e-5
    assert abs(b.yield_on_long_vwap - 3.95170 / 139.69) < 1e-12
    assert abs(b.total_for_qty - 3.95170 * 3.57) < 1e-4
    assert b.degraded is False


def test_t07_duplicate_special_ledger_row_does_not_change_result():
    once = round_trip_breakdown(inputs())
    dup = round_trip_breakdown(inputs(
        long_specials=specials(("sp-1", 16.0816), ("sp-1", 16.0816))))
    assert dup.net_compensation == once.net_compensation == 16.0816
    assert dup.round_trip_per_share == once.round_trip_per_share
    assert len(dedupe_special(specials(("sp-1", 1.0), ("sp-1", 1.0), ("sp-2", 2.0)))) == 2


def test_t07_same_second_regular_settlement_survives_special_dedup():
    # Regular point at the special's second, even sharing the id string: the
    # (venue, kind, settlement_id) key keeps kinds apart, regulars untouched.
    reg = cash_point("binance", "binance.EWY", +1, 0.02777, ts=1600, settlement_id="sp-1")
    b = round_trip_breakdown(inputs(long_funding_points=(reg,)))
    assert abs(b.long_regular_funding - 0.02777) <= 1e-9
    assert b.net_compensation == 16.0816


def test_t07_unknown_fee_is_never_silent_zero():
    b = round_trip_breakdown(inputs(long_open_fee=None))
    assert b.round_trip_per_share is None and b.total_for_qty is None
    assert b.open_net_spread is None and b.fees_total is None
    assert b.upgradeable is False and b.degraded is True
    assert b.evidence_level == "DEGRADED"
    assert any("fee" in r for r in b.reasons)


def test_t07_unknown_other_costs_block_the_total():
    b = round_trip_breakdown(inputs(other_incremental_costs=None))
    assert b.round_trip_per_share is None and b.other_costs is None
    assert b.upgradeable is False and b.degraded is True
    assert any("other_costs_unknown" in r for r in b.reasons)


# --- T08 -----------------------------------------------------------------------

def delayed_inputs(**kw):
    extra = cash_point("hl-io", "hl-io.EWY", -1, -0.50, ts=2500, settlement_id="reg-late")
    after = cash_point("hl-io", "hl-io.EWY", -1, -9.0, ts=3500, settlement_id="reg-after")
    base = dict(
        short_funding_points=(
            cash_point("hl-io", "hl-io.EWY", -1, -0.695, settlement_id="reg-2"), extra, after),
        delayed_exit_ts=DELAYED_EXIT,
        stress=StressAssumptions(comp_shortfall_per_share=0.0,
                                 short_overcharge_per_share=0.0,
                                 exit_spread_worsening_per_share=0.0),
    )
    base.update(kw)
    return inputs(**base)


def test_t08_delayed_unlock_adds_exactly_one_funding_cost_in_stress_only():
    b = round_trip_breakdown(delayed_inputs())
    assert abs(b.regular_funding_net - (-0.66723)) <= 1e-9  # base excludes late point
    delayed = {s.name: s for s in b.stress_scenarios}["DELAYED_UNLOCK"]
    assert abs(delayed.delta_per_share - (-0.50)) <= 1e-9  # exactly one extra point
    assert b.stress_per_share == b.round_trip_per_share - 0.50


def test_t08_extra_funding_between_counts_the_crossed_point_once():
    pts = (cash_point("hl-io", "hl-io.EWY", -1, -0.50, ts=2500, settlement_id="a"),
           cash_point("hl-io", "hl-io.EWY", -1, -9.0, ts=3500, settlement_id="b"))
    got = extra_funding_between(pts, (), EXIT, DELAYED_EXIT)
    assert abs(got.amount_per_share - (-0.50)) <= 1e-9


def test_t08_negative_stress_is_not_upgradeable():
    b = round_trip_breakdown(delayed_inputs(
        stress=StressAssumptions(comp_shortfall_per_share=0.0,
                                 short_overcharge_per_share=0.0,
                                 exit_spread_worsening_per_share=99.0)))
    assert b.stress_per_share < 0 and b.upgradeable is False


def test_t08_base_below_yield_threshold_is_not_upgradeable():
    b = round_trip_breakdown(inputs(long_entry_vwap=1000.0))  # yield collapses
    assert b.round_trip_per_share is not None
    assert b.yield_on_long_vwap < 0.025
    assert b.upgradeable is False


def test_t08_missing_exit_evidence_degrades_and_blocks_upgrade():
    b = round_trip_breakdown(inputs(
        exit_evidence=ExitEvidence(expected_exit_ts=EXIT, basis="UNKNOWN", reliable=False)))
    assert b.degraded is True and abs(b.expected_exit_spread - (-0.34267)) <= 1e-9  # degraded estimate kept
    assert b.round_trip_per_share is None and b.upgradeable is False


def test_t08_negative_open_spread_passes_when_compensation_covers():
    b = round_trip_breakdown(inputs())
    assert b.open_net_spread < 0
    assert b.round_trip_per_share > 0 and b.upgradeable is True


def test_t08_missing_margin_inputs_are_unknown_not_ok():
    b = round_trip_breakdown(inputs(margin_inputs=(
        MarginPressureInput(market_id="binance.EWY"),
        MarginPressureInput(market_id="hl-io.EWY", maintenance_margin_per_share=2.0,
                            adverse_move_per_share=5.0),
    )))
    by_market = {m.market_id: m for m in b.margin_pressure}
    assert by_market["binance.EWY"].status == "UNKNOWN"
    assert by_market["hl-io.EWY"].status == "PRESSURE"


def test_regular_funding_net_unknown_point_poisons_only_its_total():
    unknown = FundingPoint(venue="binance", market_id="binance.EWY", settlement_ts=1500,
                           side=+1, rate=None, mark_price=100.0, kind="REGULAR",
                           settlement_id="reg-x")
    got = regular_funding_net((unknown,), (), entry_ts=ENTRY, exit_ts=EXIT)
    assert got.amount_per_share is None and got.long_amount_per_share is None
    assert got.short_amount_per_share == 0.0  # empty leg sums to explicit zero points


# --- Review P1-2: delayed-unlock stress always emitted (spec §5) ---------------

def test_review_missing_delayed_exit_still_emits_unquantified_scenario_and_blocks():
    b = round_trip_breakdown(inputs(delayed_exit_ts=None))
    by_name = {s.name: s for s in b.stress_scenarios}
    assert "DELAYED_UNLOCK" in by_name
    assert by_name["DELAYED_UNLOCK"].delta_per_share is None
    assert by_name["DELAYED_UNLOCK"].stressed_per_share is None
    assert b.stress_per_share is None        # never summed away
    assert b.upgradeable is False
    assert any("delayed" in r for r in b.reasons)


# --- Review P1-3: per-component-kind compensation (spec §2/§5) -----------------

def _kind_rule(venue, native, comp_kind, kinds=(), frac=None):
    return LegRule(event_id="EWY01:CASH_DISTRIBUTION:2026Q4", venue=venue,
                   native_id=native, compensation=comp_kind,
                   compensation_fraction=frac, component_kinds=kinds,
                   eligibility_snapshot_ts=40, eligibility_verified=True,
                   exclusion_verified=True, basis="VERIFIED",
                   evidence_expires_ts=10_000, verified_ts=50, source_ref="rule:1")


def test_review_rule_covering_one_kind_never_full_sums_other_kind():
    # Long rule recognises ORDINARY only; short rule explicitly pays nothing
    # on everything. The old collapsed sum would report 16.0; the capital-
    # gains kind is UNKNOWN for the long leg and must block, not vanish.
    b = round_trip_breakdown(inputs(
        long_rule=_kind_rule("binance", "binance.EWY", "FULL", kinds=("ORDINARY",)),
        short_rule=_kind_rule("hl-io", "hl-io.EWY", "EXPLICIT_NONE"),
        distribution_amount_per_share=16.0,
        component_amounts=(("ORDINARY", 10.0), ("CAPITAL_GAINS_ST", 6.0)),
    ))
    assert b.net_compensation is None and b.rule_net_compensation is None
    assert b.net_compensation != 16.0
    assert b.upgradeable is False
    assert any("CAPITAL_GAINS_ST" in r for r in b.reasons)


def test_review_per_kind_compensation_sums_when_both_kinds_covered():
    b = round_trip_breakdown(inputs(
        long_rule=_kind_rule("binance", "binance.EWY", "FULL"),
        short_rule=_kind_rule("hl-io", "hl-io.EWY", "PARTIAL", frac=0.5),
        distribution_amount_per_share=16.0,
        component_amounts=(("ORDINARY", 10.0), ("CAPITAL_GAINS_ST", 6.0)),
    ))
    # ordinary: 10 - 5 = 5 ; capital gains: 6 - 3 = 3 ; total 8 (not 16-8 by luck of totals alone)
    assert b.rule_net_compensation == 8.0
    assert b.net_compensation is not None
