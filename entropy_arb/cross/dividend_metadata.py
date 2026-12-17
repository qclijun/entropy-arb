"""Dividend scanner ticket 07: machine metadata adapters (read-only).

Public read-only endpoints -> typed metadata specs / AdmissionEvidence /
SpecialFundingEntry. No order path, no credentials, no writes. Every parser
is defensive: malformed payloads or missing fields come back UNKNOWN with a
visible reason, never a silent zero or a guessed value.

Verified live shapes (fetched 2026-12-17, trimmed fixtures in
tests/fixtures/):
- GET https://fapi.binance.com/fapi/v1/exchangeInfo -> {"symbols": [...]};
  EWYUSDT is TRADIFI_PERPETUAL / TRADING with LOT_SIZE.stepSize=0.01 and
  MIN_NOTIONAL.notional=5.
- GET https://fapi.binance.com/fapi/v1/fundingRate?symbol=&limit= ->
  [{"symbol", "fundingTime" (ms), "fundingRate", "markPrice", "rateType"}];
  rateType is Regular or Special. Regular rows are NOT special cash; they
  stay in the regular-funding channel. Special rows become signed
  SpecialFundingEntry rows (`settlement_id = binance:<symbol>:<ms>:<type>`).
  Missing markPrice keeps amount_per_share None (UNKNOWN).
- POST https://api.hyperliquid.xyz/info {"type":"metaAndAssetCtxs","dex":...}
  -> universe entries carry szDecimals/maxLeverage/marginTableId; HL does
  not publish a minimum notional, so min_notional stays None with reason
  `hl_min_notional_unpublished`.
- GET https://api.arcus.xyz/v1/markets -> markets[] with baseAsset,
  fullAssetName, stepSize, minOrderSize, minOrderNotional, effective fee
  ppm, initial/maintenance margin fractions, nextFundingAt,
  upcomingCorporateActions. EWY-USD is absent from the live market list
  (2026-12-17) -> UNKNOWN with `arcus_market_absent:EWY-USD`.
- GET https://api.arcus.xyz/v1/corporateActions/<market> -> HTTP 400 for
  EWY-USD (`SourceFetchError` names HTTP 400 + market, so source health
  shows it instead of a silent skip); SPY-USD returns 200.
"""
from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from entropy_arb.cross.dividend_events import UNKNOWN, AdmissionEvidence
from entropy_arb.cross.dividend_funding import (
    MarginPressureInput,
    SpecialFundingEntry,
)
from entropy_arb.cross.symbols import Market

BINANCE_EXCHANGE_INFO_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"
BINANCE_FUNDING_RATE_URL = "https://fapi.binance.com/fapi/v1/fundingRate"
ARCUS_MARKETS_URL = "https://api.arcus.xyz/v1/markets"
ARCUS_CORPORATE_ACTIONS_URL = "https://api.arcus.xyz/v1/corporateActions"

BINANCE_CONTRACT_TYPES = frozenset({"TRADIFI_PERPETUAL", "PERPETUAL"})


class SourceFetchError(RuntimeError):
    """Visible read-only fetch failure (status/market named in message)."""


def _float_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


@dataclass(frozen=True)
class ContractSpec:
    """One venue market's parsed machine metadata (None == UNKNOWN)."""
    venue: str
    market_id: str
    native_symbol: str
    status: Optional[str] = None
    contract_type: Optional[str] = None
    base_asset: Optional[str] = None
    quote_asset: Optional[str] = None
    margin_asset: Optional[str] = None
    qty_step: Optional[float] = None
    min_notional: Optional[float] = None
    min_order_size: Optional[float] = None
    economic_multiplier: Optional[float] = None
    full_asset_name: Optional[str] = None
    max_leverage: Optional[float] = None
    margin_table_id: Optional[int] = None
    next_funding_ts: Optional[int] = None
    taker_fee_bps: Optional[float] = None
    # Kept/validated from the published shape, but v1 entries and exits are
    # taker-only VWAP walks, so evaluate consumes only taker_fee_bps.
    maker_fee_bps: Optional[float] = None
    initial_margin_fraction: Optional[float] = None
    maintenance_margin_fraction: Optional[float] = None
    mark_price: Optional[float] = None
    funding_rate: Optional[float] = None
    oracle_price: Optional[float] = None
    upcoming_corporate_actions: tuple[Any, ...] = ()
    listing_ok: bool = False
    source_ref: str = ""
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FundingRateParse:
    """Special rows from Binance fundingRate plus visible parse reasons.

    `regular_rows` counts Regular rows seen and deliberately NOT converted
    into special entries (04: only specials enter net compensation).
    """
    entries: tuple[SpecialFundingEntry, ...] = ()
    reasons: tuple[str, ...] = ()
    regular_rows: int = 0


def _unknown_spec(market: Market, source_ref: str, reason: str) -> ContractSpec:
    return ContractSpec(venue=market.venue, market_id=market.id,
                        native_symbol=str(market.native),
                        economic_multiplier=None,
                        source_ref=source_ref, reasons=(f"{UNKNOWN}:{reason}",))


def unknown_contract_spec(market: Market, reason: str) -> ContractSpec:
    """Explicit UNKNOWN metadata spec for fetch/parse unavailability."""
    return _unknown_spec(market, f"metadata:{market.id}", reason)


def _positive(value: Any) -> Optional[float]:
    out = _float_or_none(value)
    return out if out is not None and out > 0 else None


# --- Binance exchangeInfo ----------------------------------------------------------

def parse_binance_exchange_info(payload: Any, *, market: Market) -> ContractSpec:
    """Parse exchangeInfo -> ContractSpec for one Market (never raises)."""
    src = f"binance:exchangeInfo:{market.native}"
    if not isinstance(payload, Mapping) or not isinstance(payload.get("symbols"), list):
        return _unknown_spec(market, src, "binance_exchange_info_malformed")
    symbols = payload["symbols"]
    row = next((s for s in symbols if isinstance(s, Mapping)
                and s.get("symbol") == market.native), None)
    if row is None:
        return _unknown_spec(market, src, f"binance_symbol_absent:{market.native}")
    reasons: list[str] = []
    status = row.get("status") if isinstance(row.get("status"), str) else None
    contract_type = row.get("contractType") if isinstance(row.get("contractType"), str) else None
    base = row.get("baseAsset") if isinstance(row.get("baseAsset"), str) else None
    quote = row.get("quoteAsset") if isinstance(row.get("quoteAsset"), str) else None
    margin = row.get("marginAsset") if isinstance(row.get("marginAsset"), str) else None
    if status != "TRADING":
        reasons.append(f"binance_status_not_trading:{status}")
    if contract_type not in BINANCE_CONTRACT_TYPES:
        reasons.append(f"binance_contract_type_unsupported:{contract_type}")
    if base is None or base.upper() != market.base.upper():
        reasons.append(f"binance_base_asset_mismatch:{base}")
    if quote != "USDT" or margin != "USDT":
        reasons.append(f"binance_quote_margin_unexpected:{quote}/{margin}")

    qty_step = min_notional = None
    filters = row.get("filters")
    if not isinstance(filters, list):
        reasons.append("binance_filters_missing")
        filters = []
    for f in filters:
        if not isinstance(f, Mapping):
            continue
        ft = f.get("filterType")
        if ft == "LOT_SIZE":
            qty_step = _positive(f.get("stepSize"))
            if qty_step is None:
                reasons.append("binance_lot_size_invalid")
        elif ft == "MIN_NOTIONAL":
            min_notional = _positive(f.get("notional"))
            if min_notional is None:
                reasons.append("binance_min_notional_invalid")
    if not any(isinstance(f, Mapping) and f.get("filterType") == "LOT_SIZE"
               for f in filters):
        reasons.append("binance_lot_size_missing")
    if not any(isinstance(f, Mapping) and f.get("filterType") == "MIN_NOTIONAL"
               for f in filters):
        reasons.append("binance_min_notional_missing")

    mult = _positive(market.ct)
    if mult is None:
        reasons.append("binance_economic_multiplier_unknown")
    listing_ok = status == "TRADING" and contract_type in BINANCE_CONTRACT_TYPES \
        and base is not None and base.upper() == market.base.upper() \
        and quote == "USDT" and margin == "USDT"
    return ContractSpec(
        venue=market.venue, market_id=market.id, native_symbol=str(row.get("symbol")),
        status=status, contract_type=contract_type, base_asset=base,
        quote_asset=quote, margin_asset=margin, qty_step=qty_step,
        min_notional=min_notional, economic_multiplier=mult,
        listing_ok=listing_ok, source_ref=src, reasons=tuple(reasons))


# --- Binance fundingRate -> SpecialFundingEntry ---------------------------------------

def parse_binance_funding_rate(payload: Any, *, symbol: str,
                               market_id: str = "", side: int = 1,
                               venue: str = "binance") -> FundingRateParse:
    """Parse fundingRate rows; only rateType == Special becomes a special entry.

    Cash sign follows 04 FundingPoint semantics: a positive rate means longs
    pay, so cash to the leg holder = -side * rate * markPrice. Missing mark
    price leaves amount None (UNKNOWN), never 0. Regular rows are counted as
    regular_rows and are not emitted as special cash.
    """
    if side not in (+1, -1):
        raise ValueError(f"side must be +1/-1, got {side!r}")
    if not isinstance(payload, list):
        return FundingRateParse(reasons=(f"{UNKNOWN}:funding_rate_payload_not_list",))
    entries: list[SpecialFundingEntry] = []
    reasons: list[str] = []
    regular_rows = 0
    for row in payload:
        if not isinstance(row, Mapping):
            reasons.append(f"{UNKNOWN}:funding_rate_row_malformed")
            continue
        if symbol and row.get("symbol") not in (None, symbol):
            reasons.append(f"{UNKNOWN}:funding_rate_symbol_mismatch:{row.get('symbol')}")
            continue
        rate_type = row.get("rateType")
        if rate_type == "Regular":
            regular_rows += 1
            continue
        if rate_type != "Special":
            reasons.append(f"{UNKNOWN}:funding_rate_unknown_rate_type:{rate_type!r}")
            continue
        financing_time = _int_or_none(row.get("fundingTime"))
        if financing_time is None:
            reasons.append(f"{UNKNOWN}:funding_rate_missing_funding_time")
            continue
        sid = f"binance:{symbol}:{financing_time}:{rate_type}"
        rate = _float_or_none(row.get("fundingRate"))
        mark = _positive(row.get("markPrice"))
        amount: Optional[float] = None
        if rate is None:
            reasons.append(f"{UNKNOWN}:funding_rate_missing_rate:{sid}")
        elif mark is None:
            reasons.append(f"{UNKNOWN}:funding_rate_missing_mark_price:{sid}")
        else:
            amount = -side * rate * mark
        entries.append(SpecialFundingEntry(
            venue=venue, settlement_id=sid, amount_per_share=amount,
            market_id=market_id, settlement_ts=financing_time // 1000))
    return FundingRateParse(entries=tuple(entries), reasons=tuple(reasons),
                            regular_rows=regular_rows)


# --- Hyperliquid metaAndAssetCtxs -------------------------------------------------

def parse_hl_meta_and_asset_ctxs(payload: Any, *, market: Market) -> ContractSpec:
    """Parse HL [meta, ctxs] for one coin; universe + ctx fields recorded."""
    src = f"hl:metaAndAssetCtxs:{market.native}"
    try:
        meta, ctxs = payload[0], payload[1]
        universe = meta["universe"]
        names = [u.get("name") for u in universe]
        idx = names.index(market.native)
        entry = universe[idx]
    except (TypeError, KeyError, IndexError, ValueError, AttributeError):
        return _unknown_spec(market, src, f"hl_coin_absent:{market.native}")
    reasons: list[str] = []
    sz = _int_or_none(entry.get("szDecimals"))
    qty_step = None
    if sz is None or sz < 0:
        reasons.append(f"hl_szDecimals_invalid:{entry.get('szDecimals')!r}")
    else:
        qty_step = 10.0 ** (-sz)
    max_leverage = _positive(entry.get("maxLeverage"))
    if max_leverage is None:
        reasons.append("hl_max_leverage_missing")
    margin_table_id = _int_or_none(entry.get("marginTableId"))
    ctx: Any = None
    try:
        if isinstance(ctxs, (list, tuple)) and idx < len(ctxs):
            ctx = ctxs[idx]
    except TypeError:
        ctx = None
    mark = funding = oracle = None
    if isinstance(ctx, Mapping):
        mark = _positive(ctx.get("markPx"))
        funding = _float_or_none(ctx.get("funding"))
        oracle = _positive(ctx.get("oraclePx"))
    else:
        reasons.append(f"hl_ctx_absent:{market.native}")
    reasons.append("hl_min_notional_unpublished")  # HL publishes no min notional
    return ContractSpec(
        venue=market.venue, market_id=market.id, native_symbol=str(market.native),
        qty_step=qty_step, min_notional=None,
        economic_multiplier=_positive(market.ct),
        max_leverage=max_leverage, margin_table_id=margin_table_id,
        mark_price=mark, funding_rate=funding, oracle_price=oracle,
        listing_ok=True, source_ref=src, reasons=tuple(reasons))


# --- Arcus /v1/markets ---------------------------------------------------------------

def parse_arcus_market(payload: Any, *, market: Market) -> ContractSpec:
    """Parse /v1/markets for one marketDisplayName (e.g. SPY-USD)."""
    src = f"arcus:markets:{market.native}"
    if not isinstance(payload, Mapping) or not isinstance(payload.get("markets"), list):
        return _unknown_spec(market, src, "arcus_markets_malformed")
    row = next((m for m in payload["markets"] if isinstance(m, Mapping)
                and str(m.get("marketDisplayName", "")).upper()
                == str(market.native).upper()), None)
    if row is None:
        return _unknown_spec(market, src, f"arcus_market_absent:{market.native}")
    reasons: list[str] = []
    status = row.get("status") if isinstance(row.get("status"), str) else None
    ctype = row.get("type") if isinstance(row.get("type"), str) else None
    if status != "ONLINE":
        reasons.append(f"arcus_status_not_online:{status}")
    if ctype != "PERPETUAL":
        reasons.append(f"arcus_type_unsupported:{ctype}")

    def field_float(key: str, reason: str) -> Optional[float]:
        val = _float_or_none(row.get(key))
        if val is None:
            reasons.append(reason)
        return val

    qty_step = field_float("stepSize", "arcus_step_size_missing")
    min_notional = field_float("minOrderNotional", "arcus_min_notional_missing")
    min_order_size = _float_or_none(row.get("minOrderSize"))
    taker_ppm = _float_or_none(row.get("effectiveTakerFeePpm"))
    maker_ppm = _float_or_none(row.get("effectiveMakerFeePpm"))
    taker_bps = taker_ppm / 100.0 if taker_ppm is not None else None
    maker_bps = maker_ppm / 100.0 if maker_ppm is not None else None
    if taker_bps is None:
        reasons.append("arcus_fee_taker_missing")
    if maker_bps is None:
        reasons.append("arcus_fee_maker_missing")
    init_margin = _float_or_none(row.get("initialMarginFraction"))
    maint_margin = _float_or_none(row.get("maintenanceMarginFraction"))
    if init_margin is None:
        reasons.append("arcus_initial_margin_missing")
    if maint_margin is None:
        reasons.append("arcus_maintenance_margin_missing")
    next_funding = _int_or_none(row.get("nextFundingAt"))
    if next_funding is None:
        reasons.append("arcus_next_funding_at_missing")
    upcoming_raw = row.get("upcomingCorporateActions")
    if upcoming_raw is None:
        upcoming: tuple[Any, ...] = ()
    elif isinstance(upcoming_raw, list):
        upcoming = tuple(upcoming_raw)
    else:
        reasons.append("arcus_upcoming_corporate_actions_malformed")
        upcoming = ()
    base = row.get("baseAsset") if isinstance(row.get("baseAsset"), str) else None
    quote = row.get("quoteAsset") if isinstance(row.get("quoteAsset"), str) else None
    if base is None:
        reasons.append("arcus_base_asset_missing")
    if quote is None:
        reasons.append("arcus_quote_asset_missing")
    full_name = row.get("fullAssetName") if isinstance(row.get("fullAssetName"), str) else None
    listing_ok = status == "ONLINE" and ctype == "PERPETUAL" \
        and base is not None and quote is not None
    return ContractSpec(
        venue=market.venue, market_id=market.id, native_symbol=str(market.native),
        status=status, contract_type=ctype, base_asset=base, quote_asset=quote,
        qty_step=qty_step, min_notional=min_notional,
        min_order_size=min_order_size,
        economic_multiplier=_positive(market.ct),
        full_asset_name=full_name, next_funding_ts=next_funding,
        taker_fee_bps=taker_bps, maker_fee_bps=maker_bps,
        initial_margin_fraction=init_margin,
        maintenance_margin_fraction=maint_margin,
        mark_price=_positive(row.get("markPrice")),
        funding_rate=_float_or_none(row.get("fundingRate")),
        oracle_price=_positive(row.get("oraclePrice")),
        upcoming_corporate_actions=upcoming,
        listing_ok=listing_ok, source_ref=src, reasons=tuple(reasons))


# --- spec -> AdmissionEvidence / margin inputs ---------------------------------------

def admission_evidence_from_spec(
        spec: ContractSpec, *, security: Optional[Mapping[str, Any]] = None,
        received_seq: int = 0, verified_ts: Optional[int] = None,
        evidence_expires_ts: Optional[int] = None) -> AdmissionEvidence:
    """Combine a machine ContractSpec with security-master identity fields.

    Missing security-master fields stay None (leverage_direction None means
    UNKNOWN, never the unleveraged default). A spec that failed listing
    checks gets verified_ts=None so 02 admission rejects it with visible
    source_ref reasons.
    """
    sec = security or {}
    if "native_symbol" in sec:
        raw_native = sec.get("native_symbol")
        native_symbol: Optional[str] = (
            raw_native.strip() if isinstance(raw_native, str)
            and raw_native.strip() else None)
    else:
        native_symbol = spec.native_symbol
    vts = verified_ts if verified_ts is not None else _int_or_none(sec.get("verified_ts"))
    if not spec.listing_ok:
        vts = None
    exp = evidence_expires_ts if evidence_expires_ts is not None \
        else _int_or_none(sec.get("evidence_expires_ts"))
    ref_parts = [spec.source_ref]
    ref_parts.extend(spec.reasons)
    if isinstance(sec.get("source_ref"), str) and sec["source_ref"].strip():
        ref_parts.append(sec["source_ref"])
    return AdmissionEvidence(
        market_id=spec.market_id, native_symbol=native_symbol,
        security_id=sec.get("security_id"), issuer=sec.get("issuer"),
        share_class=sec.get("share_class"),
        leverage_direction=sec.get("leverage_direction"),
        leverage_multiple=_float_or_none(sec.get("leverage_multiple")),
        split_version=sec.get("split_version"),
        economic_multiplier=spec.economic_multiplier,
        qty_step=spec.qty_step, min_notional=spec.min_notional,
        verified_ts=vts, evidence_expires_ts=exp,
        source_ref=";".join(ref_parts), received_seq=received_seq,
        listing_ok=spec.listing_ok)


def margin_pressure_input_from_spec(spec: ContractSpec) -> MarginPressureInput:
    """Explicit margin amounts from published mark+fractions; missing -> None.

    Adverse move is not published by any machine endpoint -> None (UNKNOWN).
    """
    maint = init = None
    if spec.mark_price is not None and spec.maintenance_margin_fraction is not None:
        maint = spec.mark_price * spec.maintenance_margin_fraction
    if spec.mark_price is not None and spec.initial_margin_fraction is not None:
        init = spec.mark_price * spec.initial_margin_fraction
    return MarginPressureInput(
        market_id=spec.market_id, maintenance_margin_per_share=maint,
        adverse_move_per_share=None, initial_margin_per_share=init)


# --- read-only REST fetchers ----------------------------------------------------------

def _get_json(url: str, *, timeout: float, label: str) -> Any:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed public URL
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise SourceFetchError(f"{label}_http_{exc.code}") from exc
    except Exception as exc:  # timeouts/DNS/JSON errors stay visible
        raise SourceFetchError(f"{label}_fetch_error:{type(exc).__name__}:{exc}") from exc


def fetch_binance_exchange_info(*, timeout: float = 10.0) -> Any:
    return _get_json(BINANCE_EXCHANGE_INFO_URL, timeout=timeout,
                     label="binance_exchange_info")


def fetch_binance_funding_rate(symbol: str, *, limit: int = 100,
                               timeout: float = 10.0) -> Any:
    query = urllib.parse.urlencode({"symbol": symbol, "limit": int(limit)})
    return _get_json(f"{BINANCE_FUNDING_RATE_URL}?{query}", timeout=timeout,
                     label=f"binance_funding_rate:{symbol}")


def fetch_arcus_markets(*, timeout: float = 10.0) -> Any:
    return _get_json(ARCUS_MARKETS_URL, timeout=timeout, label="arcus_markets")


def fetch_arcus_corporate_actions(market: str, *, timeout: float = 10.0) -> Any:
    url = f"{ARCUS_CORPORATE_ACTIONS_URL}/{market}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise SourceFetchError(
            f"arcus_corporate_actions_http_{exc.code}:{market}") from exc
    except Exception as exc:
        raise SourceFetchError(
            f"arcus_corporate_actions_fetch_error:{type(exc).__name__}:{exc}") from exc
