"""Dividend scanner ticket 02: event merge/visibility, leg compensation, contract admission.

Acceptance: spec Testing T01 (TBD/calendar/observe + final/zero/cancel branches,
low-allocation and no-pair stay listed), T02 (three-source dedup, issuer-final vs
venue-estimated coexist, no future-version leak), T03 (leveraged-ETF and
split-version admission rejects, expired-compensation rejects, equal nets zero,
partial counts only the difference).
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.dividend_events import (  # noqa: E402
    AdmissionEvidence,
    ComponentAmount,
    DividendConfig,
    EventRevision,
    LegRule,
    admit_pair,
    event_list,
    leg_amount,
    merge_events,
    net_compensation,
)

EX = dt.date(2026, 12, 18)


def rev(rid="r1", seq=1, ts=100, sec="EWY01", batch="2026Q4", scope="ISSUER",
        comps=(), status="ACTIVE", ex=EX, source="issuer:cal", **kw):
    return EventRevision(
        revision_id=rid, security_id=sec, action_type="CASH_DISTRIBUTION",
        batch=batch, scope=scope, components=tuple(comps), announcement_status=status,
        ex_date=ex, received_ts=ts, received_seq=seq, source_ref=source, **kw)


def comp(kind="ORDINARY", status="FINAL", low=2.0, high=None, ccy="USD"):
    return ComponentAmount(kind=kind, status=status, amount_low=low,
                           amount_high=low if high is None else high, currency=ccy)


def evd(market="binance.EWY", sec="EWY01", lev_dir="NONE", lev_mult=1.0,
        split="v3", **kw):
    base = dict(market_id=market, security_id=sec, issuer="iShares",
                share_class="common", leverage_direction=lev_dir,
                leverage_multiple=lev_mult, split_version=split,
                native_symbol="EWY", economic_multiplier=1.0, qty_step=0.01,
                min_notional=5.0, verified_ts=50, evidence_expires_ts=10_000,
                source_ref="spec:EWY")
    base.update(kw)
    return AdmissionEvidence(**base)


def rule(comp_kind="FULL", frac=None, **kw):
    base = dict(event_id="EWY01:CASH_DISTRIBUTION:2026Q4", venue="binance",
                native_id="binance.EWY", compensation=comp_kind,
                compensation_fraction=frac, eligibility_snapshot_ts=40,
                eligibility_verified=True,
                exclusion_verified=True, basis="VERIFIED",
                evidence_expires_ts=10_000, verified_ts=50, source_ref="rule:1")
    base.update(kw)
    return LegRule(**base)


# --- T01 ---------------------------------------------------------------------

def test_t01_tbd_amount_enters_calendar_priority_observe_only():
    cfg = DividendConfig()
    revisions = [rev(comps=[comp(status="ESTIMATED", low=None, high=None)],
                     manual_watch=True)]
    records = event_list(revisions, cfg=cfg, as_of_ts=200)
    assert len(records) == 1
    r = records[0]
    assert r.security_id == "EWY01"
    assert r.components[0].amount_low is None and r.components[0].amount_high is None
    assert r.allocation_pct is None
    assert r.priority_recording is True
    assert r.observation_only is True
    assert r.gate_applicable is True
    assert r.config_version == cfg.digest()
    assert r.evaluated_ts == 200
    assert r.revision_id == "r1"
    assert r.prev_trading_day == dt.date(2026, 12, 17)  # Thu before Fri ex-date


def _t01_branch(mid_status, mid_comps, **kw):
    revisions = [rev("r1", 1, 100, comps=[comp(status="ESTIMATED", low=None, high=None)]),
                 rev("r2", 2, 200, status=mid_status, comps=mid_comps, **kw)]
    return event_list(revisions, as_of_ts=300,
                      reference_prices={"EWY01": 40.0})[0]


def test_t01_final_branch_recomputes_with_known_amount():
    r = _t01_branch("ACTIVE", [comp(status="FINAL", low=1.2)])
    assert r.status == "FINAL"
    assert r.components[0].amount_low == 1.2
    assert r.allocation_pct == 3.0
    assert r.priority_recording is True
    assert r.observation_only is False


def test_t01_zero_branch_stays_listed_and_stops_upgrade():
    r = _t01_branch("ACTIVE", [comp(status="ZERO_CONFIRMED", low=0.0)])
    assert r.status == "ZERO_CONFIRMED"
    assert r.components[0].amount_low == 0.0
    assert r.allocation_pct == 0.0
    assert r.observation_only is False
    assert r.gate_applicable is True


def test_t01_cancelled_branch_stays_listed_revoked():
    r = _t01_branch("CANCELLED", [])
    assert r.status == "CANCELLED"
    assert r.gate_applicable is False
    assert r.observation_only is False


def test_t01_low_allocation_still_listed_and_gates():
    revisions = [rev(comps=[comp(status="FINAL", low=0.1)])]
    r = event_list(revisions, as_of_ts=200, reference_prices={"EWY01": 100.0})[0]
    assert r.allocation_pct == 0.1
    assert r.priority_recording is False
    assert r.gate_applicable is True
    assert "allocation_below_priority_floor" in r.reasons


def test_t01_no_pair_still_listed_and_gates():
    revisions = [rev(comps=[comp(status="FINAL", low=2.0)])]
    r = event_list(revisions, as_of_ts=200)[0]
    assert "no_admitted_pair" in r.reasons
    assert r.gate_applicable is True
    assert r.native_contract_ids == ()


# --- T02 ---------------------------------------------------------------------

def test_t02_three_source_duplicate_counts_once():
    revisions = [
        rev("r1", 1, 100, comps=[comp()], source="issuer"),
        rev("r2", 2, 110, comps=[comp()], source="occ"),
        rev("r3", 3, 120, comps=[comp()], source="arcus"),
    ]
    events = merge_events(revisions, as_of_ts=200)
    assert len(events) == 1
    assert len(events[0].components) == 1
    total = sum(c.amount_low for c in events[0].components)
    assert total == 2.0
    assert events[0].components[0].source_refs == ("issuer", "occ", "arcus")


def test_t02_issuer_final_and_venue_estimated_coexist():
    revisions = [
        rev("r1", 1, 100, scope="ISSUER", comps=[comp(status="FINAL", low=2.0)], source="issuer"),
        rev("r2", 2, 110, scope="VENUE", comps=[comp(status="ESTIMATED", low=1.5, high=2.5)], source="binance"),
    ]
    (event,) = merge_events(revisions, as_of_ts=200)
    by_scope = {c.scope: c for c in event.components}
    assert by_scope["ISSUER"].status == "FINAL"
    assert by_scope["ISSUER"].amount_low == 2.0
    assert by_scope["VENUE"].status == "ESTIMATED"
    assert by_scope["VENUE"].amount_low == 1.5 and by_scope["VENUE"].amount_high == 2.5
    assert event.status == "FINAL"


def test_t02_later_revision_never_changes_earlier_output():
    revisions = [
        rev("r1", 1, 100, comps=[comp(status="ESTIMATED", low=1.0)]),
        rev("r2", 2, 200, comps=[comp(status="FINAL", low=2.0)]),
        rev("r3", 3, 300, comps=[comp(status="FINAL", low=0.5)]),  # downward revision
    ]
    at150 = merge_events(revisions, as_of_ts=150)[0]
    at250 = merge_events(revisions, as_of_ts=250)[0]
    at350 = merge_events(revisions, as_of_ts=350)[0]
    by_seq = merge_events(revisions, as_of_ts=999, up_to_seq=2)[0]
    assert at150.components[0].amount_low == 1.0 and at150.components[0].status == "ESTIMATED"
    assert at250.components[0].amount_low == 2.0 and at250.components[0].status == "FINAL"
    assert at350.components[0].amount_low == 0.5
    assert by_seq.components[0].amount_low == 2.0
    assert at150.revision_ids == ("r1",)


def test_t02_same_day_different_batches_separate_and_date_change_keeps_event():
    revisions = [
        rev("r1", 1, 100, batch="A", comps=[comp()], ex=dt.date(2026, 12, 18)),
        rev("r2", 2, 110, batch="A", comps=[comp()], ex=dt.date(2026, 12, 21)),
        rev("r3", 3, 120, batch="B", comps=[comp()], ex=dt.date(2026, 12, 18)),
    ]
    events = merge_events(revisions, as_of_ts=200)
    assert len(events) == 2
    a = next(e for e in events if e.batch == "A")
    assert a.event_id == "EWY01:CASH_DISTRIBUTION:A"
    assert a.ex_date == dt.date(2026, 12, 21)
    assert a.ex_dates == (dt.date(2026, 12, 18), dt.date(2026, 12, 21))


def test_t02_components_stored_independently():
    revisions = [rev(comps=[comp("ORDINARY", low=1.0),
                            comp("CAPITAL_GAINS_ST", low=0.3),
                            comp("CAPITAL_GAINS_LT", low=0.7)])]
    (event,) = merge_events(revisions, as_of_ts=200)
    got = {c.kind: c.amount_low for c in event.components}
    assert got == {"ORDINARY": 1.0, "CAPITAL_GAINS_ST": 0.3, "CAPITAL_GAINS_LT": 0.7}


# --- T03 ---------------------------------------------------------------------

def test_t03_same_ticker_leveraged_etf_rejected():
    underlying = evd(market="binance.EWY", sec="EWY-STOCK")
    leveraged = evd(market="hl-xyz.SNDQ", sec="SNDQ-ETF", lev_dir="LONG", lev_mult=2.0,
                    native_symbol="EWY")  # same ticker, different security/leverage
    res = admit_pair(underlying, leveraged, as_of_ts=200)
    assert res.admitted is False
    assert any("leverage" in r for r in res.reasons)
    assert any("security" in r for r in res.reasons)


def test_t03_identical_evidence_admitted_control():
    res = admit_pair(evd(market="binance.EWY"), evd(market="hl-io.EWY"), as_of_ts=200)
    assert res.admitted is True
    assert res.reasons == ()


def test_t03_split_version_mismatch_rejected():
    res = admit_pair(evd(market="binance.EWY", split="v3"),
                     evd(market="hl-io.EWY", split="v2"), as_of_ts=200)
    assert res.admitted is False
    assert any("split_version" in r for r in res.reasons)


def test_t03_unknown_multiplier_or_step_rejected():
    res = admit_pair(evd(market="binance.EWY", economic_multiplier=None),
                     evd(market="hl-io.EWY"), as_of_ts=200)
    assert res.admitted is False
    assert any("economic_multiplier" in r for r in res.reasons)


def test_t03_unknown_amount_entitlement_stays_unknown():
    out = leg_amount(rule(), None, as_of_ts=200)
    assert out.known is False and out.amount is None
    assert out.reason == "amount_unknown"


def test_t03_expired_compensation_eligibility_rejected_not_zero():
    r = rule(evidence_expires_ts=150)
    out = leg_amount(r, 2.0, as_of_ts=200)
    assert out.known is False
    assert out.amount is None
    assert "expired" in out.reason


def test_t03_equal_compensation_nets_zero():
    out = net_compensation(rule(), rule(venue="hl-io", native_id="hl-io.EWY"),
                           2.0, as_of_ts=200)
    assert out.known is True
    assert out.amount == 0.0


def test_t03_partial_compensation_only_counts_difference():
    long_full = rule()
    short_partial = rule("PARTIAL", 0.5, venue="hl-io", native_id="hl-io.EWY")
    out = net_compensation(long_full, short_partial, 2.0, as_of_ts=200)
    assert out.known is True
    assert out.amount == 1.0  # long receives 2.0, short pays only 1.0


def test_t03_explicit_none_counts_zero_unknown_never_zero():
    none_rule = rule("EXPLICIT_NONE", venue="hl-io", native_id="hl-io.EWY")
    out = net_compensation(rule(), none_rule, 2.0, as_of_ts=200)
    assert out.known is True and out.amount == 2.0

    unknown_rule = rule("UNKNOWN", venue="hl-io", native_id="hl-io.EWY")
    out2 = net_compensation(rule(), unknown_rule, 2.0, as_of_ts=200)
    assert out2.known is False and out2.amount is None


def test_t03_prior_price_and_missing_verification_never_confirm():
    amount = 2.0
    for bad in (rule(basis="PRIOR"),
                rule(basis="PRICE_INFERENCE"),
                rule(eligibility_verified=False),
                rule(exclusion_verified=False),
                rule(eligibility_snapshot_ts=None, eligibility_verified=True)):
        out = leg_amount(bad, amount, as_of_ts=200)
        assert out.known is False, bad
        assert out.amount is None, bad
