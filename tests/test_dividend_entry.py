"""Dividend scanner ticket 05: unified read-only entry, alerts, gate, replay.

T09 alert continuity (3 valid samples once; duplicate old quote / skipped
beat / rule change recount; third sample at the deadline barred; revoke,
restart and replay traceability), T10 read-only + independent no-open gate
(same event observable in the scanner while a protected strategy is blocked;
expired-calendar, no-pair and held-position compatibility; zero write
actions), T11 online-vs-replay equality and degraded-only conclusions when
one leg's depth history is removed.
"""
import dataclasses
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

from entropy_arb.cross.dividend import (  # noqa: E402
    AlertTracker,
    DividendView,
    PairScenario,
    ReplayStep,
    evaluate,
    evaluate_with_alerts,
    replay,
    replay_report,
)
from entropy_arb.cross.dividend_books import LegQuote  # noqa: E402
from entropy_arb.cross.dividend_events import (  # noqa: E402
    AdmissionEvidence,
    ComponentAmount,
    DividendConfig,
    EventRevision,
    LegRule,
)
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    ExitEvidence,
    StressAssumptions,
)
from entropy_arb.cross.dividend_recording import LegClock, UtcInterval  # noqa: E402

CFG = DividendConfig(alert_cadence_sec=10, alert_confirm_samples=3,
                     safety_margin_sec=0, scan_tiers_usd=(500.0, 25_000.0))
EVENT_ID = "EWY01:CASH_DISTRIBUTION:2026Q4"
LONG, SHORT = "binance.EWY", "hl-io.EWY"
DEADLINE = 10_000


def admission(market):
    return AdmissionEvidence(
        market_id=market, security_id="EWY01", issuer="iShares",
        share_class="common", leverage_direction="NONE", leverage_multiple=1.0,
        split_version="v3", native_symbol="EWY", economic_multiplier=1.0,
        qty_step=0.01, min_notional=5.0, verified_ts=50,
        evidence_expires_ts=20_000, source_ref="spec:EWY")


def revision(seq=1, ts=500, status="FINAL", amount=16.0, revision_id="rev1",
             announcement="ACTIVE"):
    return EventRevision(
        revision_id=revision_id, security_id="EWY01",
        action_type="CASH_DISTRIBUTION", batch="2026Q4", scope="ISSUER",
        ex_date=dt.date(2026, 12, 24), received_ts=ts, received_seq=seq,
        source_ref="issuer:cal", announcement_status=announcement,
        components=(ComponentAmount(kind="ORDINARY", status=status,
                                    amount_low=amount, amount_high=amount,
                                    currency="USD"),),
        verified_ts=600 if status == "FINAL" else None)


def rule(market, seq, venue):
    return LegRule(event_id=EVENT_ID, venue=venue, native_id=market,
                   compensation="FULL" if market == LONG else "EXPLICIT_NONE",
                   received_ts=500, received_seq=seq, source_ref="rule:1",
                   eligibility_snapshot_ts=40, eligibility_verified=True,
                   exclusion_verified=True, basis="VERIFIED",
                   evidence_expires_ts=20_000, verified_ts=50)


def clock(market, venue, end=DEADLINE):
    return LegClock(event_id=EVENT_ID, market_id=market, venue=venue,
                    eligible=(UtcInterval(0, end),),
                    eligibility_snapshot_ts=100, eligibility_verified=True,
                    evidence_expires_ts=20_000, source_ref="clock:1")


def scenario(seq=4, **kw):
    base = dict(
        event_id=EVENT_ID, long_market_id=LONG, short_market_id=SHORT,
        received_seq=seq, long_open_fee=0.01, short_open_fee=0.01,
        long_exit_fee=0.01, short_exit_fee=0.01, other_incremental_costs=0.0,
        expected_exit_ts=9_000, delayed_exit_ts=9_500,
        exit_evidence=ExitEvidence(expected_exit_ts=9_000,
                                   basis="SAME_SCALE_EXIT_BOOK", reliable=True,
                                   source_ref="book:exit"),
        stress=StressAssumptions(comp_shortfall_per_share=0.0,
                                 short_overcharge_per_share=0.0,
                                 exit_spread_worsening_per_share=0.0),
        source_ref="scen:1")
    base.update(kw)
    return PairScenario(**base)


def quote(market, seq, ts, bids, asks, **kw):
    return LegQuote(market_id=market, received_seq=seq,
                    received_ts_ms=ts * 1000, bids=tuple(bids),
                    asks=tuple(asks), age_ms=10, **kw)


def long_quote(seq, ts=1000):
    return quote(LONG, seq, ts, [(99.0, 100.0)], [(100.0, 100.0)])


def short_quote(seq, ts=1000, bids=((98.0, 100.0),)):
    return quote(SHORT, seq, ts, list(bids), [(101.0, 100.0)])


def view(cursor, *, revisions=(), rules=(), quotes=(), scenarios=None,
         admissions=None, clocks=None):
    return DividendView(
        cursor_seq=cursor,
        revisions=revisions or (revision(),),
        leg_rules=rules or (rule(LONG, 2, "binance"), rule(SHORT, 3, "hl-io")),
        admissions=admissions if admissions is not None else (admission(LONG), admission(SHORT)),
        clocks=clocks if clocks is not None else (clock(LONG, "binance"), clock(SHORT, "hl-io")),
        quotes=quotes,
        scenarios=scenarios if scenarios is not None else (scenario(),),
        gate_strategies=("maker-spy",))


def step(now, seq_cursor, quote_seq, **kw):
    """One beat: fresh long+short quotes at `quote_seq`/`quote_seq+1`."""
    quotes = kw.pop("quotes", None) or (
        long_quote(quote_seq, now), short_quote(quote_seq + 1, now))
    return ReplayStep(now_ts=now, view=view(seq_cursor, quotes=quotes, **kw))


def beats(times_seqs, **kw):
    return [step(t, 1000 + i, s, **kw) for i, (t, s) in enumerate(times_seqs)]


def finals(transitions):
    return [t for t in transitions if t.kind == "FINAL_OPPORTUNITY"]


# --- T09 -----------------------------------------------------------------------

def test_t09_three_valid_samples_alert_once():
    steps = beats([(1000, 10), (1010, 20), (1020, 30), (1030, 40)])
    out = replay(steps, CFG)
    got = finals(out.all_transitions)
    assert len(got) == 1 and got[0].ts == 1020
    assert got[0].event_id == EVENT_ID and got[0].revision_id == "rev1"
    assert got[0].consecutive_valid == 3 and got[0].config_version == CFG.version
    assert got[0].received_seqs == (30, 31)
    # scores themselves carry event/revision/tier traceability
    score = out.results[0].scores[0]
    assert score.tier_usd == 500.0 and score.capacity.passed is True
    assert score.revision_id == "rev1" and score.evidence_level == "VERIFIED"


def test_t09_duplicate_delivery_of_same_beat_is_idempotent():
    tracker = AlertTracker(CFG)
    r1 = evaluate_with_alerts(1000, step(1000, 1000, 10).view, CFG, tracker)
    dup = evaluate_with_alerts(1000, step(1000, 1000, 10).view, CFG, tracker)
    assert dup.alerts == ()
    evaluate_with_alerts(1010, step(1010, 1001, 20).view, CFG, tracker)
    r3 = evaluate_with_alerts(1020, step(1020, 1002, 30).view, CFG, tracker)
    assert [t.kind for t in r1.alerts] == []
    assert len(finals(r3.alerts)) == 1  # duplicate did not double-count


def test_t09_duplicate_old_quote_forces_recount():
    steps = [
        step(1000, 1000, 10),
        step(1010, 2000, 10),   # later tick, same quote seqs: stale beat
        step(1020, 3000, 20),
        step(1030, 4000, 30),
        step(1040, 5000, 40),
    ]
    out = replay(steps, CFG)
    got = finals(out.all_transitions)
    assert len(got) == 1 and got[0].ts == 1040  # recount after the stale beat


def test_t09_skipped_beat_forces_recount():
    steps = beats([(1000, 10), (1010, 20), (1040, 30), (1050, 40), (1060, 50)])
    out = replay(steps, CFG)
    got = finals(out.all_transitions)
    assert len(got) == 1 and got[0].ts == 1060  # gap 1010->1040 reset the count


def test_t09_rule_change_forces_recount():
    rules_v1 = (rule(LONG, 2, "binance"), rule(SHORT, 3, "hl-io"))
    rules_v2 = (rule(LONG, 900, "binance"), rule(SHORT, 901, "hl-io"))
    union = rules_v1 + rules_v2
    steps = [
        ReplayStep(1000, view(100, rules=union, quotes=(long_quote(10, 1000), short_quote(11, 1000)))),
        ReplayStep(1010, view(101, rules=union, quotes=(long_quote(20, 1010), short_quote(21, 1010)))),
        ReplayStep(1020, view(950, rules=union, quotes=(long_quote(30, 1020), short_quote(31, 1020)))),
        ReplayStep(1030, view(951, rules=union, quotes=(long_quote(40, 1030), short_quote(41, 1030)))),
        ReplayStep(1040, view(952, rules=union, quotes=(long_quote(50, 1040), short_quote(51, 1040)))),
    ]
    out = replay(steps, CFG)
    got = finals(out.all_transitions)
    assert len(got) == 1 and got[0].ts == 1040  # v2 samples recount from beat 3


def test_t09_third_sample_exactly_at_deadline_is_barred():
    steps = beats([(9980, 10), (9990, 20), (10000, 30)])
    out = replay(steps, CFG)
    assert finals(out.all_transitions) == []
    at_deadline = out.results[-1].scores[0]
    assert at_deadline.seconds_left == 0
    assert at_deadline.eligible_for_continuity is False
    assert any("deadline" in r for r in at_deadline.reasons)


def test_t09_cancel_revokes_immediately_and_restart_reconfirms():
    steps = beats([(1000, 10), (1010, 20), (1020, 30)])
    tracker = AlertTracker(CFG)
    results = [evaluate_with_alerts(s.now_ts, s.view, CFG, tracker) for s in steps]
    assert len(finals(results[-1].alerts)) == 1
    # Announcement cancelled: immediate invalidation, no continuity wait.
    cancelled = revision(seq=2000, ts=1030, status="CANCELLED", amount=None,
                         revision_id="rev2", announcement="CANCELLED")
    pool = (revision(), cancelled)
    r = evaluate_with_alerts(1030, step(1030, 2001, 40, revisions=pool).view, CFG, tracker)
    assert [t.kind for t in r.alerts] == ["INVALIDATED"]
    assert any("cancel" in reason or "changed" in reason for reason in r.alerts[0].reasons)

    # Restart WITH a recoverable snapshot: continuity survives.
    tracker2 = AlertTracker(CFG)
    evaluate_with_alerts(1000, step(1000, 1000, 10).view, CFG, tracker2)
    evaluate_with_alerts(1010, step(1010, 1001, 20).view, CFG, tracker2)
    restored = AlertTracker.from_snapshot(tracker2.snapshot(), CFG)
    r = evaluate_with_alerts(1020, step(1020, 1002, 30).view, CFG, restored)
    assert len(finals(r.alerts)) == 1

    # Restart WITHOUT recoverable evidence: re-confirm from scratch.
    fresh = AlertTracker(CFG)
    evaluate_with_alerts(1020, step(1020, 1002, 30).view, CFG, fresh)
    r = evaluate_with_alerts(1030, step(1030, 1003, 40).view, CFG, fresh)
    assert finals(r.alerts) == []  # only 2 fresh samples so far


def test_t09_failed_yield_resets_continuity():
    quotes_low = (long_quote(30, 1020), short_quote(31, 1020, bids=((85.0, 100.0),)))
    steps = [
        step(1000, 1000, 10),
        step(1010, 1001, 20),
        ReplayStep(1020, view(1002, quotes=quotes_low)),
        step(1030, 1003, 40),
        step(1040, 1004, 50),
    ]
    out = replay(steps, CFG)
    assert finals(out.all_transitions) == []
    assert out.results[2].scores[0].eligible_for_continuity is False


# --- T10 -----------------------------------------------------------------------

def opening_block_style(result, now, symbol, strategy, *, has_position=False):
    """Simulated protected-strategy consumer (mirrors CorporateWatch style)."""
    for w in result.gate_windows:
        if w.symbol != symbol or w.strategy != strategy:
            continue
        if w.reason == "calendar_expired":
            return "calendar_stale"
        if w.start_ts <= now < w.end_ts:
            return "exit_window:dividend_window" if has_position \
                else f"dividend_window:{w.event_id}"
    return None


def test_t10_same_event_observable_in_scanner_and_blocks_protected_strategy():
    est = revision(status="ESTIMATED", amount=14.0)
    r = evaluate(1000, view(1000, revisions=(est,),
                            quotes=(long_quote(10, 1000), short_quote(11, 1000))), CFG)
    assert r.events[0].status == "ESTIMATED" and r.events[0].observation_only is True
    assert r.scores and r.scores[0].stage == "ESTIMATE"  # research observe continues
    assert opening_block_style(r, 1000, "EWY01", "maker-spy") is not None
    assert opening_block_style(r, 1000, "EWY01", "other-strategy") is None


def test_t10_no_pair_event_still_emits_gate_window():
    r = evaluate(1000, view(1000, admissions=(admission(LONG),),
                            quotes=(long_quote(10, 1000),)), CFG)
    assert r.scores == ()
    assert r.gate_windows and r.gate_windows[0].reason == "dividend_event_no_pair"
    assert opening_block_style(r, 1000, "EWY01", "maker-spy")  # blocked anyway


def test_t10_expired_calendar_and_held_position_compatibility():
    past_clocks = (clock(LONG, "binance", end=900), clock(SHORT, "hl-io", end=900))
    r = evaluate(1000, view(1000, clocks=past_clocks,
                            quotes=(long_quote(10, 1000), short_quote(11, 1000))), CFG)
    assert r.gate_windows[0].reason == "calendar_expired"
    assert opening_block_style(r, 1000, "EWY01", "maker-spy") == "calendar_stale"

    live = evaluate(1000, view(1000, quotes=(long_quote(10, 1000), short_quote(11, 1000))), CFG)
    assert opening_block_style(live, 1000, "EWY01", "maker-spy", has_position=True) \
        .startswith("exit_window")
    assert live.scores  # scanner reporting is separate from the protected block


def test_t10_outputs_are_data_only_with_zero_write_actions():
    r = evaluate(1000, step(1000, 1000, 10).view, CFG)

    def walk(obj, seen):
        if id(obj) in seen:
            return
        seen.add(id(obj))
        assert not callable(obj), f"callable leaked into outputs: {obj!r}"
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            fld = dataclasses.fields(obj)
            with pytest.raises(dataclasses.FrozenInstanceError):
                setattr(obj, fld[0].name, getattr(obj, fld[0].name))
            for f in dataclasses.fields(obj):
                assert not any(tok in f.name for tok in ("order", "trade", "write", "service", "send"))
                walk(getattr(obj, f.name), seen)
        elif isinstance(obj, (tuple, list)):
            for item in obj:
                walk(item, seen)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                walk(k, seen); walk(v, seen)

    walk(r, set())
    assert r.config_version == CFG.version


# --- T11 -----------------------------------------------------------------------

def test_t11_online_and_replay_are_identical():
    est = revision(status="ESTIMATED", amount=14.0)
    fin = revision(seq=5000, ts=900, revision_id="rev2")  # ts<=now at step 1: only the seq cursor excludes it
    steps = [
        ReplayStep(1000, view(100, revisions=(est, fin),
                              quotes=(long_quote(10, 1000), short_quote(11, 1000)))),
        ReplayStep(2000, view(5001, revisions=(est, fin),
                              quotes=(long_quote(20, 2000), short_quote(21, 2000)))),
        ReplayStep(2010, view(5002, revisions=(est, fin),
                              quotes=(long_quote(30, 2010), short_quote(31, 2010)))),
        ReplayStep(2020, view(5003, revisions=(est, fin),
                              quotes=(long_quote(40, 2020), short_quote(41, 2020)))),
    ]
    online_tracker = AlertTracker(CFG)
    online = [evaluate_with_alerts(s.now_ts, s.view, CFG, online_tracker) for s in steps]
    replayed = replay(steps, CFG)
    assert replayed.results == tuple(online)
    # No future leak: the FINAL revision sits in the pool yet step 1 is ESTIMATE.
    assert online[0].events[0].status == "ESTIMATED"
    assert online[1].events[0].status == "FINAL"
    assert len(finals(replayed.all_transitions)) == 1
    summary = replay_report(replayed.results)
    assert summary.total_steps == 4
    assert any("DEPTH" in r or "capacity" in r for r, _ in summary.rejection_reasons) \
        or summary.tier_stats


def test_t11_missing_leg_depth_is_degraded_plus_gap_never_fillable():
    # per-beat long quotes only; the short leg history is removed
    steps = [ReplayStep(t, view(1000 + i, quotes=(long_quote(s, t),)))
             for i, (t, s) in enumerate([(1000, 10), (1010, 20), (1020, 30)])]
    out = replay(steps, CFG)
    assert finals(out.all_transitions) == []
    last = out.results[-1]
    assert last.scores and last.scores[0].capacity.passed is False
    assert last.scores[0].eligible_for_continuity is False
    assert last.scores[0].degraded is True
    assert any(g.market_id == SHORT for g in last.health.coverage_gaps)
    assert last.health.status in ("INCOMPLETE", "DEGRADED")


def test_t11_slow_depth_only_yields_degraded_estimate_not_a_fillable_score():
    slow_bids = [(98.0 - i, 2.0) for i in range(5)] + [(90.0, 1000.0)]
    sq = quote(SHORT, 11, 1000, slow_bids, [(101.0, 100.0)],
               fast_levels=5, deep_age_ms=9000)
    r = evaluate(1000, view(1000, quotes=(long_quote(10, 1000), sq)), CFG)
    by_tier = {s.tier_usd: s for s in r.scores if s.long_market_id == LONG}
    big = by_tier[25_000.0]
    assert big.capacity.passed is False and big.eligible_for_continuity is False
    assert big.capacity.degraded_matched_qty > big.capacity.matched_qty
    assert big.degraded is True and big.capacity.reason == "DEPTH_INSUFFICIENT"


def test_t11_future_quote_beyond_cursor_never_selected():
    future = long_quote(999, 1000)
    r = evaluate(1000, view(100, quotes=(long_quote(10, 1000), future,
                                         short_quote(11, 1000))), CFG)
    fwd = [s for s in r.scores if s.long_market_id == LONG][0]
    assert fwd.received_seqs == (10, 11)  # seq 999 is beyond cursor 100


# --- Review P2-4/P2-5: cursor discipline + caller-supplied gate strategies ----

def test_review_gate_strategies_default_empty_caller_must_supply():
    v = DividendView(cursor_seq=100, revisions=(revision(),),
                     leg_rules=(rule(LONG, 2, "binance"), rule(SHORT, 3, "hl-io")),
                     admissions=(admission(LONG), admission(SHORT)),
                     clocks=(clock(LONG, "binance"), clock(SHORT, "hl-io")),
                     quotes=(long_quote(10, 1000), short_quote(11, 1000)),
                     scenarios=(scenario(),))
    assert v.gate_strategies == ()
    r = evaluate(1000, v, CFG)
    assert r.gate_windows == ()  # no hardcoded protected strategy


def test_review_future_admission_and_clock_beyond_cursor_invisible():
    future_adm = AdmissionEvidence(
        market_id="okx.EWY", security_id="EWY01", issuer="iShares",
        share_class="common", leverage_direction="NONE", leverage_multiple=1.0,
        split_version="v3", native_symbol="EWY", economic_multiplier=1.0,
        qty_step=0.01, min_notional=5.0, verified_ts=50,
        evidence_expires_ts=20_000, source_ref="spec:EWY", received_seq=9999)
    # A future clock that would end eligibility at 900 (already past at eval)
    # sits FIRST in the pool: if the cursor filter drops, the deadline dies.
    future_clock = clock(LONG, "binance", end=900)
    future_clock = dataclasses.replace(future_clock, received_seq=9999)
    v = view(100, admissions=(admission(LONG), admission(SHORT), future_adm),
             clocks=(future_clock, clock(LONG, "binance"), clock(SHORT, "hl-io")),
             quotes=(long_quote(10, 1000), short_quote(11, 1000)))
    r = evaluate(1000, v, CFG)
    assert "okx.EWY" not in {s.long_market_id for s in r.scores}
    assert "okx.EWY" not in {s.short_market_id for s in r.scores}
    fwd = [s for s in r.scores if s.tier_usd == 500.0
           and s.long_market_id == LONG and s.short_market_id == SHORT][0]
    assert fwd.deadline is not None and fwd.deadline.openable is True


def test_review_future_reference_price_beyond_cursor_is_unknown():
    est = revision(status="ESTIMATED", amount=14.0)
    base = dict(cursor_seq=100, revisions=(est,), gate_strategies=("maker-spy",))
    hidden = DividendView(reference_prices={"EWY01": 100.0},
                          reference_price_seqs={"EWY01": 9999}, **base)
    assert evaluate(1000, hidden, CFG).events[0].allocation_pct is None
    visible = DividendView(reference_prices={"EWY01": 100.0},
                           reference_price_seqs={"EWY01": 5}, **base)
    assert evaluate(1000, visible, CFG).events[0].allocation_pct == 14.0


# --- Review P2-6: human-readable summary (spec §1) -----------------------------

def test_review_human_summary_renders_top_score_fields():
    from entropy_arb.cross.dividend import format_human_summary
    r = evaluate(1000, step(1000, 1000, 10).view, CFG)
    text = format_human_summary(r)
    assert "EWY01" in text
    assert LONG in text and SHORT in text
    assert "matched_qty=" in text
    assert "500" in text            # tier notional
    assert "9000" in text           # seconds left to the 10000 deadline at t=1000
    assert "base_yield=" in text and "stress_yield=" in text
    assert "effective_deadline=" in text
    assert "rev1" in text           # compensation/revision version traceability
