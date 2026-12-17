"""Dividend scanner ticket 05: unified read-only entry, alerts, gate, replay.

Pure evaluator + explicit alert state + replay driver over injected inputs
(spec §1, §3.3, §6; T09-T11). No clock reads, no I/O, no writes: `evaluate`
takes `now_ts` and a `DividendView` and returns frozen data records. The
view's seq-carrying inputs (revisions, leg rules, quotes, scenarios) are
filtered by `received_seq <= cursor_seq` BEFORE any leg join, so a future
revision/quote sitting in the pool can never leak into an earlier step, and
same-timestamp inputs order by received_seq. Admissions and leg clocks are
snapshot evidence supplied by the caller for that cursor (their own expiry
timestamps gate them at `now_ts`).

Alert continuity is explicit state (`AlertTracker`), rebuildable from
`snapshot()`. Restart without a snapshot (or with a lost one) re-confirms
from scratch by construction: a fresh tracker has zero consecutive samples.
Delivering the identical evaluation twice (same now_ts + cursor_seq) is a
no-op; a later tick reusing the same quote received_seqs is a stale beat and
resets continuity. Live feed adapters / a deployed service are out of scope
(spec Out of Scope): the unified entry is `evaluate` + `replay` over
injected inputs, and that gap is recorded honestly in the evidence file.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
from dataclasses import dataclass, field
from typing import Mapping, Optional, Sequence

from entropy_arb.cross.dividend_books import (
    LegQuote,
    TierCapacity,
    exit_walk,
    tier_capacities,
)
from entropy_arb.cross.dividend_events import (
    UNKNOWN,
    AdmissionEvidence,
    DividendConfig,
    DividendEvent,
    EventListRecord,
    EventRevision,
    LegRule,
    NoOpenWindow,
    admit_pair,
    event_list,
    merge_events,
)
from entropy_arb.cross.dividend_funding import (
    ExitEvidence,
    FundingPoint,
    MarginPressureInput,
    RoundTripInputs,
    ScoreBreakdown,
    SpecialFundingEntry,
    StressAssumptions,
    round_trip_breakdown,
)
from entropy_arb.cross.dividend_recording import (
    CoverageGap,
    EffectiveDeadline,
    LegClock,
    RecordingPlan,
    effective_deadline,
    local_midnight_ts,
)

STAGE_FINAL = "FINAL"
STAGE_ESTIMATE = "ESTIMATE"
STAGE_OBSERVE = "OBSERVE"

ALERT_FINAL = "FINAL_OPPORTUNITY"
ALERT_ESTIMATE = "ESTIMATE_OPPORTUNITY"
ALERT_INVALIDATED = "INVALIDATED"

_EVIDENCE_RANK = {"VERIFIED": 0, "REPORTED": 1, "DEGRADED": 2, UNKNOWN: 3}


# --- injected inputs -------------------------------------------------------------

@dataclass(frozen=True)
class PairScenario:
    """Per-direction cashflow scenario snapshot (fees, funding, exit basis).

    Visible only when `received_seq <= cursor`; its contents are the caller's
    snapshot for that cursor. Fees/costs left None stay UNKNOWN downstream.
    """
    event_id: str
    long_market_id: str
    short_market_id: str
    received_seq: int = 0
    long_open_fee: Optional[float] = None
    short_open_fee: Optional[float] = None
    long_exit_fee: Optional[float] = None
    short_exit_fee: Optional[float] = None
    other_incremental_costs: Optional[float] = None
    long_specials: tuple[SpecialFundingEntry, ...] = ()
    short_specials: tuple[SpecialFundingEntry, ...] = ()
    long_funding_points: tuple[FundingPoint, ...] = ()
    short_funding_points: tuple[FundingPoint, ...] = ()
    expected_exit_ts: Optional[int] = None
    delayed_exit_ts: Optional[int] = None
    exit_evidence: Optional[ExitEvidence] = None
    stress: StressAssumptions = StressAssumptions()
    margin_inputs: tuple[MarginPressureInput, ...] = ()
    source_ref: str = ""
    # Effective taker fee bps per leg from --fee-profile (ticket 07); used
    # only where the explicit per-share fee field is None. Missing rate stays
    # None (UNKNOWN), never 0.
    long_fee_bps: Optional[float] = None
    short_fee_bps: Optional[float] = None


@dataclass(frozen=True)
class DividendView:
    """Everything one evaluation may see; seq-carrying pools filter by cursor."""
    cursor_seq: int
    revisions: tuple[EventRevision, ...] = ()
    leg_rules: tuple[LegRule, ...] = ()
    admissions: tuple[AdmissionEvidence, ...] = ()
    clocks: tuple[LegClock, ...] = ()
    quotes: tuple[LegQuote, ...] = ()
    scenarios: tuple[PairScenario, ...] = ()
    reference_prices: Mapping[str, float] = field(default_factory=dict)
    # Optional per-symbol receive seq for reference prices (review P2-4):
    # a price whose seq is beyond the cursor is invisible (UNKNOWN allocation).
    reference_price_seqs: Mapping[str, int] = field(default_factory=dict)
    gate_strategies: tuple[str, ...] = ()   # caller-supplied (§3); empty = no gate windows
    recording_plan: Optional[RecordingPlan] = None
    # Evidence-pack records that could not be attached (ticket 07 review P2):
    # surfaced in health reasons, never silently dropped.
    unapplied_evidence: tuple[str, ...] = ()


# --- outputs ---------------------------------------------------------------------

@dataclass(frozen=True)
class DataHealth:
    status: str                       # OK | DEGRADED | INCOMPLETE
    reasons: tuple[str, ...]
    coverage_gaps: tuple[CoverageGap, ...]
    missing_market_ids: tuple[str, ...]
    degraded_score_count: int


@dataclass(frozen=True)
class PairScore:
    event_id: str
    revision_id: str
    security_id: str
    long_market_id: str
    short_market_id: str
    tier_usd: float
    stage: str                        # FINAL | ESTIMATE | OBSERVE
    evidence_level: str
    reasons: tuple[str, ...]          # failed conditions retained in full
    capacity: TierCapacity
    breakdown: Optional[ScoreBreakdown]
    deadline: Optional[EffectiveDeadline]
    seconds_left: int
    base_yield: Optional[float]
    stress_per_share: Optional[float]
    stress_yield: Optional[float]
    eligible_for_continuity: bool     # valid FINAL-stage sample for the tracker
    estimate_eligible: bool           # valid ESTIMATE-stage hint (separate path)
    degraded: bool
    evaluated_ts: int
    cursor_seq: int
    config_version: str
    received_seqs: tuple[int, int]
    rule_seqs: tuple[int, int]
    scenario_seq: Optional[int]
    source_refs: tuple[str, ...]
    distribution_amount_per_share: Optional[float]


@dataclass(frozen=True)
class AlertTransition:
    kind: str                         # FINAL_OPPORTUNITY | ESTIMATE_OPPORTUNITY | INVALIDATED
    event_id: str
    revision_id: str
    long_market_id: str
    short_market_id: str
    tier_usd: float
    ts: int
    consecutive_valid: int
    reasons: tuple[str, ...]
    evidence_level: str
    config_version: str
    received_seqs: tuple[int, int]


@dataclass(frozen=True)
class EvaluationResult:
    evaluated_ts: int
    cursor_seq: int
    config_version: str
    events: tuple[EventListRecord, ...]
    recording_plan: Optional[RecordingPlan]
    scores: tuple[PairScore, ...]
    gate_windows: tuple[NoOpenWindow, ...]
    health: DataHealth
    alerts: tuple[AlertTransition, ...] = ()


# --- visibility helpers (filter BEFORE any join) ----------------------------------

def _visible_revisions(view: DividendView, now_ts: int) -> tuple[EventRevision, ...]:
    return tuple(r for r in view.revisions
                 if r.received_seq <= view.cursor_seq and r.received_ts <= now_ts)


def _visible_rules(view: DividendView, now_ts: int) -> tuple[LegRule, ...]:
    return tuple(r for r in view.leg_rules
                 if r.received_seq <= view.cursor_seq and r.received_ts <= now_ts)


def _latest_quote(view: DividendView, market_id: str) -> Optional[LegQuote]:
    cand = [q for q in view.quotes
            if q.market_id == market_id and q.received_seq <= view.cursor_seq]
    if not cand:
        return None
    return max(cand, key=lambda q: (q.received_seq, q.received_ts_ms))


def _latest_rule(rules: Sequence[LegRule], event_id: str,
                 market_id: str) -> Optional[LegRule]:
    cand = [r for r in rules if r.event_id == event_id and r.native_id == market_id]
    if not cand:
        return None
    return max(cand, key=lambda r: (r.received_seq, r.received_ts))


def _latest_scenario(view: DividendView, event_id: str, long_id: str,
                     short_id: str) -> Optional[PairScenario]:
    cand = [s for s in view.scenarios
            if s.event_id == event_id and s.long_market_id == long_id
            and s.short_market_id == short_id
            and s.received_seq <= view.cursor_seq]
    if not cand:
        return None
    return max(cand, key=lambda s: s.received_seq)


def _visible_admissions(view: DividendView) -> tuple[AdmissionEvidence, ...]:
    return tuple(a for a in view.admissions if a.received_seq <= view.cursor_seq)


def _visible_clocks(view: DividendView) -> tuple[LegClock, ...]:
    return tuple(c for c in view.clocks if c.received_seq <= view.cursor_seq)


def _latest_clock(view: DividendView, event_id: str,
                  market_id: str) -> Optional[LegClock]:
    for c in _visible_clocks(view):
        if c.event_id == event_id and c.market_id == market_id:
            return c
    return None


def _stage_and_amount(event: DividendEvent) -> tuple[str, Optional[float], Optional[int], tuple[tuple[str, Optional[float]], ...]]:
    """(stage, total amount, final-arrival ts, per-kind amounts).

    Per-kind amounts feed per-component-kind compensation downstream
    (review P1-3): kinds are never collapsed before leg rules apply.
    """
    if event.status == "CANCELLED" or not event.components:
        return STAGE_OBSERVE, None, None, ()
    by_kind: dict[str, list] = {}
    for c in event.components:
        by_kind.setdefault(c.kind, []).append(c)
    total = 0.0
    all_final = True
    final_ts: Optional[int] = None
    kind_amounts: list[tuple[str, Optional[float]]] = []
    for kind in sorted(by_kind):
        states = by_kind[kind]
        if all(s.status == "CANCELLED" for s in states):
            continue
        finals = [s for s in states if s.status == "FINAL" and s.point_amount is not None]
        zeros = [s for s in states if s.status == "ZERO_CONFIRMED"]
        if finals:
            kind_amounts.append((kind, finals[0].point_amount))
            total += finals[0].point_amount  # type: ignore[operator]
            fin_ts = max(s.received_ts for s in states if s.status == "FINAL")
            final_ts = fin_ts if final_ts is None else max(final_ts, fin_ts)
            continue
        if zeros and len(zeros) == len(states):
            kind_amounts.append((kind, 0.0))
            total += 0.0
            continue
        all_final = False
        lows = [s.amount_low for s in states if s.amount_low is not None]
        if not lows:
            kind_amounts.append((kind, None))
            return (STAGE_ESTIMATE if not all_final else STAGE_FINAL), None, final_ts, tuple(kind_amounts)
        kind_amounts.append((kind, min(lows)))
        total += min(lows)
    if all(s.status in ("FINAL", "ZERO_CONFIRMED", "CANCELLED") for s in event.components):
        all_final = True
    if event.status == "ZERO_CONFIRMED":
        return STAGE_FINAL, 0.0, final_ts, tuple(kind_amounts)
    return (STAGE_FINAL if all_final else STAGE_ESTIMATE), total, final_ts, tuple(kind_amounts)


def _deadline(view: DividendView, event: DividendEvent, long_id: str, short_id: str,
              *, now_ts: int, cfg: DividendConfig,
              final_arrival_ts: Optional[int]) -> Optional[EffectiveDeadline]:
    a = _latest_clock(view, event.event_id, long_id)
    b = _latest_clock(view, event.event_id, short_id)
    if a is None or b is None:
        return None
    wins = a.eligible + b.eligible + a.increase_banned + b.increase_banned
    if not wins:
        horizon_start, horizon_end = now_ts, now_ts
    else:
        horizon_start = min(w.start_ts for w in wins)
        horizon_end = max(w.end_ts for w in wins)
    return effective_deadline(
        a, b, evaluated_ts=now_ts, horizon_start=horizon_start,
        horizon_end=horizon_end, safety_margin_sec=cfg.safety_margin_sec,
        final_arrival_ts=final_arrival_ts)


def _gate_windows(view: DividendView, events: Sequence[EventListRecord],
                  merged: Mapping[str, DividendEvent], *,
                  now_ts: int) -> tuple[NoOpenWindow, ...]:
    out: list[NoOpenWindow] = []
    for rec in events:
        if not rec.gate_applicable:
            continue
        event = merged.get(rec.event_id)
        clocks = [c for c in _visible_clocks(view) if c.event_id == rec.event_id]
        intervals = [w for c in clocks
                     for w in c.eligible + c.increase_banned + c.halted]
        if intervals:
            start = min(w.start_ts for w in intervals)
            end = max(w.end_ts for w in intervals)
        elif rec.ex_date is not None:
            start = local_midnight_ts(rec.prev_trading_day or rec.ex_date,
                                      rec.tz_name)
            end = local_midnight_ts(rec.ex_date + dt.timedelta(days=1), rec.tz_name)
        elif event is not None:
            start = end = event.latest_received_ts
        else:
            start = end = now_ts
        if now_ts >= end and end > start:
            reason = "calendar_expired"
        elif "no_admitted_pair" in rec.reasons:
            reason = "dividend_event_no_pair"
        elif rec.status == "ZERO_CONFIRMED":
            reason = "zero_confirmed_event"
        else:
            reason = "dividend_event_window"
        for strategy in view.gate_strategies:
            out.append(NoOpenWindow(
                symbol=rec.security_id, strategy=strategy, start_ts=start,
                end_ts=end, reason=reason, event_id=rec.event_id,
                evidence_level=rec.evidence_level))
    return tuple(sorted(out, key=lambda w: (w.symbol, w.strategy, w.start_ts,
                                            w.event_id)))


def _score_sort_key(s: PairScore) -> tuple:
    def neg(v: Optional[float]) -> float:
        return -v if v is not None else float("inf")
    return (_EVIDENCE_RANK.get(s.evidence_level, 3), s.tier_usd,
            neg(s.stress_yield), neg(s.base_yield), s.seconds_left,
            s.event_id, s.long_market_id, s.short_market_id)


# --- the pure evaluator -------------------------------------------------------------

def evaluate(now_ts: int, view: DividendView, cfg: Optional[DividendConfig] = None) -> EvaluationResult:
    """Score every admitted ordered pair x tier from inputs visible at the cursor.

    Pure: same (now_ts, view, cfg) always yields the same records, and no
    record carries any callable or write action (T10). Alerts are stateful
    and belong to `AlertTracker`; `evaluate_with_alerts` composes the two.
    """
    config = cfg or DividendConfig()
    cursor = view.cursor_seq
    revisions = _visible_revisions(view, now_ts)
    rules = _visible_rules(view, now_ts)
    admissions = _visible_admissions(view)
    visible_prices = {k: v for k, v in view.reference_prices.items()
                      if view.reference_price_seqs.get(k, 0) <= cursor}
    events = event_list(revisions, rules, admissions, as_of_ts=now_ts,
                        up_to_seq=cursor, cfg=config,
                        reference_prices=visible_prices)
    merged = {e.event_id: e for e in merge_events(
        revisions, as_of_ts=now_ts, up_to_seq=cursor)}

    scores: list[PairScore] = []
    missing_markets: set[str] = set()
    for rec in events:
        event = merged[rec.event_id]
        stage, amount, final_ts, kind_amounts = _stage_and_amount(event)
        pool = [a for a in admissions
                if (a.security_id or "").strip().upper() == rec.security_id]
        for long_adm in pool:
            for short_adm in pool:
                if long_adm.market_id == short_adm.market_id:
                    continue
                long_rule = _latest_rule(rules, rec.event_id, long_adm.market_id)
                short_rule = _latest_rule(rules, rec.event_id, short_adm.market_id)
                long_q = _latest_quote(view, long_adm.market_id)
                short_q = _latest_quote(view, short_adm.market_id)
                if long_q is None:
                    missing_markets.add(long_adm.market_id)
                if short_q is None:
                    missing_markets.add(short_adm.market_id)
                long_clock = _latest_clock(view, rec.event_id, long_adm.market_id)
                short_clock = _latest_clock(view, rec.event_id, short_adm.market_id)
                deadline = None
                if long_clock is not None and short_clock is not None:
                    deadline = _deadline(view, event, long_adm.market_id,
                                         short_adm.market_id, now_ts=now_ts,
                                         cfg=config,
                                         final_arrival_ts=final_ts if stage == STAGE_FINAL else None)
                scen = _latest_scenario(view, rec.event_id, long_adm.market_id,
                                        short_adm.market_id)
                caps = tier_capacities(
                    long_q, short_q, long_adm, short_adm, evaluated_ts=now_ts,
                    cfg=config,
                    clocks=(long_clock, short_clock))
                for cap in caps:
                    reasons: list[str] = []
                    blockers: list[str] = []
                    if stage != STAGE_FINAL:
                        blockers.append(f"stage_not_final:{stage}")
                    if event.status == "CANCELLED":
                        blockers.append("event_cancelled")
                    if rec.evidence_level != "VERIFIED" and stage == STAGE_FINAL:
                        blockers.append(f"event_evidence_not_verified:{rec.evidence_level}")
                    if long_rule is None or short_rule is None:
                        blockers.append("leg_rule_unknown")
                    if scen is None:
                        blockers.append("scenario_unknown")
                    if deadline is None:
                        blockers.append("deadline_unknown")
                    elif not deadline.openable or now_ts >= (deadline.effective_deadline_ts or 0):
                        blockers.append(f"deadline_not_openable:{deadline.reason}")
                    if not cap.passed:
                        blockers.append(f"capacity:{cap.reason}")
                        reasons.extend(cap.reasons)
                    degraded = not cap.passed and (
                        cap.degraded_matched_qty > cap.matched_qty
                        or cap.reason in ("DEPTH_UNKNOWN", None) and cap.matched_qty == 0.0)
                    if cap.touch_band_risk:
                        reasons.append("touch_band_risk")
                    if cap.hl_fast_undeclared:
                        reasons.extend(r for r in cap.reasons
                                       if "hl_fast_levels_undeclared" in r)

                    breakdown: Optional[ScoreBreakdown] = None
                    if (long_rule is not None and short_rule is not None
                            and scen is not None and cap.long_vwap is not None
                            and cap.short_vwap is not None):
                        exit_w = exit_walk(long_q, short_q, long_adm, short_adm,  # type: ignore[arg-type]
                                           qty=cap.target_qty if cap.passed else cap.matched_qty,
                                           evaluated_ts=now_ts, cfg=config)
                        entry_ts = now_ts

                        def _fee(explicit: Optional[float], bps: Optional[float],
                                 vwap: Optional[float]) -> Optional[float]:
                            if explicit is not None:
                                return explicit
                            if bps is None or vwap is None:
                                return None
                            return vwap * bps / 10_000.0

                        long_open_fee = _fee(scen.long_open_fee, scen.long_fee_bps,
                                             cap.long_vwap)
                        short_open_fee = _fee(scen.short_open_fee, scen.short_fee_bps,
                                              cap.short_vwap)
                        long_exit_fee = _fee(scen.long_exit_fee, scen.long_fee_bps,
                                             exit_w.long_vwap if exit_w.passed else None)
                        short_exit_fee = _fee(scen.short_exit_fee, scen.short_fee_bps,
                                              exit_w.short_vwap if exit_w.passed else None)
                        inp = RoundTripInputs(
                            long_entry_vwap=cap.long_vwap,
                            short_entry_vwap=cap.short_vwap,
                            long_open_fee=long_open_fee,
                            short_open_fee=short_open_fee,
                            long_exit_vwap=exit_w.long_vwap if exit_w.passed else None,
                            short_exit_vwap=exit_w.short_vwap if exit_w.passed else None,
                            long_exit_fee=long_exit_fee,
                            short_exit_fee=short_exit_fee,
                            other_incremental_costs=scen.other_incremental_costs,
                            distribution_amount_per_share=amount,
                            component_amounts=kind_amounts,
                            long_rule=long_rule, short_rule=short_rule,
                            as_of_ts=now_ts,
                            long_specials=scen.long_specials,
                            short_specials=scen.short_specials,
                            long_funding_points=scen.long_funding_points,
                            short_funding_points=scen.short_funding_points,
                            entry_ts=entry_ts,
                            expected_exit_ts=scen.expected_exit_ts,
                            delayed_exit_ts=scen.delayed_exit_ts,
                            exit_evidence=scen.exit_evidence,
                            tier_usd=cap.tier_usd,
                            matched_qty=cap.matched_qty,
                            stress=scen.stress,
                            margin_inputs=scen.margin_inputs)
                        breakdown = round_trip_breakdown(inp, cfg=config)
                        if not cap.passed:
                            breakdown = dataclasses.replace(
                                breakdown, upgradeable=False, degraded=True,
                                evidence_level="DEGRADED",
                                reasons=breakdown.reasons + ("capacity_not_passed",))
                            degraded = True
                        if breakdown.yield_on_long_vwap is None or breakdown.yield_on_long_vwap < config.min_base_yield:
                            blockers.append("base_yield_below_floor")
                        if breakdown.stress_per_share is None or breakdown.stress_per_share <= config.min_stress_per_share:
                            blockers.append("stress_not_positive")
                        if breakdown.degraded:
                            degraded = True
                            blockers.append("cashflow_degraded")
                        reasons.extend(breakdown.reasons)
                    else:
                        blockers.append("cashflow_unknown")
                        degraded = True

                    reasons.extend(blockers)
                    eligible = (stage == STAGE_FINAL and cap.passed
                                and deadline is not None and deadline.openable
                                and now_ts < (deadline.effective_deadline_ts or 0)
                                and breakdown is not None and breakdown.upgradeable
                                and not degraded and not blockers)
                    estimate_eligible = (stage == STAGE_ESTIMATE and cap.passed
                                         and deadline is not None and deadline.openable
                                         and breakdown is not None
                                         and breakdown.round_trip_per_share is not None
                                         and not breakdown.degraded
                                         and breakdown.yield_on_long_vwap is not None
                                         and breakdown.yield_on_long_vwap >= config.min_base_yield
                                         and breakdown.stress_per_share is not None
                                         and breakdown.stress_per_share > config.min_stress_per_share)
                    if eligible or estimate_eligible:
                        evidence = "VERIFIED" if eligible else rec.evidence_level
                    elif degraded:
                        evidence = "DEGRADED"
                    elif rec.evidence_level == UNKNOWN:
                        evidence = UNKNOWN
                    else:
                        evidence = "REPORTED"
                    long_px = cap.long_vwap
                    stress_yield = (breakdown.stress_per_share / long_px
                                    if breakdown is not None and breakdown.stress_per_share is not None
                                    and long_px else None)
                    refs = tuple(dict.fromkeys(
                        list(rec.source_refs)
                        + [r.source_ref for r in (long_rule, short_rule) if r is not None]
                        + ([scen.source_ref] if scen is not None and scen.source_ref else [])))
                    scores.append(PairScore(
                        event_id=rec.event_id, revision_id=rec.revision_id,
                        security_id=rec.security_id,
                        long_market_id=long_adm.market_id,
                        short_market_id=short_adm.market_id,
                        tier_usd=cap.tier_usd, stage=stage,
                        evidence_level=evidence,
                        reasons=tuple(dict.fromkeys(reasons)),
                        capacity=cap, breakdown=breakdown, deadline=deadline,
                        seconds_left=deadline.seconds_left if deadline else 0,
                        base_yield=breakdown.yield_on_long_vwap if breakdown else None,
                        stress_per_share=breakdown.stress_per_share if breakdown else None,
                        stress_yield=stress_yield,
                        eligible_for_continuity=bool(eligible),
                        estimate_eligible=bool(estimate_eligible),
                        degraded=bool(degraded),
                        evaluated_ts=now_ts, cursor_seq=cursor,
                        config_version=config.version,
                        received_seqs=cap.received_seqs,
                        rule_seqs=(long_rule.received_seq if long_rule else -1,
                                   short_rule.received_seq if short_rule else -1),
                        scenario_seq=scen.received_seq if scen else None,
                        source_refs=refs,
                        distribution_amount_per_share=amount))

    scores_t = tuple(sorted(scores, key=_score_sort_key))
    gaps: list[CoverageGap] = []
    for market in sorted(missing_markets):
        ev = next((r.event_id for r in events
                   if market in {a.market_id for a in pool_for(view, r)}), "")
        gaps.append(CoverageGap("MISSING_MARKET", market, ev, now_ts, now_ts,
                                "no_visible_quote"))
    if view.recording_plan is not None:
        for m in view.recording_plan.missing_market_ids:
            if m not in missing_markets:
                missing_markets.add(m)
        gaps.extend(view.recording_plan.gaps)
    health_reasons: list[str] = []
    health_reasons.extend(f"evidence_unapplied:{r}" for r in view.unapplied_evidence)
    if missing_markets:
        health_reasons.extend(f"missing_quote:{m}" for m in sorted(missing_markets))
    degraded_count = sum(1 for s in scores_t if s.degraded)
    if degraded_count:
        health_reasons.append(f"degraded_scores:{degraded_count}")
    status = "INCOMPLETE" if missing_markets else ("DEGRADED" if degraded_count else "OK")
    health = DataHealth(status=status, reasons=tuple(health_reasons),
                        coverage_gaps=tuple(gaps),
                        missing_market_ids=tuple(sorted(missing_markets)),
                        degraded_score_count=degraded_count)
    return EvaluationResult(
        evaluated_ts=now_ts, cursor_seq=cursor, config_version=config.version,
        events=events, recording_plan=view.recording_plan, scores=scores_t,
        gate_windows=_gate_windows(view, events, merged, now_ts=now_ts),
        health=health)


def pool_for(view: DividendView, rec: EventListRecord) -> tuple[AdmissionEvidence, ...]:
    return tuple(a for a in _visible_admissions(view)
                 if (a.security_id or "").strip().upper() == rec.security_id)


# --- alert state machine ------------------------------------------------------------

@dataclass
class _KeyState:
    count: int = 0
    last_valid_ts: Optional[int] = None
    last_seqs: Optional[tuple[int, int]] = None
    fingerprint: Optional[tuple] = None
    alerted_final: bool = False
    alerted_estimate: bool = False


def make_key_state(count: int = 0, last_valid_ts: Optional[int] = None,
                   last_seqs: Optional[tuple[int, int]] = None,
                   fingerprint: Optional[tuple] = None,
                   alerted_final: bool = False,
                   alerted_estimate: bool = False) -> _KeyState:
    """Public constructor for persisted per-key alert state (ticket 06 CLI
    state restore); callers never touch the private _KeyState directly."""
    return _KeyState(count=count, last_valid_ts=last_valid_ts,
                     last_seqs=last_seqs, fingerprint=fingerprint,
                     alerted_final=alerted_final,
                     alerted_estimate=alerted_estimate)


@dataclass(frozen=True)
class AlertState:
    """Explicit, serialisable continuity evidence (restart recovery contract).

    Persist this between beats; restore via `AlertTracker.from_snapshot`.
    A restart that cannot produce a snapshot starts a fresh tracker and
    re-confirms from zero samples — there is no implicit recovery.
    """
    entries: tuple[tuple[tuple, _KeyState], ...]
    seen_evals: tuple[tuple[int, int], ...]


class AlertTracker:
    """3-consecutive-valid-sample upgrade with spec §6 reset conditions."""

    def __init__(self, cfg: Optional[DividendConfig] = None) -> None:
        self._cfg = cfg or DividendConfig()
        self._state: dict[tuple, _KeyState] = {}
        self._seen: set[tuple[int, int]] = set()

    @classmethod
    def from_snapshot(cls, state: AlertState,
                      cfg: Optional[DividendConfig] = None) -> "AlertTracker":
        tr = cls(cfg)
        tr._state = {k: dataclasses.replace(v) for k, v in state.entries}
        tr._seen = set(state.seen_evals)
        return tr

    def snapshot(self) -> AlertState:
        return AlertState(
            entries=tuple(sorted(((k, dataclasses.replace(v))
                                   for k, v in self._state.items()),
                                  key=lambda kv: str(kv[0]))),
            seen_evals=tuple(sorted(self._seen)))

    def observe(self, result: EvaluationResult) -> tuple[AlertTransition, ...]:
        eval_key = (result.evaluated_ts, result.cursor_seq)
        if eval_key in self._seen:
            return ()  # duplicate delivery / replay of this beat: idempotent
        self._seen.add(eval_key)
        cfg = self._cfg
        now = result.evaluated_ts
        transitions: list[AlertTransition] = []
        present: set[tuple] = set()

        def transition(kind: str, s: PairScore, reasons: Sequence[str],
                       count: int) -> AlertTransition:
            return AlertTransition(
                kind=kind, event_id=s.event_id, revision_id=s.revision_id,
                long_market_id=s.long_market_id,
                short_market_id=s.short_market_id, tier_usd=s.tier_usd, ts=now,
                consecutive_valid=count, reasons=tuple(reasons),
                evidence_level=s.evidence_level,
                config_version=result.config_version,
                received_seqs=s.received_seqs)

        for s in result.scores:
            key = (s.event_id, s.revision_id, s.long_market_id,
                   s.short_market_id, s.tier_usd)
            present.add(key)
            st = self._state.setdefault(key, _KeyState())
            fingerprint = (s.rule_seqs, s.scenario_seq)
            if st.fingerprint is not None and fingerprint != st.fingerprint:
                if st.alerted_final or st.alerted_estimate:
                    transitions.append(transition(
                        ALERT_INVALIDATED, s,
                        ("rule_or_scenario_changed",) + s.reasons, st.count))
                st.count = 0
                st.last_valid_ts = None
                st.last_seqs = None
                st.alerted_final = False
                st.alerted_estimate = False
            st.fingerprint = fingerprint

            if s.eligible_for_continuity:
                if st.last_seqs is not None and s.received_seqs == st.last_seqs \
                        and st.last_valid_ts is not None and now > st.last_valid_ts:
                    # Later tick reusing the same quotes: stale beat, recount.
                    if st.alerted_final:
                        transitions.append(transition(
                            ALERT_INVALIDATED, s,
                            ("stale_duplicate_quote",) + s.reasons, st.count))
                    st.alerted_final = False
                    st.count = 0
                    st.last_valid_ts = None
                    st.last_seqs = None
                    continue
                if st.last_valid_ts is not None \
                        and now - st.last_valid_ts > cfg.alert_cadence_sec:
                    st.count = 0  # skipped beat
                    st.last_valid_ts = None
                st.count += 1
                st.last_valid_ts = now
                st.last_seqs = s.received_seqs
                if st.count >= cfg.alert_confirm_samples and not st.alerted_final:
                    st.alerted_final = True
                    transitions.append(transition(
                        ALERT_FINAL, s, ("three_consecutive_valid_samples",), st.count))
            elif s.stage == STAGE_ESTIMATE and s.estimate_eligible:
                st.count = 0
                st.last_valid_ts = None
                st.last_seqs = None
                if st.alerted_final:  # stage regressed from final
                    transitions.append(transition(
                        ALERT_INVALIDATED, s, ("stage_not_final",) + s.reasons, 0))
                    st.alerted_final = False
                if not st.alerted_estimate:
                    st.alerted_estimate = True
                    transitions.append(transition(
                        ALERT_ESTIMATE, s, ("estimate_stage_hint",), 0))
            else:
                was = st.alerted_final or st.alerted_estimate
                st.count = 0
                st.last_valid_ts = None
                st.last_seqs = None
                st.alerted_final = False
                st.alerted_estimate = False
                if was:
                    transitions.append(transition(
                        ALERT_INVALIDATED, s, s.reasons, 0))

        # Alerted keys now absent (revision replaced, event gone): revoke now.
        for key in sorted(set(self._state) - present, key=str):
            st = self._state[key]
            if st.alerted_final or st.alerted_estimate:
                ev, rev, long_id, short_id, tier = key
                transitions.append(AlertTransition(
                    kind=ALERT_INVALIDATED, event_id=ev, revision_id=rev,
                    long_market_id=long_id, short_market_id=short_id,
                    tier_usd=float(tier), ts=now, consecutive_valid=0,
                    reasons=("score_absent_revision_or_event_changed",),
                    evidence_level=UNKNOWN, config_version=result.config_version,
                    received_seqs=(-1, -1)))
                st.alerted_final = False
                st.alerted_estimate = False
                st.count = 0
                st.last_valid_ts = None
                st.last_seqs = None
        return tuple(transitions)


def evaluate_with_alerts(now_ts: int, view: DividendView,
                         cfg: Optional[DividendConfig],
                         tracker: AlertTracker) -> EvaluationResult:
    """Online path: pure evaluate, then the alert state machine consumes it."""
    result = evaluate(now_ts, view, cfg)
    return dataclasses.replace(result, alerts=tracker.observe(result))


# --- replay driver ------------------------------------------------------------------

@dataclass(frozen=True)
class ReplayStep:
    now_ts: int
    view: DividendView


@dataclass(frozen=True)
class ReplayOutcome:
    results: tuple[EvaluationResult, ...]
    all_transitions: tuple[AlertTransition, ...]


def replay(steps: Sequence[ReplayStep], cfg: Optional[DividendConfig] = None,
           tracker: Optional[AlertTracker] = None) -> ReplayOutcome:
    """Feed ordered steps (by received_seq cursor) through evaluate+alerts.

    This is the same path as `evaluate_with_alerts`, so online and replay
    outputs are identical by construction (T11); no warmup, no future rows:
    each step's view filters by its own cursor inside `evaluate`.
    """
    config = cfg or DividendConfig()
    tr = tracker or AlertTracker(config)
    results = tuple(evaluate_with_alerts(s.now_ts, s.view, config, tr) for s in steps)
    all_t = tuple(t for r in results for t in r.alerts)
    return ReplayOutcome(results=results, all_transitions=all_t)


@dataclass(frozen=True)
class TierStats:
    tier_usd: float
    total: int
    capacity_passed: int
    eligible: int


@dataclass(frozen=True)
class ReplaySummary:
    total_steps: int
    tier_stats: tuple[TierStats, ...]
    rejection_reasons: tuple[tuple[str, int], ...]
    undecidable_ts: tuple[int, ...]
    first_evaluation_ts: Optional[int]
    lead_time_sec: Optional[int]   # first sighting -> earliest effective deadline


def replay_report(results: Sequence[EvaluationResult]) -> ReplaySummary:
    """Aggregate coverage/rejection/lead-time facts from replay results."""
    tiers: dict[float, list[int]] = {}
    reasons: dict[str, int] = {}
    undecidable: list[int] = []
    first_ts = results[0].evaluated_ts if results else None
    deadlines: list[int] = []
    for r in results:
        if r.health.status != "OK":
            undecidable.append(r.evaluated_ts)
        for s in r.scores:
            if s.deadline is not None and s.deadline.effective_deadline_ts is not None \
                    and s.deadline.effective_deadline_ts > r.evaluated_ts:
                deadlines.append(s.deadline.effective_deadline_ts)
            bucket = tiers.setdefault(s.tier_usd, [0, 0, 0])
            bucket[0] += 1
            if s.capacity.passed:
                bucket[1] += 1
            if s.eligible_for_continuity:
                bucket[2] += 1
            for reason in s.capacity.reasons:
                reasons[reason] = reasons.get(reason, 0) + 1
            if not s.capacity.passed and s.capacity.reason:
                reasons[s.capacity.reason] = reasons.get(s.capacity.reason, 0) + 1
            for reason in s.reasons:
                if reason.startswith(("capacity:", "deadline", "stage_", "cashflow", "base_yield", "stress_")):
                    reasons[reason] = reasons.get(reason, 0) + 1
    stats = tuple(TierStats(t, *tiers[t]) for t in sorted(tiers))
    lead = (min(deadlines) - first_ts) if (deadlines and first_ts is not None) else None
    return ReplaySummary(
        total_steps=len(results), tier_stats=stats,
        rejection_reasons=tuple(sorted(reasons.items())),
        undecidable_ts=tuple(undecidable), first_evaluation_ts=first_ts,
        lead_time_sec=lead)


# --- human-readable summary (spec §1 面向人工的摘要) ----------------------------------

def _fmt(value: Optional[float]) -> str:
    return UNKNOWN if value is None else f"{value:.6g}"


def format_human_summary(result: EvaluationResult) -> str:
    """Pure one-line-per-score rendering of an evaluation for a human reader.

    Each score leads with symbol, long/short venues, tier, matched quantity
    and both leg notionals, base/stress yields, the effective deadline with
    seconds left, and the top reasons — every machine record stays available
    on the EvaluationResult itself. UNKNOWN yields/deadlines stay explicit.
    """
    lines = [f"evaluated_ts={result.evaluated_ts} cursor_seq={result.cursor_seq} "
             f"config={result.config_version[:12]} health={result.health.status}"]
    for s in result.scores:
        cap = s.capacity
        long_notional = (cap.matched_qty * cap.long_vwap
                         if cap.long_vwap is not None else None)
        short_notional = (cap.matched_qty * cap.short_vwap
                          if cap.short_vwap is not None else None)
        deadline_ts = s.deadline.effective_deadline_ts if s.deadline else None
        top = ";".join(s.reasons[:3]) if s.reasons else "-"
        lines.append(
            f"{s.security_id} long={s.long_market_id} short={s.short_market_id} "
            f"tier_usd={_fmt(s.tier_usd)} matched_qty={_fmt(cap.matched_qty)} "
            f"long_notional={_fmt(long_notional)} short_notional={_fmt(short_notional)} "
            f"base_yield={_fmt(s.base_yield)} stress_yield={_fmt(s.stress_yield)} "
            f"effective_deadline={UNKNOWN if deadline_ts is None else deadline_ts} "
            f"seconds_left={s.seconds_left} stage={s.stage} revision={s.revision_id} "
            f"evidence={s.evidence_level} reasons={top}")
    return "\n".join(lines) + "\n"
