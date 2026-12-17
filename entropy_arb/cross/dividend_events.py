"""Dividend scanner domain core (ticket 02): events, leg rules, contract admission.

Pure, no I/O, no clock — live and replay share this layer. Spec:
docs/strategies/dividend-arbitrage-scanner-spec.md §2, §3.1, §4 (first bullet).

Invariants:
- Revisions are append-only; visibility is by (received_ts, received_seq).
  A later revision never changes an earlier-timestamp evaluation.
- UNKNOWN is explicit (None amounts), never silent 0. Only an
  EXPLICIT_NONE leg rule counts as zero compensation.
- Issuer-final does not imply venue-final: component state is per scope.
- Ticket/price proximity never admits a pair; admission is evidence-based.

Seams left for later tickets (names per exploration notes §c): LegQuote /
TierCapacity in dividend_books.py, funding types in dividend_funding.py,
the evaluator/DividendOutputs and NoOpenWindow consumption in ticket 05.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from typing import Mapping, Optional, Sequence

from entropy_arb.cross.symbols import Market
from entropy_arb.maker.corporate import prev_trading_day

UNKNOWN = "UNKNOWN"

SCOPE_ISSUER = "ISSUER"
SCOPE_VENUE = "VENUE"
SCOPES = frozenset({SCOPE_ISSUER, SCOPE_VENUE})

COMPONENT_KINDS = frozenset(
    {"ORDINARY", "CAPITAL_GAINS_ST", "CAPITAL_GAINS_LT", "SPECIAL"})
COMPONENT_STATUSES = frozenset(
    {"ESTIMATED", "FINAL", "ZERO_CONFIRMED", "CANCELLED", UNKNOWN})
ANNOUNCEMENT_STATUSES = frozenset({"ACTIVE", "CANCELLED", "ZERO_CONFIRMED"})

COMP_FULL = "FULL"
COMP_PARTIAL = "PARTIAL"
COMP_EXPLICIT_NONE = "EXPLICIT_NONE"
COMP_UNKNOWN = "UNKNOWN"
COMPENSATIONS = frozenset(
    {COMP_FULL, COMP_PARTIAL, COMP_EXPLICIT_NONE, COMP_UNKNOWN})

BASIS_VERIFIED = "VERIFIED"
BASES = frozenset({BASIS_VERIFIED, "PRIOR", "PRICE_INFERENCE"})


def _finite_nonneg(value: Optional[float], name: str) -> None:
    if value is not None and (not math.isfinite(value) or value < 0):
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")


@dataclass(frozen=True)
class DividendConfig:
    """Versioned scanner config (ticket 02 slice; tickets 03–05 extend it).

    `version` is the sha256 digest of the canonical field JSON, stamped on
    every output record (maker-config digest precedent).
    """
    priority_floor_pct: float = 2.0   # estimated allocation % that raises priority only
    holidays: tuple[str, ...] = ()    # ISO dates, for prev_trading_day via reuse
    # Ticket 04 (capacity/cashflow) knobs, same versioned-config regime.
    scan_tiers_usd: tuple[float, ...] = (500.0, 2_000.0, 5_000.0, 10_000.0, 25_000.0)
    max_quote_age_ms: int = 1000
    max_leg_skew_ms: int = 1000
    min_base_yield: float = 0.025     # research threshold (spec \u00a76); 05 owns alerting
    # Ticket 05 (entry/alerts) knobs, same versioned-config regime.
    alert_cadence_sec: int = 10       # expected scoring cadence
    alert_confirm_samples: int = 3    # consecutive valid samples to upgrade
    safety_margin_sec: int = 0        # subtracted from the original deadline
    min_stress_per_share: float = 0.0  # combined stress must exceed this (>0 default)
    # Ticket 06 review: calendar-source polling/expiry knobs (spec \u00a71/\u00a72:
    # configured source polling, failure backoff and expiry, all visible).
    # source_poll_sec governs the gap AFTER a successful refresh;
    # source_backoff_*_sec govern retries AFTER a failure (they never mask
    # each other); source_max_age_sec is when cached evidence turns EXPIRED.
    source_poll_sec: int = 3600
    source_backoff_base_sec: int = 60
    source_backoff_max_sec: int = 3600
    source_max_age_sec: int = 2 * 86400

    def __post_init__(self) -> None:
        if not math.isfinite(self.priority_floor_pct) or self.priority_floor_pct < 0:
            raise ValueError(f"bad priority_floor_pct {self.priority_floor_pct!r}")
        if not self.scan_tiers_usd or any(
                not math.isfinite(t) or t <= 0 for t in self.scan_tiers_usd) \
                or len(set(self.scan_tiers_usd)) != len(self.scan_tiers_usd):
            raise ValueError(f"bad scan_tiers_usd {self.scan_tiers_usd!r}")
        if self.max_quote_age_ms < 0 or self.max_leg_skew_ms < 0:
            raise ValueError("quote age/skew limits must be >= 0")
        if not math.isfinite(self.min_base_yield) or self.min_base_yield < 0:
            raise ValueError(f"bad min_base_yield {self.min_base_yield!r}")
        if self.alert_cadence_sec <= 0 or self.alert_confirm_samples <= 0:
            raise ValueError("alert cadence/samples must be > 0")
        if self.safety_margin_sec < 0:
            raise ValueError("safety_margin_sec must be >= 0")
        if not math.isfinite(self.min_stress_per_share):
            raise ValueError(f"bad min_stress_per_share {self.min_stress_per_share!r}")
        if self.source_poll_sec <= 0 or self.source_backoff_base_sec <= 0 \
                or self.source_backoff_max_sec <= 0 or self.source_max_age_sec <= 0:
            raise ValueError("source poll/backoff/max_age must be > 0")
        if self.source_backoff_max_sec < self.source_backoff_base_sec:
            raise ValueError("source_backoff_max_sec must be >= source_backoff_base_sec")

    def digest(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    @property
    def version(self) -> str:
        return self.digest()


@dataclass(frozen=True)
class ComponentAmount:
    """One distribution component of an announcement; amounts None == UNKNOWN."""
    kind: str
    status: str
    amount_low: Optional[float] = None
    amount_high: Optional[float] = None
    currency: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind not in COMPONENT_KINDS:
            raise ValueError(f"unknown component kind {self.kind!r}")
        if self.status not in COMPONENT_STATUSES:
            raise ValueError(f"unknown component status {self.status!r}")
        _finite_nonneg(self.amount_low, "amount_low")
        _finite_nonneg(self.amount_high, "amount_high")
        if self.amount_low is not None and self.amount_high is not None \
                and self.amount_low > self.amount_high:
            raise ValueError("amount_low > amount_high")
        if self.status == "ZERO_CONFIRMED" and (self.amount_low != 0.0 or self.amount_high != 0.0):
            raise ValueError("ZERO_CONFIRMED requires explicit 0 amounts")
        if self.status == UNKNOWN and (self.amount_low is not None or self.amount_high is not None):
            raise ValueError("UNKNOWN amount must stay None, never a number")


@dataclass(frozen=True)
class EventRevision:
    """One append-only announcement revision from one source."""
    revision_id: str
    security_id: str
    action_type: str
    batch: str
    scope: str                       # ISSUER | VENUE
    ex_date: dt.date
    received_ts: int
    received_seq: int
    source_ref: str
    components: tuple[ComponentAmount, ...] = ()
    announcement_status: str = "ACTIVE"   # ACTIVE | CANCELLED | ZERO_CONFIRMED
    record_date: Optional[dt.date] = None
    pay_date: Optional[dt.date] = None
    tz_name: str = "America/New_York"
    published_ts: int = 0
    effective_from_ts: Optional[int] = None
    effective_to_ts: Optional[int] = None
    verified_ts: Optional[int] = None
    is_special: bool = False
    manual_watch: bool = False

    def __post_init__(self) -> None:
        if self.scope not in SCOPES:
            raise ValueError(f"unknown scope {self.scope!r}")
        if self.announcement_status not in ANNOUNCEMENT_STATUSES:
            raise ValueError(f"unknown announcement_status {self.announcement_status!r}")
        if not self.security_id.strip() or not self.batch.strip():
            raise ValueError("security_id and batch are required")

    @property
    def event_key(self) -> tuple[str, str, str]:
        return (self.security_id.strip().upper(),
                self.action_type.strip().upper(), self.batch.strip())

    @property
    def event_id(self) -> str:
        return ":".join(self.event_key)


@dataclass(frozen=True)
class ComponentState:
    """Merged, scope-specific state of one component at one visibility cursor."""
    kind: str
    scope: str
    status: str
    amount_low: Optional[float]
    amount_high: Optional[float]
    currency: Optional[str]
    revision_id: str
    source_refs: tuple[str, ...]
    received_seq: int
    received_ts: int
    verified: bool

    @property
    def point_amount(self) -> Optional[float]:
        if self.amount_low is not None and self.amount_low == self.amount_high:
            return self.amount_low
        return None


@dataclass(frozen=True)
class DividendEvent:
    """Merged snapshot of one (security, action type, batch) at a cursor."""
    event_id: str
    security_id: str
    action_type: str
    batch: str
    ex_date: Optional[dt.date]
    ex_dates: tuple[dt.date, ...]
    status: str
    components: tuple[ComponentState, ...]
    revision_ids: tuple[str, ...]
    source_refs: tuple[str, ...]
    latest_received_seq: int
    latest_received_ts: int
    tz_name: str
    record_date: Optional[dt.date] = None
    pay_date: Optional[dt.date] = None
    is_special: bool = False
    manual_watch: bool = False


def visible_revisions(revisions: Sequence[EventRevision], *, as_of_ts: int,
                      up_to_seq: Optional[int] = None) -> tuple[EventRevision, ...]:
    """Revisions visible at a cursor, in receive order. No future leak."""
    out = [r for r in revisions
           if r.received_ts <= as_of_ts
           and (up_to_seq is None or r.received_seq <= up_to_seq)]
    return tuple(sorted(out, key=lambda r: (r.received_seq, r.received_ts, r.revision_id)))


def _event_status(states: Sequence[ComponentState]) -> str:
    if not states:
        return UNKNOWN
    statuses = [s.status for s in states]
    if all(s == "CANCELLED" for s in statuses):
        return "CANCELLED"
    if all(s == "ZERO_CONFIRMED" for s in statuses):
        return "ZERO_CONFIRMED"
    if "FINAL" in statuses:
        return "FINAL"
    if "ESTIMATED" in statuses:
        return "ESTIMATED"
    if "ZERO_CONFIRMED" in statuses:
        return "ZERO_CONFIRMED"
    return UNKNOWN


def merge_events(revisions: Sequence[EventRevision], *, as_of_ts: int,
                 up_to_seq: Optional[int] = None) -> tuple[DividendEvent, ...]:
    """Merge visible revisions by (security, action type, batch).

    Per (component kind, scope) the latest visible revision wins; identical
    re-reports from other sources accumulate source_refs but stay one state.
    A whole-event CANCELLED/ZERO revision replaces that scope's states.
    """
    visible = visible_revisions(revisions, as_of_ts=as_of_ts, up_to_seq=up_to_seq)
    by_key: dict[tuple[str, str, str], list[EventRevision]] = {}
    for r in visible:
        by_key.setdefault(r.event_key, []).append(r)

    events: list[DividendEvent] = []
    for key in sorted(by_key):
        revs = by_key[key]
        states: dict[tuple[str, str], ComponentState] = {}
        for r in revs:
            if r.announcement_status == "CANCELLED":
                for k in [k for k in states if k[1] == r.scope]:
                    old = states[k]
                    states[k] = ComponentState(
                        kind=old.kind, scope=old.scope, status="CANCELLED",
                        amount_low=None, amount_high=None, currency=old.currency,
                        revision_id=r.revision_id,
                        source_refs=_plus(old.source_refs, r.source_ref),
                        received_seq=r.received_seq, received_ts=r.received_ts,
                        verified=r.verified_ts is not None)
                continue
            if r.announcement_status == "ZERO_CONFIRMED" and not r.components:
                for k in [k for k in states if k[1] == r.scope]:
                    old = states[k]
                    states[k] = ComponentState(
                        kind=old.kind, scope=old.scope, status="ZERO_CONFIRMED",
                        amount_low=0.0, amount_high=0.0, currency=old.currency,
                        revision_id=r.revision_id,
                        source_refs=_plus(old.source_refs, r.source_ref),
                        received_seq=r.received_seq, received_ts=r.received_ts,
                        verified=r.verified_ts is not None)
                continue
            for c in r.components:
                k = (c.kind, r.scope)
                prev_state = states.get(k)
                refs = _plus(prev_state.source_refs, r.source_ref) if prev_state is not None else (r.source_ref,)
                states[k] = ComponentState(
                    kind=c.kind, scope=r.scope, status=c.status,
                    amount_low=c.amount_low, amount_high=c.amount_high,
                    currency=c.currency, revision_id=r.revision_id,
                    source_refs=refs, received_seq=r.received_seq,
                    received_ts=r.received_ts, verified=r.verified_ts is not None)
        comps = tuple(states[k] for k in sorted(states))
        last = revs[-1]
        ex_dates = tuple(dict.fromkeys(r.ex_date for r in revs))
        events.append(DividendEvent(
            event_id=":".join(key), security_id=key[0], action_type=key[1],
            batch=key[2], ex_date=last.ex_date, ex_dates=ex_dates,
            status=_event_status(comps), components=comps,
            revision_ids=tuple(r.revision_id for r in revs),
            source_refs=tuple(dict.fromkeys(r.source_ref for r in revs)),
            latest_received_seq=max(r.received_seq for r in revs),
            latest_received_ts=max(r.received_ts for r in revs),
            tz_name=last.tz_name, record_date=last.record_date,
            pay_date=last.pay_date,
            is_special=any(r.is_special for r in revs),
            manual_watch=any(r.manual_watch for r in revs)))
    return tuple(events)


def _plus(refs: tuple[str, ...], ref: str) -> tuple[str, ...]:
    return refs if ref in refs else refs + (ref,)


# --- leg rules ---------------------------------------------------------------

@dataclass(frozen=True)
class LegRule:
    """Verified compensation rule for one (event, venue, native contract)."""
    event_id: str
    venue: str
    native_id: str                 # Market.id of the native contract
    compensation: str               # FULL | PARTIAL | EXPLICIT_NONE | UNKNOWN
    received_ts: int = 0
    received_seq: int = 0
    source_ref: str = ""
    compensation_fraction: Optional[float] = None   # required iff PARTIAL
    component_kinds: tuple[str, ...] = ()           # empty = all components
    eligibility_snapshot_ts: Optional[int] = None
    eligibility_verified: bool = False
    exclusion_verified: bool = False
    basis: str = BASIS_VERIFIED     # VERIFIED | PRIOR | PRICE_INFERENCE
    evidence_expires_ts: Optional[int] = None
    verified_ts: Optional[int] = None

    def __post_init__(self) -> None:
        if self.compensation not in COMPENSATIONS:
            raise ValueError(f"unknown compensation {self.compensation!r}")
        if self.basis not in BASES:
            raise ValueError(f"unknown basis {self.basis!r}")
        if self.compensation == COMP_PARTIAL:
            f = self.compensation_fraction
            if f is None or not math.isfinite(f) or not 0.0 < f < 1.0:
                raise ValueError(f"PARTIAL requires 0 < fraction < 1, got {f!r}")


@dataclass(frozen=True)
class AmountResult:
    amount: Optional[float]           # None == UNKNOWN, never a silent zero
    known: bool
    reason: str


def _unknown(reason: str) -> AmountResult:
    return AmountResult(amount=None, known=False, reason=reason)


def leg_amount(rule: LegRule, amount: Optional[float], *, as_of_ts: int,
               component_kind: Optional[str] = None) -> AmountResult:
    """Per-leg entitlement for one component amount at a visibility cursor.

    Only a currently-verified rule confirms an amount. EXPLICIT_NONE is the
    only compensation that counts as zero. Expired priors, price inference,
    and missing eligibility/exclusion verification stay UNKNOWN.
    """
    _finite_nonneg(amount, "amount")
    if component_kind is not None and rule.component_kinds \
            and component_kind not in rule.component_kinds:
        return _unknown(f"rule_not_for_component:{component_kind}")
    if rule.evidence_expires_ts is not None and as_of_ts >= rule.evidence_expires_ts:
        return _unknown("evidence_expired")
    if rule.basis != BASIS_VERIFIED:
        return _unknown(f"unconfirmed_basis:{rule.basis}")
    if rule.eligibility_snapshot_ts is None or not rule.eligibility_verified:
        return _unknown("eligibility_not_verified")
    if not rule.exclusion_verified:
        return _unknown("exclusion_not_verified")
    if rule.compensation == COMP_EXPLICIT_NONE:
        return AmountResult(amount=0.0, known=True, reason="explicit_none")
    if rule.compensation == COMP_UNKNOWN:
        return _unknown("compensation_unknown")
    if amount is None:
        return _unknown("amount_unknown")
    if rule.compensation == COMP_FULL:
        return AmountResult(amount=amount, known=True, reason="full")
    # PARTIAL (fraction validated at construction)
    assert rule.compensation_fraction is not None  # validated for PARTIAL
    return AmountResult(amount=amount * rule.compensation_fraction,
                        known=True, reason="partial")


def net_compensation(long_rule: LegRule, short_rule: LegRule,
                     amount: Optional[float], *, as_of_ts: int,
                     component_kind: Optional[str] = None) -> AmountResult:
    """Long-leg receipts minus short-leg payables; UNKNOWN if either is."""
    got = leg_amount(long_rule, amount, as_of_ts=as_of_ts, component_kind=component_kind)
    paid = leg_amount(short_rule, amount, as_of_ts=as_of_ts, component_kind=component_kind)
    if not (got.known and paid.known):
        reasons = [r.reason for r in (got, paid) if not r.known]
        return _unknown("+".join(reasons))
    assert got.amount is not None and paid.amount is not None
    return AmountResult(amount=got.amount - paid.amount, known=True,
                        reason="net_compensation")


# --- contract admission --------------------------------------------------------

@dataclass(frozen=True)
class AdmissionEvidence:
    """Per-listing evidence that a native contract is the claimed exposure."""
    market_id: str                    # Market.id, e.g. binance.EWY / hl-io.EWY
    native_symbol: Optional[str]              # venue ticker (never sufficient alone)
    security_id: Optional[str] = None
    issuer: Optional[str] = None
    share_class: Optional[str] = None
    leverage_direction: Optional[str] = "NONE"  # NONE | LONG | SHORT; None = UNKNOWN
    leverage_multiple: Optional[float] = None
    split_version: Optional[str] = None
    economic_multiplier: Optional[float] = None   # cf. Market.ct
    qty_step: Optional[float] = None
    min_notional: Optional[float] = None
    verified_ts: Optional[int] = None
    evidence_expires_ts: Optional[int] = None
    source_ref: str = ""
    received_seq: int = 0   # cursor visibility (review P2-4); 0 = always visible
    # Machine listing gate (ticket 07 review P1): False means the venue
    # metadata explicitly rejected the listing; overlays must never turn it
    # into verified evidence.
    listing_ok: bool = True


def admission_from_market(market: Market, *, security_id: Optional[str],
                          issuer: Optional[str], share_class: Optional[str],
                          leverage_direction: str, leverage_multiple: Optional[float],
                          split_version: Optional[str], qty_step: Optional[float],
                          min_notional: Optional[float], verified_ts: Optional[int],
                          evidence_expires_ts: Optional[int] = None,
                          source_ref: str = "",
                          economic_multiplier: Optional[float] = None,
                          received_seq: int = 0) -> AdmissionEvidence:
    """Build evidence from a discovered Market; multiplier defaults to Market.ct."""
    return AdmissionEvidence(
        market_id=market.id, native_symbol=market.base, security_id=security_id,
        issuer=issuer, share_class=share_class,
        leverage_direction=leverage_direction, leverage_multiple=leverage_multiple,
        split_version=split_version,
        economic_multiplier=market.ct if economic_multiplier is None else economic_multiplier,
        qty_step=qty_step, min_notional=min_notional, verified_ts=verified_ts,
        evidence_expires_ts=evidence_expires_ts, source_ref=source_ref,
        received_seq=received_seq)


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    reasons: tuple[str, ...]          # rejection reasons; empty when admitted
    market_ids: tuple[str, ...]


def _missing(value: Optional[str]) -> bool:
    return value is None or not value.strip() or value.strip().upper() == UNKNOWN


def admit_pair(a: AdmissionEvidence, b: AdmissionEvidence, *,
               as_of_ts: int) -> AdmissionResult:
    """Admit only if both evidences confirm the same underlying exposure.

    Ticker equality and price proximity are deliberately not inputs here.
    """
    reasons: list[str] = []
    if a.market_id == b.market_id:
        reasons.append("same_market")
    for label, x, y in (("security_id", a.security_id, b.security_id),
                        ("issuer", a.issuer, b.issuer),
                        ("share_class", a.share_class, b.share_class),
                        ("split_version", a.split_version, b.split_version)):
        if _missing(x) or _missing(y):
            reasons.append(f"{label}_unknown")
        elif x is not None and y is not None and x.strip().upper() != y.strip().upper():
            reasons.append(f"{label}_mismatch")
    if _missing(a.leverage_direction) or _missing(b.leverage_direction):
        reasons.append("leverage_direction_unknown")
    if (a.leverage_direction or "").strip().upper() \
            != (b.leverage_direction or "").strip().upper() \
            or a.leverage_multiple is None or b.leverage_multiple is None \
            or not math.isclose(a.leverage_multiple, b.leverage_multiple, rel_tol=0.0, abs_tol=1e-12):
        reasons.append("leverage_mismatch")
    for ev in (a, b):
        if not ev.listing_ok:
            reasons.append(f"listing_not_ok:{ev.market_id}")
        if ev.economic_multiplier is None or not math.isfinite(ev.economic_multiplier) \
                or ev.economic_multiplier <= 0:
            reasons.append(f"economic_multiplier_unknown:{ev.market_id}")
        if ev.qty_step is None or not math.isfinite(ev.qty_step) or ev.qty_step <= 0:
            reasons.append(f"qty_step_unknown:{ev.market_id}")
        if ev.min_notional is None or not math.isfinite(ev.min_notional) or ev.min_notional <= 0:
            reasons.append(f"min_notional_unknown:{ev.market_id}")
        if ev.verified_ts is None:
            reasons.append(f"evidence_unverified:{ev.market_id}")
        if ev.evidence_expires_ts is not None and as_of_ts >= ev.evidence_expires_ts:
            reasons.append(f"evidence_expired:{ev.market_id}")
    return AdmissionResult(admitted=not reasons, reasons=tuple(reasons),
                           market_ids=(a.market_id, b.market_id))


# --- event list output (ticket 02; scoring/alerts are tickets 04–05) ----------

@dataclass(frozen=True)
class NoOpenWindow:
    """Seam type for ticket 05's gate output; not populated by ticket 02."""
    symbol: str
    strategy: str
    start_ts: int
    end_ts: int                       # [start, end)
    reason: str
    event_id: str
    evidence_level: str


@dataclass(frozen=True)
class EventListRecord:
    event_id: str
    security_id: str
    action_type: str
    batch: str
    ex_date: Optional[dt.date]
    prev_trading_day: Optional[dt.date]
    status: str
    components: tuple[ComponentState, ...]
    native_contract_ids: tuple[str, ...]
    evaluated_ts: int
    evaluated_seq: Optional[int]
    config_version: str
    source_refs: tuple[str, ...]
    evidence_level: str
    reasons: tuple[str, ...]
    allocation_pct: Optional[float]     # None == UNKNOWN
    priority_recording: bool
    observation_only: bool
    gate_applicable: bool
    revision_id: str                    # latest visible revision, or UNKNOWN
    tz_name: str


def _allocation_basis(event: DividendEvent) -> Optional[float]:
    """Per-share basis amount for the priority floor; None when unknown.

    Per component kind prefer a FINAL point amount, else the estimated low
    bound. Scopes are not summed together (issuer + venue would double count).
    """
    by_kind: dict[str, list[ComponentState]] = {}
    for c in event.components:
        by_kind.setdefault(c.kind, []).append(c)
    total = 0.0
    for kind, states in sorted(by_kind.items()):
        if all(s.status == "CANCELLED" for s in states):
            continue
        finals = [s.point_amount for s in states
                  if s.status == "FINAL" and s.point_amount is not None]
        if finals:
            total += finals[0]
            continue
        lows = [s.amount_low for s in states if s.amount_low is not None]
        if lows:
            total += min(lows)
            continue
        return None
    return total


def event_list(revisions: Sequence[EventRevision],
               leg_rules: Sequence[LegRule] = (),
               admissions: Sequence[AdmissionEvidence] = (),
               *, as_of_ts: int, up_to_seq: Optional[int] = None,
               cfg: Optional[DividendConfig] = None,
               reference_prices: Optional[Mapping[str, float]] = None) -> tuple[EventListRecord, ...]:
    """Event-list records visible at the cursor (spec §3.1).

    TBD, low-allocation, zero, cancelled and unpaired events all stay listed;
    the 2% estimate floor only raises `priority_recording`, never membership.
    """
    config = cfg or DividendConfig()
    prices = reference_prices or {}
    holidays = frozenset(config.holidays)
    visible_rules = [r for r in leg_rules
                     if r.received_ts <= as_of_ts
                     and (up_to_seq is None or r.received_seq <= up_to_seq)]

    records: list[EventListRecord] = []
    for event in merge_events(revisions, as_of_ts=as_of_ts, up_to_seq=up_to_seq):
        reasons: list[str] = []
        basis = None if event.status == "CANCELLED" else _allocation_basis(event)
        ref = prices.get(event.security_id)
        allocation: Optional[float] = None
        if basis is None:
            reasons.append("amount_unknown")
        elif ref is None or not math.isfinite(ref) or ref <= 0:
            reasons.append("allocation_unknown")
        else:
            allocation = 100.0 * basis / ref
            if allocation < config.priority_floor_pct:
                reasons.append("allocation_below_priority_floor")

        priority = bool(
            (allocation is not None and allocation >= config.priority_floor_pct)
            or (basis is None and (event.is_special or event.manual_watch
                                   or any(c.kind.startswith("CAPITAL_GAINS")
                                          for c in event.components))))
        if event.status == "CANCELLED":
            reasons.append("cancelled")
        if event.status == "ZERO_CONFIRMED":
            reasons.append("zero_confirmed")

        native_ids = sorted({r.native_id for r in visible_rules
                             if r.event_id == event.event_id})
        if not native_ids:
            native_ids = sorted({a.market_id for a in admissions
                                 if (a.security_id or "").strip().upper() == event.security_id})
        admitted = 0
        pool = [a for a in admissions
                if (a.security_id or "").strip().upper() == event.security_id]
        for i in range(len(pool)):
            for j in range(i + 1, len(pool)):
                if admit_pair(pool[i], pool[j], as_of_ts=as_of_ts).admitted:
                    admitted += 1
        if admitted == 0:
            reasons.append("no_admitted_pair")

        confirmed = bool(event.components) and all(
            c.status in ("FINAL", "ZERO_CONFIRMED") for c in event.components)
        if event.components:
            evidence = "VERIFIED" if confirmed and all(c.verified for c in event.components) else "REPORTED"
        else:
            evidence = UNKNOWN
        observation_only = not confirmed and event.status != "CANCELLED" \
            and event.status != "ZERO_CONFIRMED"

        records.append(EventListRecord(
            event_id=event.event_id, security_id=event.security_id,
            action_type=event.action_type, batch=event.batch,
            ex_date=event.ex_date,
            prev_trading_day=prev_trading_day(event.ex_date, holidays)
            if event.ex_date is not None else None,
            status=event.status, components=event.components,
            native_contract_ids=tuple(native_ids), evaluated_ts=as_of_ts,
            evaluated_seq=up_to_seq, config_version=config.version,
            source_refs=event.source_refs, evidence_level=evidence,
            reasons=tuple(reasons), allocation_pct=allocation,
            priority_recording=priority, observation_only=observation_only,
            gate_applicable=event.status != "CANCELLED",
            revision_id=event.revision_ids[-1] if event.revision_ids else UNKNOWN,
            tz_name=event.tz_name))
    return tuple(records)
