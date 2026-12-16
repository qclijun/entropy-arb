"""Dividend scanner ticket 04 (books): per-tier matchable capacity (spec T06).

Small tiers pass independently while large tiers are rejected on depth;
touch-band is a risk flag only; stale/empty/truncated/replayed/crossed books,
HL fast/slow depth, multiplier/step misalignment and increase bans each carry
distinct reasons, and every tier reports target/matched qty, limiting leg,
levels used, VWAPs, quote ages and receive seq/ts for continuity accounting.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.dividend_books import (  # noqa: E402
    LegQuote,
    exit_walk,
    tier_capacities,
)
from entropy_arb.cross.dividend_events import AdmissionEvidence, DividendConfig  # noqa: E402
from entropy_arb.cross.dividend_recording import LegClock, UtcInterval  # noqa: E402

CFG = DividendConfig(max_quote_age_ms=1000, max_leg_skew_ms=1000)
LONG = "binance.EWY"
SHORT = "hl-io.EWY"


def evd(market, **kw):
    base = dict(market_id=market, security_id="EWY01", issuer="iShares",
                share_class="common", leverage_direction="NONE",
                leverage_multiple=1.0, split_version="v3", native_symbol="EWY",
                economic_multiplier=1.0, qty_step=0.01, min_notional=5.0,
                verified_ts=50, evidence_expires_ts=10_000, source_ref="spec:EWY")
    base.update(kw)
    return AdmissionEvidence(**base)


def quote(market, bids, asks, seq=10, ts_ms=1_000_000, age_ms=100, **kw):
    return LegQuote(market_id=market, received_seq=seq, received_ts_ms=ts_ms,
                    bids=tuple(bids), asks=tuple(asks), age_ms=age_ms, **kw)


def deep_long(total_levels=5, qty=100.0):
    return quote(LONG, [(139.0, qty)] * 1, [(140.0, qty)] + [(141.0, qty)] * (total_levels - 1))


def deep_short(qty=100.0):
    return quote(SHORT, [(129.0, qty)], [(130.0, qty)])


def caps(long_q=None, short_q=None, long_adm=None, short_adm=None, tiers=(500.0, 25000.0), **kw):
    return tier_capacities(
        long_q or deep_long(), short_q or deep_short(),
        long_adm or evd(LONG), short_adm or evd(SHORT),
        evaluated_ts=2000, cfg=CFG, tiers=tiers, **kw)


# --- T06 core: independent tiers, touch-band risk only -------------------------

def test_t06_small_tier_passes_large_tier_independently_rejected_on_depth():
    long_q = quote(LONG, [(139.0, 10.0)], [(140.0, 10.0), (141.0, 10.0)])
    short_q = quote(SHORT, [(129.0, 4.0), (128.0, 4.0)], [(130.0, 10.0)])
    small, large = caps(long_q, short_q)
    assert small.tier_usd == 500.0 and small.passed is True and small.reason is None
    assert small.long_vwap == 140.0 and small.short_vwap == 129.0
    assert small.matched_qty > 0 and small.limiting_leg is None
    assert small.received_seqs == (10, 10)
    assert small.long_age_ms == 100 and small.short_age_ms == 100
    assert small.leg_skew_ms == 0
    # Large tier: target 25000/140 = 178.57 shares, short bids total only 8.
    assert large.passed is False
    assert large.reason == "DEPTH_INSUFFICIENT"
    assert large.limiting_leg == SHORT
    assert large.matched_qty == 8.0
    assert large.target_qty > large.matched_qty
    assert large.levels_used_short == 2
    assert large.truncated is False


def test_t06_touch_band_is_risk_flag_not_rejection_and_bids_still_count():
    short_q = quote(SHORT, [(129.0, 20.0)], [(130.0, 10.0)], touch_band=True)
    small, large = caps(short_q=short_q)
    assert small.passed is True and small.touch_band_risk is True
    assert "TOUCH_BAND_RISK" in small.reasons
    assert large.reason == "DEPTH_INSUFFICIENT"  # depth, not the touch band
    assert large.touch_band_risk is True


# --- T06 freshness / structural rejects ----------------------------------------

def test_t06_stale_quote_rejected_as_stale():
    stale = quote(SHORT, [(129.0, 100.0)], [(130.0, 10.0)], age_ms=5000)
    c = caps(short_q=stale)[0]
    assert c.passed is False and c.reason == "STALE" and c.matched_qty == 0.0


def test_t06_leg_skew_rejected_as_stale():
    skewed = quote(SHORT, [(129.0, 100.0)], [(130.0, 10.0)], ts_ms=1_000_000 + 5000)
    c = caps(short_q=skewed)[0]
    assert c.passed is False and c.reason == "STALE"
    assert c.leg_skew_ms == 5000


def test_t06_missing_age_is_depth_unknown_not_stale():
    no_age = quote(SHORT, [(129.0, 100.0)], [(130.0, 10.0)], age_ms=None)
    c = caps(short_q=no_age)[0]
    assert c.passed is False and c.reason == "DEPTH_UNKNOWN"
    assert any("invalid_age" in r for r in c.reasons)


def test_t06_empty_side_is_depth_unknown():
    empty = quote(SHORT, [], [(130.0, 10.0)])
    c = caps(short_q=empty)[0]
    assert c.passed is False and c.reason == "DEPTH_UNKNOWN"
    assert c.matched_qty == 0.0 and c.long_vwap is None


def test_t06_truncated_book_is_depth_unknown():
    trunc = quote(SHORT, [(129.0, 100.0)], [(130.0, 10.0)], truncated=True)
    c = caps(short_q=trunc)[0]
    assert c.passed is False and c.reason == "DEPTH_UNKNOWN"
    assert c.truncated is True


def test_t06_crossed_book_rejected_with_its_own_reason():
    crossed = quote(SHORT, [(131.0, 100.0)], [(130.0, 10.0)])
    c = caps(short_q=crossed)[0]
    assert c.passed is False and c.reason == "CROSSED_BOOK" and c.matched_qty == 0.0


def test_t06_replayed_old_snapshot_rejected():
    old = quote(SHORT, [(129.0, 100.0)], [(130.0, 10.0)], seq=7)
    c = caps(short_q=old, previous_seqs={SHORT: 7})[0]
    assert c.passed is False and c.reason == "REPLAYED_OLD_SNAPSHOT"


# --- T06 HL fast/slow honesty ----------------------------------------------------

def test_t06_hl_slow_levels_are_degraded_only_never_confirmed():
    # Short (HL) leg: 5 provably-fresh bid levels x2 shares, then a huge slow level.
    bids = [(129.0 - i, 2.0) for i in range(5)] + [(120.0, 1000.0)]
    short_q = quote(SHORT, bids, [(130.0, 10.0)], fast_levels=5, deep_age_ms=9000)
    c = caps(short_q=short_q, tiers=(5000.0,))[0]  # target ~35.7 shares
    assert c.passed is False and c.reason == "DEPTH_INSUFFICIENT"
    assert c.matched_qty == 10.0            # confirmed: fast levels only
    assert c.degraded_matched_qty >= 35.0   # degraded estimate may use slow depth
    assert c.levels_used_short == 5
    assert c.limiting_leg == SHORT


def test_t06_hl_fast_levels_alone_can_pass_small_tier():
    bids = [(129.0 - i, 2.0) for i in range(5)] + [(120.0, 1000.0)]
    short_q = quote(SHORT, bids, [(130.0, 10.0)], fast_levels=5, deep_age_ms=9000)
    c = caps(short_q=short_q, tiers=(500.0,))[0]
    assert c.passed is True and c.matched_qty == caps(short_q=short_q, tiers=(500.0,))[0].matched_qty
    assert c.matched_qty <= 10.0


# --- T06 alignment / admission / bans --------------------------------------------

def test_t06_step_misalignment_rejects_small_tier_but_not_large():
    short_adm = evd(SHORT, qty_step=10.0)  # underlying step 10 vs long 0.01
    small, large = caps(long_q=deep_long(qty=1000.0), short_q=deep_short(1000.0), short_adm=short_adm)
    assert small.passed is False and small.reason == "STEP_OR_MIN_NOTIONAL_MISALIGNED"
    assert large.passed is True


def test_t06_multiplier_unknown_rejected_by_admission():
    c = caps(short_adm=evd(SHORT, economic_multiplier=None))[0]
    assert c.passed is False and c.reason == "ADMISSION_REJECTED"
    assert any("economic_multiplier_unknown" in r for r in c.reasons)


def test_t06_admission_mismatch_is_distinct_from_depth():
    c = caps(short_adm=evd(SHORT, leverage_multiple=2.0))[0]
    assert c.passed is False and c.reason == "ADMISSION_REJECTED"


def test_t06_increase_banned_is_distinct_reason():
    banned = UtcInterval(1500, 2500)
    clock = LegClock(event_id="EWY01:CASH_DISTRIBUTION:2026Q4", market_id=SHORT,
                     venue="hl-io", eligible=(UtcInterval(0, 10_000),),
                     eligibility_snapshot_ts=100, eligibility_verified=True,
                     increase_banned=(banned,))
    c = caps(clocks=(None, clock))[0]
    assert c.passed is False and c.reason == "INCREASE_BANNED" and c.matched_qty == 0.0


def test_t06_missing_quote_is_depth_unknown():
    c = caps(short_q=None)[0] if False else tier_capacities(
        deep_long(), None, evd(LONG), evd(SHORT), evaluated_ts=2000, cfg=CFG, tiers=(500.0,))[0]
    assert c.passed is False and c.reason == "DEPTH_UNKNOWN" and c.matched_qty == 0.0


def test_t06_default_tiers_come_from_config():
    assert DividendConfig().scan_tiers_usd == (500.0, 2000.0, 5000.0, 10000.0, 25000.0)
    result = caps(tiers=None)
    assert [c.tier_usd for c in result] == [500.0, 2000.0, 5000.0, 10000.0, 25000.0]


def test_exit_walk_swaps_sides():
    w = exit_walk(deep_long(), deep_short(), evd(LONG), evd(SHORT),
                  qty=3.0, evaluated_ts=2000, cfg=CFG)
    assert w.passed is True
    assert w.long_vwap == 139.0   # long exits by selling into bids
    assert w.short_vwap == 130.0  # short exits by buying asks


# --- Review P1-1: HL undeclared fast depth (spec §4) ---------------------------

def test_review_hl_undeclared_fast_levels_capped_at_five_and_flagged():
    # HL leg declares no fast_levels: deeper levels may be slow-stream, so
    # confirmed capacity must stop at the first 5 levels and say so.
    bids = [(129.0 - i, 2.0) for i in range(8)]  # 8 levels x 2 shares
    short_q = quote(SHORT, bids, [(130.0, 10.0)])  # fast_levels=None
    (c,) = caps(short_q=short_q, tiers=(5000.0,))
    assert c.matched_qty == 10.0            # capped: 5 levels x 2, NOT 16
    assert c.degraded_matched_qty == 16.0   # degraded estimate sees all levels
    assert c.hl_fast_undeclared is True
    assert any("hl_fast_levels_undeclared" in r for r in c.reasons)
    assert c.passed is False and c.reason == "DEPTH_INSUFFICIENT"
    # Within the first five levels a small tier still passes, still flagged.
    (small,) = caps(short_q=short_q, tiers=(500.0,))
    assert small.passed is True and small.hl_fast_undeclared is True
    assert any("hl_fast_levels_undeclared" in r for r in small.reasons)


def test_review_non_hl_undeclared_levels_unchanged_all_confirmed():
    bids = [(129.0 - i, 2.0) for i in range(8)]
    okx = "okx.EWY"
    short_q = quote(okx, bids, [(130.0, 10.0)])  # fast_levels=None, non-HL
    (c,) = caps(short_q=short_q, short_adm=evd(okx), tiers=(5000.0,))
    assert c.matched_qty == 16.0   # single-stream book: every level confirmed
    assert c.hl_fast_undeclared is False
    assert not any("hl_fast_levels_undeclared" in r for r in c.reasons)


def test_review_hl_undeclared_exit_walk_also_capped():
    hl_long = quote(SHORT, [(129.0 - i, 2.0) for i in range(8)], [(130.0, 10.0)])
    w = exit_walk(hl_long, deep_short(), evd(SHORT), evd(SHORT.replace("hl-io", "binance")),
                  qty=15.0, evaluated_ts=2000, cfg=CFG, previous_seqs={})
    # long exits into bids: only first 5 HL levels confirmed (10 shares)
    assert w.matched_qty == 10.0 and w.passed is False
    assert w.hl_fast_undeclared is True
    assert any("hl_fast_levels_undeclared" in r for r in w.reasons)
