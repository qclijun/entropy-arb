"""Collector health: two coverage measures, gaps, feed outages and `age_ms` spread.

- Collector uptime  = distinct ticks any market wrote / ticks that should exist
  (a past day: 86400 / interval; today: seconds elapsed // interval).
- Feed freshness    = rows with 0 <= age_ms <= 5000 and both sides non-empty / rows the market wrote,
  per venue and market, so collector downtime never counts against an exchange.
- Shallow           = fresh rows whose book cannot fill the default notional.
- Collector gap     = consecutive written ticks more than 30 s apart (a single missed 10 s tick,
  a 20 s step, is jitter, not a gap).
- Feed outage       = a market's rows invalid (age -1, age > 5000 or a side empty) for >= 3
  consecutive ticks while the collector kept writing.
- `age_ms` quantiles only over age_ms >= 0; age_ms = -1 is counted on its own.

Today's numbers are fed row by row from the live tail (no extra disk reads); a
past day is scanned once without decoding levels and cached as JSON.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from entropy_arb.cross import sim, store
from entropy_arb.cross.quotes import ROOT, atomic_write, day_start_ts, load_day_quotes

HEALTH_CACHE = ROOT / "logs" / "xcache" / "health"
MAX_AGE_MS = sim.Params.max_age_ms   # the same staleness the backtest refuses
GAP_S = 30
OUTAGE_TICKS = 3
HOUR_S = 3600
# (green if value >= / < first, yellow if within, red beyond) — shown as the page legend
THRESHOLDS: dict[str, dict[str, float]] = {
    "uptime_pct": {"green": 99.0, "red": 95.0},          # >= 99 green, 95..99 yellow, < 95 red
    "fresh_pct": {"green": 98.0, "red": 95.0},           # >= 98 green, 95..98 yellow, < 95 red
    "gap_s": {"green": 300, "red": 1800},                # < 5 min green, 5..30 min yellow, >= 30 min red
    "age_p95_ms": {"green": 1000, "red": 3000},          # < 1000 green, 1000..3000 yellow, >= 3000 red
}
HL_NOTE = ("Hyperliquid：第 5 档以外来自较慢的 20 档流，实际时效可能比 age_ms 晚约 10 s"
           "（entropy_arb/cross/store.py）。")
_CODE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]


def level_high(v: Optional[float], green: float, red: float) -> Optional[str]:
    """Higher is better: >= green is green, < red is red."""
    return None if v is None else "green" if v >= green else "red" if v < red else "yellow"


def level_low(v: Optional[float], green: float, red: float) -> Optional[str]:
    """Lower is better: < green is green, >= red is red."""
    return None if v is None else "green" if v < green else "red" if v >= red else "yellow"


def quantiles(ages: Counter[int]) -> dict[str, Optional[int]]:
    n = sum(ages.values())
    if not n:
        return {"p50": None, "p95": None, "p99": None, "max": None}
    out: dict[str, Optional[int]] = {}
    want = {"p50": 0.50, "p95": 0.95, "p99": 0.99}
    acc, items = 0, sorted(ages.items())
    for age, c in items:
        acc += c
        for k, q in list(want.items()):
            if acc >= q * n:                         # nearest-rank
                out[k] = age
                del want[k]
    out["max"] = items[-1][0]
    return out


@dataclass
class Acc:
    """One market's counters over a run of rows in tick order."""
    interval: int
    rows: int = 0
    fresh: int = 0
    neg1: int = 0
    stale: int = 0
    one_sided: int = 0
    shallow: int = 0
    ages: Counter[int] = field(default_factory=Counter)
    outages: int = 0
    longest: int = 0
    _run: int = 0
    _run_start: int = 0
    _run_last: int = 0

    def _close(self) -> None:
        if self._run >= OUTAGE_TICKS:
            self.outages += 1
            self.longest = max(self.longest, self._run_last - self._run_start + self.interval)
        self._run = 0

    def add(self, t: int, age: int, two_sided: bool, quote_ok: Optional[bool]) -> None:
        self.rows += 1
        if age >= 0:
            self.ages[age] += 1
        else:
            self.neg1 += 1
        valid = 0 <= age <= MAX_AGE_MS and two_sided
        if valid:
            self.fresh += 1
            self.shallow += quote_ok is False
        elif age > MAX_AGE_MS:
            self.stale += 1
        elif age >= 0:
            self.one_sided += 1
        if self._run and t - self._run_last > self.interval:
            self._close()                            # the collector skipped ticks: not consecutive
        if valid:
            self._close()
        else:
            if not self._run:
                self._run_start = t
            self._run += 1
            self._run_last = t

    def view(self) -> dict[str, Any]:
        ongoing = self._run >= OUTAGE_TICKS
        longest = max(self.longest, self._run_last - self._run_start + self.interval if ongoing else 0)
        fresh_pct = self.fresh / self.rows * 100 if self.rows else None
        q = quantiles(self.ages)
        return {"rows": self.rows, "fresh": self.fresh, "fresh_pct": fresh_pct, "neg1": self.neg1,
                "stale": self.stale, "one_sided": self.one_sided, "shallow": self.shallow,
                "shallow_pct": self.shallow / self.rows * 100 if self.rows else None,
                "outages": self.outages + ongoing, "longest_outage_s": longest, **q,
                "fresh_level": level_high(fresh_pct, **THRESHOLDS["fresh_pct"]),
                "p95_level": level_low(q["p95"], **THRESHOLDS["age_p95_ms"])}


def _gaps(ticks: list[int]) -> list[dict[str, Any]]:
    return [{"start": a, "end": b, "dur_s": b - a, "level": level_low(b - a, **THRESHOLDS["gap_s"])}
            for a, b in zip(ticks, ticks[1:]) if b - a > GAP_S]


def summarize(day: str, accs: dict[str, Acc], ticks: Iterable[int], expected: int, window: str,
              source: str) -> dict[str, Any]:
    """Page payload: collector uptime and gaps, per-venue and anomalous-market tables."""
    ts = sorted(set(ticks))
    uptime = len(ts) / expected * 100 if expected else None
    gaps = _gaps(ts)
    markets: list[dict[str, Any]] = []
    by_venue: dict[str, Acc] = {}
    for m, acc in sorted(accs.items()):
        v = acc.view()
        markets.append({"id": m, "venue": m.partition(".")[0], **v})
        agg = by_venue.setdefault(m.partition(".")[0], Acc(acc.interval))
        for k in ("rows", "fresh", "neg1", "stale", "one_sided", "shallow", "outages"):
            setattr(agg, k, getattr(agg, k) + v[k])
        agg.ages.update(acc.ages)
        agg.longest = max(agg.longest, v["longest_outage_s"])
    venues = [{"venue": k, "markets": sum(m["venue"] == k for m in markets), **a.view()}
              for k, a in sorted(by_venue.items())]
    flagged = [m for m in markets if m["fresh_level"] != "green" or m["p95_level"] not in ("green", None)
               or m["outages"] or m["shallow"]]
    return {"day": day, "window": window, "source": source, "ticks": len(ts), "expected": expected,
            "uptime_pct": uptime, "uptime_level": level_high(uptime, **THRESHOLDS["uptime_pct"]),
            "gaps": gaps, "gap_level": max((g["level"] for g in gaps), key=["green", "yellow", "red"].index,
                                           default="green"),
            "markets": len(markets), "venues": venues, "anomalies": flagged,
            "thresholds": THRESHOLDS, "notes": [HL_NOTE]}


class Today:
    """Today's counters, fed by the live tail; also keeps the last hour of rows per market."""

    def __init__(self, day: str, interval: int) -> None:
        self.day, self.interval, self.start = day, interval, day_start_ts(day)
        self.accs: dict[str, Acc] = {}
        self.ticks: set[int] = set()
        self.recent: dict[str, deque[tuple[int, int, bool, Optional[bool]]]] = {}

    def add(self, market: str, t: int, age: int, two_sided: bool, quote_ok: Optional[bool]) -> None:
        self.accs.setdefault(market, Acc(self.interval)).add(t, age, two_sided, quote_ok)
        self.ticks.add(t)
        q = self.recent.setdefault(market, deque())
        q.append((t, age, two_sided, quote_ok))
        while q and q[0][0] <= t - HOUR_S:
            q.popleft()

    def summary(self, now: float, window: str) -> dict[str, Any]:
        if window == "1h":
            lo = now - HOUR_S
            accs: dict[str, Acc] = {}
            for m, q in self.recent.items():
                acc = accs.setdefault(m, Acc(self.interval))
                for row in q:
                    if row[0] > lo:
                        acc.add(*row)
            ticks = [t for t in self.ticks if t > lo]
            return summarize(self.day, accs, ticks, HOUR_S // self.interval, "1h", "live")
        expected = max(1, int(now - self.start) // self.interval)
        return summarize(self.day, self.accs, self.ticks, expected, "all", "live")


def _files_sig(root: Path, day: str) -> list[tuple[str, int, int]]:
    return sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in (root / day).glob("*.csv*"))


def scan_day(root: Path, day: str, cache_dir: Optional[Path] = HEALTH_CACHE,
             quote_cache: Optional[Path] = None) -> dict[str, Any]:
    """A finished day's summary from one pass over its rows (levels not decoded), cached by
    the day's file names/sizes/mtimes and this module's source."""
    sig = _files_sig(root, day)
    key = hashlib.sha256(json.dumps([sig, _CODE]).encode()).hexdigest()[:16]
    path = cache_dir / f"{day}.json" if cache_dir else None
    if path is not None and path.exists():
        try:
            cached = json.loads(path.read_text())
            if cached.get("key") == key:
                return {**cached["summary"], "source": "cache"}
        except (OSError, ValueError):
            pass
    params, listed = store.read_manifest(root, day)
    interval = int(params.get("interval", 10))
    p = sim.Params(interval=interval)
    accs: dict[str, Acc] = {}
    ticks: set[int] = set()
    for m in listed:
        acc = accs[m.id] = Acc(interval)
        for t, age, bids, asks in store.read(root, day, m.id):
            acc.add(t, age, bool(bids) and bool(asks), None)
            ticks.add(t)
        if acc.fresh:            # shallow = fresh rows that never became a quote (Parquet-cached)
            acc.shallow = acc.fresh - len(load_day_quotes(root, day, m.id, p, cache_dir=quote_cache))
    summary = summarize(day, accs, ticks, 86400 // interval, "all", "scan")
    if path is not None:
        def write(tmp: Path) -> None:
            tmp.write_text(json.dumps({"key": key, "summary": summary}))
        atomic_write(path, write)
    return summary
