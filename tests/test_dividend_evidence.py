"""Dividend scanner ticket 07: config loaders, evidence pack, CLI e2e.

Covers security master / fee profile (missing/expired/never-zero), evidence
pack validation (missing source_ref/raw_snapshot, SHA mismatch, schema
errors visible and blocking), EWY sample timing/arithmetic through the pack
(clearly a regression sample, not independent validation), and the CLI
--once path matching library `evaluate`.
"""
import dataclasses
import datetime as dt
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import pytest  # noqa: E402
import yaml  # noqa: E402

from entropy_arb.cross.dividend import (  # noqa: E402
    DividendView,
    PairScenario,
    evaluate,
)
from entropy_arb.cross.dividend_books import LegQuote  # noqa: E402
from entropy_arb.cross.dividend_events import (  # noqa: E402
    AdmissionEvidence,
    ComponentAmount,
    DividendConfig,
    EventRevision,
    LegRule,
    admit_pair,
    leg_amount,
)
from entropy_arb.cross.dividend_evidence import (  # noqa: E402
    MAX_EVIDENCE_FILE_BYTES,
    SecurityMaster,
    SecurityRecord,
    apply_evidence_inputs,
    evidence_pack_health,
    input_sources_health,
    load_evidence_pack,
    load_fee_profile,
    load_security_master,
)
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    ExitEvidence,
    FundingPoint,
    RoundTripInputs,
    dedupe_special,
    round_trip_breakdown,
)
from entropy_arb.cross.dividend_metadata import (  # noqa: E402
    admission_evidence_from_spec,
    parse_binance_exchange_info,
    parse_hl_meta_and_asset_ctxs,
)
from entropy_arb.cross.symbols import Market  # noqa: E402
import xdividend  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
FIX = os.path.join(os.path.dirname(__file__), "fixtures")
PACK = os.path.join(FIX, "evidence-pack-ewy")
SECURITY_MASTER = os.path.join(ROOT, "record", "security_master.example.yaml")
FEE_PROFILE = os.path.join(ROOT, "record", "fee_profile.example.yaml")

UTC = dt.timezone.utc
EVENT_ID = "EWY:CASH_DISTRIBUTION:2026Q4"
LONG, SHORT = "binance.EWY", "hl-io.EWY"
ARRIVAL = int(dt.datetime(2026, 12, 15, 0, 0, 44, tzinfo=UTC).timestamp())
DEADLINE = int(dt.datetime(2026, 12, 15, 0, 30, 0, tzinfo=UTC).timestamp())
SETTLE = int(dt.datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC).timestamp())
BN = Market(venue="binance", base="EWY", native="EWYUSDT", fee_bps=5.0)
HL_IO = Market(venue="hl-io", base="EWY", native="io:EWY")


def fixture(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


def copy_pack(tmp_path):
    dst = tmp_path / "pack"
    shutil.copytree(PACK, dst)
    return dst


# --- security master ---------------------------------------------------------------

def test_security_master_example_loads_expected_fields():
    sm = load_security_master(SECURITY_MASTER)
    assert sm.reasons == ()
    rec = sm.records["EWY"]
    assert rec.issuer == "iShares" and rec.share_class == "common"
    assert rec.leverage_direction == "NONE" and rec.leverage_multiple == 1.0
    assert rec.split_version == "v3"
    assert rec.verified_ts == 1797206400
    assert rec.evidence_expires_ts == 4000000000
    assert rec.native_symbols["binance.EWY"] == "EWYUSDT"
    assert rec.native_symbols["hl-io.EWY"] == "io:EWY"
    assert sm.record_for_market("hl-io.EWY") is rec


def test_security_master_missing_file_is_visible_unknown(tmp_path):
    sm = load_security_master(str(tmp_path / "nope.yaml"))
    assert sm.records == {}
    assert any("security_master_missing" in r for r in sm.reasons)


def test_security_master_missing_fields_stay_none_and_block_admission(tmp_path):
    p = tmp_path / "sm.yaml"
    p.write_text("securities:\n  - security_id: EWY\n    native_symbols:\n      binance.EWY: EWYUSDT\n")
    sm = load_security_master(str(p))
    rec = sm.records["EWY"]
    assert rec.issuer is None and rec.share_class is None
    assert rec.leverage_direction is None and rec.leverage_multiple is None
    assert rec.split_version is None and rec.verified_ts is None
    for fld in ("issuer", "share_class", "leverage_direction",
                "leverage_multiple", "split_version", "verified_ts"):
        assert any(f"security_master_missing_field:EWY:{fld}" in r
                   for r in sm.reasons), fld

    payload = fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    spec = parse_binance_exchange_info(payload, market=BN)
    bare = admission_evidence_from_spec(spec)
    view = apply_evidence_inputs(
        DividendView(cursor_seq=0, admissions=(bare,)), security_master=sm)
    ev = view.admissions[0]
    assert ev.security_id == "EWY"
    assert ev.issuer is None and ev.leverage_direction is None
    assert ev.leverage_multiple is None and ev.verified_ts is None
    assert ev.native_symbol == "EWYUSDT"  # venue mapping present; identity fields missing
    res = admit_pair(ev, ev, as_of_ts=200)
    assert res.admitted is False
    assert any("security_id" in r or "issuer" in r for r in res.reasons)


def test_security_master_bad_types_are_visible_none_not_zero(tmp_path):
    p = tmp_path / "sm.yaml"
    p.write_text(
        "securities:\n  - security_id: EWY\n    issuer: iShares\n"
        "    share_class: common\n    leverage_direction: NONE\n"
        "    leverage_multiple: nope\n    split_version: v3\n"
        "    verified_ts: soon\n")
    sm = load_security_master(str(p))
    rec = sm.records["EWY"]
    assert rec.leverage_multiple is None and rec.verified_ts is None
    assert any("security_master_bad_field:EWY" in r for r in sm.reasons)


def test_security_master_expired_evidence_rejected_by_02_semantics(tmp_path):
    p = tmp_path / "sm.yaml"
    p.write_text(
        "securities:\n  - security_id: EWY\n    issuer: iShares\n"
        "    share_class: common\n    leverage_direction: NONE\n"
        "    leverage_multiple: 1.0\n    split_version: v3\n"
        "    verified_ts: 10\n    evidence_expires_ts: 100\n"
        "    native_symbols:\n      binance.EWY: EWYUSDT\n      hl-io.EWY: io:EWY\n")
    sm = load_security_master(str(p))
    payload = fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    b_spec = parse_binance_exchange_info(payload, market=BN)
    h_payload = fixture("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]
    h_spec = parse_hl_meta_and_asset_ctxs(h_payload, market=HL_IO)
    b_ev = admission_evidence_from_spec(b_spec)
    h_ev = admission_evidence_from_spec(h_spec)
    view = apply_evidence_inputs(
        DividendView(cursor_seq=0, admissions=(b_ev, h_ev)), security_master=sm)
    b2, h2 = view.admissions
    assert b2.evidence_expires_ts == 100 and h2.evidence_expires_ts == 100
    res = admit_pair(b2, h2, as_of_ts=200)
    assert res.admitted is False
    assert any("evidence_expired:binance.EWY" in r for r in res.reasons)


# --- fee profile ---------------------------------------------------------------------

def test_fee_profile_example_loads_rates_and_discount():
    fp = load_fee_profile(FEE_PROFILE)
    assert fp.reasons == ()
    assert fp.effective_taker_bps_for("binance.EWY") == pytest.approx(5.0)
    assert fp.effective_taker_bps_for("hl-io.EWY") == pytest.approx(4.5)
    assert fp.effective_taker_bps_for("hl-xyz.EWY") == pytest.approx(4.5)
    assert fp.effective_taker_bps_for("arcus.SPY") == pytest.approx(2.25)


def test_fee_profile_missing_file_or_venue_is_none_never_zero(tmp_path):
    fp = load_fee_profile(str(tmp_path / "nope.yaml"))
    assert fp.venues == {} and any("fee_profile_missing" in r for r in fp.reasons)
    assert fp.effective_taker_bps_for("binance.EWY") is None

    example = load_fee_profile(FEE_PROFILE)
    assert example.effective_taker_bps_for("okx.EWY") is None


def test_fee_profile_missing_or_bad_fields_stay_unknown(tmp_path):
    p = tmp_path / "fp.yaml"
    p.write_text(
        "venues:\n"
        "  binance:\n    taker_bps: 5.0\n    maker_bps: 2.0\n"   # no discount
        "  hl:\n    taker_bps: 4.5\n    maker_bps: 1.5\n    discount: 0.04\n"
        "  bad:\n    taker_bps: 1.0\n    maker_bps: 1.0\n    discount: 2.0\n")
    fp = load_fee_profile(str(p))
    assert fp.effective_taker_bps_for("binance.EWY") is None
    assert any("fee_profile_missing_field:binance:discount" in r for r in fp.reasons)
    assert fp.effective_taker_bps_for("hl-io.EWY") == pytest.approx(4.5 * 0.96)
    assert fp.effective_taker_bps_for("bad.X") is None
    assert any("fee_profile_bad_discount:bad" in r for r in fp.reasons)


def test_fee_profile_longest_prefix_wins(tmp_path):
    p = tmp_path / "fp.yaml"
    p.write_text(
        "venues:\n"
        "  hl:\n    taker_bps: 4.5\n    maker_bps: 1.5\n    discount: 0.0\n"
        "  hl-io:\n    taker_bps: 1.0\n    maker_bps: 0.5\n    discount: 0.0\n")
    fp = load_fee_profile(str(p))
    assert fp.effective_taker_bps_for("hl-io.EWY") == pytest.approx(1.0)
    assert fp.effective_taker_bps_for("hl-xyz.EWY") == pytest.approx(4.5)


# --- evidence pack loading / validation ------------------------------------------------

def test_evidence_pack_example_loads_all_categories():
    pack = load_evidence_pack(PACK)
    assert pack.reasons == ()
    assert len(pack.records) == 7 and all(r.accepted for r in pack.records)
    assert len(pack.revisions) == 1
    assert len(pack.leg_rules) == 2
    assert len(pack.clocks) == 2
    assert len(pack.exits) == 1
    assert len(pack.special_funding) == 1
    assert len(pack.digest) == 64
    rev = pack.revisions[0]
    assert rev.event_id == EVENT_ID and rev.received_seq == 1
    assert rev.components[0].status == "FINAL"
    assert rev.components[0].amount_low == pytest.approx(16.0816)
    rule = next(r for r in pack.leg_rules if r.native_id == LONG)
    assert rule.compensation == "FULL"
    clock = next(c for c in pack.clocks if c.market_id == LONG)
    assert clock.tz_name == "UTC"
    assert clock.regular_settlement_ts == (SETTLE,)
    assert pack.special_funding[0].entry.amount_per_share == pytest.approx(16.0816)
    health = evidence_pack_health(pack)
    assert health["accepted"] == 7 and health["rejected"] == []
    ev_meta = next(r for r in pack.records if r.kind == "events")
    assert ev_meta.reviewed_by == "ticket-07-sample"
    assert ev_meta.reviewed_at == ARRIVAL
    assert health["reviewed"] and health["reviewed"][0]["reviewed_by"] == "ticket-07-sample"


def test_evidence_pack_missing_dir_is_visible(tmp_path):
    pack = load_evidence_pack(str(tmp_path / "missing"))
    assert pack.revisions == () and pack.records == ()
    assert any("evidence_dir_missing" in r for r in pack.reasons)


def test_evidence_pack_sha_mismatch_is_rejected_with_visible_reason(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "events" / "ewy-final.json"
    data = json.loads(p.read_text())
    data["raw_snapshot"]["sha256"] = "0" * 64
    p.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    assert pack.revisions == ()                 # rejected record is invisible
    assert len(pack.leg_rules) == 2             # others still load
    rejected = [r for r in pack.records if not r.accepted]
    assert len(rejected) == 1
    assert any("raw_snapshot_sha256_mismatch" in r for r in rejected[0].reasons)
    assert evidence_pack_health(pack)["rejected"][0]["reasons"]


def test_evidence_pack_missing_raw_snapshot_or_source_ref_is_rejected(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "clocks" / "binance-ewy.json"
    data = json.loads(p.read_text())
    del data["raw_snapshot"]
    p.write_text(json.dumps(data))
    rpath = root / "leg_rules" / "hl-io-ewy.yaml"
    rule = yaml.safe_load(rpath.read_text())
    del rule["source_ref"]
    rpath.write_text(yaml.safe_dump(rule))
    pack = load_evidence_pack(str(root))
    assert len(pack.clocks) == 1 and len(pack.leg_rules) == 1
    rejected = [r for r in pack.records if not r.accepted]
    assert any("missing_raw_snapshot" in x for r in rejected for x in r.reasons)
    assert any("missing_source_ref" in x for r in rejected for x in r.reasons)


def test_evidence_pack_missing_raw_file_and_outside_root_rejected(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "exits" / "ewy-binance-hlio.json"
    data = json.loads(p.read_text())
    data["raw_snapshot"]["path"] = "book/missing/raw.json"
    p.write_text(json.dumps(data))
    sp = root / "special_funding" / "ewy-binance-long.json"
    sdata = json.loads(sp.read_text())
    sdata["raw_snapshot"] = {"path": "../outside.json", "sha256": "0" * 64}
    sp.write_text(json.dumps(sdata))
    pack = load_evidence_pack(str(root))
    assert pack.exits == () and pack.special_funding == ()
    reasons = [r for r in pack.records if not r.accepted for r in r.reasons]
    assert any("raw_snapshot_missing_file" in r for r in reasons)
    assert any("raw_snapshot_outside_root" in r for r in reasons)


def test_evidence_pack_schema_invalid_and_parse_error_visible(tmp_path):
    root = copy_pack(tmp_path)
    ep = root / "events" / "ewy-final.json"
    data = json.loads(ep.read_text())
    data["components"][0]["kind"] = "BOGUS"
    ep.write_text(json.dumps(data))
    (root / "exits" / "broken.json").write_text("{not json")
    pack = load_evidence_pack(str(root))
    assert pack.revisions == ()
    assert len(pack.exits) == 1  # the valid exit record still loads
    rejected = [r for r in pack.records if not r.accepted]
    assert len(rejected) == 2
    blob = " ".join(x for r in rejected for x in r.reasons)
    assert "schema_invalid" in blob and "parse_error" in blob


def test_evidence_pack_vague_compensation_stays_unknown_not_full_nor_zero(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "leg_rules" / "binance-ewy.yaml"
    rule = yaml.safe_load(p.read_text())
    rule["compensation"] = "maybe-ish"
    p.write_text(yaml.safe_dump(rule))
    pack = load_evidence_pack(str(root))
    got = next(r for r in pack.leg_rules if r.native_id == LONG)
    assert got.compensation == "UNKNOWN"
    assert leg_amount(got, 16.0, as_of_ts=ARRIVAL).known is False


def test_evidence_pack_explicit_none_only_when_literal(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "leg_rules" / "hl-io-ewy.yaml"
    rule = yaml.safe_load(p.read_text())
    rule["compensation"] = "EXPLICIT_NONE"
    p.write_text(yaml.safe_dump(rule))
    pack = load_evidence_pack(str(root))
    got = next(r for r in pack.leg_rules if r.native_id == SHORT)
    assert got.compensation == "EXPLICIT_NONE"
    assert leg_amount(got, 16.0, as_of_ts=ARRIVAL).amount == 0.0


def test_evidence_pack_exit_missing_reliable_and_other_costs_not_fabricated(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "exits" / "ewy-binance-hlio.json"
    data = json.loads(p.read_text())
    data.pop("reliable")
    data.pop("other_incremental_costs")
    p.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    rec = pack.exits[0]
    assert rec.exit_evidence.reliable is False   # never fabricated
    assert rec.other_incremental_costs is None   # missing stays UNKNOWN, not 0
    now = ARRIVAL
    view = _compose(now, pack=pack)
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    res = evaluate(now, view, cfg)
    score = next(s for s in res.scores if s.long_market_id == LONG
                 and s.short_market_id == SHORT and s.tier_usd == 500.0)
    assert score.eligible_for_continuity is False
    assert any("exit_evidence_unreliable" in r for r in score.reasons)
    assert any("other_costs_unknown" in r for r in score.reasons)


def test_evidence_pack_clock_local_tz_converts_to_utc_preserving_zone(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "clocks" / "binance-ewy.json"
    data = json.loads(p.read_text())
    # 2026-12-14 19:00 America/New_York == 2026-12-15 00:00 UTC (EST, UTC-5)
    data["eligible"] = [{"start": "2026-12-14T19:00:00",
                         "end": "2026-12-14T20:00:00",
                         "tz_name": "America/New_York"}]
    p.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    clock = next(c for c in pack.clocks if c.market_id == LONG)
    iv = clock.eligible[0]
    assert iv.start_ts == int(dt.datetime(2026, 12, 15, 0, 0, tzinfo=UTC).timestamp())
    assert iv.end_ts == int(dt.datetime(2026, 12, 15, 1, 0, tzinfo=UTC).timestamp())
    assert iv.tz_name == "America/New_York"


# --- view composition / T05 timing / T07 arithmetic -------------------------------------

def _base_view(now, *, valid_admissions=True):
    payload = fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    b_spec = parse_binance_exchange_info(payload, market=BN)
    h_payload = fixture("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]
    h_spec = parse_hl_meta_and_asset_ctxs(h_payload, market=HL_IO)
    b_adm = admission_evidence_from_spec(b_spec)
    h_adm = admission_evidence_from_spec(h_spec)
    if valid_admissions:
        # HL publishes no min-notional (tested above as UNKNOWN); this explicit
        # test value exercises the full upgrade path through the evidence pack.
        h_adm = dataclasses.replace(h_adm, min_notional=5.0)
    quotes = (
        LegQuote(market_id=LONG, received_seq=10, received_ts_ms=now * 1000,
                 bids=((99.0, 1000.0),), asks=((100.0, 1000.0),), age_ms=10),
        LegQuote(market_id=SHORT, received_seq=11, received_ts_ms=now * 1000,
                 bids=((98.0, 1000.0),), asks=((101.0, 1000.0),), age_ms=10,
                 fast_levels=5),
    )
    pts = now + 300
    scen = PairScenario(
        event_id=EVENT_ID, long_market_id=LONG, short_market_id=SHORT,
        received_seq=12,
        long_funding_points=(FundingPoint(
            venue="binance", market_id=LONG, settlement_ts=pts, side=+1,
            rate=0.0001, mark_price=100.0, source_ref="fixture:binance"),),
        short_funding_points=(FundingPoint(
            venue="hl-io", market_id=SHORT, settlement_ts=pts, side=-1,
            rate=0.0, mark_price=100.0, source_ref="fixture:hl"),),
        source_ref="fixture:scenario")
    from entropy_arb.cross.dividend_sources import unknown_leg_rule
    live_rules = (
        unknown_leg_rule(event_id=EVENT_ID, venue="binance", native_id=LONG,
                         received_ts=now, received_seq=50,
                         source_ref="live:unknown_leg_rule"),
        unknown_leg_rule(event_id=EVENT_ID, venue="hl-io", native_id=SHORT,
                         received_ts=now, received_seq=51,
                         source_ref="live:unknown_leg_rule"),
    )
    return DividendView(
        cursor_seq=51, admissions=(b_adm, h_adm), quotes=quotes,
        leg_rules=live_rules,
        scenarios=(scen,), reference_prices={"EWY": 100.0})


def _compose(now, *, pack=None, sm=None, fp=None, valid_admissions=True):
    return apply_evidence_inputs(
        _base_view(now, valid_admissions=valid_admissions),
        evidence_pack=pack if pack is not None else load_evidence_pack(PACK),
        security_master=sm if sm is not None else load_security_master(SECURITY_MASTER),
        fee_profile=fp if fp is not None else load_fee_profile(FEE_PROFILE))


def test_t05_ewy_timing_through_evidence_pack(tmp_path):
    now = ARRIVAL
    view = _compose(now)
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    res = evaluate(now, view, cfg)
    score = next(s for s in res.scores if s.long_market_id == LONG
                 and s.short_market_id == SHORT and s.tier_usd == 500.0)
    assert score.seconds_left == 1756          # 00:00:44 -> 00:30:00
    assert score.deadline is not None
    assert score.deadline.effective_deadline_ts == DEADLINE
    assert score.deadline.openable is True
    assert score.eligible_for_continuity is True
    assert score.reasons == () or score.evidence_level != "DEGRADED"

    # Arrival at 00:31 (event revision arrives after the only-reduce deadline):
    # no openable window -> zero prompts.
    late_pack = copy_pack_at(tmp_path, event_received_ts=int(
        dt.datetime(2026, 12, 15, 0, 31, 0, tzinfo=UTC).timestamp()))
    late_now = int(dt.datetime(2026, 12, 15, 0, 31, 0, tzinfo=UTC).timestamp())
    late_view = _compose(late_now, pack=late_pack)
    late_res = evaluate(late_now, late_view, cfg)
    late_score = next(s for s in late_res.scores if s.long_market_id == LONG
                      and s.short_market_id == SHORT and s.tier_usd == 500.0)
    assert late_score.seconds_left == 0
    assert late_score.eligible_for_continuity is False
    assert late_score.deadline is not None and late_score.deadline.openable is False


def copy_pack_at(tmp_path, *, event_received_ts):
    dst = tmp_path / "late-pack"
    shutil.copytree(PACK, dst)
    p = dst / "events" / "ewy-final.json"
    data = json.loads(p.read_text())
    data["received_ts"] = event_received_ts
    data["verified_ts"] = event_received_ts
    data["published_ts"] = event_received_ts
    p.write_text(json.dumps(data))
    return load_evidence_pack(str(dst))


def test_t07_arithmetic_through_evidence_pack_imports():
    pack = load_evidence_pack(PACK)
    fp = load_fee_profile(FEE_PROFILE)
    rev = pack.revisions[0]
    amount = rev.components[0].amount_low
    assert amount == pytest.approx(16.0816)
    rules = {r.native_id: r for r in pack.leg_rules}
    specials = tuple(rec.entry for rec in pack.special_funding
                     if rec.side == +1 and rec.event_id == rev.event_id)
    assert len(specials) == 1
    exit_rec = pack.exits[0]
    long_rate = fp.effective_taker_bps_for(LONG) / 10_000.0
    short_rate = fp.effective_taker_bps_for(SHORT) / 10_000.0
    fees = (
        139.69 * long_rate, 128.69 * short_rate,
        120.86 * long_rate, 121.08 * short_rate,
    )
    assert sum(fees) == pytest.approx(0.24267, abs=2e-6)  # T07 fixed total

    def inputs(special_rows):
        return RoundTripInputs(
            long_entry_vwap=139.69, short_entry_vwap=128.69,
            long_exit_vwap=120.86, short_exit_vwap=121.08,
            long_open_fee=fees[0], short_open_fee=fees[1],
            long_exit_fee=fees[2], short_exit_fee=fees[3],
            other_incremental_costs=exit_rec.other_incremental_costs,
            distribution_amount_per_share=amount,
            long_rule=rules[LONG], short_rule=rules[SHORT], as_of_ts=900,
            long_specials=special_rows, short_specials=(),
            long_funding_points=(FundingPoint(
                venue="binance", market_id=LONG, settlement_ts=1500, side=+1,
                rate=-0.02777 / 100.0, mark_price=100.0),),
            short_funding_points=(FundingPoint(
                venue="hl-io", market_id=SHORT, settlement_ts=1500, side=-1,
                rate=-0.695 / 100.0, mark_price=100.0),),
            entry_ts=1000, expected_exit_ts=SETTLE,
            delayed_exit_ts=exit_rec.delayed_exit_ts,
            exit_evidence=exit_rec.exit_evidence, stress=exit_rec.stress,
            tier_usd=500.0, matched_qty=3.57)

    b = round_trip_breakdown(inputs(specials))
    assert exit_rec.other_incremental_costs == 0.0  # explicit zero in pack
    assert b.net_compensation == pytest.approx(16.0816)
    assert b.special_net == pytest.approx(16.0816)
    assert b.regular_funding_net == pytest.approx(0.02777 - 0.695)
    assert b.fees_total == pytest.approx(0.24267, abs=2e-6)
    assert abs(b.round_trip_per_share - 3.95170) <= 1e-5
    assert b.degraded is False and b.upgradeable is True
    # duplicate special ledger row (same venue/kind/settlement_id) unchanged
    dup = round_trip_breakdown(inputs(specials + specials))
    assert dup.round_trip_per_share == pytest.approx(b.round_trip_per_share)
    assert len(dedupe_special(specials + specials)) == 1


def test_evidence_pack_missing_funding_unknown_blocks_upgrade(tmp_path):
    root = copy_pack(tmp_path)
    # Remove the pack's exits so apply creates a scenario with UNKNOWN funding
    # points rather than an implicit zero sum.
    (root / "exits" / "ewy-binance-hlio.json").unlink()
    pack = load_evidence_pack(str(root))
    now = ARRIVAL
    base = _base_view(now)
    view_no_scen = dataclasses.replace(base, scenarios=())
    view = apply_evidence_inputs(view_no_scen, evidence_pack=pack,
                                 security_master=load_security_master(SECURITY_MASTER),
                                 fee_profile=load_fee_profile(FEE_PROFILE))
    # no exit record -> no scenario created at all -> scenario_unknown blocker
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    res = evaluate(now, view, cfg)
    score = next(s for s in res.scores if s.long_market_id == LONG
                 and s.short_market_id == SHORT and s.tier_usd == 500.0)
    assert score.eligible_for_continuity is False
    assert any("scenario_unknown" in r for r in score.reasons)


def test_security_master_missing_leverage_direction_blocks_admission(tmp_path):
    p = tmp_path / "sm.yaml"
    p.write_text(
        "securities:\n  - security_id: EWY\n    issuer: iShares\n"
        "    share_class: common\n    leverage_multiple: 1.0\n"
        "    split_version: v3\n    verified_ts: 10\n"
        "    native_symbols:\n      binance.EWY: EWYUSDT\n      hl-io.EWY: io:EWY\n")
    sm = load_security_master(str(p))
    payload = fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    b_spec = parse_binance_exchange_info(payload, market=BN)
    h_payload = fixture("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]
    h_spec = parse_hl_meta_and_asset_ctxs(h_payload, market=HL_IO)
    b_ev = admission_evidence_from_spec(b_spec)
    h_ev = dataclasses.replace(admission_evidence_from_spec(h_spec), min_notional=5.0)
    view = apply_evidence_inputs(
        DividendView(cursor_seq=0, admissions=(b_ev, h_ev)), security_master=sm)
    b2, h2 = view.admissions
    assert b2.leverage_direction is None and h2.leverage_direction is None
    res = admit_pair(b2, h2, as_of_ts=200)
    assert res.admitted is False
    assert any("leverage_direction_unknown" in r for r in res.reasons)


def test_apply_exit_without_scenario_creates_unknown_funding_not_zero():
    now = ARRIVAL
    pack = load_evidence_pack(PACK)
    base = dataclasses.replace(_base_view(now), scenarios=())
    view = apply_evidence_inputs(
        base, evidence_pack=pack,
        security_master=load_security_master(SECURITY_MASTER),
        fee_profile=load_fee_profile(FEE_PROFILE))
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    res = evaluate(now, view, cfg)
    score = next(s for s in res.scores if s.long_market_id == LONG
                 and s.short_market_id == SHORT and s.tier_usd == 500.0)
    assert score.breakdown is not None
    assert score.breakdown.regular_funding_net is None
    assert any("funding_unknown" in r for r in score.reasons)
    assert score.eligible_for_continuity is False


def test_pack_rules_replace_live_unknown_leg_rule_placeholders():
    now = ARRIVAL
    base = _base_view(now)
    assert {r.compensation for r in base.leg_rules} == {"UNKNOWN"}
    view = _compose(now)
    by_market = {r.native_id: r for r in view.leg_rules}
    assert by_market[LONG].compensation == "FULL"
    assert by_market[SHORT].compensation == "FULL"
    assert all(r.source_ref != "live:unknown_leg_rule" for r in view.leg_rules)


# --- CLI e2e: --once with --evidence-dir / --security-master / --fee-profile ----

def test_cli_once_evidence_pack_matches_library_evaluate(tmp_path, capsys):
    now = ARRIVAL
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    pack = load_evidence_pack(PACK)
    sm = load_security_master(SECURITY_MASTER)
    fp = load_fee_profile(FEE_PROFILE)
    expected = evaluate(now, _compose(now, pack=pack, sm=sm, fp=fp), cfg)
    exp_score = next(s for s in expected.scores
                     if s.long_market_id == LONG and s.short_market_id == SHORT
                     and s.tier_usd == 500.0)

    class Provider:
        def __init__(self):
            self.calls = 0

        def __call__(self, now_ts, tick):
            self.calls += 1
            return _base_view(now_ts)

    rc = xdividend.main(
        ["--once", "--out", str(tmp_path), "--tiers", "500",
         "--safety-margin", "0", "--evidence-dir", PACK,
         "--security-master", SECURITY_MASTER, "--fee-profile", FEE_PROFILE],
        provider=Provider(), now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = [json.loads(line) for line in
           (tmp_path / "dividend.jsonl").read_text().splitlines() if line.strip()][0]
    got = next(s for s in rec["scores"] if s["long_market_id"] == LONG
               and s["short_market_id"] == SHORT and s["tier_usd"] == 500.0)
    assert got["seconds_left"] == exp_score.seconds_left == 1756
    assert got["eligible"] == exp_score.eligible_for_continuity is True
    assert got["base_yield"] == pytest.approx(exp_score.base_yield)
    assert got["stress_per_share"] == pytest.approx(exp_score.stress_per_share)
    assert rec["sources"]["evidence_pack"]["accepted"] == 7
    out = capsys.readouterr().out
    assert "evidence_dir=" in out


def test_cli_bad_pack_sha_is_visible_and_blocks_upgrade(tmp_path, capsys):
    root = copy_pack(tmp_path)
    p = root / "leg_rules" / "hl-io-ewy.yaml"
    rule = yaml.safe_load(p.read_text())
    rule["raw_snapshot"]["sha256"] = "f" * 64
    p.write_text(yaml.safe_dump(rule))
    now = ARRIVAL

    class Provider:
        def __call__(self, now_ts, tick):
            return _base_view(now_ts)

    rc = xdividend.main(
        ["--once", "--out", str(tmp_path / "out"), "--tiers", "500",
         "--safety-margin", "0", "--evidence-dir", str(root),
         "--security-master", SECURITY_MASTER, "--fee-profile", FEE_PROFILE],
        provider=Provider(), now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = [json.loads(line) for line in
           (tmp_path / "out" / "dividend.jsonl").read_text().splitlines() if line.strip()][0]
    rejected = rec["sources"]["evidence_pack"]["rejected"]
    assert any("raw_snapshot_sha256_mismatch" in x
               for r in rejected for x in r["reasons"])
    score = next(s for s in rec["scores"] if s["long_market_id"] == LONG
                 and s["short_market_id"] == SHORT and s["tier_usd"] == 500.0)
    assert score["eligible"] is False
    assert any("net_compensation_unknown" in r or "leg_rule_unknown" in r
               for r in score["reasons"])
    assert "evidence_record_rejected" in capsys.readouterr().out


def test_cli_expired_pack_evidence_blocks_upgrade(tmp_path, capsys):
    root = copy_pack(tmp_path)
    p = root / "leg_rules" / "binance-ewy.yaml"
    rule = yaml.safe_load(p.read_text())
    rule["evidence_expires_ts"] = 100
    p.write_text(yaml.safe_dump(rule))
    now = ARRIVAL

    class Provider:
        def __call__(self, now_ts, tick):
            return _base_view(now_ts)

    rc = xdividend.main(
        ["--once", "--out", str(tmp_path / "out"), "--tiers", "500",
         "--safety-margin", "0", "--evidence-dir", str(root),
         "--security-master", SECURITY_MASTER, "--fee-profile", FEE_PROFILE],
        provider=Provider(), now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = [json.loads(line) for line in
           (tmp_path / "out" / "dividend.jsonl").read_text().splitlines() if line.strip()][0]
    score = next(s for s in rec["scores"] if s["long_market_id"] == LONG
                 and s["short_market_id"] == SHORT and s["tier_usd"] == 500.0)
    assert score["eligible"] is False
    assert any("evidence_expired" in r for r in score["reasons"])


def test_cli_fee_profile_missing_venue_blocks_upgrade(tmp_path, capsys):
    p = tmp_path / "fp.yaml"
    p.write_text("venues:\n  binance:\n    taker_bps: 5.0\n"
                 "    maker_bps: 2.0\n    discount: 0.0\n")
    now = ARRIVAL

    class Provider:
        def __call__(self, now_ts, tick):
            return _base_view(now_ts)

    rc = xdividend.main(
        ["--once", "--out", str(tmp_path / "out"), "--tiers", "500",
         "--safety-margin", "0", "--evidence-dir", PACK,
         "--security-master", SECURITY_MASTER, "--fee-profile", str(p)],
        provider=Provider(), now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = [json.loads(line) for line in
           (tmp_path / "out" / "dividend.jsonl").read_text().splitlines() if line.strip()][0]
    score = next(s for s in rec["scores"] if s["long_market_id"] == LONG
                 and s["short_market_id"] == SHORT and s["tier_usd"] == 500.0)
    assert score["eligible"] is False
    assert any("fee_unknown" in r or "cashflow_degraded" in r
               for r in score["reasons"])


def test_cli_metadata_admissions_without_security_master_reject_visible(tmp_path, capsys):
    now = ARRIVAL

    class Provider:
        def __call__(self, now_ts, tick):
            return _base_view(now_ts)

    # --evidence-dir only: pack supplies event/rules/clocks/exits; no security
    # master -> identity fields missing -> admission rejects visibly.
    rc = xdividend.main(
        ["--once", "--out", str(tmp_path), "--tiers", "500",
         "--safety-margin", "0", "--evidence-dir", PACK],
        provider=Provider(), now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = [json.loads(line) for line in
           (tmp_path / "dividend.jsonl").read_text().splitlines() if line.strip()][0]
    # no security master identity -> admissions keep security_id None, so no
    # pair can match the event pool; the event remains listed with the reason.
    assert rec["scores"] == []
    assert rec["events"] and any("no_admitted_pair" in r
                                  for e in rec["events"] for r in e["reasons"])


def test_live_builder_populates_machine_metadata_admissions_and_health(tmp_path):
    now = ARRIVAL
    egress = []

    def binance_exchange_info():
        egress.append("exchangeInfo")
        return fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]

    def hl_ctx(dex):
        egress.append(("hl_ctx", dex))
        # io fixture is io:EWY; for hl-xyz we only need a parsable payload.
        return fixture("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]

    def arcus_markets():
        egress.append("arcus_markets")
        return fixture("arcus-markets-spyusd-sample-2026-12-17.json")["payload"]

    from entropy_arb.cross.symbols import Market as M
    markets = [BN, M(venue="hl-xyz", base="EWY", native="xyz:EWY"),
               M(venue="arcus", base="EWY", native="EWY-USD")]
    view, sources = xdividend.build_live_view(
        now_ts=now, markets=markets, quotes=(), revisions=(),
        next_seq_box=[0],
        binance_exchange_info_fetcher=binance_exchange_info,
        arcus_markets_fetcher=arcus_markets,
        hl_ctx_fetcher=hl_ctx)
    assert egress.count("exchangeInfo") == 1
    assert egress.count("arcus_markets") == 1
    meta_bn = sources["metadata:binance.EWY"]
    assert meta_bn["qty_step"] == pytest.approx(0.01)
    assert meta_bn["min_notional"] == pytest.approx(5.0)
    assert meta_bn["listing_ok"] is True
    # HL xyz coin absent from the io payload -> UNKNOWN reason visible.
    meta_hl = sources["metadata:hl-xyz.EWY"]
    assert meta_hl["listing_ok"] is False
    assert any("hl_coin_absent" in r for r in meta_hl["reasons"])
    # Arcus EWY absent from the live market list -> UNKNOWN reason visible.
    meta_ar = sources["metadata:arcus.EWY"]
    assert meta_ar["listing_ok"] is False
    assert any("arcus_market_absent:EWY-USD" in r for r in meta_ar["reasons"])
    assert len(view.admissions) == len(markets)
    assert all(a.security_id is None for a in view.admissions)


# --- fee rates applied at VWAP (ticket 07) -----------------------------------------

def test_fee_profile_rates_compute_vwap_fees_and_missing_rate_blocks():
    now = ARRIVAL
    pack = load_evidence_pack(PACK)
    sm = load_security_master(SECURITY_MASTER)
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    fp = load_fee_profile(FEE_PROFILE)
    view = _compose(now, pack=pack, sm=sm, fp=fp)
    res = evaluate(now, view, cfg)
    score = next(s for s in res.scores if s.long_market_id == LONG
                 and s.short_market_id == SHORT and s.tier_usd == 500.0)
    # quote VWAPs: long entry 100, short entry 98, long exit 99, short exit 101
    expected_fees = (100.0 * 5.0 / 1e4 + 98.0 * 4.5 / 1e4
                     + 99.0 * 5.0 / 1e4 + 101.0 * 4.5 / 1e4)
    assert score.breakdown is not None
    assert score.breakdown.fees_total == pytest.approx(expected_fees)
    assert score.breakdown.degraded is False

    # Without a fee profile no rate exists -> fees stay UNKNOWN (never 0).
    no_fee = apply_evidence_inputs(_base_view(now), evidence_pack=pack,
                                   security_master=sm, fee_profile=None)
    res2 = evaluate(now, no_fee, cfg)
    score2 = next(s for s in res2.scores if s.long_market_id == LONG
                  and s.short_market_id == SHORT and s.tier_usd == 500.0)
    assert score2.breakdown is not None
    assert score2.breakdown.fees_total is None
    assert score2.breakdown.degraded is True
    assert score2.eligible_for_continuity is False
    assert any("fee_unknown" in r for r in score2.reasons)


def test_evidence_pack_same_second_regular_funding_survives_special_entry():
    now = ARRIVAL
    base = _base_view(now)
    sc = base.scenarios[0]
    # regular funding point at the exact same second as the pack special entry
    same_sec = FundingPoint(venue="binance", market_id=LONG,
                            settlement_ts=SETTLE, side=+1, rate=0.001,
                            mark_price=100.0, settlement_id="same-sec")
    base = dataclasses.replace(base, scenarios=(
        dataclasses.replace(sc, long_funding_points=(same_sec,)),))
    view = apply_evidence_inputs(
        base, evidence_pack=load_evidence_pack(PACK),
        security_master=load_security_master(SECURITY_MASTER),
        fee_profile=load_fee_profile(FEE_PROFILE))
    s = view.scenarios[0]
    assert any(e.settlement_ts == SETTLE for e in s.long_specials)
    assert any(p.settlement_ts == SETTLE for p in s.long_funding_points)
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    res = evaluate(now, view, cfg)
    score = next(x for x in res.scores if x.long_market_id == LONG
                 and x.short_market_id == SHORT and x.tier_usd == 500.0)
    # Base window ends at the 01:00 settlement (exclusive); the same-second
    # regular point is still crossed by a delayed unlock stress, not swallowed.
    b = score.breakdown
    assert b is not None
    assert b.special_net == pytest.approx(16.0816)
    delayed = {x.name: x for x in b.stress_scenarios}["DELAYED_UNLOCK"]
    assert delayed.delta_per_share == pytest.approx(-0.001 * 100.0)


@pytest.mark.parametrize("attr,expected", [
    ("long_fee_bps", 5.0),
    ("short_fee_bps", 4.5),
])
def test_fee_profile_overlay_sets_leg_bps(attr, expected):
    view = _compose(ARRIVAL)
    assert getattr(view.scenarios[0], attr) == pytest.approx(expected)


def test_evidence_pack_missing_raw_snapshot_sha256_rejected(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "events" / "ewy-final.json"
    data = json.loads(p.read_text())
    del data["raw_snapshot"]["sha256"]
    p.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    assert pack.revisions == ()
    rejected = [r for r in pack.records if not r.accepted]
    assert any("missing_raw_snapshot_sha256" in x
               for r in rejected for x in r.reasons)


def test_evidence_pack_missing_raw_snapshot_path_rejected(tmp_path):
    root = copy_pack(tmp_path)
    p = root / "events" / "ewy-final.json"
    data = json.loads(p.read_text())
    del data["raw_snapshot"]["path"]
    p.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    assert pack.revisions == ()
    rejected = [r for r in pack.records if not r.accepted]
    assert any("missing_raw_snapshot_path" in x
               for r in rejected for x in r.reasons)


def test_cli_input_flags_listed_in_startup_and_parse(tmp_path):
    ns = xdividend.parse_args(
        ["--out", str(tmp_path), "--evidence-dir", "e",
         "--security-master", "s.yaml", "--fee-profile", "f.yaml"])
    lines = "\n".join(xdividend.startup_lines(ns, xdividend.build_config(ns)))
    assert "evidence_dir=e" in lines
    assert "security_master=s.yaml" in lines and "fee_profile=f.yaml" in lines


def test_new_modules_keep_read_only_import_surface():
    import ast
    base = os.path.join(ROOT, "entropy_arb", "cross")
    for rel in ("dividend_metadata.py", "dividend_evidence.py"):
        path = os.path.join(base, rel)
        src = open(path).read()
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported.update(f"{node.module}.{a.name}" for a in node.names)
        joined = " ".join(sorted(imported))
        assert "execute" not in joined, rel
        for forbidden in ("cross.execute", "place_order", "systemctl",
                          "subprocess", "os.system"):
            assert forbidden not in src, (rel, forbidden)


# --- review fixes (P1/P2) ------------------------------------------------------------

def test_security_master_overlay_does_not_resurrect_failed_listing_gate():
    payload = fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    sym = payload["symbols"][0]
    halted = {"symbols": [dict(sym, status="SETTLING")]}
    spec = parse_binance_exchange_info(halted, market=BN)
    assert spec.listing_ok is False
    b_failed = admission_evidence_from_spec(
        spec, security={"security_id": "EWY", "issuer": "iShares",
                        "share_class": "common", "leverage_direction": "NONE",
                        "leverage_multiple": 1.0, "split_version": "v3",
                        "verified_ts": 100})
    assert b_failed.verified_ts is None
    assert b_failed.listing_ok is False

    h_payload = fixture("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]
    h_spec = parse_hl_meta_and_asset_ctxs(h_payload, market=HL_IO)
    h_adm = dataclasses.replace(admission_evidence_from_spec(h_spec),
                                min_notional=5.0)
    sm = load_security_master(SECURITY_MASTER)
    view = apply_evidence_inputs(
        DividendView(cursor_seq=0, admissions=(b_failed, h_adm)),
        security_master=sm)
    b2, h2 = view.admissions
    assert b2.verified_ts is None            # master must not resurrect it
    assert b2.listing_ok is False
    assert "binance_status_not_trading:SETTLING" in b2.source_ref
    res = admit_pair(b2, h2, as_of_ts=200)
    assert res.admitted is False
    assert any("listing_not_ok:binance.EWY" in r for r in res.reasons)
    assert any("evidence_unverified:binance.EWY" in r for r in res.reasons)

    # Control: same master overlay on a valid listing admits with evidence.
    valid_spec = parse_binance_exchange_info(payload, market=BN)
    b_valid = admission_evidence_from_spec(valid_spec)
    view2 = apply_evidence_inputs(
        DividendView(cursor_seq=0, admissions=(b_valid, h_adm)),
        security_master=sm)
    b3, h3 = view2.admissions
    assert b3.listing_ok is True and h3.listing_ok is True
    assert b3.verified_ts == sm.records["EWY"].verified_ts == h3.verified_ts
    assert admit_pair(b3, h3, as_of_ts=200).admitted is True


def _distinct_security_master():
    return SecurityMaster(records={
        "EWY": SecurityRecord(
            security_id="EWY", issuer="MasterIssuer",
            share_class="master_class", leverage_direction="LONG",
            leverage_multiple=2.5, split_version="m-v9", verified_ts=1234,
            evidence_expires_ts=987654, source_ref="master:ref",
            native_symbols={"binance.EWY": "MASTER_EWY"}),
    })


@pytest.mark.parametrize("field,expected", [
    ("security_id", "EWY"),
    ("issuer", "MasterIssuer"),
    ("share_class", "master_class"),
    ("leverage_direction", "LONG"),
    ("leverage_multiple", 2.5),
    ("split_version", "m-v9"),
    ("verified_ts", 1234),
    ("evidence_expires_ts", 987654),
    ("native_symbol", "MASTER_EWY"),
    ("source_ref", ("binance:exchangeInfo:EWYUSDT", "master:ref")),
    ("qty_step", 0.01),
    ("min_notional", 5.0),
    ("economic_multiplier", 1.0),
])
def test_security_master_overlay_sets_field(field, expected):
    payload = fixture("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    spec = parse_binance_exchange_info(payload, market=BN)
    bare = admission_evidence_from_spec(spec)
    view = apply_evidence_inputs(
        DividendView(cursor_seq=0, admissions=(bare,)),
        security_master=_distinct_security_master())
    ev = view.admissions[0]
    value = getattr(ev, field)
    if field == "source_ref":
        assert all(part in value for part in expected)
    else:
        assert value == expected
    assert ev.listing_ok is True           # machine listing gate preserved


@pytest.mark.parametrize("rel,field", [
    ("events/ewy-final.json", "published_ts"),
    ("events/ewy-final.json", "received_ts"),
    ("events/ewy-final.json", "received_seq"),
    ("leg_rules/binance-ewy.yaml", "received_ts"),
    ("leg_rules/binance-ewy.yaml", "received_seq"),
    ("clocks/binance-ewy.json", "received_seq"),
])
def test_evidence_pack_missing_time_sequence_fields_rejected(tmp_path, rel, field):
    root = copy_pack(tmp_path)
    p = root / rel
    if p.suffix == ".json":
        data = json.loads(p.read_text())
        data.pop(field)
        p.write_text(json.dumps(data))
    else:
        data = yaml.safe_load(p.read_text())
        data.pop(field)
        p.write_text(yaml.safe_dump(data))
    pack = load_evidence_pack(str(root))
    assert len(pack.records) == 7
    rejected = [r for r in pack.records if not r.accepted]
    assert len(rejected) == 1 and rejected[0].path == rel
    assert field in " ".join(rejected[0].reasons)
    assert evidence_pack_health(pack)["rejected"][0]["path"] == rel


@pytest.mark.parametrize("rel,field", [
    ("events/ewy-final.json", "published_ts"),
    ("events/ewy-final.json", "received_ts"),
    ("events/ewy-final.json", "received_seq"),
    ("leg_rules/binance-ewy.yaml", "received_ts"),
    ("leg_rules/binance-ewy.yaml", "received_seq"),
])
def test_evidence_pack_null_time_sequence_fields_rejected(tmp_path, rel, field):
    root = copy_pack(tmp_path)
    p = root / rel
    if p.suffix == ".json":
        data = json.loads(p.read_text())
        data[field] = None
        p.write_text(json.dumps(data))
    else:
        data = yaml.safe_load(p.read_text())
        data[field] = None
        p.write_text(yaml.safe_dump(data))
    pack = load_evidence_pack(str(root))
    rejected = [r for r in pack.records if not r.accepted]
    assert len(rejected) == 1 and rejected[0].path == rel
    assert field in " ".join(rejected[0].reasons)


def test_evidence_pack_unmatched_special_funding_visible_reason(tmp_path):
    root = copy_pack(tmp_path)
    sp = root / "special_funding" / "ewy-binance-long.json"
    data = json.loads(sp.read_text())
    data["market_id"] = "hl-xyz.EWY"       # no scenario/leg matches this
    sp.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    view = apply_evidence_inputs(
        _base_view(ARRIVAL), evidence_pack=pack,
        security_master=load_security_master(SECURITY_MASTER),
        fee_profile=load_fee_profile(FEE_PROFILE))
    assert any("special_funding_unmatched" in r
               and "sample:EWY:special:1" in r
               for r in view.unapplied_evidence)
    cfg = DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)
    res = evaluate(ARRIVAL, view, cfg)
    assert any("special_funding_unmatched" in r for r in res.health.reasons)


def test_cli_unmatched_special_funding_in_sources_and_warn(tmp_path, capsys):
    root = copy_pack(tmp_path)
    sp = root / "special_funding" / "ewy-binance-long.json"
    data = json.loads(sp.read_text())
    data["market_id"] = "hl-xyz.EWY"
    sp.write_text(json.dumps(data))

    class Provider:
        def __call__(self, now_ts, tick):
            return _base_view(now_ts)

    rc = xdividend.main(
        ["--once", "--out", str(tmp_path / "out"), "--tiers", "500",
         "--safety-margin", "0", "--evidence-dir", str(root),
         "--security-master", SECURITY_MASTER, "--fee-profile", FEE_PROFILE],
        provider=Provider(), now_fn=lambda: float(ARRIVAL), sleep_fn=lambda s: None)
    assert rc == 0
    rec = [json.loads(line) for line in
           (tmp_path / "out" / "dividend.jsonl").read_text().splitlines()
           if line.strip()][0]
    unapplied = rec["sources"]["evidence_pack"]["unapplied"]
    assert any("special_funding_unmatched" in r and "sample:EWY:special:1" in r
               for r in unapplied)
    assert "WARN evidence_unapplied" in capsys.readouterr().out


def test_evidence_pack_oversized_record_file_rejected_visible(tmp_path):
    root = copy_pack(tmp_path)
    big = root / "events" / "zz-oversized.json"
    with open(big, "wb") as fh:
        fh.truncate(MAX_EVIDENCE_FILE_BYTES + 1)
    pack = load_evidence_pack(str(root))
    assert len(pack.revisions) == 1        # valid records still load
    rejected = [r for r in pack.records if not r.accepted]
    assert len(rejected) == 1
    assert rejected[0].path == "events/zz-oversized.json"
    assert any("record_file_too_large" in r for r in rejected[0].reasons)
    assert "record_file_too_large" in str(evidence_pack_health(pack)["rejected"])


def test_evidence_pack_configurable_max_file_bytes_rejects(tmp_path):
    root = copy_pack(tmp_path)
    pack = load_evidence_pack(str(root), max_file_bytes=8)
    assert len(pack.records) == 7
    assert all(not r.accepted for r in pack.records)
    assert all(any("record_file_too_large" in x for x in r.reasons)
               for r in pack.records)


def test_evidence_pack_oversized_raw_snapshot_rejected(tmp_path):
    root = copy_pack(tmp_path)
    big = root / "issuer" / "ewy-20261215" / "raw-big.bin"
    with open(big, "wb") as fh:
        fh.truncate(MAX_EVIDENCE_FILE_BYTES + 1)
    p = root / "events" / "ewy-final.json"
    data = json.loads(p.read_text())
    data["raw_snapshot"]["path"] = "issuer/ewy-20261215/raw-big.bin"
    p.write_text(json.dumps(data))
    pack = load_evidence_pack(str(root))
    assert pack.revisions == ()
    rejected = [r for r in pack.records if not r.accepted]
    assert any("raw_snapshot_too_large" in x for r in rejected for x in r.reasons)


def _build_arcus_spy_view():
    now = ARRIVAL
    arcus_spy = Market(venue="arcus", base="SPY", native="SPY-USD")
    hl_spy = Market(venue="hl-io", base="SPY", native="io:SPY")
    rev = EventRevision(
        revision_id="spy-rev-1", security_id="SPY",
        action_type="CASH_DISTRIBUTION", batch="2026Q4", scope="ISSUER",
        ex_date=dt.date(2026, 12, 15), received_ts=now, received_seq=1,
        source_ref="issuer:spy",
        components=(ComponentAmount(kind="ORDINARY", status="FINAL",
                                    amount_low=1.0, amount_high=1.0,
                                    currency="USD"),))

    def arcus_markets():
        return fixture("arcus-markets-spyusd-sample-2026-12-17.json")["payload"]

    return xdividend.build_live_view(
        now_ts=now, markets=[arcus_spy, hl_spy], quotes=(),
        revisions=(rev,), next_seq_box=[0],
        arcus_markets_fetcher=arcus_markets)


def test_live_builder_wires_arcus_long_leg_fee_bps():
    view, _sources = _build_arcus_spy_view()
    sc = next(s for s in view.scenarios if s.long_market_id == "arcus.SPY")
    assert sc.long_fee_bps == pytest.approx(2.25)
    assert sc.short_fee_bps is None


def test_live_builder_wires_arcus_short_leg_fee_bps():
    view, _sources = _build_arcus_spy_view()
    sc = next(s for s in view.scenarios if s.short_market_id == "arcus.SPY")
    assert sc.short_fee_bps == pytest.approx(2.25)
    assert sc.long_fee_bps is None


def test_live_builder_wires_arcus_margin_inputs_unknown_visible():
    now = ARRIVAL
    view, sources = _build_arcus_spy_view()
    sc = next(s for s in view.scenarios if s.long_market_id == "arcus.SPY")
    margins = {m.market_id: m for m in sc.margin_inputs}
    assert set(margins) == {"arcus.SPY"}    # HL publishes no margin fields
    am = margins["arcus.SPY"]
    assert am.maintenance_margin_per_share == pytest.approx(704.68 * 0.013334)
    assert am.initial_margin_per_share == pytest.approx(704.68 * 0.02)
    assert am.adverse_move_per_share is None  # not published -> stays UNKNOWN
    meta = sources["metadata:arcus.SPY"]
    assert meta["taker_fee_bps"] == pytest.approx(2.25)
    assert meta["maintenance_margin_fraction"] == pytest.approx(0.013334)

    # The wired margin inputs surface as an explicit UNKNOWN pressure, not 0.
    rule_l = LegRule(event_id=EVENT_ID, venue="arcus", native_id="arcus.SPY",
                     compensation="FULL", received_ts=now, received_seq=1,
                     source_ref="test", eligibility_snapshot_ts=1,
                     eligibility_verified=True, exclusion_verified=True,
                     basis="VERIFIED")
    rule_s = LegRule(event_id=EVENT_ID, venue="hl-io", native_id="hl-io.SPY",
                     compensation="FULL", received_ts=now, received_seq=2,
                     source_ref="test", eligibility_snapshot_ts=1,
                     eligibility_verified=True, exclusion_verified=True,
                     basis="VERIFIED")
    b = round_trip_breakdown(RoundTripInputs(
        long_entry_vwap=100.0, short_entry_vwap=99.0,
        long_open_fee=0.05, short_open_fee=0.05,
        long_exit_vwap=99.0, short_exit_vwap=100.0,
        long_exit_fee=0.05, short_exit_fee=0.05,
        other_incremental_costs=0.0, distribution_amount_per_share=1.0,
        long_rule=rule_l, short_rule=rule_s, as_of_ts=now,
        exit_evidence=ExitEvidence(expected_exit_ts=now + 100, basis="test",
                                   reliable=True, source_ref="test"),
        entry_ts=now, expected_exit_ts=now + 100, delayed_exit_ts=now + 200,
        tier_usd=500.0, matched_qty=1.0, margin_inputs=sc.margin_inputs))
    assert "margin_pressure_unknown" in b.reasons
    pressure = {m.market_id: m for m in b.margin_pressure}
    assert pressure["arcus.SPY"].status == "UNKNOWN"
    assert any("margin_input_unknown:adverse_move" in r
               for r in pressure["arcus.SPY"].reasons)
