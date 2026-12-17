"""Dividend scanner ticket 07: machine metadata adapters (offline fixtures).

Fixtures are trimmed public responses recorded 2026-12-17 (see each
fixture's `_source`); no live network is used. Malformed / missing shapes
must come back UNKNOWN with a visible reason, never a silent zero.
"""
import json
import os
import sys
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import pytest  # noqa: E402

from entropy_arb.cross.dividend_events import admit_pair  # noqa: E402
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    dedupe_special,
    regular_funding_net,
    FundingPoint,
)
from entropy_arb.cross.dividend_metadata import (  # noqa: E402
    SourceFetchError,
    admission_evidence_from_spec,
    fetch_arcus_corporate_actions,
    margin_pressure_input_from_spec,
    parse_arcus_market,
    parse_binance_exchange_info,
    parse_binance_funding_rate,
    parse_hl_meta_and_asset_ctxs,
)
from entropy_arb.cross.symbols import Market  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def load(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


BN = Market(venue="binance", base="EWY", native="EWYUSDT", fee_bps=5.0)
HL_IO = Market(venue="hl-io", base="EWY", native="io:EWY")
HL_XYZ = Market(venue="hl-xyz", base="EWY", native="xyz:EWY")
ARCUS_SPY = Market(venue="arcus", base="SPY", native="SPY-USD")
ARCUS_EWY = Market(venue="arcus", base="EWY", native="EWY-USD")


# --- Binance exchangeInfo -> AdmissionEvidence --------------------------------

def test_binance_exchange_info_parses_verified_ewy_shape():
    payload = load("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    spec = parse_binance_exchange_info(payload, market=BN)
    assert spec.listing_ok is True and spec.reasons == ()
    assert spec.native_symbol == "EWYUSDT"
    assert spec.status == "TRADING"
    assert spec.contract_type == "TRADIFI_PERPETUAL"
    assert (spec.base_asset, spec.quote_asset, spec.margin_asset) == ("EWY", "USDT", "USDT")
    assert spec.qty_step == pytest.approx(0.01)
    assert spec.min_notional == pytest.approx(5.0)
    assert spec.economic_multiplier == pytest.approx(1.0)  # Market.ct
    assert spec.source_ref == "binance:exchangeInfo:EWYUSDT"

    ev = admission_evidence_from_spec(
        spec, security=dict(
            security_id="EWY", issuer="iShares", share_class="common",
            leverage_direction="NONE", leverage_multiple=1.0,
            split_version="v3", verified_ts=100,
            evidence_expires_ts=9_000, native_symbol="EWYUSDT"))
    assert ev.market_id == "binance.EWY"
    assert ev.native_symbol == "EWYUSDT"
    assert ev.security_id == "EWY" and ev.issuer == "iShares"
    assert ev.qty_step == pytest.approx(0.01)
    assert ev.min_notional == pytest.approx(5.0)
    assert ev.economic_multiplier == pytest.approx(1.0)
    assert ev.verified_ts == 100 and ev.evidence_expires_ts == 9_000


def test_binance_exchange_info_multiplier_comes_from_market_ct():
    payload = load("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    m = Market(venue="binance", base="EWY", native="EWYUSDT", ct=10.0)
    spec = parse_binance_exchange_info(payload, market=m)
    assert spec.economic_multiplier == pytest.approx(10.0)


def test_binance_exchange_info_missing_symbol_is_unknown_with_reason():
    payload = load("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    other = Market(venue="binance", base="NOPE", native="NOPEUSDT")
    spec = parse_binance_exchange_info(payload, market=other)
    assert spec.listing_ok is False and spec.qty_step is None
    assert spec.min_notional is None and spec.economic_multiplier is None
    assert any("binance_symbol_absent" in r for r in spec.reasons)
    ev = admission_evidence_from_spec(spec, security={"security_id": "NOPE"})
    assert ev.qty_step is None and ev.verified_ts is None  # never silently admitted


def test_binance_exchange_info_malformed_payload_is_unknown():
    for payload in (None, {}, {"symbols": "nope"}):
        spec = parse_binance_exchange_info(payload, market=BN)
        assert spec.listing_ok is False
        assert spec.qty_step is None and spec.min_notional is None
        assert any("binance_exchange_info_malformed" in r for r in spec.reasons)
    rows = parse_binance_exchange_info({"symbols": [42]}, market=BN)
    assert rows.listing_ok is False and rows.qty_step is None
    assert any("binance_symbol_absent" in r for r in rows.reasons)


def test_binance_exchange_info_non_trading_or_unsupported_contract_rejected():
    payload = load("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    sym = payload["symbols"][0]
    halted = {"symbols": [dict(sym, status="SETTLING")]}
    spec = parse_binance_exchange_info(halted, market=BN)
    assert spec.listing_ok is False
    assert any("binance_status_not_trading" in r for r in spec.reasons)
    ev = admission_evidence_from_spec(
        spec, security={"security_id": "EWY", "issuer": "iShares",
                        "share_class": "common", "leverage_direction": "NONE",
                        "leverage_multiple": 1.0, "split_version": "v3",
                        "verified_ts": 100})
    assert ev.verified_ts is None
    assert "binance_status_not_trading" in ev.source_ref

    bad_type = {"symbols": [dict(sym, contractType="CURRENT_QUARTER")]}
    spec2 = parse_binance_exchange_info(bad_type, market=BN)
    assert spec2.listing_ok is False
    assert any("binance_contract_type_unsupported" in r for r in spec2.reasons)


def test_binance_exchange_info_missing_filter_keeps_none_not_zero():
    payload = load("binance-exchange-info-ewyusdt-sample-2026-12-17.json")["payload"]
    sym = payload["symbols"][0]
    stripped = {"symbols": [dict(sym, filters=[
        f for f in sym["filters"] if f["filterType"] != "LOT_SIZE"])]}
    spec = parse_binance_exchange_info(stripped, market=BN)
    assert spec.qty_step is None and spec.min_notional == pytest.approx(5.0)
    assert any("binance_lot_size_missing" in r or "step" in r for r in spec.reasons)


# --- Binance fundingRate -> SpecialFundingEntry --------------------------------

def test_binance_funding_rate_special_row_becomes_signed_special_entry():
    payload = load("binance-funding-rate-ewyusdt-sample-2026-12-17.json")["payload"]
    out = parse_binance_funding_rate(payload, symbol="EWYUSDT",
                                     market_id="binance.EWY", side=+1)
    assert out.reasons == ()
    assert out.regular_rows == 99
    assert len(out.entries) == 1
    e = out.entries[0]
    assert e.kind == "SPECIAL"
    assert e.venue == "binance"
    assert e.market_id == "binance.EWY"
    assert e.settlement_id == "binance:EWYUSDT:1797296401002:Special"
    assert e.settlement_ts == 1797296401   # ms -> s floor
    # signed cash to the leg holder: -side * rate * markPrice
    assert e.amount_per_share == pytest.approx(0.11567 * 139.03)

    short = parse_binance_funding_rate(payload, symbol="EWYUSDT",
                                       market_id="binance.EWY", side=-1)
    assert short.entries[0].amount_per_share == pytest.approx(-0.11567 * 139.03)


def test_binance_funding_rate_regular_rows_not_in_special_entries():
    payload = load("binance-funding-rate-ewyusdt-sample-2026-12-17.json")["payload"]
    out = parse_binance_funding_rate(payload, symbol="EWYUSDT", side=+1)
    assert all(":Special" in e.settlement_id for e in out.entries)
    assert all(":Regular" not in e.settlement_id for e in out.entries)


def test_binance_funding_rate_missing_mark_is_unknown_not_zero():
    rows = [{"symbol": "EWYUSDT", "fundingTime": 1797296401002,
             "fundingRate": "-0.11567", "rateType": "Special"}]
    out = parse_binance_funding_rate(rows, symbol="EWYUSDT",
                                     market_id="binance.EWY", side=+1)
    assert len(out.entries) == 1
    e = out.entries[0]
    assert e.amount_per_share is None
    assert e.settlement_id == "binance:EWYUSDT:1797296401002:Special"
    assert any("mark" in r.lower() for r in out.reasons)


def test_binance_funding_rate_duplicate_row_deduped_by_04_key():
    payload = load("binance-funding-rate-ewyusdt-sample-2026-12-17.json")["payload"]
    special = [r for r in payload if r.get("rateType") == "Special"]
    out = parse_binance_funding_rate(special + special, symbol="EWYUSDT",
                                     market_id="binance.EWY", side=+1)
    assert len(out.entries) == 2  # parser does not fabricate depup; 04 owns it
    assert len(dedupe_special(out.entries)) == 1


def test_binance_funding_rate_malformed_payload_and_rows_visible():
    out = parse_binance_funding_rate({"not": "a list"}, symbol="EWYUSDT")
    assert out.entries == ()
    assert any("funding_rate_payload" in r for r in out.reasons)

    bad = [{"symbol": "EWYUSDT", "rateType": "Special",
            "fundingRate": "0.1", "markPrice": "100"}]  # no fundingTime
    out2 = parse_binance_funding_rate(bad, symbol="EWYUSDT", side=+1)
    assert out2.entries == ()
    assert any("funding_time" in r for r in out2.reasons)

    weird = [{"symbol": "EWYUSDT", "fundingTime": 1, "rateType": "BOGUS",
              "fundingRate": "0.1", "markPrice": "100"}]
    out3 = parse_binance_funding_rate(weird, symbol="EWYUSDT", side=+1)
    assert out3.entries == ()
    assert any("rate_type" in r for r in out3.reasons)


def test_binance_special_entry_same_second_regular_funding_point_survives():
    # 04 semantics: special entries enter net compensation only; a regular
    # funding point in the same second is a separate list and survives.
    payload = load("binance-funding-rate-ewyusdt-sample-2026-12-17.json")["payload"]
    specials = parse_binance_funding_rate(payload, symbol="EWYUSDT",
                                          market_id="binance.EWY", side=+1).entries
    same_sec = specials[0].settlement_ts
    pt = FundingPoint(venue="binance", market_id="binance.EWY",
                      settlement_ts=same_sec, side=+1, rate=0.0002,
                      mark_price=100.0, settlement_id="same-sec")
    net = regular_funding_net((pt,), (), entry_ts=same_sec - 1, exit_ts=same_sec + 1)
    assert net.amount_per_share == pytest.approx(-0.02)


# --- HL metaAndAssetCtxs ---------------------------------------------------------

def test_hl_meta_ctx_parses_sz_decimals_leverage_and_ctx_fields():
    payload = load("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]
    spec = parse_hl_meta_and_asset_ctxs(payload, market=HL_IO)
    assert spec.listing_ok is True
    assert spec.qty_step == pytest.approx(0.01)        # 10^-2
    assert spec.max_leverage == pytest.approx(25.0)
    assert spec.margin_table_id == 25
    assert spec.mark_price == pytest.approx(124.53)
    assert spec.funding_rate == pytest.approx(0.0000366834)
    assert spec.oracle_price == pytest.approx(124.42)
    assert spec.min_notional is None                   # HL does not publish it
    assert any("hl_min_notional_unpublished" in r for r in spec.reasons)
    ev = admission_evidence_from_spec(
        spec, security={"security_id": "EWY", "issuer": "iShares",
                        "share_class": "common", "leverage_direction": "NONE",
                        "leverage_multiple": 1.0, "split_version": "v3",
                        "verified_ts": 100, "native_symbol": "io:EWY"})
    assert ev.qty_step == pytest.approx(0.01)
    assert ev.min_notional is None
    # cannot admit without minimum notional evidence
    other = admission_evidence_from_spec(
        spec, security={"security_id": "EWY", "issuer": "iShares",
                        "share_class": "common", "leverage_direction": "NONE",
                        "leverage_multiple": 1.0, "split_version": "v3",
                        "verified_ts": 100, "native_symbol": "io:EWY"})
    assert admit_pair(ev, other, as_of_ts=200).admitted is False
    assert any("min_notional" in r for r in
               admit_pair(ev, other, as_of_ts=200).reasons)


def test_hl_meta_ctx_xyz_fixture_parses_own_decimals():
    payload = load("hl-meta-asset-ctxs-xyz-ewy-sample-2026-12-17.json")["payload"]
    spec = parse_hl_meta_and_asset_ctxs(payload, market=HL_XYZ)
    assert spec.qty_step == pytest.approx(0.001)       # 10^-3
    assert spec.max_leverage == pytest.approx(20.0)
    assert spec.margin_table_id == 20
    assert spec.mark_price == pytest.approx(124.38)


def test_hl_meta_ctx_missing_coin_or_malformed_is_unknown():
    payload = load("hl-meta-asset-ctxs-io-ewy-sample-2026-12-17.json")["payload"]
    missing = parse_hl_meta_and_asset_ctxs(payload, market=HL_XYZ)
    assert missing.listing_ok is False and missing.qty_step is None
    assert any("hl_coin_absent" in r for r in missing.reasons)
    malformed = parse_hl_meta_and_asset_ctxs("nope", market=HL_IO)
    assert malformed.listing_ok is False and malformed.qty_step is None
    assert any("hl_coin_absent" in r for r in malformed.reasons)


# --- Arcus /v1/markets -------------------------------------------------------------

def test_arcus_markets_parses_spy_fixture_fields():
    payload = load("arcus-markets-spyusd-sample-2026-12-17.json")["payload"]
    spec = parse_arcus_market(payload, market=ARCUS_SPY)
    assert spec.listing_ok is True
    assert spec.base_asset == "SPY" and spec.quote_asset == "USD"
    assert spec.full_asset_name == "SPDR S&P 500 ETF Trust"
    assert spec.status == "ONLINE" and spec.contract_type == "PERPETUAL"
    assert spec.qty_step == pytest.approx(0.0000001)
    assert spec.min_order_size == pytest.approx(0.001)
    assert spec.min_notional == pytest.approx(5.0)
    assert spec.taker_fee_bps == pytest.approx(2.25)   # 225 ppm
    assert spec.maker_fee_bps == pytest.approx(0.0)    # 0 ppm
    assert spec.initial_margin_fraction == pytest.approx(0.02)
    assert spec.maintenance_margin_fraction == pytest.approx(0.013334)
    assert spec.next_funding_ts == 1797512400
    assert spec.upcoming_corporate_actions == ()
    assert spec.mark_price == pytest.approx(704.68)
    ev = admission_evidence_from_spec(
        spec, security=dict(security_id="SPY", issuer="State Street",
                            share_class="common", leverage_direction="NONE",
                            leverage_multiple=1.0, split_version="v1",
                            verified_ts=100, native_symbol="SPY-USD"))
    assert ev.market_id == "arcus.SPY"
    assert ev.qty_step == pytest.approx(0.0000001)
    assert ev.min_notional == pytest.approx(5.0)


def test_arcus_markets_ewy_absent_is_unknown_with_reason():
    payload = load("arcus-markets-spyusd-sample-2026-12-17.json")["payload"]
    spec = parse_arcus_market(payload, market=ARCUS_EWY)
    assert spec.listing_ok is False and spec.qty_step is None
    assert spec.min_notional is None and spec.taker_fee_bps is None
    assert any("arcus_market_absent:EWY-USD" in r for r in spec.reasons)


def test_arcus_markets_missing_fee_and_margin_fields_stay_none():
    payload = {"markets": [{
        "marketDisplayName": "SPY-USD", "baseAsset": "SPY", "quoteAsset": "USD",
        "status": "ONLINE", "type": "PERPETUAL", "stepSize": "0.01",
        "minOrderNotional": "5", "minOrderSize": "0.1"}]}
    spec = parse_arcus_market(payload, market=ARCUS_SPY)
    assert spec.taker_fee_bps is None and spec.maker_fee_bps is None
    assert spec.initial_margin_fraction is None and spec.maintenance_margin_fraction is None
    assert spec.next_funding_ts is None
    assert any("arcus_fee" in r for r in spec.reasons)


def test_arcus_markets_malformed_is_unknown():
    for payload in (None, {}, {"markets": "nope"}):
        spec = parse_arcus_market(payload, market=ARCUS_SPY)
        assert spec.listing_ok is False and spec.qty_step is None
        assert any("arcus_markets_malformed" in r for r in spec.reasons)


def test_arcus_margin_pressure_inputs_are_explicit_or_none():
    payload = load("arcus-markets-spyusd-sample-2026-12-17.json")["payload"]
    spec = parse_arcus_market(payload, market=ARCUS_SPY)
    inp = margin_pressure_input_from_spec(spec)
    assert inp.market_id == "arcus.SPY"
    assert inp.maintenance_margin_per_share == pytest.approx(704.68 * 0.013334)
    assert inp.initial_margin_per_share == pytest.approx(704.68 * 0.02)
    assert inp.adverse_move_per_share is None  # no published adverse move
    empty = parse_arcus_market({"markets": [{"marketDisplayName": "SPY-USD",
                                             "baseAsset": "SPY", "quoteAsset": "USD",
                                             "status": "ONLINE", "type": "PERPETUAL",
                                             "stepSize": "0.01",
                                             "minOrderNotional": "5"}]},
                               market=ARCUS_SPY)
    inp2 = margin_pressure_input_from_spec(empty)
    assert inp2.maintenance_margin_per_share is None
    assert inp2.initial_margin_per_share is None


# --- Arcus corporate actions HTTP 400 visibility -----------------------------------

def test_fetch_arcus_corporate_actions_reports_400_with_market(monkeypatch):
    def boom(url, timeout=10):
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", boom)
    with pytest.raises(SourceFetchError) as excinfo:
        fetch_arcus_corporate_actions("EWY-USD")
    assert "arcus_corporate_actions_http_400:EWY-USD" in str(excinfo.value)


# --- ticket 07: timeout/malformed visible + premiumIndex nextFundingTime -----------

def test_binance_premium_index_missing_next_funding_time_stays_unknown():
    from entropy_arb.cross.dividend_sources import binance_predicted_funding
    payload = load("binance-premium-index-ewyusdt-sample-2026-12-16.json")["payload"]
    payload = dict(payload)
    payload.pop("nextFundingTime")
    pred = binance_predicted_funding(payload)
    assert pred.rate == pytest.approx(0.00002246)
    assert pred.settlement_ts is None       # no fabricated epoch 0
    assert any("UNKNOWN" in r for r in pred.reasons)


def test_live_builder_metadata_timeout_is_visible_unknown():
    import xdividend
    from entropy_arb.cross.dividend_metadata import parse_binance_exchange_info as _p  # noqa: F401

    def timeout_fetch():
        raise TimeoutError("timed out")

    view, sources = xdividend.build_live_view(
        now_ts=1_000, markets=[BN], quotes=(), revisions=(),
        next_seq_box=[0], binance_exchange_info_fetcher=timeout_fetch)
    meta = sources["metadata:binance.EWY"]
    assert meta["listing_ok"] is False and meta["qty_step"] is None
    assert any("metadata_fetch_error:TimeoutError" in r for r in meta["reasons"])
    adm = view.admissions[0]
    assert adm.qty_step is None and adm.verified_ts is None


def test_arcus_corporate_actions_400_visible_in_poller_health():
    from entropy_arb.cross.dividend_sources import CalendarPoller

    def fetch_400():
        raise SourceFetchError("arcus_corporate_actions_http_400:EWY-USD")

    poller = CalendarPoller("arcus:EWY-USD", fetch_400,
                            lambda body: (), min_interval_sec=3600,
                            max_age_sec=7200, backoff_base_sec=60,
                            backoff_max_sec=3600)
    res = poller.refresh(1_000, next_seq=1)
    assert res.health.status == "NEVER_SUCCEEDED"
    assert any("arcus_corporate_actions_http_400:EWY-USD" in r
               for r in res.health.reasons)
