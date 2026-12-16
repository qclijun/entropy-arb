"""Dividend scanner ticket 03: per-leg clocks, effective deadlines, recording plan.

Pure types/functions over injected inputs (spec §2 second half, §3.2; tickets
04/05 consume the deadline/eligibility and plan/gap types from here). No I/O,
no service control, no changes to xcollect/store collector behaviour: a
recording plan is a versioned handoff record the recorder acks, never a write
to the existing recording tree.

Invariants:
- All instants are UTC epoch seconds; intervals are [start, end). The
  original timezone is retained on every interval/clock, never flattened to
  a fixed offset (DST comes from ZoneInfo, corporate.py construction pattern).
- Ex-date, US open, per-venue settlement, increase-ban, halt and eligibility
  are separate fields; no deadline is ever derived from the US open.
- UNKNOWN eligibility (unverified or expired) blocks prompts explicitly; it
  is never treated as eligible, and recovered increase-permission after a
  reopen does not restore prompts once eligibility has ended.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field
from typing import Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

UNKNOWN = "UNKNOWN"

GAP_LATE_DISCOVERY = "LATE_DISCOVERY"
GAP_TIMEOUT_UNLOCK = "TIMEOUT_UNLOCK"
GAP_MISSING_MARKET = "MISSING_MARKET"


# --- intervals (UTC instants, original tz retained) ----------------------------

@dataclass(frozen=True)
class UtcInterval:
    """[start_ts, end_ts) in UTC epoch seconds, with its origin timezone kept."""
    start_ts: int
    end_ts: int
    tz_name: str = "UTC"
    origin_start: str = ""                    # ISO wall time as supplied, when known
    origin_end: str = ""

    def __post_init__(self) -> None:
        if self.end_ts < self.start_ts:
            raise ValueError(f"end_ts {self.end_ts} < start_ts {self.start_ts}")

    def contains(self, ts: int) -> bool:
        return self.start_ts <= ts < self.end_ts

    @property
    def duration_sec(self) -> int:
        return self.end_ts - self.start_ts


def _tz_name(tz: object) -> str:
    key = getattr(tz, "key", None)
    return str(key) if key else str(tz)


def interval_from_local(start: dt.datetime, end: dt.datetime) -> UtcInterval:
    """Build a UTC interval from tz-aware wall times in their original zone."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("interval_from_local requires tz-aware datetimes")
    return UtcInterval(
        start_ts=int(round(start.timestamp())), end_ts=int(round(end.timestamp())),
        tz_name=_tz_name(start.tzinfo),
        origin_start=start.isoformat(), origin_end=end.isoformat())


def ts_from_local(day: dt.date, at: dt.time, tz_name: str = "America/New_York") -> int:
    """Epoch seconds of a wall time in `tz_name` (ZoneInfo handles DST)."""
    wall = dt.datetime.combine(day, at, ZoneInfo(tz_name))
    return int(round(wall.timestamp()))


def local_midnight_ts(day: dt.date, tz_name: str = "America/New_York") -> int:
    return ts_from_local(day, dt.time(0, 0), tz_name)


def _intersect(a: Sequence[UtcInterval], b: Sequence[UtcInterval]) -> tuple[UtcInterval, ...]:
    out: list[UtcInterval] = []
    for x in a:
        for y in b:
            lo, hi = max(x.start_ts, y.start_ts), min(x.end_ts, y.end_ts)
            if lo < hi:
                out.append(UtcInterval(lo, hi, x.tz_name, x.origin_start, x.origin_end))
    return tuple(sorted(out, key=lambda w: (w.start_ts, w.end_ts)))


def _subtract(windows: Sequence[UtcInterval],
              cuts: Sequence[UtcInterval]) -> tuple[UtcInterval, ...]:
    out = list(windows)
    for cut in cuts:
        nxt: list[UtcInterval] = []
        for w in out:
            if cut.end_ts <= w.start_ts or cut.start_ts >= w.end_ts:
                nxt.append(w)
                continue
            if w.start_ts < cut.start_ts:
                nxt.append(UtcInterval(w.start_ts, cut.start_ts, w.tz_name,
                                       w.origin_start, w.origin_end))
            if cut.end_ts < w.end_ts:
                nxt.append(UtcInterval(cut.end_ts, w.end_ts, w.tz_name,
                                       w.origin_start, w.origin_end))
        out = nxt
    return tuple(out)


# --- per-leg clock --------------------------------------------------------------

@dataclass(frozen=True)
class LegClock:
    """One leg's clocks for one event: bans, halts, eligibility, settlements.

    Ex-date / US-open / venue-settlement instants are carried separately and
    never feed the deadline; only increase bans, halts and eligibility do.
    """
    event_id: str
    market_id: str                       # Market.id, e.g. binance.EWY / hl-io.EWY
    venue: str
    tz_name: str = "UTC"
    increase_banned: tuple[UtcInterval, ...] = ()
    halted: tuple[UtcInterval, ...] = ()
    eligible: tuple[UtcInterval, ...] = ()
    eligibility_snapshot_ts: Optional[int] = None
    eligibility_verified: bool = False
    evidence_expires_ts: Optional[int] = None
    regular_settlement_ts: tuple[int, ...] = ()
    special_settlement_ts: Optional[int] = None
    ex_ts: Optional[int] = None
    us_open_ts: Optional[int] = None
    index_switch_ts: Optional[int] = None
    observed_unlock_ts: Optional[int] = None
    source_ref: str = ""
    received_seq: int = 0   # cursor visibility (review P2-4); 0 = always visible

    def increase_allowed_at(self, ts: int) -> bool:
        return not any(w.contains(ts) for w in self.increase_banned + self.halted)

    def eligibility_known(self) -> bool:
        return bool(self.eligible and self.eligibility_verified
                    and self.eligibility_snapshot_ts is not None)

    def eligible_at(self, ts: int) -> bool:
        if not self.eligibility_known() or self.eligibility_snapshot_ts is None:
            return False
        if ts < self.eligibility_snapshot_ts:
            return False
        if self.evidence_expires_ts is not None and ts >= self.evidence_expires_ts:
            return False
        return any(w.contains(ts) for w in self.eligible)


def _eligibility_blocker(clock: LegClock) -> Optional[str]:
    if not clock.eligible:
        return f"eligibility_unknown:{clock.market_id}:no_eligible_window"
    if not clock.eligibility_verified or clock.eligibility_snapshot_ts is None:
        return f"eligibility_unknown:{clock.market_id}:unverified_snapshot"
    return None


def openable_intervals(a: LegClock, b: LegClock, *, horizon_start: int,
                       horizon_end: int) -> tuple[UtcInterval, ...]:
    """Continuous windows where BOTH legs may increase AND stay eligible.

    Eligibility windows intersected, clipped to the horizon, minus each
    leg's increase-ban and halt intervals. Empty when either leg's
    eligibility is unknown (see effective_deadline for the named reason).
    """
    if _eligibility_blocker(a) or _eligibility_blocker(b):
        return ()
    horizon = (UtcInterval(horizon_start, horizon_end, a.tz_name),)
    windows = _intersect(_intersect(a.eligible, b.eligible), horizon)
    cuts = a.increase_banned + a.halted + b.increase_banned + b.halted
    return _subtract(windows, cuts)


@dataclass(frozen=True)
class EffectiveDeadline:
    """Display record: original deadline, safety margin, effective deadline."""
    event_id: str
    market_ids: tuple[str, str]
    evaluated_ts: int
    final_arrival_ts: int
    window_start_ts: Optional[int]
    original_deadline_ts: Optional[int]   # un-margined end of the openable window
    effective_deadline_ts: Optional[int]  # original - safety margin
    safety_margin_sec: int
    seconds_left: int                     # effective - evaluated, clamped >= 0
    seconds_after_arrival: int            # openable seconds from final arrival
    openable: bool
    reason: str


def effective_deadline(a: LegClock, b: LegClock, *, evaluated_ts: int,
                       horizon_start: int, horizon_end: int,
                       safety_margin_sec: int = 0,
                       final_arrival_ts: Optional[int] = None) -> EffectiveDeadline:
    """Earliest openable-window end minus the config safety margin (spec §2).

    The candidate window is the openable interval containing the final
    arrival, or the next one starting after it. Prompts exist only at/after
    the final arrival and strictly before the effective deadline.
    """
    if safety_margin_sec < 0:
        raise ValueError(f"safety_margin_sec must be >= 0, got {safety_margin_sec!r}")
    arrival = evaluated_ts if final_arrival_ts is None else final_arrival_ts

    def make(window_start_ts: Optional[int], original: Optional[int],
             effective: Optional[int], seconds_left: int, after_arrival: int,
             openable: bool, reason: str) -> EffectiveDeadline:
        return EffectiveDeadline(
            event_id=a.event_id, market_ids=(a.market_id, b.market_id),
            evaluated_ts=evaluated_ts, final_arrival_ts=arrival,
            window_start_ts=window_start_ts, original_deadline_ts=original,
            effective_deadline_ts=effective, safety_margin_sec=safety_margin_sec,
            seconds_left=seconds_left, seconds_after_arrival=after_arrival,
            openable=openable, reason=reason)

    for clock in (a, b):
        blocker = _eligibility_blocker(clock)
        if blocker:
            return make(None, None, None, 0, 0, False, blocker)
    windows = openable_intervals(a, b, horizon_start=horizon_start,
                                 horizon_end=horizon_end)
    candidate: Optional[UtcInterval] = None
    for w in windows:
        if w.end_ts - safety_margin_sec > arrival:
            candidate = w
            break
    if candidate is None:
        reason = ("final_arrival_after_deadline" if windows and arrival >= windows[-1].end_ts
                  else "no_openable_intersection")
        return make(None, None, None, 0, 0, False, reason)
    original = candidate.end_ts
    effective = original - safety_margin_sec
    after_arrival = max(0, effective - max(arrival, candidate.start_ts))
    seconds_left = max(0, effective - evaluated_ts)
    openable = evaluated_ts >= arrival and arrival < effective and evaluated_ts < effective
    if openable:
        reason = "ok"
    elif evaluated_ts < arrival:
        reason = "final_not_arrived"
    elif arrival >= effective:
        reason = "final_arrival_after_deadline"
    else:
        reason = "effective_deadline_passed"
    return make(candidate.start_ts, original, effective, seconds_left,
                after_arrival, openable, reason)


# --- recording plan ---------------------------------------------------------------

@dataclass(frozen=True)
class RecordingConfig:
    """Versioned recording/deadline knobs (ticket 03 slice of scanner config)."""
    pre_record_sec: int = 72 * 3600
    unlock_timeout_sec: int = 3600

    def __post_init__(self) -> None:
        if self.pre_record_sec < 0 or self.unlock_timeout_sec < 0:
            raise ValueError("pre_record_sec/unlock_timeout_sec must be >= 0")

    def digest(self) -> str:
        canonical = json.dumps({"pre_record_sec": self.pre_record_sec,
                                "unlock_timeout_sec": self.unlock_timeout_sec},
                               sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    @property
    def version(self) -> str:
        return self.digest()


def first_path_required_market_ids(base: str = "EWY") -> tuple[str, ...]:
    """First complete path (spec §1/§3): Binance plus both Hyperliquid dex legs."""
    return tuple(sorted((f"binance.{base}", f"hl-io.{base}", f"hl-xyz.{base}")))


def check_required_markets(discovered: Sequence[str],
                           required: Sequence[str]) -> tuple[str, ...]:
    """Required markets absent from discovery, asserted as a whole set.

    Default discovery silently excludes CEX venues, so a healthy-looking
    universe can still be missing legs; the plan must name them.
    """
    found = set(discovered)
    return tuple(sorted(m for m in required if m not in found))


@dataclass(frozen=True)
class RecordingRequest:
    """One event's need to record one market, from discovery to plan end."""
    event_id: str
    market_id: str
    venue: str
    end_ts: int                              # settlement/reopen + exit observation
    discovered_ts: int
    event_instant_ts: Optional[int] = None   # earliest relevant venue instant
    ex_date: Optional[dt.date] = None        # fallback clock when instant unknown
    tz_name: str = "America/New_York"        # issuer timezone for the fallback
    expected_unlock_ts: Optional[int] = None
    observed_unlock_ts: Optional[int] = None


@dataclass(frozen=True)
class PlannedNeed:
    event_id: str
    market_id: str
    venue: str
    ideal_start_ts: int
    start_ts: int
    end_ts: int
    discovered_ts: int
    late_discovered: bool


@dataclass(frozen=True)
class SubscriptionNeed:
    """Aggregated recording need per market; ends at the LAST need's end."""
    market_id: str
    venue: str
    start_ts: int
    end_ts: int
    event_ids: tuple[str, ...]
    need_count: int


@dataclass(frozen=True)
class CoverageGap:
    kind: str                      # LATE_DISCOVERY | TIMEOUT_UNLOCK | MISSING_MARKET
    market_id: str
    event_id: str
    start_ts: int
    end_ts: int                    # [start, end)
    reason: str


@dataclass(frozen=True)
class RecordingPlan:
    version: str                   # digest of needs+required+config; changes on any edit
    generated_ts: int
    needs: tuple[PlannedNeed, ...]
    subscriptions: tuple[SubscriptionNeed, ...]
    gaps: tuple[CoverageGap, ...]
    required_market_ids: tuple[str, ...]
    missing_market_ids: tuple[str, ...]
    discovered_market_ids: tuple[str, ...]
    config_version: str


def _ideal_start(req: RecordingRequest, cfg: RecordingConfig) -> int:
    if req.event_instant_ts is not None:
        return req.event_instant_ts - cfg.pre_record_sec
    if req.ex_date is None:
        raise ValueError(f"{req.market_id}: neither event_instant_ts nor ex_date given")
    # Conservative fallback: local midnight of the issuer ex-date (spec §3.2).
    return local_midnight_ts(req.ex_date, req.tz_name)


def build_recording_plan(requests: Sequence[RecordingRequest], *,
                         discovered_market_ids: Sequence[str] = (),
                         required_market_ids: Sequence[str] = (),
                         now_ts: int, cfg: Optional[RecordingConfig] = None) -> RecordingPlan:
    """Versioned recording plan from injected needs/discovery (pure, no I/O).

    Default start is 72h before the earliest relevant venue instant (or the
    issuer ex-date local midnight when unknown). Late discovery starts now
    and records a LATE_DISCOVERY gap. An expected-but-unobserved unlock past
    `unlock_timeout_sec` records a TIMEOUT_UNLOCK gap and keeps recording.
    """
    config = cfg or RecordingConfig()
    needs: list[PlannedNeed] = []
    gaps: list[CoverageGap] = []
    for req in requests:
        ideal = _ideal_start(req, config)
        late = req.discovered_ts > ideal
        start = req.discovered_ts if late else ideal
        end = req.end_ts
        if late:
            gaps.append(CoverageGap(GAP_LATE_DISCOVERY, req.market_id, req.event_id,
                                    ideal, req.discovered_ts,
                                    "discovered_after_ideal_start"))
        if req.expected_unlock_ts is not None:
            timeout_at = req.expected_unlock_ts + config.unlock_timeout_sec
            if req.observed_unlock_ts is None and now_ts > timeout_at:
                gaps.append(CoverageGap(GAP_TIMEOUT_UNLOCK, req.market_id, req.event_id,
                                        timeout_at, now_ts, "unlock_not_observed"))
                end = max(end, now_ts)
            elif req.observed_unlock_ts is not None and req.observed_unlock_ts > timeout_at:
                gaps.append(CoverageGap(GAP_TIMEOUT_UNLOCK, req.market_id, req.event_id,
                                        timeout_at, req.observed_unlock_ts,
                                        "unlock_observed_after_timeout"))
                end = max(end, req.observed_unlock_ts)
        if end <= start:
            raise ValueError(f"{req.market_id}: end_ts {end} <= start_ts {start}")
        needs.append(PlannedNeed(req.event_id, req.market_id, req.venue, ideal,
                                 start, end, req.discovered_ts, late))

    by_market: dict[str, list[PlannedNeed]] = {}
    for n in needs:
        by_market.setdefault(n.market_id, []).append(n)
    subscriptions = tuple(sorted(
        (SubscriptionNeed(market, group[0].venue,
                          min(n.start_ts for n in group),
                          max(n.end_ts for n in group),
                          tuple(sorted({n.event_id for n in group})),
                          len(group))
         for market, group in by_market.items()),
        key=lambda s: s.market_id))

    missing = check_required_markets(discovered_market_ids, required_market_ids)
    for market in missing:
        group = by_market.get(market)
        if group:
            for n in group:
                gaps.append(CoverageGap(GAP_MISSING_MARKET, market, n.event_id,
                                        n.start_ts, n.end_ts,
                                        "required_market_not_discovered"))
        else:
            gaps.append(CoverageGap(GAP_MISSING_MARKET, market, "", now_ts, now_ts,
                                    "required_market_not_discovered"))
    gaps_t = tuple(sorted(gaps, key=lambda g: (g.kind, g.market_id, g.event_id,
                                               g.start_ts, g.end_ts)))
    needs_t = tuple(sorted(needs, key=lambda n: (n.market_id, n.event_id, n.start_ts)))
    canonical = json.dumps({
        "needs": [[n.event_id, n.market_id, n.venue, n.ideal_start_ts, n.start_ts,
                   n.end_ts, n.discovered_ts] for n in needs_t],
        "required": sorted(required_market_ids),
        "config": config.digest(),
    }, sort_keys=True)
    return RecordingPlan(
        version=hashlib.sha256(canonical.encode()).hexdigest(),
        generated_ts=now_ts, needs=needs_t, subscriptions=subscriptions, gaps=gaps_t,
        required_market_ids=tuple(sorted(required_market_ids)),
        missing_market_ids=missing,
        discovered_market_ids=tuple(sorted(set(discovered_market_ids))),
        config_version=config.version)


def active_subscriptions(plan: RecordingPlan, ts: int) -> tuple[SubscriptionNeed, ...]:
    return tuple(s for s in plan.subscriptions if s.start_ts <= ts < s.end_ts)


def subscription_refcount_at(plan: RecordingPlan, market_id: str, ts: int) -> int:
    """Live needs for one market at `ts`; >0 until the LAST need ends."""
    return sum(1 for n in plan.needs
               if n.market_id == market_id and n.start_ts <= ts < n.end_ts)


def recording_plan_symbols_text(plan: RecordingPlan,
                                aliases: Optional[Mapping[str, str]] = None) -> str:
    """Serialise a plan to the xcollect `--symbols` file format (spec §1/§3).

    One canonical symbol per line (tools/xcollect.load_symbols-compatible:
    uppercase names, `#` comments/blanks ignored by the loader). Canonical
    names come from `symbols.canon` over each planned market's venue/base;
    this is a pure serialisation — no service control, no live polling.
    """
    from entropy_arb.cross.symbols import canon
    table = aliases or {}
    names: set[str] = set()
    market_ids = {n.market_id for n in plan.needs} | {s.market_id for s in plan.subscriptions}
    for market_id in market_ids:
        venue, dot, base = market_id.partition(".")
        if not dot:
            venue, base = "", market_id
        names.add(canon(venue, base, dict(table)).upper())
    return "\n".join(sorted(names)) + ("\n" if names else "")


# --- versioned handoff acknowledgement --------------------------------------------

@dataclass(frozen=True)
class MarketConfirmation:
    market_id: str
    subscribed: bool
    first_valid_quote_ts: Optional[int]
    confirmed: bool                  # only when version matches AND subscribed AND quoted
    reasons: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PlanHandoff:
    plan_version: str
    loaded_version: Optional[str]
    acked_ts: Optional[int]
    actual_subscriptions: tuple[str, ...]
    confirmations: tuple[MarketConfirmation, ...]
    confirmed: bool                  # every required/planned market confirmed
    status: str                      # CONFIRMED | HOT_UPDATE_FAILED | NOT_LOADED |
                                     # SUBSCRIPTION_MISMATCH | AWAITING_FIRST_VALID_QUOTE
    reasons: tuple[str, ...]
    evaluated_ts: int
    missing_subscriptions: tuple[str, ...]
    extra_subscriptions: tuple[str, ...]


def handoff_status(plan: RecordingPlan, *, loaded_version: Optional[str],
                   acked_ts: Optional[int] = None,
                   actual_subscriptions: Sequence[str] = (),
                   first_valid_quotes: Optional[Mapping[str, Optional[int]]] = None,
                   evaluated_ts: int) -> PlanHandoff:
    """Recorder acknowledgement checked against the plan version (spec §3.2).

    Subscription completion is confirmed only at the first valid two-sided
    quote: a loaded version plus a listed subscription is NOT yet confirmed.
    A stale loaded version fails even if quotes are flowing for the old plan.
    """
    quotes = first_valid_quotes or {}
    targets = sorted({s.market_id for s in plan.subscriptions}
                     | set(plan.required_market_ids))
    actual = tuple(sorted(set(actual_subscriptions)))
    version_ok = loaded_version is not None and loaded_version == plan.version
    confirmations: list[MarketConfirmation] = []
    reasons: list[str] = []
    for market in targets:
        subscribed = market in actual
        quote_ts = quotes.get(market)
        m_reasons: list[str] = []
        if not version_ok:
            m_reasons.append("plan_version_not_loaded")
        if not subscribed:
            m_reasons.append("not_subscribed")
        if quote_ts is None:
            m_reasons.append("first_valid_quote_missing")
        confirmations.append(MarketConfirmation(
            market_id=market, subscribed=subscribed, first_valid_quote_ts=quote_ts,
            confirmed=version_ok and subscribed and quote_ts is not None,
            reasons=tuple(m_reasons)))
    missing_subs = tuple(m for m in targets if m not in actual)
    extra_subs = tuple(s for s in actual if s not in targets)
    if loaded_version is None:
        status = "NOT_LOADED"
        reasons.append("plan_not_loaded")
    elif not version_ok:
        status = "HOT_UPDATE_FAILED"
        reasons.append(f"loaded_version_mismatch:{loaded_version}!={plan.version}")
    elif missing_subs:
        status = "SUBSCRIPTION_MISMATCH"
        reasons.extend(f"missing_subscription:{m}" for m in missing_subs)
    elif any(c.first_valid_quote_ts is None for c in confirmations):
        status = "AWAITING_FIRST_VALID_QUOTE"
        reasons.extend(f"first_valid_quote_missing:{c.market_id}"
                       for c in confirmations if c.first_valid_quote_ts is None)
    else:
        status = "CONFIRMED"
    return PlanHandoff(
        plan_version=plan.version, loaded_version=loaded_version, acked_ts=acked_ts,
        actual_subscriptions=actual, confirmations=tuple(confirmations),
        confirmed=status == "CONFIRMED", status=status, reasons=tuple(reasons),
        evaluated_ts=evaluated_ts, missing_subscriptions=missing_subs,
        extra_subscriptions=extra_subs)
