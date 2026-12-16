"""Dividend scanner ticket 04 (funding): round-trip cashflows + stress (spec §5).

Pure arithmetic, no I/O. Per underlying share, in one quote currency, cash
inflows positive, costs positive-then-subtracted (spec §5 table verbatim):
open net spread, net compensation, regular funding net, expected exit spread,
other incremental costs, round-trip net, yield on long entry VWAP.

Honesty rules (do NOT copy gate.round_funding / xgate.funding shortcuts):
- UNKNOWN is explicit None everywhere — a missing fee, FX rate, funding rate
  or distribution amount never becomes a silent 0. Only an explicitly supplied
  0 counts as zero.
- Special funding enters ONLY net compensation and is deduped by
  (venue, kind, settlement_id); regular settlements are a separate list, so a
  same-second regular settlement (even sharing the id string) survives.
- Net compensation consumes ticket 02's `net_compensation` (rule-based
  entitlement difference) and adds deduped signed special-funding cash.
- Regular funding is enumerated per settlement point inside the holding
  window — including variable-frequency points and points crossed only when
  unlock is delayed. Historical cumulative rates are never a future cap: each
  point carries its own predicted rate, mark, source and limits.
- Missing/unreliable exit evidence degrades the whole breakdown.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

from entropy_arb.cross.dividend_events import (
    UNKNOWN,
    DividendConfig,
    LegRule,
    net_compensation,
)

KIND_REGULAR = "REGULAR"
KIND_SPECIAL = "SPECIAL"
SCENARIO_LONG_UNDERCOMPENSATED = "LONG_UNDERCOMPENSATED"
SCENARIO_SHORT_OVERCHARGED = "SHORT_OVERCHARGED"
SCENARIO_DELAYED_UNLOCK = "DELAYED_UNLOCK"
SCENARIO_EXIT_WORSENING = "EXIT_SPREAD_WORSENING"


def _check_amount(value: Optional[float], name: str) -> None:
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value!r}")


def _check_cost(value: Optional[float], name: str) -> None:
    _check_amount(value, name)
    if value is not None and value < 0:
        raise ValueError(f"{name} is a cost and must be >= 0, got {value!r}")


# --- funding points -------------------------------------------------------------

@dataclass(frozen=True)
class FundingPoint:
    """One predicted/observed REGULAR settlement for one leg position.

    Signed cash per underlying share received by the holder:
        cash = -side * rate * mark_price * fx_to_quote
    (positive rate: longs pay, shorts receive). `rate`/`mark_price` None is
    UNKNOWN. `fx_to_quote` None means the point currency already is the quote
    currency; a foreign point without FX stays UNKNOWN, never 1.0 silently.
    """
    venue: str
    market_id: str
    settlement_ts: Optional[int]  # None == UNKNOWN instant (never a fake 0)
    side: int                       # +1 long leg, -1 short leg
    rate: Optional[float]
    mark_price: Optional[float]
    kind: str = KIND_REGULAR
    settlement_id: str = ""
    currency: str = "USD"
    fx_to_quote: Optional[float] = None
    source_ref: str = ""
    rate_limit: Optional[float] = None   # venue cap on |rate|, when published

    def __post_init__(self) -> None:
        if self.side not in (+1, -1):
            raise ValueError(f"side must be +1/-1, got {self.side!r}")
        _check_amount(self.rate, "rate")
        if self.mark_price is not None and self.mark_price <= 0:
            raise ValueError(f"mark_price must be > 0, got {self.mark_price!r}")
        _check_amount(self.fx_to_quote, "fx_to_quote")
        if self.fx_to_quote is not None and self.fx_to_quote <= 0:
            raise ValueError("fx_to_quote must be > 0")

    def cash_per_share(self, quote_currency: str = "USD") -> Optional[float]:
        if self.rate is None or self.mark_price is None:
            return None
        if self.currency != quote_currency:
            if self.fx_to_quote is None:
                return None
            fx = self.fx_to_quote
        else:
            fx = self.fx_to_quote if self.fx_to_quote is not None else 1.0
        return -self.side * self.rate * self.mark_price * fx


@dataclass(frozen=True)
class SpecialFundingEntry:
    """One special-funding cash row for one leg; amount signed per share.

    Enters net compensation ONLY. Deduped by (venue, kind, settlement_id):
    replays of the same ledger row change nothing.
    """
    venue: str
    settlement_id: str
    amount_per_share: Optional[float]     # signed cash to the leg holder; None UNKNOWN
    kind: str = KIND_SPECIAL
    market_id: str = ""
    settlement_ts: Optional[int] = None

    def __post_init__(self) -> None:
        if self.kind != KIND_SPECIAL:
            raise ValueError(f"special entry kind must be SPECIAL, got {self.kind!r}")
        if not self.settlement_id.strip():
            raise ValueError("special funding requires a settlement_id for dedup")
        _check_amount(self.amount_per_share, "amount_per_share")

    @property
    def dedup_key(self) -> tuple[str, str, str]:
        return (self.venue, self.kind, self.settlement_id)


def dedupe_special(entries: Sequence[SpecialFundingEntry]) -> tuple[SpecialFundingEntry, ...]:
    """First row per (venue, kind, settlement_id) wins; duplicates dropped."""
    seen: set[tuple[str, str, str]] = set()
    out: list[SpecialFundingEntry] = []
    for e in entries:
        if e.dedup_key not in seen:
            seen.add(e.dedup_key)
            out.append(e)
    return tuple(out)


def _special_net(entries: Sequence[SpecialFundingEntry]) -> Optional[float]:
    total = 0.0
    for e in dedupe_special(entries):
        if e.amount_per_share is None:
            return None
        total += e.amount_per_share
    return total


# --- regular funding net ---------------------------------------------------------

@dataclass(frozen=True)
class FundingNet:
    amount_per_share: Optional[float]        # None when any in-window point is UNKNOWN
    long_amount_per_share: Optional[float]
    short_amount_per_share: Optional[float]
    reasons: tuple[str, ...]


def _sum_points(points: Sequence[FundingPoint], quote_currency: str,
                lo: int, hi: int) -> tuple[Optional[float], tuple[str, ...]]:
    total = 0.0
    reasons: list[str] = []
    for p in points:
        if p.settlement_ts is None:
            # Unknown instant cannot be placed in (or out of) the window:
            # funding is UNKNOWN, never a silent zero / skipped point.
            reasons.append(f"funding_unknown:{p.market_id}@UNKNOWN")
            continue
        if not (lo <= p.settlement_ts < hi):
            continue
        cash = p.cash_per_share(quote_currency)
        if cash is None:
            reasons.append(f"funding_unknown:{p.market_id}@{p.settlement_ts}")
        else:
            total += cash
    return (None if reasons else total), tuple(reasons)


def regular_funding_net(long_points: Sequence[FundingPoint],
                        short_points: Sequence[FundingPoint], *,
                        entry_ts: int, exit_ts: int,
                        quote_currency: str = "USD") -> FundingNet:
    """Signed per-share regular funding over [entry_ts, exit_ts), per leg."""
    long_amt, long_reasons = _sum_points(long_points, quote_currency, entry_ts, exit_ts)
    short_amt, short_reasons = _sum_points(short_points, quote_currency, entry_ts, exit_ts)
    total = None if (long_amt is None or short_amt is None) else long_amt + short_amt
    return FundingNet(amount_per_share=total, long_amount_per_share=long_amt,
                      short_amount_per_share=short_amt,
                      reasons=long_reasons + short_reasons)


def extra_funding_between(long_points: Sequence[FundingPoint],
                          short_points: Sequence[FundingPoint],
                          base_exit_ts: int, delayed_exit_ts: int,
                          quote_currency: str = "USD") -> FundingNet:
    """Regular funding crossed ONLY by delaying exit to `delayed_exit_ts`."""
    return regular_funding_net(long_points, short_points, entry_ts=base_exit_ts,
                               exit_ts=delayed_exit_ts, quote_currency=quote_currency)


# --- exit evidence, stress, margin ------------------------------------------------

@dataclass(frozen=True)
class ExitEvidence:
    """Frozen basis for the expected exit spread; unreliable/absent degrades."""
    expected_exit_ts: Optional[int] = None
    basis: str = UNKNOWN      # SAME_SCALE_EXIT_BOOK | HISTORICAL_NORMAL | UNKNOWN
    reliable: bool = False
    source_ref: str = ""
    normal_range_low: Optional[float] = None    # expected-exit-spread range, per share
    normal_range_high: Optional[float] = None


@dataclass(frozen=True)
class StressAssumptions:
    """Explicit per-share stress magnitudes; None means 'cannot quantify'."""
    comp_shortfall_per_share: Optional[float] = None     # long leg receives less
    short_overcharge_per_share: Optional[float] = None   # short leg pays more
    exit_spread_worsening_per_share: Optional[float] = None

    def __post_init__(self) -> None:
        for name in ("comp_shortfall_per_share", "short_overcharge_per_share",
                     "exit_spread_worsening_per_share"):
            _check_cost(getattr(self, name), name)


@dataclass(frozen=True)
class StressScenario:
    name: str
    delta_per_share: Optional[float]     # signed addition to the base round trip
    stressed_per_share: Optional[float]


@dataclass(frozen=True)
class MarginPressureInput:
    market_id: str
    maintenance_margin_per_share: Optional[float] = None
    adverse_move_per_share: Optional[float] = None   # mark move against the position
    initial_margin_per_share: Optional[float] = None


@dataclass(frozen=True)
class LegMarginPressure:
    market_id: str
    status: str            # WITHIN_INPUTS | PRESSURE | UNKNOWN
    reasons: tuple[str, ...]


def _margin_pressure(inp: MarginPressureInput) -> LegMarginPressure:
    missing = [n for n, v in (("maintenance_margin", inp.maintenance_margin_per_share),
                              ("adverse_move", inp.adverse_move_per_share)) if v is None]
    if missing:
        return LegMarginPressure(inp.market_id, UNKNOWN,
                                 tuple(f"margin_input_unknown:{m}" for m in missing))
    assert inp.maintenance_margin_per_share is not None and inp.adverse_move_per_share is not None
    if inp.adverse_move_per_share >= inp.maintenance_margin_per_share:
        return LegMarginPressure(inp.market_id, "PRESSURE",
                                 ("adverse_move>=maintenance_margin",))
    return LegMarginPressure(inp.market_id, "WITHIN_INPUTS", ())


# --- round-trip breakdown ------------------------------------------------------------

@dataclass(frozen=True)
class RoundTripInputs:
    long_entry_vwap: float
    short_entry_vwap: float
    long_open_fee: Optional[float]
    short_open_fee: Optional[float]
    long_exit_vwap: Optional[float]
    short_exit_vwap: Optional[float]
    long_exit_fee: Optional[float]
    short_exit_fee: Optional[float]
    other_incremental_costs: Optional[float]      # None = UNKNOWN, never silent 0
    distribution_amount_per_share: Optional[float]
    long_rule: LegRule
    short_rule: LegRule
    as_of_ts: int
    long_specials: tuple[SpecialFundingEntry, ...] = ()
    short_specials: tuple[SpecialFundingEntry, ...] = ()
    long_funding_points: tuple[FundingPoint, ...] = ()
    short_funding_points: tuple[FundingPoint, ...] = ()
    entry_ts: int = 0
    expected_exit_ts: Optional[int] = None
    delayed_exit_ts: Optional[int] = None
    exit_evidence: Optional[ExitEvidence] = None
    tier_usd: Optional[float] = None
    matched_qty: Optional[float] = None
    # Per-component-kind amounts ((kind, amount_per_share), ...). When given,
    # net compensation is computed per kind (LegRule.component_kinds applies)
    # and summed; empty keeps the legacy single-amount path.
    component_amounts: tuple[tuple[str, Optional[float]], ...] = ()
    quote_currency: str = "USD"
    stress: StressAssumptions = StressAssumptions()
    margin_inputs: tuple[MarginPressureInput, ...] = ()

    def __post_init__(self) -> None:
        for name in ("long_entry_vwap", "short_entry_vwap"):
            v = getattr(self, name)
            if not math.isfinite(v) or v <= 0:
                raise ValueError(f"{name} must be finite > 0, got {v!r}")
        for name in ("long_exit_vwap", "short_exit_vwap"):
            v = getattr(self, name)
            if v is not None and (not math.isfinite(v) or v <= 0):
                raise ValueError(f"{name} must be finite > 0, got {v!r}")
        for name in ("long_open_fee", "short_open_fee", "long_exit_fee",
                     "short_exit_fee", "other_incremental_costs"):
            _check_cost(getattr(self, name), name)
        _check_amount(self.distribution_amount_per_share, "distribution_amount_per_share")


@dataclass(frozen=True)
class ScoreBreakdown:
    """Per-share round-trip result (spec §5); the shape ticket 05 consumes."""
    long_market_id: str
    short_market_id: str
    tier_usd: Optional[float]
    open_net_spread: Optional[float]
    net_compensation: Optional[float]
    rule_net_compensation: Optional[float]
    special_net: Optional[float]
    regular_funding_net: Optional[float]
    long_regular_funding: Optional[float]
    short_regular_funding: Optional[float]
    expected_exit_spread: Optional[float]
    other_costs: Optional[float]
    fees_total: Optional[float]
    round_trip_per_share: Optional[float]
    yield_on_long_vwap: Optional[float]
    total_for_qty: Optional[float]
    breakeven_exit_spread: Optional[float]
    stress_per_share: Optional[float]
    stress_scenarios: tuple[StressScenario, ...]
    margin_pressure: tuple[LegMarginPressure, ...]
    upgradeable: bool
    degraded: bool
    reasons: tuple[str, ...]
    evidence_level: str


def round_trip_breakdown(inp: RoundTripInputs, *,
                         cfg: Optional[DividendConfig] = None) -> ScoreBreakdown:
    """Pure per-share round-trip arithmetic (spec §5 table) plus stress.

    `upgradeable` is a flag for ticket 05's evaluator, not an alert: it needs a
    known base at/above the configured yield floor, a known positive combined
    stress result, reliable exit evidence, and no UNKNOWN cost/compensation.
    """
    config = cfg or DividendConfig()
    reasons: list[str] = []

    fees = (inp.long_open_fee, inp.short_open_fee, inp.long_exit_fee, inp.short_exit_fee)
    fees_total: Optional[float] = None
    if any(f is None for f in fees):
        reasons.append("fee_unknown")
    else:
        fees_total = sum(float(f) for f in fees if f is not None)

    open_spread: Optional[float] = None
    if inp.long_open_fee is None or inp.short_open_fee is None:
        reasons.append("open_fee_unknown")
    else:
        open_spread = inp.short_entry_vwap - inp.long_entry_vwap \
            - inp.long_open_fee - inp.short_open_fee

    if inp.component_amounts:
        # Per-kind leg rules first, then sum: a rule covering only some kinds
        # leaves the other kinds UNKNOWN (blocking), never silently full-sum.
        kind_total = 0.0
        kind_unknowns: list[str] = []
        for kind, kind_amount in inp.component_amounts:
            part = net_compensation(inp.long_rule, inp.short_rule, kind_amount,
                                    as_of_ts=inp.as_of_ts, component_kind=kind)
            if part.known and part.amount is not None:
                kind_total += part.amount
            else:
                kind_unknowns.append(part.reason)
        if kind_unknowns:
            rule_amount = None
            reasons.append(f"net_compensation_unknown:{'+'.join(kind_unknowns)}")
        else:
            rule_amount = kind_total
    else:
        rule_net = net_compensation(inp.long_rule, inp.short_rule,
                                    inp.distribution_amount_per_share,
                                    as_of_ts=inp.as_of_ts)
        rule_amount = rule_net.amount if rule_net.known else None
        if not rule_net.known:
            reasons.append(f"net_compensation_unknown:{rule_net.reason}")
    long_special = _special_net(inp.long_specials)
    short_special = _special_net(inp.short_specials)
    special_net: Optional[float] = None
    if long_special is None or short_special is None:
        reasons.append("special_funding_unknown")
    else:
        special_net = long_special + short_special
    net_comp: Optional[float] = None
    if rule_amount is not None and special_net is not None:
        net_comp = rule_amount + special_net

    evidence = inp.exit_evidence
    exit_reliable = bool(evidence and evidence.reliable
                         and evidence.expected_exit_ts is not None)
    exit_ts = inp.expected_exit_ts
    if evidence is not None and evidence.expected_exit_ts is not None:
        exit_ts = evidence.expected_exit_ts if exit_ts is None else exit_ts
    degraded = not exit_reliable
    if not exit_reliable:
        reasons.append("exit_evidence_unreliable")
    if inp.long_exit_vwap is None or inp.short_exit_vwap is None:
        reasons.append("exit_prices_unknown")
        degraded = True
    if inp.long_exit_fee is None or inp.short_exit_fee is None:
        reasons.append("exit_fee_unknown")

    # The spread itself is arithmetic on the supplied prices; without reliable
    # exit evidence it stays a degraded estimate and cannot enter the total.
    exit_spread: Optional[float] = None
    if inp.long_exit_vwap is not None and inp.short_exit_vwap is not None \
            and inp.long_exit_fee is not None and inp.short_exit_fee is not None:
        exit_spread = inp.long_exit_vwap - inp.short_exit_vwap \
            - inp.long_exit_fee - inp.short_exit_fee

    funding = regular_funding_net(inp.long_funding_points, inp.short_funding_points,
                                  entry_ts=inp.entry_ts,
                                  exit_ts=exit_ts if exit_ts is not None else inp.entry_ts,
                                  quote_currency=inp.quote_currency)
    reasons.extend(funding.reasons)

    if inp.other_incremental_costs is None:
        reasons.append("other_costs_unknown")

    round_trip: Optional[float] = None
    if exit_reliable and open_spread is not None and net_comp is not None \
            and funding.amount_per_share is not None and exit_spread is not None \
            and inp.other_incremental_costs is not None:
        round_trip = open_spread + net_comp + funding.amount_per_share \
            + exit_spread - inp.other_incremental_costs
    breakeven: Optional[float] = None
    if open_spread is not None and net_comp is not None \
            and funding.amount_per_share is not None \
            and inp.other_incremental_costs is not None:
        breakeven = -(open_spread + net_comp + funding.amount_per_share
                      - inp.other_incremental_costs)
    yld = round_trip / inp.long_entry_vwap if round_trip is not None else None
    total = round_trip * inp.matched_qty if (round_trip is not None
                                             and inp.matched_qty is not None) else None

    # Stress scenarios: each delta is explicit or the scenario is unquantified.
    scenarios: list[StressScenario] = []

    def add_scenario(name: str, delta: Optional[float]) -> None:
        stressed = round_trip + delta if (round_trip is not None and delta is not None) else None
        scenarios.append(StressScenario(name=name, delta_per_share=delta,
                                        stressed_per_share=stressed))

    s = inp.stress
    add_scenario(SCENARIO_LONG_UNDERCOMPENSATED,
                 -s.comp_shortfall_per_share if s.comp_shortfall_per_share is not None else None)
    add_scenario(SCENARIO_SHORT_OVERCHARGED,
                 -s.short_overcharge_per_share if s.short_overcharge_per_share is not None else None)
    if inp.delayed_exit_ts is not None and exit_ts is not None:
        extra = extra_funding_between(inp.long_funding_points, inp.short_funding_points,
                                      exit_ts, inp.delayed_exit_ts, inp.quote_currency)
        reasons.extend(f"delayed:{r}" for r in extra.reasons)
        add_scenario(SCENARIO_DELAYED_UNLOCK, extra.amount_per_share)
    else:
        # Spec §5: stress must cover delayed-unlock crossing the next funding
        # point. Unquantified (delta=None) blocks combined stress/upgradeable
        # via the all-deltas-known rule below — never silently omitted.
        reasons.append("delayed_unlock_unknown:missing_delayed_exit_ts"
                       if inp.delayed_exit_ts is None else
                       "delayed_unlock_unknown:missing_expected_exit_ts")
        add_scenario(SCENARIO_DELAYED_UNLOCK, None)
    add_scenario(SCENARIO_EXIT_WORSENING,
                 -s.exit_spread_worsening_per_share
                 if s.exit_spread_worsening_per_share is not None else None)

    stress_total: Optional[float] = None
    if round_trip is not None and scenarios \
            and all(sc.delta_per_share is not None for sc in scenarios):
        stress_total = round_trip + sum(float(sc.delta_per_share) for sc in scenarios
                                        if sc.delta_per_share is not None)

    margin = tuple(_margin_pressure(m) for m in inp.margin_inputs)
    if any(m.status == UNKNOWN for m in margin):
        reasons.append("margin_pressure_unknown")

    # Any UNKNOWN blocking component degrades the breakdown (never a silent 0).
    if fees_total is None or net_comp is None or funding.amount_per_share is None \
            or inp.other_incremental_costs is None or open_spread is None:
        degraded = True

    upgradeable = bool(
        round_trip is not None and yld is not None and yld >= config.min_base_yield
        and stress_total is not None and stress_total > 0
        and exit_reliable and not degraded and fees_total is not None
        and net_comp is not None and inp.other_incremental_costs is not None)
    evidence_level = "VERIFIED" if (upgradeable or (round_trip is not None and not degraded)) \
        else "DEGRADED"
    return ScoreBreakdown(
        long_market_id=inp.long_rule.native_id, short_market_id=inp.short_rule.native_id,
        tier_usd=inp.tier_usd, open_net_spread=open_spread, net_compensation=net_comp,
        rule_net_compensation=rule_amount, special_net=special_net,
        regular_funding_net=funding.amount_per_share,
        long_regular_funding=funding.long_amount_per_share,
        short_regular_funding=funding.short_amount_per_share,
        expected_exit_spread=exit_spread, other_costs=inp.other_incremental_costs,
        fees_total=fees_total, round_trip_per_share=round_trip,
        yield_on_long_vwap=yld, total_for_qty=total, breakeven_exit_spread=breakeven,
        stress_per_share=stress_total, stress_scenarios=tuple(scenarios),
        margin_pressure=margin, upgradeable=upgradeable, degraded=degraded,
        reasons=tuple(reasons), evidence_level=evidence_level)
