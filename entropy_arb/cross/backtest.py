"""Shared cross-venue backtest entrypoints, fee resolution, and pool worker job."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

from . import sim
from .quotes import (
    DEFAULT_QUOTE_CACHE,
    ROOT,
    load_quotes,
    normalize_days,
    warmup_start_ts,
)
from .symbols import Market, pairs

FEES_PATH = ROOT / "record" / "fees.yaml"


def entry_key(entry: float) -> str:
    """Stable string key for JSON `entries` maps, matching CLI column headers."""
    return f"{entry:g}"


def load_fee_discounts(path: Path = FEES_PATH) -> dict[str, float]:
    """Load per-venue taker fee discount rates from YAML; empty dict if file is absent."""
    if not path.exists():
        return {}
    raw = (yaml.safe_load(path.read_text()) or {}).get("discount") or {}
    return {str(k): float(v) for k, v in raw.items()}


def venue_discount(venue: str, discounts: Mapping[str, float]) -> float:
    """Return discount for `venue`: exact match beats `prefix-` match."""
    if venue in discounts:
        return float(discounts[venue])
    for prefix, rate in discounts.items():
        if venue.startswith(prefix + "-"):
            return float(rate)
    return 0.0


def resolve_fees(
    markets: Iterable[Market],
    discounts: Mapping[str, float],
    overrides: Optional[Mapping[str, float]] = None,
) -> dict[str, float]:
    """Resolve effective taker fee (bps) per market ID."""
    ovr = overrides or {}
    return {
        m.id: float(ovr[m.venue])
        if m.venue in ovr
        else (m.fee_bps or 0.0) * (1.0 - venue_discount(m.venue, discounts))
        for m in markets
    }


@dataclass(frozen=True)
class PairReplay:
    symbol: str
    a: str
    b: str
    venue_a: str
    venue_b: str
    fee_rt: float
    spreads: sim.Spreads
    stats: dict[str, Any]
    rounds: dict[float, list[sim.Round]]
    summaries: dict[float, dict[str, Any]]

    def json_row(self) -> dict[str, Any]:
        """JSON-serializable summary row keyed by string entry thresholds."""
        return {
            "id": f"{self.a}~{self.b}",
            "symbol": self.symbol,
            "a": self.a,
            "b": self.b,
            "venue_a": self.venue_a,
            "venue_b": self.venue_b,
            "fee_rt": self.fee_rt,
            **self.stats,
            "entries": {entry_key(e): summ for e, summ in self.summaries.items()},
        }


def replay_pair(
    symbol: str,
    a: str,
    b: str,
    qa: dict[int, sim.Quote],
    qb: dict[int, sim.Quote],
    fee_rt: float,
    entries: Sequence[float],
    p: sim.Params,
    *,
    start_ts: Optional[int] = None,
) -> Optional[PairReplay]:
    """Replay one pair from loaded quotes; ticks before `start_ts` warm up the center only."""
    s = sim.spreads(qa, qb, p, start_ts=start_ts)
    if not s.t:
        return None
    stats = sim.describe(s, p)
    rounds: dict[float, list[sim.Round]] = {}
    summaries: dict[float, dict[str, Any]] = {}
    for entry in entries:
        rs = sim.simulate(qa, qb, s, entry, fee_rt, p)
        rounds[entry] = rs
        summaries[entry] = sim.summarize(rs, stats["hours"], p)
    return PairReplay(
        symbol=symbol,
        a=a,
        b=b,
        venue_a=a.partition(".")[0],
        venue_b=b.partition(".")[0],
        fee_rt=fee_rt,
        spreads=s,
        stats=stats,
        rounds=rounds,
        summaries=summaries,
    )


def backtest_pair(
    root: Path,
    days: Sequence[str],
    symbol: str,
    a: str,
    b: str,
    fee_rt: float,
    entries: Sequence[float],
    p: sim.Params,
    *,
    cache_dir: Optional[Path] = DEFAULT_QUOTE_CACHE,
    warmup: bool = True,
) -> Optional[PairReplay]:
    """Load quotes for both legs across `days` (with optional center warmup) and replay."""
    sorted_days = normalize_days(days)
    if not sorted_days:
        return None
    qa = load_quotes(root, sorted_days, a, p, cache_dir=cache_dir, warmup=warmup)
    qb = load_quotes(root, sorted_days, b, p, cache_dir=cache_dir, warmup=warmup)
    start_ts = warmup_start_ts(sorted_days, p, warmup)
    return replay_pair(symbol, a, b, qa, qb, fee_rt, entries, p, start_ts=start_ts)


@dataclass(frozen=True)
class SymbolJob:
    root: Path
    days: tuple[str, ...]
    symbol: str
    listings: tuple[Market, ...]
    fees: dict[str, float]
    entries: tuple[float, ...]
    params: sim.Params
    cache_dir: Optional[Path] = DEFAULT_QUOTE_CACHE
    warmup: bool = True


@dataclass(frozen=True)
class SymbolResult:
    symbol: str
    rows: tuple[dict[str, Any], ...]


def run_symbol(job: SymbolJob) -> SymbolResult:
    """Top-level multiprocessing worker: load quotes once per listing and replay all pairs."""
    sorted_days = normalize_days(job.days)
    if not sorted_days:
        return SymbolResult(job.symbol, ())
    start_ts = warmup_start_ts(sorted_days, job.params, job.warmup)
    quotes_by_market = {
        m.id: load_quotes(
            job.root,
            sorted_days,
            m.id,
            job.params,
            cache_dir=job.cache_dir,
            warmup=job.warmup,
        )
        for m in job.listings
    }
    rows: list[dict[str, Any]] = []
    for a, b in pairs(list(job.listings)):
        fee_rt = 2 * (job.fees[a.id] + job.fees[b.id])
        rep = replay_pair(
            job.symbol,
            a.id,
            b.id,
            quotes_by_market[a.id],
            quotes_by_market[b.id],
            fee_rt,
            job.entries,
            job.params,
            start_ts=start_ts,
        )
        if rep is not None:
            rows.append(rep.json_row())
    return SymbolResult(job.symbol, tuple(rows))
