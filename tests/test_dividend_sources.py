"""Dividend scanner ticket 06: data-source adapters (offline, fixture-driven).

Payload honesty: HL/Binance fixtures are live captures dated 2026-12-16
(see each fixture's _source); Arcus fixture follows the parse_actions
schema verified in test_spy_corporate.py. Anything unverifiable must come
back UNKNOWN with a visible reason, never a silent zero.
"""
import dataclasses
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

from entropy_arb.cross.dividend_books import LegQuote  # noqa: E402
from entropy_arb.cross.dividend_events import leg_amount  # noqa: E402
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    dedupe_special,
    regular_funding_net,
)
from entropy_arb.cross.dividend_recording import (  # noqa: E402
    check_required_markets,
    first_path_required_market_ids,
)
from entropy_arb.cross.dividend_sources import (  # noqa: E402
    CalendarPoller,
    binance_predicted_funding,
    funding_point_from_predicted,
    hl_ctx_predicted_funding,
    hl_predicted_funding,
    leg_quote_from_snapshot,
    leg_rule_from_announcement,
    parse_arcus_actions,
    parse_issuer_calendar,
    provenance_fast_levels,
    special_entries_from_settled_rows,
)

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def load(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


# --- predicted funding: HL predictedFundings (verified live shape) -----------

def test_hl_predicted_fundings_parses_hlperp_row():
    rows = load("hl-predicted-fundings-sample-2026-12-16.json")["rows"]
    pred = hl_predicted_funding(rows, "BTC")
    assert pred.rate == pytest.approx(0.0000092194)
    assert pred.settlement_ts == 1797411600
    assert pred.reasons == ()
    pt = funding_point_from_predicted(pred, venue="hl", market_id="hl.BTC", side=+1)
    assert pt.rate == pytest.approx(0.0000092194)
    if pt.mark_price is not None:
        assert pt.cash_per_share() == pytest.approx(-0.0000092194 * pt.mark_price)
    else:
        assert pt.rate is not None  # caller may supply the mark later


def test_hl_predicted_missing_coin_is_unknown_never_zero():
    rows = load("hl-predicted-fundings-sample-2026-12-16.json")["rows"]
    pred = hl_predicted_funding(rows, "io:EWY")  # absent from main-dex rows (live capture)
    assert pred.rate is None and pred.settlement_ts is None
    assert any("UNKNOWN" in r for r in pred.reasons)
    pt = funding_point_from_predicted(pred, venue="hl-io", market_id="hl-io.EWY",
                                      side=-1, expected_settlement_ts=2000)
    assert pt.rate is None  # UNKNOWN blocks upgrade downstream; never 0.0


def test_hl_ctx_funding_has_rate_and_mark_but_no_settlement_time():
    payload = load("hl-meta-ctx-io-ewy-sample-2026-12-16.json")["payload"]
    pred = hl_ctx_predicted_funding(payload, "io:EWY")
    assert pred.rate == pytest.approx(0.0000095709)
    assert pred.mark_price == pytest.approx(120.2)
    assert pred.settlement_ts is None  # ctxs carries no nextFundingTime
    assert any("no_next_funding_time" in r for r in pred.reasons)
    # Fix 3: no fabricated epoch-0 settlement; the UNKNOWN instant makes
    # regular funding UNKNOWN (never a silent zero), reason on source_ref.
    pt = funding_point_from_predicted(pred, venue="hl-io",
                                      market_id="hl-io.EWY", side=-1)
    assert pt.settlement_ts is None
    assert pt.rate == pytest.approx(0.0000095709)
    assert "hl_ctx_no_next_funding_time" in pt.source_ref
    net = regular_funding_net((), (pt,), entry_ts=1000, exit_ts=2000)
    assert net.amount_per_share is None
    assert any("funding_unknown" in r for r in net.reasons)


def test_binance_premium_index_parses_verified_shape():
    payload = load("binance-premium-index-ewyusdt-sample-2026-12-16.json")["payload"]
    pred = binance_predicted_funding(payload)
    assert pred.rate == pytest.approx(0.00002246)
    assert pred.mark_price == pytest.approx(120.33)
    assert pred.settlement_ts == 1797436800
    pt = funding_point_from_predicted(pred, venue="binance",
                                      market_id="binance.EWY", side=+1)
    assert pt.cash_per_share() == pytest.approx(-0.00002246 * 120.33)


def test_binance_malformed_payload_is_unknown():
    pred = binance_predicted_funding({"symbol": "EWYUSDT"})
    assert pred.rate is None and pred.mark_price is None
    assert any("UNKNOWN" in r for r in pred.reasons)


# --- feeds -> LegQuote ---------------------------------------------------------

def test_leg_quote_from_snapshot_converts_string_levels():
    q = leg_quote_from_snapshot(
        "binance.EWY", (42, [("99.5", "10"), ("99.0", "20")], [("100.0", "5")]),
        received_seq=7, received_ts_ms=123_000)
    assert isinstance(q, LegQuote)
    assert q.bids == ((99.5, 10.0), (99.0, 20.0)) and q.age_ms == 42
    assert q.received_seq == 7 and q.fast_levels is None


class _FakeHLFeed:
    with_deep = True
    fast = {}


class _FakeTopFeed:
    latest = {}


def test_hl_feed_provenance_declares_fast_levels_binance_does_not():
    assert provenance_fast_levels(_FakeHLFeed()) == 5
    assert provenance_fast_levels(_FakeTopFeed()) is None
    assert provenance_fast_levels(None) is None


def test_hl_quote_without_provenance_leaves_fast_levels_undeclared():
    # fast_levels=None on an hl market -> ticket 04 caps at 5 and flags it.
    q = leg_quote_from_snapshot("hl-io.EWY", (10, [("98", "100")], [("101", "100")]),
                                received_seq=1, received_ts_ms=1000,
                                fast_levels=provenance_fast_levels(None))
    assert q.fast_levels is None


# --- event sources -> EventRevision -------------------------------------------

def test_arcus_actions_parse_to_revision_with_unknown_amount():
    body = load("arcus-corporate-actions-sample.json")["payload"]
    revs = parse_arcus_actions(body, market="EWY-USD", security_id="EWY",
                               received_ts=1000, received_seq=3,
                               source_ref="arcus:EWY-USD")
    assert len(revs) == 1
    r = revs[0]
    assert r.revision_id == "arcus:CA-EWY-DIV:v1"
    assert r.ex_date == dt.date(2026, 12, 24) and r.received_seq == 3
    assert r.components[0].status == "UNKNOWN"  # Arcus shape carries no amount
    assert r.components[0].amount_low is None  # never a silent zero


def test_issuer_calendar_unverified_shape_is_explicit_unknown():
    items, reasons = parse_issuer_calendar("<html>some calendar page</html>",
                                           security_id="EWY", received_ts=1,
                                           received_seq=1)
    assert items == ()
    assert any("unverified" in r.lower() or "UNKNOWN" in r for r in reasons)


# --- announcements -> LegRule ---------------------------------------------------

def _announcement(**kw):
    base = dict(event_id="EWY:CASH_DISTRIBUTION:2026Q4", venue="hl-io",
                native_id="hl-io.EWY", received_ts=1000, received_seq=5,
                source_ref="ann:1")
    base.update(kw)
    return base


def test_leg_rule_explicit_none_only_when_explicit():
    explicit = leg_rule_from_announcement(
        {"compensation": "EXPLICIT_NONE"}, **_announcement(),
        eligibility_snapshot_ts=10, eligibility_verified=True,
        exclusion_verified=True)
    assert explicit.compensation == "EXPLICIT_NONE"
    assert leg_amount(explicit, 16.0, as_of_ts=1000).amount == 0.0

    silent = leg_rule_from_announcement({}, **_announcement(),
                                        eligibility_snapshot_ts=10,
                                        eligibility_verified=True,
                                        exclusion_verified=True)
    assert silent.compensation == "UNKNOWN"
    assert leg_amount(silent, 16.0, as_of_ts=1000).known is False  # blocks, not zero

    vague = leg_rule_from_announcement({"compensation": "none-ish"},
                                       **_announcement())
    assert vague.compensation == "UNKNOWN"


def test_leg_rule_partial_requires_fraction_in_open_unit_interval():
    missing = leg_rule_from_announcement({"compensation": "PARTIAL"},
                                         **_announcement())
    assert missing.compensation == "UNKNOWN"
    assert missing.compensation_fraction is None
    out_of_range = leg_rule_from_announcement(
        {"compensation": "PARTIAL", "compensation_fraction": 1.5},
        **_announcement())
    assert out_of_range.compensation == "UNKNOWN"
    valid = leg_rule_from_announcement(
        {"compensation": "PARTIAL", "compensation_fraction": 0.5},
        **_announcement())
    assert valid.compensation == "PARTIAL"
    assert valid.compensation_fraction == pytest.approx(0.5)


# --- settled special funding rows ------------------------------------------------

def test_special_entries_need_id_and_dedupe_by_key():
    rows = [
        {"settlement_id": "sp1", "amount_per_share": 0.5, "settlement_ts": 900},
        {"settlement_id": "sp1", "amount_per_share": 0.5, "settlement_ts": 900},
        {"settlement_id": "sp2"},  # amount UNKNOWN stays None
    ]
    entries = special_entries_from_settled_rows(rows, venue="binance",
                                                market_id="binance.EWY")
    assert len(dedupe_special(entries)) == 2
    assert entries[2].amount_per_share is None
    with pytest.raises(ValueError):
        special_entries_from_settled_rows([{"amount_per_share": 1.0}],
                                          venue="binance", market_id="binance.EWY")


# --- required venues health ------------------------------------------------------

def test_check_required_markets_lists_hl_legs_when_cex_only():
    required = first_path_required_market_ids("EWY")
    assert set(required) == {"binance.EWY", "hl-io.EWY", "hl-xyz.EWY"}
    assert check_required_markets(("binance.EWY",), required) == (
        "hl-io.EWY", "hl-xyz.EWY")


# --- calendar poller: rate limit / backoff / expiry / cache ---------------------

def _rev(rid, ex):
    from entropy_arb.cross.dividend_events import EventRevision
    return EventRevision(revision_id=rid, security_id="EWY",
                         action_type="CASH_DISTRIBUTION", batch="2026Q4",
                         scope="ISSUER", ex_date=ex, received_ts=0,
                         received_seq=0, source_ref="fake")


def test_poller_rate_limit_backoff_and_expiry_are_visible():
    calls = {"n": 0}
    state = {"fail": False}
    near = int(dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc).timestamp())

    def fetch():
        calls["n"] += 1
        if state["fail"]:
            raise RuntimeError("boom")
        return {"ok": True}

    def parse(_payload):
        return (_rev("r-near", dt.date(2026, 12, 24)),)

    poller = CalendarPoller("fake-cal", fetch, parse, min_interval_sec=3600,
                            max_age_sec=7200, backoff_base_sec=60,
                            backoff_max_sec=3600)
    r1 = poller.refresh(near, next_seq=1)
    assert calls["n"] == 1 and r1.health.status == "OK"
    assert r1.revisions[0].received_seq == 1 and r1.next_seq == 2

    r2 = poller.refresh(near + 10, next_seq=r1.next_seq)  # inside rate limit
    assert calls["n"] == 1  # no second fetch
    assert r2.health.last_success_ts == near

    state["fail"] = True
    r3 = poller.refresh(near + 7200 + 1, next_seq=r2.next_seq)  # past max_age, fails
    assert r3.health.status == "EXPIRED"
    assert r3.health.consecutive_failures >= 1
    assert r3.health.next_retry_ts == near + 7201 + 60  # first failure: base backoff
    assert r3.health.next_retry_ts > near + 7200
    assert [r.revision_id for r in r3.revisions] == ["r-near"]  # cached, flagged expired

    calls_after = calls["n"]
    # NOTE: at +30s the 3600s rate limit would also suppress a fetch; the
    # next_retry_ts equality above is the single-point backoff check, and
    # this call-count check covers refresh() not fetching during backoff.
    r4 = poller.refresh(near + 7200 + 30, next_seq=r3.next_seq)  # in backoff
    assert calls["n"] == calls_after  # backoff suppresses retry


def test_poller_retains_far_events_beyond_21d_refresh():
    now = int(dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc).timestamp())
    payloads = [
        (_rev("r-far", dt.date(2027, 3, 1)), _rev("r-near", dt.date(2026, 12, 24))),
        (_rev("r-near2", dt.date(2026, 12, 25)),),
    ]

    def fetch():
        return payloads.pop(0)

    poller = CalendarPoller("fake-cal", fetch, lambda p: p,
                            min_interval_sec=0, max_age_sec=10**9)
    r1 = poller.refresh(now, next_seq=1)
    assert {r.revision_id for r in r1.revisions} == {"r-far", "r-near"}
    r2 = poller.refresh(now + 86400, next_seq=r1.next_seq)
    assert "r-far" in {r.revision_id for r in r2.revisions}  # far event retained


# --- poller scheduling (review P2-4): poll after success, backoff after failure ---

def test_poller_backoff_governs_immediately_after_failure_not_poll():
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        raise RuntimeError("boom")

    poller = CalendarPoller("fake-cal", fetch, lambda p: (),
                            min_interval_sec=3600, max_age_sec=10**9,
                            backoff_base_sec=60, backoff_max_sec=3600)
    t0 = 1_700_000_000
    r1 = poller.refresh(t0, next_seq=1)
    assert calls["n"] == 1
    assert r1.health.next_retry_ts == t0 + 60  # single-point backoff check
    r2 = poller.refresh(t0 + 30, next_seq=1)  # inside backoff: no fetch
    assert calls["n"] == 1
    r3 = poller.refresh(t0 + 60, next_seq=1)  # backoff elapsed, poll NOT elapsed
    assert calls["n"] == 2  # retry governed by backoff, not the 3600s poll gap
    assert r3.health.next_retry_ts == t0 + 60 + 120  # exponential: 2nd failure
    assert r3.health.consecutive_failures == 2


def test_poller_poll_governs_after_success():
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        return {"ok": True}

    poller = CalendarPoller("fake-cal", fetch, lambda p: (),
                            min_interval_sec=3600, max_age_sec=10**9,
                            backoff_base_sec=60, backoff_max_sec=3600)
    t0 = 1_700_000_000
    poller.refresh(t0, next_seq=1)
    assert calls["n"] == 1
    poller.refresh(t0 + 3599, next_seq=1)  # inside poll gap: no fetch
    assert calls["n"] == 1
    poller.refresh(t0 + 3600, next_seq=1)  # poll gap elapsed: fetch again
    assert calls["n"] == 2


def test_poller_seq_monotonic_and_refetch_does_not_churn():
    now = int(dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc).timestamp())
    payloads = [
        (_rev("r-a", dt.date(2026, 12, 24)),),
        (_rev("r-a", dt.date(2026, 12, 24)), _rev("r-b", dt.date(2026, 12, 25))),
        (_rev("r-a", dt.date(2026, 12, 24)), _rev("r-b", dt.date(2026, 12, 25))),
    ]

    def fetch():
        return payloads.pop(0)

    poller = CalendarPoller("fake-cal", fetch, lambda p: p,
                            min_interval_sec=0, max_age_sec=10**9)
    r1 = poller.refresh(now, next_seq=10)
    assert [r.received_seq for r in r1.revisions] == [10]
    assert r1.next_seq == 11
    r2 = poller.refresh(now + 60, next_seq=r1.next_seq)
    seqs = {r.revision_id: r.received_seq for r in r2.revisions}
    assert seqs == {"r-a": 10, "r-b": 11}  # r-a not churned, r-b monotonic
    assert r2.next_seq == 12
    r3 = poller.refresh(now + 120, next_seq=r2.next_seq)
    assert r3.next_seq == 12  # pure refetch: no seq consumed
    assert [r.received_seq for r in r3.revisions] == [10, 11]
