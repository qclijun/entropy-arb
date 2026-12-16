"""Dividend scanner ticket 06: read-only data-source adapters.

Thin seams between public read-only payloads / local snapshots and the
ticket 01-05 domain types. No orders, no writes, no service control.
Payload honesty (hard rule): only shapes verified live or by recorded
fixtures are parsed into numbers; anything else comes back UNKNOWN with a
visible reason, never a silent zero.

Verified-live shapes (fetched 2026-12-16, samples in tests/fixtures/):
- HL predicted funding: POST https://api.hyperliquid.xyz/info
  {"type": "predictedFundings"} -> [[coin, [[venue, {"fundingRate": str,
  "nextFundingTime": ms, "fundingIntervalHours": int}], ...]], ...]; the
  "HlPerp" entry is HL's own prediction. Builder-dex coins (e.g. io:EWY)
  are absent from the main-dex list -> UNKNOWN, honestly.
- HL asset ctxs: POST {"type": "metaAndAssetCtxs", "dex": "io"} ->
  [{"universe": [...]}, [{..., "funding": str, "markPx": str, ...}]].
  Carries a funding rate and mark but NO next funding time, so the
  settlement instant stays UNKNOWN (reason visible) rather than guessed.
- Binance premium index: GET https://fapi.binance.com/fapi/v1/premiumIndex
  -> {"symbol", "markPrice", "lastFundingRate", "nextFundingTime", ...}
  (all strings except the ms timestamps). lastFundingRate is used as the
  predicted next rate, source-ref stamped on every point.

Fixture/schema-only shapes:
- Arcus corporate actions: the maker/corporate.parse_actions schema
  (verified by tests/test_spy_corporate.py). That shape carries no cash
  amount, so cash-dividend components stay UNKNOWN (None), never 0.
- Issuer/OCC calendar pages: no clean public API shape was verified, so
  parse_issuer_calendar returns UNKNOWN/empty with reasons. The live
  fetcher seam (injected fetch callable on CalendarPoller) is real; a
  parser must be supplied per source once a sample is recorded.
- Venue announcements: leg_rule_from_announcement consumes a NORMALIZED
  mapping (an adapter contract, not a claimed wire shape). EXPLICIT_NONE
  only when the normalized compensation is literally "EXPLICIT_NONE";
  anything absent/unrecognized is UNKNOWN. Per-venue mappers that produce
  the normalized mapping are out of scope until a shape is verified.
- Settled special funding: normalized ledger rows
  {"settlement_id", "amount_per_share"} (seam contract). The settled-rate
  fetchers in tools/venue_costs return (ts, rate) pairs, not special
  amounts, so they cannot fabricate SpecialFundingEntry rows.
"""
from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from entropy_arb.cross.dividend_books import HL_FAST_LEVELS, LegQuote
from entropy_arb.cross.dividend_events import (
    UNKNOWN,
    ComponentAmount,
    EventRevision,
    LegRule,
)
from entropy_arb.cross.dividend_funding import FundingPoint, SpecialFundingEntry
from entropy_arb.cross.dividend_recording import (  # noqa: F401  (re-exported for callers)
    check_required_markets,
)
from entropy_arb.maker.corporate import CASH_DIVIDEND, parse_actions

CALENDAR_WINDOW_DAYS = 21

FetchFn = Callable[[], Any]
ParseFn = Callable[[Any], "tuple[EventRevision, ...]"]


def _float_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


# --- predicted funding --------------------------------------------------------

@dataclass(frozen=True)
class PredictedFunding:
    """One venue's predicted next funding rate; None fields are UNKNOWN."""
    rate: Optional[float]
    mark_price: Optional[float]
    settlement_ts: Optional[int]       # epoch seconds of next funding
    source_ref: str
    reasons: tuple[str, ...] = ()


def _unknown_pred(source_ref: str, reason: str) -> PredictedFunding:
    return PredictedFunding(rate=None, mark_price=None, settlement_ts=None,
                            source_ref=source_ref,
                            reasons=(f"{UNKNOWN}:{reason}",))


def hl_predicted_funding(payload: Any, coin: str, *,
                         mark_price: Optional[float] = None) -> PredictedFunding:
    """Parse HL `predictedFundings` rows; the HlPerp entry is HL's own rate."""
    src = f"hl:predictedFundings:{coin}"
    if not isinstance(payload, Sequence) or isinstance(payload, (str, Mapping)):
        return _unknown_pred(src, "payload_not_rows")
    for row in payload:
        if not (isinstance(row, (list, tuple)) and len(row) == 2 and row[0] == coin):
            continue
        venues = row[1]
        if not isinstance(venues, (list, tuple)):
            break
        for entry in venues:
            if isinstance(entry, (list, tuple)) and len(entry) == 2 \
                    and entry[0] == "HlPerp" and isinstance(entry[1], Mapping):
                body = entry[1]
                rate = _float_or_none(body.get("fundingRate"))
                nxt = body.get("nextFundingTime")
                settle = int(nxt) // 1000 if isinstance(nxt, (int, float)) \
                    and not isinstance(nxt, bool) else None
                if rate is None:
                    return _unknown_pred(src, "fundingRate_unparseable")
                reasons = () if settle is not None else (f"{UNKNOWN}:hl_no_next_funding_time",)
                return PredictedFunding(rate=rate, mark_price=mark_price,
                                        settlement_ts=settle, source_ref=src,
                                        reasons=reasons)
        return _unknown_pred(src, "hlperp_entry_missing")
    return _unknown_pred(src, "coin_absent_from_predictedFundings")


def hl_ctx_predicted_funding(payload: Any, coin: str) -> PredictedFunding:
    """Parse HL metaAndAssetCtxs [meta, ctxs]; no settlement time is carried."""
    src = f"hl:metaAndAssetCtxs:{coin}"
    try:
        meta, ctxs = payload[0], payload[1]
        names = [a.get("name") for a in meta["universe"]]
        idx = names.index(coin)
        ctx = ctxs[idx]
    except (TypeError, KeyError, IndexError, ValueError, AttributeError):
        return _unknown_pred(src, "ctx_entry_missing")
    rate = _float_or_none(ctx.get("funding")) if isinstance(ctx, Mapping) else None
    mark = _float_or_none(ctx.get("markPx")) if isinstance(ctx, Mapping) else None
    if rate is None:
        return _unknown_pred(src, "funding_unparseable")
    return PredictedFunding(
        rate=rate, mark_price=mark, settlement_ts=None, source_ref=src,
        reasons=(f"{UNKNOWN}:hl_ctx_no_next_funding_time",))


def binance_predicted_funding(payload: Any) -> PredictedFunding:
    """Parse Binance premiumIndex; lastFundingRate is the predicted rate."""
    src = "binance:premiumIndex"
    if not isinstance(payload, Mapping):
        return _unknown_pred(src, "payload_not_mapping")
    symbol = str(payload.get("symbol", UNKNOWN))
    src = f"{src}:{symbol}"
    rate = _float_or_none(payload.get("lastFundingRate"))
    mark = _float_or_none(payload.get("markPrice"))
    nxt = payload.get("nextFundingTime")
    settle = int(nxt) // 1000 if isinstance(nxt, (int, float)) \
        and not isinstance(nxt, bool) else None
    if rate is None or mark is None or settle is None:
        return PredictedFunding(rate=rate, mark_price=mark, settlement_ts=settle,
                                source_ref=src,
                                reasons=(f"{UNKNOWN}:binance_premium_index_incomplete",))
    return PredictedFunding(rate=rate, mark_price=mark, settlement_ts=settle,
                            source_ref=src)


def funding_point_from_predicted(pred: PredictedFunding, *, venue: str,
                                 market_id: str, side: int,
                                 mark_price: Optional[float] = None,
                                 expected_settlement_ts: Optional[int] = None,
                                 currency: str = "USD") -> FundingPoint:
    """FundingPoint from a prediction; UNKNOWN predictions stay rate=None.

    Unknown settlement instant stays None (never a fabricated epoch 0 or a
    guessed boundary) unless the caller supplies expected_settlement_ts;
    a None settlement cannot be windowed, so regular_funding_net reports
    funding UNKNOWN for it. Prediction reasons ride on source_ref so they
    reach evaluate via PairScore.source_refs instead of being dropped.
    """
    settle = pred.settlement_ts
    if settle is None:
        settle = expected_settlement_ts
    source_ref = pred.source_ref
    if pred.reasons:
        source_ref = source_ref + ";" + ";".join(pred.reasons)
    return FundingPoint(
        venue=venue, market_id=market_id, settlement_ts=settle, side=side,
        rate=pred.rate,
        mark_price=mark_price if mark_price is not None else pred.mark_price,
        currency=currency, source_ref=source_ref)


# --- live REST fetchers (verified shapes above; sync stdlib HTTP) ------------

def fetch_binance_premium_index(symbol: str, *, timeout: float = 10.0) -> Any:
    """GET futures premiumIndex for `symbol` (e.g. EWYUSDT). Read-only."""
    import json as _json
    import urllib.request
    url = f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={symbol}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed public URL
        return _json.loads(resp.read().decode())


def fetch_hl_predicted_fundings(dex: str = "", *, timeout: float = 10.0) -> Any:
    """POST HL info predictedFundings. Read-only; `dex` may be "" (main)."""
    import json as _json
    import urllib.request
    body: dict[str, Any] = {"type": "predictedFundings"}
    if dex:
        body["dex"] = dex
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=_json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed public URL
        return _json.loads(resp.read().decode())


def fetch_hl_meta_and_asset_ctxs(dex: str = "", *, timeout: float = 10.0) -> Any:
    """POST HL info metaAndAssetCtxs (rate+mark, no settlement instant)."""
    import json as _json
    import urllib.request
    body: dict[str, Any] = {"type": "metaAndAssetCtxs"}
    if dex:
        body["dex"] = dex
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=_json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed public URL
        return _json.loads(resp.read().decode())


# --- feeds -> LegQuote -----------------------------------------------------------

def provenance_fast_levels(feed: Any) -> Optional[int]:
    """Declared provably-fresh leading levels, from feed provenance.

    HLFeed merges a 5-level fast stream with a slower deep stream
    (venues.HLFeed.fast/with_deep), so 5 is declared. Single-stream feeds
    (Binance depth5 etc.) declare None = all levels fresh. Unknown feeds
    declare None; on hl-* markets ticket 04 then caps at 5 and flags
    `hl_fast_undeclared` instead of silently confirming the deep levels.
    """
    if feed is None:
        return None
    if hasattr(feed, "fast") and hasattr(feed, "with_deep"):
        return HL_FAST_LEVELS
    return None


def leg_quote_from_snapshot(market_id: str, snapshot: Any, *,
                            received_seq: int, received_ts_ms: int,
                            fast_levels: Optional[int] = None,
                            deep_age_ms: Optional[int] = None,
                            truncated: bool = False) -> Optional[LegQuote]:
    """venues/cex `snapshot(now)` -> LegQuote. Snapshot None -> None (gap)."""
    if snapshot is None:
        return None
    age_ms, bids, asks = snapshot
    def conv(levels: Sequence[Any]) -> tuple[tuple[float, float], ...]:
        return tuple((float(px), float(sz)) for px, sz in levels)
    return LegQuote(market_id=market_id, received_seq=received_seq,
                    received_ts_ms=received_ts_ms, bids=conv(bids),
                    asks=conv(asks),
                    age_ms=int(age_ms) if age_ms is not None else None,
                    deep_age_ms=deep_age_ms, fast_levels=fast_levels,
                    truncated=truncated)


# --- event sources -> EventRevision ----------------------------------------------

def parse_arcus_actions(body: Mapping[str, Any], *, market: str,
                        security_id: str, received_ts: int, received_seq: int,
                        source_ref: str) -> tuple[EventRevision, ...]:
    """Arcus corporateActions (parse_actions schema) -> EventRevision rows.

    The Arcus shape carries no cash amount, so a cash dividend's component
    is UNKNOWN (amounts None) until a venue/issuer source supplies one.
    """
    out: list[EventRevision] = []
    for a in parse_actions(body, market):
        cancelled = a.status == "CANCELLED"
        comps: tuple[ComponentAmount, ...]
        if a.type == CASH_DIVIDEND:
            comps = (ComponentAmount(kind="ORDINARY", status=UNKNOWN),)
            action_type = "CASH_DISTRIBUTION"
        else:
            comps = ()
            action_type = a.type
        out.append(EventRevision(
            revision_id=f"arcus:{a.id}:v{a.version}", security_id=security_id,
            action_type=action_type, batch=a.id, scope="VENUE",
            ex_date=a.ex_date, received_ts=received_ts,
            received_seq=received_seq, source_ref=source_ref,
            components=comps,
            announcement_status="CANCELLED" if cancelled else "ACTIVE",
            tz_name="UTC"))
    return tuple(out)


def parse_issuer_calendar(payload: Any, *, security_id: str, received_ts: int,
                          received_seq: int,
                          tz_name: str = "America/New_York"
                          ) -> tuple[tuple[EventRevision, ...], tuple[str, ...]]:
    """Issuer/OCC calendar seam: no verified public shape -> UNKNOWN/empty.

    A live fetcher can be injected into CalendarPoller today; this parser
    stays an explicit UNKNOWN stub until a recorded sample verifies a
    shape. It never guesses dates or amounts from page text.
    """
    _ = (payload, security_id, received_ts, received_seq, tz_name)
    return (), (f"{UNKNOWN}:issuer_calendar_shape_unverified",)


# --- announcements -> LegRule -------------------------------------------------------

_COMP_MAP = {"FULL": "FULL", "PARTIAL": "PARTIAL",
             "EXPLICIT_NONE": "EXPLICIT_NONE", "UNKNOWN": UNKNOWN}


def leg_rule_from_announcement(payload: Mapping[str, Any], *,
                               event_id: str, venue: str, native_id: str,
                               received_ts: int, received_seq: int,
                               source_ref: str,
                               eligibility_snapshot_ts: Optional[int] = None,
                               eligibility_verified: bool = False,
                               exclusion_verified: bool = False,
                               evidence_expires_ts: Optional[int] = None,
                               verified_ts: Optional[int] = None,
                               basis: str = "VERIFIED") -> LegRule:
    """Normalized announcement mapping -> LegRule.

    EXPLICIT_NONE only when `compensation` is literally EXPLICIT_NONE in
    the normalized mapping; absent or unrecognized values stay UNKNOWN.
    PARTIAL requires a numeric compensation_fraction in (0, 1).
    """
    raw = payload.get("compensation") if isinstance(payload, Mapping) else None
    comp = _COMP_MAP.get(str(raw).strip().upper(), UNKNOWN) if raw is not None else UNKNOWN
    fraction = _float_or_none(payload.get("compensation_fraction")) \
        if isinstance(payload, Mapping) else None
    if comp == "PARTIAL" and (fraction is None or not 0.0 < fraction < 1.0):
        comp = UNKNOWN
        fraction = None
    kinds_raw = payload.get("component_kinds") if isinstance(payload, Mapping) else None
    kinds = tuple(str(k) for k in kinds_raw) if isinstance(kinds_raw, (list, tuple)) else ()
    return LegRule(event_id=event_id, venue=venue, native_id=native_id,
                   compensation=comp, received_ts=received_ts,
                   received_seq=received_seq, source_ref=source_ref,
                   compensation_fraction=fraction if comp == "PARTIAL" else None,
                   component_kinds=kinds,
                   eligibility_snapshot_ts=eligibility_snapshot_ts,
                   eligibility_verified=eligibility_verified,
                   exclusion_verified=exclusion_verified, basis=basis,
                   evidence_expires_ts=evidence_expires_ts,
                   verified_ts=verified_ts)


def unknown_leg_rule(*, event_id: str, venue: str, native_id: str,
                     received_ts: int = 0, received_seq: int = 0,
                     source_ref: str = "") -> LegRule:
    """Explicit UNKNOWN rule used live when no announcement shape is verified."""
    return LegRule(event_id=event_id, venue=venue, native_id=native_id,
                   compensation=UNKNOWN, received_ts=received_ts,
                   received_seq=received_seq, source_ref=source_ref)


# --- settled special funding rows ----------------------------------------------------

def special_entries_from_settled_rows(rows: Sequence[Mapping[str, Any]], *,
                                      venue: str,
                                      market_id: str = "") -> tuple[SpecialFundingEntry, ...]:
    """Normalized settled rows -> SpecialFundingEntry (04 dedup input).

    amount_per_share absent -> None (UNKNOWN, blocks). settlement_id
    absent -> ValueError: an id is never fabricated for dedup.
    """
    out: list[SpecialFundingEntry] = []
    for row in rows:
        sid = row.get("settlement_id")
        if sid is None or not str(sid).strip():
            raise ValueError(f"special funding row lacks settlement_id: {row!r}")
        amount = _float_or_none(row.get("amount_per_share"))
        ts_raw = row.get("settlement_ts")
        sts = int(ts_raw) if isinstance(ts_raw, (int, float)) \
            and not isinstance(ts_raw, bool) else None
        out.append(SpecialFundingEntry(
            venue=venue, settlement_id=str(sid), amount_per_share=amount,
            market_id=market_id, settlement_ts=sts))
    return tuple(out)


# --- calendar poller: rate limit, backoff, expiry, cache -----------------------------

@dataclass(frozen=True)
class SourceHealth:
    """Visible source state: last success, failures, retry and expiry."""
    name: str
    status: str                    # OK | BACKOFF | EXPIRED | NEVER_SUCCEEDED
    last_success_ts: Optional[int]
    last_attempt_ts: Optional[int]
    consecutive_failures: int
    next_retry_ts: Optional[int]
    cached_revisions: int
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class PollResult:
    revisions: tuple[EventRevision, ...]
    health: SourceHealth
    next_seq: int


class CalendarPoller:
    """Periodic calendar refresh with rate limit, backoff and expiry.

    Injected `fetch` returns a payload; `parse` turns it into revisions
    (their received_seq is reassigned here for genuinely new revision_ids
    only, so re-fetching the same announcement never churns continuity).
    Cached revisions are retained across failures and beyond the 21-day
    window (far-future events stay listed); expiry is reported through
    SourceHealth.status == "EXPIRED", never by silently dropping data.
    """

    def __init__(self, name: str, fetch: FetchFn, parse: ParseFn, *,
                 min_interval_sec: int = 3600,
                 max_age_sec: int = 2 * 86400,
                 backoff_base_sec: int = 60,
                 backoff_max_sec: int = 3600) -> None:
        # min_interval_sec is the POST-SUCCESS poll gap only (config
        # source_poll_sec). After a failure the due instant is governed by
        # exponential backoff alone, so a 3600s poll gap can never mask a
        # +60s retry (review P2-4).
        self._name = name
        self._fetch = fetch
        self._parse = parse
        self._min_interval = int(min_interval_sec)
        self._max_age = int(max_age_sec)
        self._backoff_base = int(backoff_base_sec)
        self._backoff_max = int(backoff_max_sec)
        self._cache: dict[str, EventRevision] = {}
        self._last_success: Optional[int] = None
        self._last_attempt: Optional[int] = None
        self._failures = 0
        self._next_retry: Optional[int] = None
        self._next_attempt: Optional[int] = None
        self._last_error = ""

    def health(self, now_ts: int) -> SourceHealth:
        reasons: list[str] = []
        if self._last_success is None:
            status = "NEVER_SUCCEEDED"
            reasons.append("no_successful_fetch_yet")
        elif now_ts - self._last_success > self._max_age:
            status = "EXPIRED"
            reasons.append(f"last_success_age_sec={now_ts - self._last_success}>max_age_sec={self._max_age}")
        elif self._failures and self._next_retry is not None and now_ts < self._next_retry:
            status = "BACKOFF"
            reasons.append(f"backoff_until={self._next_retry}")
        else:
            status = "OK"
        if self._last_error:
            reasons.append(f"last_error={self._last_error}")
        return SourceHealth(name=self._name, status=status,
                            last_success_ts=self._last_success,
                            last_attempt_ts=self._last_attempt,
                            consecutive_failures=self._failures,
                            next_retry_ts=self._next_retry,
                            cached_revisions=len(self._cache),
                            reasons=tuple(reasons))

    def refresh(self, now_ts: int, *, next_seq: int) -> PollResult:
        seq = int(next_seq)
        due = self._next_attempt is None or now_ts >= self._next_attempt
        if due:
            self._last_attempt = now_ts
            try:
                payload = self._fetch()
                parsed = self._parse(payload)
            except Exception as exc:  # fetch/parse failure stays visible
                self._failures += 1
                self._last_error = f"{type(exc).__name__}:{exc}"
                backoff = min(self._backoff_max,
                              self._backoff_base * (2 ** (self._failures - 1)))
                self._next_retry = now_ts + backoff
                self._next_attempt = self._next_retry  # backoff governs retry
            else:
                for rev in parsed:
                    if rev.revision_id not in self._cache:
                        self._cache[rev.revision_id] = dataclasses.replace(
                            rev, received_seq=seq, received_ts=now_ts)
                        seq += 1
                self._last_success = now_ts
                self._failures = 0
                self._last_error = ""
                self._next_retry = None
                self._next_attempt = now_ts + self._min_interval  # poll governs
        health = self.health(now_ts)
        # An attempted-and-failed refresh past max_age is EXPIRED even when
        # the failure just landed (age already exceeds the limit).
        revisions = tuple(sorted(self._cache.values(),
                                 key=lambda r: (r.received_seq, r.revision_id)))
        return PollResult(revisions=revisions, health=health, next_seq=seq)
