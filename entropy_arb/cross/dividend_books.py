"""Dividend scanner ticket 04 (books): per-tier matchable capacity (spec §4, T06).

Pure, no I/O, no clock. `sim.vwap` semantics (best-first walk, None on
exhaustion) are the reference, but `sim.Quote` cannot carry age/seq/provenance,
so the walk is rewritten here to report filled quantity, limiting leg, levels
used and quote ages per USD tier.

Units: level price is quote-currency per underlying share; level qty is in
contract units, so underlying qty available = qty * economic_multiplier.
Target underlying qty for a tier = tier_usd / long best ask (spec: size by the
long leg's buy amount), aligned DOWN to both legs' qty steps (in underlying
units) before walking. A tier that cannot reach its aligned target is
rejected at that tier only — a smaller tier is evaluated independently, never
passed by shrinking.

Freshness honesty (exploration notes §5, option (a) for v1): a quote may
declare `fast_levels` — only that leading run is provably fresh. Confirmed
capacity walks fast levels only; deeper (slow-stream) levels feed a separate
degraded estimate and never confirmed capacity. HL legs that fail to declare
`fast_levels` are capped at HL_FAST_LEVELS (5) and flagged undeclared —
levels that cannot be proven fresh never count as confirmed capacity
(spec §4). No quantities are ever summed across different sample times:
this module evaluates exactly one synchronous pair of snapshots.

Touch-band (price-limit) contact is a risk flag only, never a rejection.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

from entropy_arb.cross.dividend_events import (
    AdmissionEvidence,
    DividendConfig,
    admit_pair,
)
from entropy_arb.cross.dividend_recording import LegClock

Level = tuple[float, float]  # (price per underlying, qty in contract units)

HL_FAST_LEVELS = 5            # HL fast stream = first 5 levels (spec §4)
DEPTH_INSUFFICIENT = "DEPTH_INSUFFICIENT"
DEPTH_UNKNOWN = "DEPTH_UNKNOWN"
INCREASE_BANNED = "INCREASE_BANNED"
STALE = "STALE"
CROSSED_BOOK = "CROSSED_BOOK"
REPLAYED_OLD = "REPLAYED_OLD_SNAPSHOT"
ADMISSION_REJECTED = "ADMISSION_REJECTED"
MISALIGNED = "STEP_OR_MIN_NOTIONAL_MISALIGNED"
INVALID_BOOK = "INVALID_BOOK"


@dataclass(frozen=True)
class LegQuote:
    """One leg's synchronous book snapshot, richer than `sim.Quote`.

    `age_ms` None means UNKNOWN age (never treated as fresh). `fast_levels`
    None means every level counts as provably fresh on single-stream (non-HL)
    feeds; on HL markets (market_id starts with "hl") an undeclared
    `fast_levels` is capped at HL_FAST_LEVELS and flagged
    `hl_fast_undeclared` instead of silently confirming all levels. An int
    caps provably-fresh levels at that leading run (HL fast stream = 5).
    `deep_age_ms` is slow-stream provenance, reported but never sufficient to
    confirm capacity in v1. `truncated` marks a cut book: depth beyond it is
    unknown, so the snapshot cannot prove a fill.
    """
    market_id: str
    received_seq: int
    received_ts_ms: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    age_ms: Optional[int]
    deep_age_ms: Optional[int] = None
    fast_levels: Optional[int] = None
    truncated: bool = False
    touch_band: bool = False

    def __post_init__(self) -> None:
        for side in (self.bids, self.asks):
            for px, qty in side:
                if not math.isfinite(px) or px <= 0:
                    raise ValueError(f"{self.market_id}: bad level price {px!r}")
                if not math.isfinite(qty) or qty < 0:
                    raise ValueError(f"{self.market_id}: bad level qty {qty!r}")
        if self.fast_levels is not None and self.fast_levels < 0:
            raise ValueError("fast_levels must be >= 0")

    @property
    def received_ts(self) -> int:
        return self.received_ts_ms // 1000


@dataclass(frozen=True)
class TierCapacity:
    """Per-tier capacity report; fields 05's continuity accounting consumes."""
    tier_usd: float
    target_qty: float                 # underlying, aligned target (0 if unalignable)
    matched_qty: float                # CONFIRMED matchable underlying (fast levels)
    degraded_matched_qty: float       # estimate including slow-stream levels
    limiting_leg: Optional[str]       # market_id of the constraining leg, None if tie/pass
    levels_used_long: int
    levels_used_short: int
    degraded_levels_used_long: int
    degraded_levels_used_short: int
    long_vwap: Optional[float]        # VWAP for matched_qty (entry: long buys asks)
    short_vwap: Optional[float]       # VWAP for matched_qty (entry: short sells bids)
    degraded_long_vwap: Optional[float]
    degraded_short_vwap: Optional[float]
    passed: bool                      # matched_qty reaches the aligned target
    reason: Optional[str]             # primary distinct reason; None when passed
    reasons: tuple[str, ...]
    long_market_id: str
    short_market_id: str
    received_seqs: tuple[int, int]
    received_ts_ms: tuple[int, int]
    long_age_ms: Optional[int]
    short_age_ms: Optional[int]
    leg_skew_ms: Optional[int]
    truncated: bool
    touch_band_risk: bool
    fast_levels_long: Optional[int]
    fast_levels_short: Optional[int]
    deep_age_ms_long: Optional[int]
    deep_age_ms_short: Optional[int]
    hl_fast_undeclared: bool = False   # HL leg(s) capped without a declared fast run

    @property
    def target_notional_usd(self) -> float:
        return self.tier_usd


@dataclass(frozen=True)
class ExitWalk:
    """Exit-side walk (sides swapped): long sells bids, short buys asks."""
    qty: float
    matched_qty: float
    limiting_leg: Optional[str]
    levels_used_long: int
    levels_used_short: int
    long_vwap: Optional[float]
    short_vwap: Optional[float]
    passed: bool
    reason: Optional[str]
    reasons: tuple[str, ...]
    hl_fast_undeclared: bool = False


@dataclass(frozen=True)
class _Walk:
    filled: float          # underlying qty filled walking toward target
    vwap: Optional[float]
    levels_used: int


def _walk(levels: Sequence[Level], multiplier: float, target_qty: float) -> _Walk:
    remaining = target_qty
    filled = 0.0
    notional = 0.0
    used = 0
    for px, qty in levels:
        if remaining <= 0:
            break
        avail = qty * multiplier
        if avail <= 0:
            continue
        take = min(avail, remaining)
        notional += take * px
        filled += take
        remaining -= take
        used += 1
    vwap = notional / filled if filled > 0 else None
    return _Walk(filled=filled, vwap=vwap, levels_used=used)


def _floor_common(qty: float, step_a: float, step_b: float) -> float:
    """Largest qty <= `qty` aligned to both steps (iterated floors converge)."""
    q = qty
    for _ in range(10):
        floored = min(math.floor(q / step_a + 1e-9) * step_a,
                      math.floor(q / step_b + 1e-9) * step_b)
        if floored >= q - 1e-9 * max(1.0, q) or floored <= 0:
            return max(floored, 0.0)
        q = floored
    return max(q, 0.0)


def _sorted(levels: Sequence[Level], bids: bool) -> bool:
    prices = [px for px, _ in levels]
    return prices == sorted(prices, reverse=bids)


@dataclass(frozen=True)
class _Structural:
    """One structural defect: machine `code` for the primary reason + report text."""
    code: str
    text: str


def _structural_reasons(q: Optional[LegQuote], *, market: str, cfg: DividendConfig,
                        previous_seq: Optional[int]) -> tuple[_Structural, ...]:
    """Per-leg snapshot validity; empty means the book may be walked."""
    if q is None:
        return (_Structural("missing_quote", f"{market}:missing_quote"),)
    out: list[_Structural] = []
    if q.age_ms is None or q.age_ms < 0:
        out.append(_Structural("invalid_age", f"{market}:invalid_age"))
    elif q.age_ms > cfg.max_quote_age_ms:
        out.append(_Structural("stale_age", f"{market}:stale_age_ms={q.age_ms}"))
    if previous_seq is not None and q.received_seq <= previous_seq:
        out.append(_Structural("replayed_old",
                               f"{market}:replayed_old_snapshot:seq={q.received_seq}"))
    if not q.bids or not q.asks:
        out.append(_Structural("empty_side", f"{market}:empty_side"))
    elif q.bids[0][0] >= q.asks[0][0]:
        out.append(_Structural("crossed_book", f"{market}:crossed_book"))
    if not _sorted(q.bids, bids=True) or not _sorted(q.asks, bids=False):
        out.append(_Structural("unsorted_levels", f"{market}:unsorted_levels"))
    if q.truncated:
        out.append(_Structural("truncated", f"{market}:truncated"))
    return tuple(out)


def _texts(items: Sequence[_Structural]) -> tuple[str, ...]:
    return tuple(s.text for s in items)


_PRIMARY_BY_CODE = {  # priority order, most specific integrity defect first
    "crossed_book": CROSSED_BOOK,
    "replayed_old": REPLAYED_OLD,
    "unsorted_levels": INVALID_BOOK,
    "stale_age": STALE,
    "leg_skew": STALE,
}


def _primary(items: Sequence[_Structural], fallback: str) -> str:
    # Structured codes, not substring search over report text: market ids and
    # seq numbers in the text can no longer create false primary reasons.
    for code, primary in _PRIMARY_BY_CODE.items():
        if any(s.code == code for s in items):
            return primary
    if any(s.code in ("missing_quote", "invalid_age", "empty_side", "truncated")
           for s in items):
        return DEPTH_UNKNOWN
    return fallback


def _is_hl(market_id: str) -> bool:
    return market_id.lower().startswith("hl")


def _hl_undeclared(q: Optional[LegQuote]) -> bool:
    return q is not None and q.fast_levels is None and _is_hl(q.market_id)


def _undeclared_text(market_id: str) -> str:
    return f"{market_id}:hl_fast_levels_undeclared_capped_at_{HL_FAST_LEVELS}"


def _effective_fast_levels(q: LegQuote) -> Optional[int]:
    if q.fast_levels is not None:
        return q.fast_levels
    if _is_hl(q.market_id):
        return HL_FAST_LEVELS
    return None


def _confirmed(levels: Sequence[Level], fast_levels: Optional[int],
               market_id: str = "") -> tuple[Level, ...]:
    # HL with no declared fast run: only the first HL_FAST_LEVELS levels can
    # be proven to be on the fast stream; the rest stays a degraded estimate.
    if fast_levels is None and _is_hl(market_id):
        fast_levels = HL_FAST_LEVELS
    if fast_levels is None:
        return tuple(levels)
    return tuple(levels[:fast_levels])


def _make_tier(*, tier: float, target: float, matched: float, degraded: float,
               limiting: Optional[str], walk_long: _Walk, walk_short: _Walk,
               deg_long: _Walk, deg_short: _Walk, passed: bool,
               reason: Optional[str], reasons: tuple[str, ...],
               long_q: Optional[LegQuote], short_q: Optional[LegQuote],
               skew: Optional[int]) -> TierCapacity:
    def meta(q: Optional[LegQuote]):
        return (q.received_seq if q else -1, q.received_ts_ms if q else -1,
                q.age_ms if q else None, q.fast_levels if q else None,
                q.deep_age_ms if q else None)

    lseq, lts, lage, lfast, ldeep = meta(long_q)
    sseq, sts, sage, sfast, sdeep = meta(short_q)
    return TierCapacity(
        tier_usd=tier, target_qty=target, matched_qty=matched,
        degraded_matched_qty=degraded, limiting_leg=limiting,
        levels_used_long=walk_long.levels_used, levels_used_short=walk_short.levels_used,
        degraded_levels_used_long=deg_long.levels_used,
        degraded_levels_used_short=deg_short.levels_used,
        long_vwap=walk_long.vwap, short_vwap=walk_short.vwap,
        degraded_long_vwap=deg_long.vwap, degraded_short_vwap=deg_short.vwap,
        passed=passed, reason=reason, reasons=reasons,
        long_market_id=long_q.market_id if long_q else "",
        short_market_id=short_q.market_id if short_q else "",
        received_seqs=(lseq, sseq), received_ts_ms=(lts, sts),
        long_age_ms=lage, short_age_ms=sage, leg_skew_ms=skew,
        truncated=bool((long_q and long_q.truncated) or (short_q and short_q.truncated)),
        touch_band_risk=bool((long_q and long_q.touch_band) or (short_q and short_q.touch_band)),
        fast_levels_long=lfast, fast_levels_short=sfast,
        deep_age_ms_long=ldeep, deep_age_ms_short=sdeep,
        hl_fast_undeclared=bool(_hl_undeclared(long_q) or _hl_undeclared(short_q)))


def _empty_walk() -> _Walk:
    return _Walk(filled=0.0, vwap=None, levels_used=0)


def tier_capacities(long_q: Optional[LegQuote], short_q: Optional[LegQuote],
                    long_adm: AdmissionEvidence, short_adm: AdmissionEvidence,
                    *, evaluated_ts: int, cfg: DividendConfig,
                    tiers: Optional[Sequence[float]] = None,
                    clocks: Optional[tuple[Optional[LegClock], Optional[LegClock]]] = None,
                    previous_seqs: Optional[Mapping[str, int]] = None) -> tuple[TierCapacity, ...]:
    """Evaluate every tier independently; a failed tier never shrinks to pass.

    `evaluated_ts` is epoch seconds (ticket 03 clock domain). Reasons are
    distinct: DEPTH_INSUFFICIENT (provably not enough on the confirmed walk),
    DEPTH_UNKNOWN (missing/invalid-age/empty/truncated snapshot),
    INCREASE_BANNED (a LegClock bans or halts increases at `evaluated_ts`),
    STALE (age or leg skew beyond config), ADMISSION_REJECTED, MISALIGNED.
    """
    tier_list = tuple(tiers) if tiers is not None else cfg.scan_tiers_usd
    prev = previous_seqs or {}
    skew: Optional[int] = None
    if long_q is not None and short_q is not None:
        skew = abs(long_q.received_ts_ms - short_q.received_ts_ms)

    base_reasons: list[str] = []
    admission = admit_pair(long_adm, short_adm, as_of_ts=evaluated_ts)
    if not admission.admitted:
        base_reasons.extend(f"admission:{r}" for r in admission.reasons)
    for _q, clk in ((long_q, clocks[0] if clocks else None),
                   (short_q, clocks[1] if clocks else None)):
        if clk is not None and not clk.increase_allowed_at(evaluated_ts):
            base_reasons.append(f"increase_banned:{clk.market_id}")
    structural = _structural_reasons(
        long_q, market=long_adm.market_id, cfg=cfg,
        previous_seq=prev.get(long_adm.market_id)) \
        + _structural_reasons(
            short_q, market=short_adm.market_id, cfg=cfg,
            previous_seq=prev.get(short_adm.market_id))
    if skew is not None and skew > cfg.max_leg_skew_ms:
        structural = structural + (_Structural("leg_skew", f"leg_skew_ms={skew}"),)

    def reject_all(reason: str, texts: Sequence[str]) -> tuple[TierCapacity, ...]:
        """Tier-independent verdicts (ban/admission/structural) at every tier."""
        return tuple(_make_tier(
            tier=t, target=0.0, matched=0.0, degraded=0.0, limiting=None,
            walk_long=_empty_walk(), walk_short=_empty_walk(),
            deg_long=_empty_walk(), deg_short=_empty_walk(), passed=False,
            reason=reason, reasons=tuple(texts),
            long_q=long_q, short_q=short_q, skew=skew) for t in tier_list)

    if any(r.startswith("increase_banned") for r in base_reasons):
        return reject_all(INCREASE_BANNED, base_reasons)
    if not admission.admitted:
        return reject_all(ADMISSION_REJECTED, base_reasons)
    if structural:
        primary = STALE if any(s.code == "leg_skew" for s in structural) else _primary(structural, DEPTH_UNKNOWN)
        return reject_all(primary, _texts(structural))

    assert long_q is not None and short_q is not None  # structural check passed
    assert long_adm.economic_multiplier and short_adm.economic_multiplier
    assert long_adm.qty_step and short_adm.qty_step
    assert long_adm.min_notional is not None and short_adm.min_notional is not None
    step_long = long_adm.qty_step * long_adm.economic_multiplier
    step_short = short_adm.qty_step * short_adm.economic_multiplier
    touch = ("TOUCH_BAND_RISK",) if (long_q.touch_band or short_q.touch_band) else ()
    undeclared = tuple(_undeclared_text(q.market_id) for q in (long_q, short_q)
                       if _hl_undeclared(q))

    out: list[TierCapacity] = []
    for tier in tier_list:
        raw_target = tier / long_q.asks[0][0]
        target = _floor_common(raw_target, step_long, step_short)
        misaligned = target <= 0 or target * long_q.asks[0][0] < long_adm.min_notional - 1e-9 \
            or target * short_q.bids[0][0] < short_adm.min_notional - 1e-9
        if misaligned:
            out.append(_make_tier(
                tier=tier, target=target, matched=0.0, degraded=0.0, limiting=None,
                walk_long=_empty_walk(), walk_short=_empty_walk(),
                deg_long=_empty_walk(), deg_short=_empty_walk(), passed=False,
                reason=MISALIGNED,
                reasons=(f"aligned_target={target}",) + touch + undeclared,
                long_q=long_q, short_q=short_q, skew=skew))
            continue
        walk_long = _walk(_confirmed(long_q.asks, long_q.fast_levels, long_q.market_id),
                          long_adm.economic_multiplier, target)
        walk_short = _walk(_confirmed(short_q.bids, short_q.fast_levels, short_q.market_id),
                           short_adm.economic_multiplier, target)
        deg_long = _walk(long_q.asks, long_adm.economic_multiplier, target)
        deg_short = _walk(short_q.bids, short_adm.economic_multiplier, target)
        matched_raw = min(walk_long.filled, walk_short.filled)
        matched = _floor_common(matched_raw, step_long, step_short)
        if matched < matched_raw:  # re-walk VWAPs at the aligned matched qty
            walk_long = _walk(_confirmed(long_q.asks, long_q.fast_levels, long_q.market_id),
                              long_adm.economic_multiplier, matched) if matched > 0 else _empty_walk()
            walk_short = _walk(_confirmed(short_q.bids, short_q.fast_levels, short_q.market_id),
                               short_adm.economic_multiplier, matched) if matched > 0 else _empty_walk()
        degraded_raw = min(deg_long.filled, deg_short.filled)
        degraded = _floor_common(degraded_raw, step_long, step_short)
        if degraded < degraded_raw and degraded > 0:
            deg_long = _walk(long_q.asks, long_adm.economic_multiplier, degraded)
            deg_short = _walk(short_q.bids, short_adm.economic_multiplier, degraded)
        limiting = None
        if walk_long.filled < walk_short.filled:
            limiting = long_adm.market_id
        elif walk_short.filled < walk_long.filled:
            limiting = short_adm.market_id
        passed = matched >= target - 1e-9
        reasons = touch + undeclared + (() if passed else (f"matched={matched} < target={target}",))
        # Levels-used must reflect the walk that produced the reported VWAPs;
        # on a partial fill the walk above already consumed what it could.
        out.append(_make_tier(
            tier=tier, target=target, matched=matched, degraded=degraded,
            limiting=None if passed else (limiting or short_adm.market_id),
            walk_long=walk_long, walk_short=walk_short,
            deg_long=deg_long, deg_short=deg_short, passed=passed,
            reason=None if passed else DEPTH_INSUFFICIENT, reasons=reasons,
            long_q=long_q, short_q=short_q, skew=skew))
    return tuple(out)


def exit_walk(long_q: LegQuote, short_q: LegQuote,
              long_adm: AdmissionEvidence, short_adm: AdmissionEvidence,
              *, qty: float, evaluated_ts: int, cfg: DividendConfig,
              previous_seqs: Optional[Mapping[str, int]] = None) -> ExitWalk:
    """Exit capacity for `qty` underlying: long sells bids, short buys asks."""
    prev = previous_seqs or {}
    structural = _structural_reasons(long_q, market=long_adm.market_id, cfg=cfg,
                                     previous_seq=prev.get(long_adm.market_id)) \
        + _structural_reasons(short_q, market=short_adm.market_id, cfg=cfg,
                              previous_seq=prev.get(short_adm.market_id))
    skew = abs(long_q.received_ts_ms - short_q.received_ts_ms)
    if skew > cfg.max_leg_skew_ms:
        structural = structural + (_Structural("leg_skew", f"leg_skew_ms={skew}"),)
    undeclared = tuple(_undeclared_text(q.market_id) for q in (long_q, short_q)
                       if _hl_undeclared(q))
    hl_flag = bool(undeclared)
    if structural:
        primary = STALE if any(s.code == "leg_skew" for s in structural) else _primary(structural, DEPTH_UNKNOWN)
        return ExitWalk(qty=qty, matched_qty=0.0, limiting_leg=None, levels_used_long=0,
                        levels_used_short=0, long_vwap=None, short_vwap=None, passed=False,
                        reason=primary, reasons=_texts(structural) + undeclared,
                        hl_fast_undeclared=hl_flag)
    assert long_adm.economic_multiplier and short_adm.economic_multiplier
    wl = _walk(_confirmed(long_q.bids, long_q.fast_levels, long_q.market_id), long_adm.economic_multiplier, qty)
    ws = _walk(_confirmed(short_q.asks, short_q.fast_levels, short_q.market_id), short_adm.economic_multiplier, qty)
    matched = min(wl.filled, ws.filled)
    limiting = long_adm.market_id if wl.filled < ws.filled else \
        (short_adm.market_id if ws.filled < wl.filled else None)
    passed = matched >= qty - 1e-9
    return ExitWalk(qty=qty, matched_qty=matched, limiting_leg=limiting,
                    levels_used_long=wl.levels_used, levels_used_short=ws.levels_used,
                    long_vwap=wl.vwap, short_vwap=ws.vwap, passed=passed,
                    reason=None if passed else DEPTH_INSUFFICIENT,
                    reasons=undeclared + (() if passed else (f"matched={matched} < qty={qty}",)),
                    hl_fast_undeclared=hl_flag)
