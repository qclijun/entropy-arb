"""Reward share estimation and the Tuesday k calibration (spec 7.3).

Scoring model (spec section 2): a market's weekly maker pool is split per side,
and each side's budget is split by distance band -- 0-5 / 5-10 / 10-25 bps get
85% / 10% / 5%. Inside a band a quote's score is `notional * exp(-k * distance)`
and our share is our score over our score plus everyone else's. `k` is not
published, so it is an explicit hypothesis here: simulate one week's reward for
a grid of k, keep the k values whose simulated reward brackets the actual
`makerUSDC` from Tuesday, and intersect the brackets across weeks. An empty
intersection means the scoring model (snapshot spacing, band weights, distance
decay, pool split) is wrong, not that k is out of range.

Inputs are the reward week's per-minute depth snapshots (`tools/ondo_lp.py
sample`, binned; or tickrec raw books via `--ticks`, scored at exact distances) and our own resting orders derived from the append-only ledger, so the
simulation uses the quotes that were really in the book at each snapshot. The
reward is a time average over the whole week, so a minute without a depth sample
counts as a zero share: with a partial tape the result is a lower bound, which
`report()` says out loud.

Read-only: nothing here is imported by the trading core, and a failure only
means no calibration this week.
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import csv
import datetime as dt
import glob
import zlib
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import (TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Mapping,
                    Optional, Sequence, Tuple)

from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.window import weekly_budget

if TYPE_CHECKING:  # keeps aiohttp out of the read-only model's import path
    from entropy_arb.maker.venue_ondo import OndoCredentials

BPS = 1e4
WEEK = 7 * 86400.0
WEEK_MINUTES = WEEK / 60
SIDES = ("buy", "sell")
SIDE_COL = {"buy": "bid", "sell": "ask"}
# depth CSV columns, matching tools/ondo_lp.py's sampler (a test keeps them in sync)
BINS: Tuple[Tuple[str, float, float], ...] = (
    ("0_1", 0.0, 1.0), ("1_2", 1.0, 2.0), ("2_3", 2.0, 3.0), ("3_4", 3.0, 4.0),
    ("4_5", 4.0, 5.0), ("5_10", 5.0, 10.0), ("10_25", 10.0, 25.0))
# (lo_bps, hi_bps, share of that side's budget), spec section 2
BANDS: Tuple[Tuple[float, float, float], ...] = (
    (0.0, 5.0, 0.85), (5.0, 10.0, 0.10), (10.0, 25.0, 0.05))
BIN_EDGES = tuple((lo, hi) for _, lo, hi in BINS)
BAND_EDGES = tuple((lo, hi) for lo, hi, _ in BANDS)
# bin centres, only used to map each bin onto its band (bins never straddle a band edge)
BIN_DIST = tuple((lo + hi) / 2 for _, lo, hi in BINS)
BAND_OF_BIN = tuple(max(b for b, (lo, _, _) in enumerate(BANDS) if lo <= c) for c in BIN_DIST)

Quotes = Sequence[Tuple[str, float, float]]  # (side, distance_bps, resting_notional)
QuotesAt = Callable[["Snapshot"], Quotes]
Intervals = Tuple[Tuple[float, float], ...]


# ---------------------------------------------------------------- data loading

@dataclass(frozen=True)
class Snapshot:
    ts: float
    mid: float
    depth: Mapping[str, float]  # 'bid_0_1' / 'ask_10_25' -> resting notional USD
    spread_bps: float = 0.0
    # (side, distance_bps, notional) per price level, from a raw book (`load_depth_raw`);
    # when present it is scored instead of `depth`, at exact distances
    levels: Tuple[Tuple[str, float, float], ...] = ()
    weight: float = 1.0  # fraction of a minute slot this sample stands for


@dataclass(frozen=True)
class Resting:
    """One of our quotes: price, quantity and the interval it was in the book."""
    coid: str
    side: str
    px: float
    qty: float
    start: float
    end: float = math.inf
    fills: Tuple[Tuple[float, float], ...] = ()  # (ts, qty) booked against it

    def live_at(self, ts: float) -> bool:
        return self.start <= ts < self.end

    def remaining(self, ts: float) -> float:
        return max(0.0, self.qty - sum(q for t, q in self.fills if t <= ts))

    def live_notional(self, ts: float) -> float:
        """USD still resting at `ts`; 0 once terminal or fully filled."""
        if not self.live_at(ts):
            return 0.0
        qty = self.remaining(ts)
        return self.px * qty if qty > 0 else 0.0


def _epoch(text: Any) -> float:
    """ISO date/datetime -> epoch seconds; a naive value is UTC."""
    d = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.UTC)
    return d.timestamp()


def reward_week_start(ts: float) -> float:
    """Tuesday 00:00 UTC of the reward week containing `ts`.

    The schedule API's weeks run Tuesday to Tuesday (`weekStartUnix` 1793664000
    is 2026-11-03), which is why results are published Tuesday 00:00 UTC.
    """
    d = dt.datetime.fromtimestamp(ts, dt.UTC)
    start = d.date() - dt.timedelta(days=(d.weekday() - 1) % 7)
    return dt.datetime.combine(start, dt.time(0, 0), tzinfo=dt.UTC).timestamp()


def parse_week(text: str) -> float:
    """Reward-week start for a date (or datetime) inside that week."""
    return reward_week_start(_epoch(text))


def last_complete_week(now: float) -> float:
    """The most recently finished reward week; Tuesday runs calibrate this one."""
    return reward_week_start(now) - WEEK


def load_depth(path: str, symbol: str, start: float, end: float) -> List[Snapshot]:
    """One market's sampled depth rows inside [start, end)."""
    out: List[Snapshot] = []
    with open(path) as f:
        for r in csv.DictReader(f):
            if r["market"] != symbol or not r.get("mid"):
                continue
            ts = _epoch(r["time_utc"])
            mid = float(r["mid"])
            if not (start <= ts < end) or mid <= 0:
                continue
            depth = {f"{s}_{col}": float(r.get(f"{s}_{col}") or 0.0)
                     for s in ("bid", "ask") for col, _, _ in BINS}
            out.append(Snapshot(ts, mid, depth, float(r.get("spread_bps") or 0.0)))
    return sorted(out, key=lambda x: x.ts)


def _raw_lines(path: str) -> Iterable[str]:
    """Lines of a tickrec file: one gzip member per recorder start, and the file being
    written today ends mid-member, so read member by member and stop at a torn tail."""
    if not str(path).endswith(".gz"):
        with open(path, encoding="utf-8", errors="replace") as f:
            yield from f
        return
    dec, buf = zlib.decompressobj(16 + zlib.MAX_WBITS), b""
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            while chunk:
                try:
                    buf += dec.decompress(chunk)
                except zlib.error:
                    return
                chunk = b""
                if dec.eof:  # next member starts in unused_data
                    chunk, dec = dec.unused_data, zlib.decompressobj(16 + zlib.MAX_WBITS)
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                yield ln.decode("utf-8", errors="replace")


def load_depth_raw(paths: Sequence[str], market: str, start: float, end: float,
                   per_minute: int = 6, max_age: float = 300.0) -> List[Snapshot]:
    """Snapshots with exact `levels` from tickrec's `ondo.raw.tsv.gz` files.

    Each depthBooksPerps frame is a full book; the sample at t is the latest frame at or
    before t (exchange time). Ondo scores one random instant per minute, so each minute is
    sampled `per_minute` times at weight 1/per_minute: one instant per minute lets a
    seconds-long sweep of the top hand our quote a whole minute of 100% share. Frames only
    arrive on change, so a quiet book is carried forward up to `max_age` s; a longer gap
    (recorder down) leaves the sample out.
    """
    step = 60.0 / per_minute
    out: List[Snapshot] = []
    t = start
    last: Optional[Tuple[float, Dict[float, float], Dict[float, float]]] = None

    def emit(until: float) -> None:
        nonlocal t
        while t < min(until, end):
            if last is not None and t - last[0] <= max_age and last[1] and last[2]:
                bid, ask = max(last[1]), min(last[2])
                mid = (bid + ask) / 2
                lv = tuple((side, d, px * q) for side, book in (("buy", last[1]), ("sell", last[2]))
                           for px, q in book.items() if (d := _distance(px, mid)) < BANDS[-1][1])
                out.append(Snapshot(t, mid, {}, (ask - bid) / mid * BPS, lv, 1.0 / per_minute))
            t += step

    for path in paths:
        for line in _raw_lines(path):
            parts = line.split("\t", 2)
            if len(parts) < 3 or '"depthBooksPerps"' not in parts[2]:
                continue
            try:
                msg = json.loads(parts[2])
            except ValueError:
                continue
            if msg.get("type") != "update":
                continue
            for bk in msg.get("data") or []:
                if bk.get("market") != market or not bk.get("time"):
                    continue
                ts = _epoch(bk["time"])
                emit(ts)
                if last is None or ts >= last[0]:
                    last = (ts, {float(p): float(q) for p, q in bk.get("bids") or [] if float(q) > 0},
                            {float(p): float(q) for p, q in bk.get("asks") or [] if float(q) > 0})
    emit(end)
    return out


def load_orders(ledger: Ledger, market: str, venue: str = "ondo") -> List[Resting]:
    """Our non-IOC quotes from the ledger: place intent -> order_final, minus fills.

    Reduce-only unwind quotes are included: they rest in the book and are scored
    like any other quote. An order missing `order_final` (for example after a
    crash or shutdown race) is bounded by the next matching `(venue, market)`
    `cancel_all` or process `run` barrier by ledger `seq`; only orders placed
    after the last barrier stay open (`math.inf`).
    Orders that ended `rejected` or `lost` without a fill never rested and are dropped.
    """
    places = {e["coid"]: e for e in ledger.events("intent")
              if e.get("action") == "place" and e.get("venue") == venue
              and e.get("market") == market and not e.get("ioc")}
    finals = {e["coid"]: e["ts"] for e in ledger.events("order_final")
              if e.get("venue") == venue}
    # never in the book: a venue refusal (post-only cross) or a probe that never found it
    absent = {e["coid"] for e in ledger.events("order_final")
              if e.get("venue") == venue and e.get("state") in ("rejected", "lost")}
    fills: Dict[str, List[Tuple[float, float]]] = {}
    for f in ledger.events("fill"):
        if f.get("venue") == venue and f.get("coid") in places:
            fills.setdefault(f["coid"], []).append((f["ts"], float(f["qty"])))

    barriers: List[Tuple[int, float]] = [
        (int(e["seq"]), float(e["ts"]))
        for e in ledger.events("cancel_all")
        if e.get("venue") == venue and e.get("market") == market
    ]
    barriers.extend((int(e["seq"]), float(e["ts"])) for e in ledger.events("run"))
    barriers.sort(key=lambda item: item[0])
    barrier_seqs = [seq for seq, _ in barriers]

    out: List[Resting] = []
    for coid, e in places.items():
        if coid in absent and coid not in fills:
            continue
        start = float(e["ts"])
        if coid in finals:
            end = float(finals[coid])
        else:
            idx = bisect.bisect_right(barrier_seqs, int(e["seq"]))
            # Clamp to start so step-timestamp cancel_all slightly earlier than intent never yields end < start.
            end = max(start, barriers[idx][1]) if idx < len(barriers) else math.inf
        out.append(Resting(e["coid"], e["side"], float(e["px"]), float(e["qty"]),
                           start, end, tuple(sorted(fills.get(coid, [])))))
    return sorted(out, key=lambda o: (o.start, o.coid))


def load_orders_from_db(path: str, market: str, venue: str = "ondo") -> List[Resting]:
    """`load_orders` for a ledger path; a missing file means no quotes were recorded."""
    if not Path(path).exists():
        return []
    led = Ledger(path)
    try:
        return load_orders(led, market, venue)
    finally:
        led.close()


# -------------------------------------------------------------------- scoring

def _index(edges: Sequence[Tuple[float, float]], dist: float) -> Optional[int]:
    for i, (lo, hi) in enumerate(edges):
        if lo <= dist < hi:
            return i
    return None


def competitor_depth(depth: Mapping[str, float], quotes: Quotes) -> Dict[str, float]:
    """Remove our own resting notional from a sampled depth row.

    The public sampler sees our quotes like anyone else's, so scoring the raw
    row would make us compete with ourselves. Each quote is removed from the
    bin its distance falls in, clamped at zero for a snapshot that moved
    between the sampler's read and the ledger's state.
    """
    out = dict(depth)
    for side, dist, notional in quotes:
        i = _index(BIN_EDGES, dist)
        if i is None or notional <= 0:
            continue
        key = f"{SIDE_COL[side]}_{BINS[i][0]}"
        out[key] = max(0.0, out.get(key, 0.0) - notional)
    return out


def competitor_levels(levels: Sequence[Tuple[str, float, float]],
                      quotes: Quotes) -> Tuple[Tuple[str, float, float], ...]:
    """`competitor_depth` for a raw book: take each of our quotes out of the level at its
    distance (both come from `_distance` on the same mid); a quote not in the book is skipped."""
    out = list(levels)
    for side, dist, notional in quotes:
        if notional <= 0:
            continue
        hits = [i for i, (s, d, _) in enumerate(out) if s == side and abs(d - dist) < 1e-6]
        if hits:
            s, d, n = out[hits[0]]
            out[hits[0]] = (s, d, max(0.0, n - notional))
    return tuple(out)


def bin_weight(i: int, k: float) -> float:
    """Mean of exp(-k * d) over bin i, its notional spread evenly across the bin.

    The sampler keeps one notional per bin. Scoring it at the midpoint understates the
    bin, because exp is convex: at k=2 a 10-25 bp bin scores ~1e5x too low, which hands a
    quote resting at 10 bp nearly the whole band. Still an approximation; prefer `levels`.
    """
    _, lo, hi = BINS[i]
    return 1.0 if k == 0 else (math.exp(-k * lo) - math.exp(-k * hi)) / (k * (hi - lo))


def snapshot_shares(quotes: Quotes, depth: Mapping[str, float], k: float,
                    levels: Optional[Sequence[Tuple[str, float, float]]] = None,
                    ) -> Dict[Tuple[str, int], float]:
    """Our share of each (side, band) score at one snapshot.

    `quotes` are (side, distance_bps, resting_notional); everyone else is `levels`
    (exact distances) when given, else the binned `depth` (use `competitor_levels` /
    `competitor_depth` to remove our own quotes first). A side or band with no score
    at all yields 0, not "no competition".
    """
    ours = {side: [0.0] * len(BANDS) for side in SIDES}
    others = {side: [0.0] * len(BANDS) for side in SIDES}
    for side, dist, notional in quotes:
        b = _index(BAND_EDGES, dist)
        if b is not None and notional > 0:
            ours[side][b] += notional * math.exp(-k * dist)
    if levels is not None:
        for side, dist, notional in levels:
            b = _index(BAND_EDGES, dist)
            if b is not None and notional > 0:
                others[side][b] += notional * math.exp(-k * dist)
    else:
        for side in SIDES:
            for i, (col, _, _) in enumerate(BINS):
                notional = depth.get(f"{SIDE_COL[side]}_{col}", 0.0)
                if notional:
                    others[side][BAND_OF_BIN[i]] += notional * bin_weight(i, k)
    out: Dict[Tuple[str, int], float] = {}
    for side in SIDES:
        for b in range(len(BANDS)):
            total = ours[side][b] + others[side][b]
            out[(side, b)] = ours[side][b] / total if total > 0 else 0.0
    return out


@dataclass(frozen=True)
class Sim:
    """A week's simulated reward under one k hypothesis."""
    k: float
    reward_usd: float
    share: float                      # budget-weighted mean share over the week, 0..1
    by_band: Mapping[Tuple[str, int], float]  # mean share per (side, band)
    quoted_usd: float                 # mean resting notional per sampled snapshot
    snapshots: int                    # depth samples used
    minutes: float                    # minute slots the week's average covers
    touch_minutes: int                # samples where our own quote set the touch

    @property
    def coverage(self) -> float:
        return self.snapshots / self.minutes if self.minutes else 0.0


def _distance(px: float, mid: float) -> float:
    return abs(px / mid - 1.0) * BPS


def live_quotes(orders: Sequence[Resting], snap: Snapshot) -> List[Tuple[str, float, float]]:
    out = []
    for o in orders:
        notional = o.live_notional(snap.ts)
        if notional > 0:
            out.append((o.side, _distance(o.px, snap.mid), notional))
    return out


def actual_quotes(orders: Sequence[Resting]) -> QuotesAt:
    """Our really-rested quotes as a `QuotesAt` (for the depth-removal hook)."""
    return lambda snap: live_quotes(orders, snap)


def quotes_at_distance(orders: Sequence[Resting], size_usd: float, d_bps: float) -> QuotesAt:
    """Replace each live quote by one of `size_usd` at exactly `d_bps` (d_target what-if)."""
    def quotes(snap: Snapshot) -> Quotes:
        sides = sorted({o.side for o in orders if o.live_notional(snap.ts) > 0})
        return [(side, d_bps, size_usd) for side in sides]
    return quotes


def simulate_quotes(snapshots: Sequence[Snapshot], quotes: QuotesAt, k: float, budget_usd: float,
                    *, minutes: float = WEEK_MINUTES,
                    actual_quotes: Optional[QuotesAt] = None) -> Sim:
    """Mean share over the week's minute slots, scaled to the market's budget.

    `quotes(snapshot)` scores us. Our actual quotes are removed from the sampled
    depth as well; pass `actual_quotes` when the what-if scores different quotes
    than the ones really in the book. A minute with no depth sample, or with no
    quote resting, contributes a zero share, so a partial tape yields a lower
    bound (compare `coverage`).
    """
    sums: Dict[Tuple[str, int], float] = {(s, b): 0.0
                                          for s in SIDES for b in range(len(BANDS))}
    actual = actual_quotes or quotes
    quoted = touch = n = 0.0
    for snap in snapshots:
        q = list(quotes(snap))
        rested = list(actual(snap))
        n += snap.weight
        quoted += sum(notional for _, _, notional in q) * snap.weight
        if snap.spread_bps > 0 and any(d < snap.spread_bps / 2 for _, d, _ in rested):
            touch += snap.weight  # the sampled mid includes our own quote: distances are understated
        shares = (snapshot_shares(q, {}, k, competitor_levels(snap.levels, rested)) if snap.levels
                  else snapshot_shares(q, competitor_depth(snap.depth, rested), k))
        for key, share in shares.items():
            sums[key] += share * snap.weight
    means = {key: value / minutes for key, value in sums.items()}
    weighted = {side: sum(BANDS[b][2] * means[(side, b)] for b in range(len(BANDS)))
                for side in SIDES}
    share = (weighted["buy"] + weighted["sell"]) / 2
    return Sim(k, budget_usd * share, share, means, quoted / n if n else 0.0, round(n), minutes,
               round(touch))


def simulate(snapshots: Sequence[Snapshot], orders: Sequence[Resting], k: float,
             budget_usd: float, *, minutes: float = WEEK_MINUTES) -> Sim:
    return simulate_quotes(snapshots, lambda snap: live_quotes(orders, snap), k, budget_usd,
                           minutes=minutes)


def reward_curve(snapshots: Sequence[Snapshot], orders: Sequence[Resting],
                 ks: Iterable[float], budget_usd: float,
                 *, minutes: float = WEEK_MINUTES) -> Dict[float, Sim]:
    return {k: simulate(snapshots, orders, k, budget_usd, minutes=minutes) for k in ks}


# ---------------------------------------------------------------- calibration

@dataclass(frozen=True)
class WeekInput:
    week_start: float
    actual_usd: float
    snapshots: Sequence[Snapshot]
    orders: Sequence[Resting]
    budget_usd: float


@dataclass(frozen=True)
class WeekResult:
    week_start: float
    actual_usd: float
    budget_usd: float
    snapshots: int
    sims: Mapping[float, Sim]
    intervals: Intervals            # k values whose simulation brackets the actual
    reason: str                     # why `intervals` is empty, empty when it is not
    ratio: Optional[float]          # actual / simulated at `current_k`


@dataclass(frozen=True)
class Calibration:
    weeks: Tuple[WeekResult, ...]
    k: Intervals                            # intersection over weeks
    reason: str                             # why `k` is empty, empty when it is not
    suggested_d_target_bps: Optional[float]
    d_curve: Mapping[float, float]          # candidate d_target -> simulated reward/wk


def _merge(intervals: Iterable[Tuple[float, float]]) -> Intervals:
    out: List[Tuple[float, float]] = []
    for lo, hi in sorted(intervals):
        if out and lo <= out[-1][1] + 1e-9:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return tuple(out)


def intersect(*sets: Intervals) -> Intervals:
    """Intersection of interval sets, keeping disjoint pieces apart."""
    if not sets:
        return ()
    current: Intervals = tuple(sets[0])
    for other in sets[1:]:
        current = _merge((max(a, c), min(b, d)) for a, b in current for c, d in other
                         if max(a, c) <= min(b, d) + 1e-9)
    return current


def feasible_intervals(actual_usd: float,
                       curve: Mapping[float, float]) -> Tuple[Intervals, str]:
    """Grid points whose simulated reward brackets the actual one.

    Every bracketing neighbour pair contributes its span, merged where they
    touch, so a non-monotone curve (our quotes farther from mid than the
    competition's) still yields the full feasible set. No pair means no k on
    this grid reproduces the actual reward.
    """
    ks = sorted(curve)
    brackets = [(k1, k2) for k1, k2 in zip(ks, ks[1:])
                if (curve[k1] - actual_usd) * (curve[k2] - actual_usd) <= 0]
    if brackets:
        return _merge(brackets), ""
    values = [curve[k] for k in ks]
    return (), (f"actual ${actual_usd:,.2f} is outside the simulated range "
                f"[${min(values):,.2f}, ${max(values):,.2f}] over k in "
                f"[{ks[0]:g}, {ks[-1]:g}]: no k on this grid reproduces it")


def _midpoint(interval: Tuple[float, float]) -> float:
    return (interval[0] + interval[1]) / 2


def _slots(snapshots: Sequence[Snapshot]) -> int:
    """Minute slots covered (sub-minute raw samples carry fractional weights)."""
    return round(sum(s.weight for s in snapshots))


def calibrate(weeks: Sequence[WeekInput], *, ks: Sequence[float], current_k: float,
              d_candidates: Sequence[float] = (), d_slack: float = 0.10,
              size_usd: float = 0.0, minutes: float = WEEK_MINUTES) -> Calibration:
    results: List[WeekResult] = []
    for w in weeks:
        if not w.snapshots:
            results.append(WeekResult(w.week_start, w.actual_usd, w.budget_usd, 0, {}, (),
                                      "no depth snapshots for this week", None))
            continue
        sims = reward_curve(w.snapshots, w.orders, ks, w.budget_usd, minutes=minutes)
        if not any(s.quoted_usd > 0 for s in sims.values()):
            results.append(WeekResult(w.week_start, w.actual_usd, w.budget_usd,
                                      _slots(w.snapshots), sims, (),
                                      "no resting orders at any snapshot (the ledger has "
                                      "no quotes for this week)", None))
            continue
        intervals, reason = feasible_intervals(w.actual_usd,
                                               {k: s.reward_usd for k, s in sims.items()})
        ref = sims.get(current_k) or simulate(w.snapshots, w.orders, current_k, w.budget_usd,
                                              minutes=minutes)
        ratio = w.actual_usd / ref.reward_usd if ref.reward_usd > 0 else None
        results.append(WeekResult(w.week_start, w.actual_usd, w.budget_usd, _slots(w.snapshots),
                                  sims, intervals, reason, ratio))

    k: Intervals = ()
    missing = [r for r in results if not r.intervals]
    if not results:
        reason = "no week to calibrate"
    elif missing:
        reason = "; ".join(f"week {_day(r.week_start)}: {r.reason}" for r in missing)
    else:
        k = intersect(*[r.intervals for r in results])
        if k:
            reason = ""
        else:
            spread = ", ".join(f"{_day(r.week_start)} {_fmt(r.intervals)}" for r in results)
            reason = (f"weeks disagree ({spread}) so the intersection is empty: the scoring "
                      f"assumption (snapshot spacing, band weights, distance decay, pool "
                      f"split) is wrong; re-check it before quoting off k")

    d_curve: Dict[float, float] = {}
    suggested = None
    if k and d_candidates and size_usd > 0:
        k_mid = _midpoint(max(k, key=lambda iv: iv[1] - iv[0]))
        for d in d_candidates:
            totals = [simulate_quotes(w.snapshots, quotes_at_distance(w.orders, size_usd, d),
                                      k_mid, w.budget_usd, minutes=minutes,
                                      actual_quotes=actual_quotes(w.orders)).reward_usd
                      for w in weeks if w.snapshots]
            d_curve[d] = sum(totals) / len(totals) if totals else 0.0
        if d_curve:
            best = max(d_curve.values())
            suggested = max(d for d, v in d_curve.items() if v >= (1 - d_slack) * best)
    return Calibration(tuple(results), k, reason, suggested, d_curve)


# ------------------------------------------------------- actual reward history

def parse_history(payload: Any) -> Dict[float, float]:
    """week_start -> makerUSDC from `/v1/rewards/v2/history`, tolerant of its shape.

    A live read-only call on 2026-11-14 confirmed the container
    `{"result": {"totalUSDC": str, "weeks": [...]}}` (recorded in
    tests/fixtures/ondo-rewards-history-empty.json); that account had no reward
    weeks yet, so the per-week keys are still unknown and every plausible
    spelling is accepted. An empty result means "enter it by hand".
    """
    items = payload
    while isinstance(items, dict):
        items = next((items[key] for key in ("result", "history", "weeks", "data", "rewards")
                      if key in items), None)
    out: Dict[float, float] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        week = next((item[key] for key in ("weekStartUnix", "weekStart", "week_start", "week")
                     if item.get(key) is not None), None)
        amount = next((item[key] for key in ("makerUSDC", "maker_usdc", "makerRewardUSDC",
                                             "rewardUSDC", "usdc", "amount", "total")
                       if item.get(key) is not None), None)
        if week is None or amount is None:
            continue
        try:
            start = float(week)
        except (TypeError, ValueError):
            start = _epoch(week)
        out[reward_week_start(start)] = float(amount)
    return out


def reward_credentials(env: Mapping[str, str]) -> "OndoCredentials":
    """Credentials for the reward history only.

    The account that earns rewards is the production one, so default to
    production keys and host when available; an explicit `ONDO_SANDBOX_BASE_URL`
    or `ONDO_BASE_URL` still wins.
    """
    from entropy_arb.maker.venue_ondo import OndoCredentials

    if env.get("ONDO_SANDBOX_BASE_URL"):
        return OndoCredentials.from_env(env)
    if env.get("ONDO_API_KEY_ID") and env.get("ONDO_API_SECRET"):
        return OndoCredentials.from_env(env, sandbox=False)
    return OndoCredentials.from_env(env)


def fetch_history() -> Dict[float, float]:
    """Pull the authenticated reward history once; the caller falls back to manual input."""
    import aiohttp

    from entropy_arb.maker.venue_ondo import OndoRest

    async def go() -> Dict[float, float]:
        async with aiohttp.ClientSession() as session:
            rest = OndoRest(reward_credentials(os.environ), session=session)
            return parse_history(await rest.reward_history())

    return asyncio.run(go())


def load_actuals(path: str) -> Dict[float, float]:
    """CSV (`week,usd`) or a JSON object {week: usd} / list of rows."""
    if Path(path).suffix.lower() == ".json":
        raw = json.loads(Path(path).read_text())
        pairs = raw.items() if isinstance(raw, dict) else (
            (row.get("week") or row.get("week_start"), row.get("usd") or row.get("amount"))
            for row in raw)
        return {reward_week_start(_epoch(week)): float(usd) for week, usd in pairs
                if week is not None and usd is not None}
    out = {}
    with open(path) as f:
        for row in csv.reader(f):
            if len(row) >= 2 and row[0].strip() and not row[0].startswith("#"):
                try:
                    out[reward_week_start(_epoch(row[0]))] = float(row[1])
                except ValueError:
                    continue  # header
    return out


def schedule_budget(path: str, week_start: float, eligible_count: int) -> Optional[float]:
    """This market's weekly maker budget from a recorded schedule response."""
    if not Path(path).exists():
        return None
    return weekly_budget(json.loads(Path(path).read_text()), week_start, eligible_count)


# ------------------------------------------------------------------------- CLI

def _day(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).date().isoformat()


def _fmt(intervals: Intervals) -> str:
    return " ∪ ".join(f"[{lo:g}, {hi:g}]" for lo, hi in intervals) or "none"


def _k_grid(a: argparse.Namespace) -> List[float]:
    if a.k_step <= 0:
        raise SystemExit("--k-step must be positive")
    n = int(round((a.k_max - a.k_min) / a.k_step))
    return [round(a.k_min + i * a.k_step, 10) for i in range(n + 1)]


def _d_candidates(cfg: Mapping[str, Any]) -> List[float]:
    q = cfg["quote"]
    step = 0.5
    n = int(round((q["d_cap_bps"] - q["d_min_bps"]) / step))
    out = {round(q["d_target_bps"], 10)}
    out |= {round(q["d_min_bps"] + i * step, 10) for i in range(n + 1)}
    return sorted(d for d in out if q["d_min_bps"] <= d <= q["d_cap_bps"])


def _band_depth(depth_csv: str, symbol: str, start: float, end: float) -> str:
    """Context line from the research sampler: median 0-5 bps competing depth."""
    tools = str(Path(__file__).resolve().parents[2] / "tools")
    try:
        if tools not in sys.path:
            sys.path.insert(0, tools)
        from ondo_lp import band_depth  # type: ignore[import-not-found]  # noqa: PLC0415
        d = band_depth(depth_csv, symbol, start, end)
    except Exception:  # noqa: BLE001 - never fail a calibration over a context line
        return ""
    parts = []
    for weekend, name in ((False, "weekday"), (True, "weekend")):
        median, n = d[weekend]
        parts.append(f"{name} ${median:,.0f} (n={n})" if median is not None
                     else f"{name} no samples")
    return f"week {_day(start)} median 0-5 bps competing depth: " + ", ".join(parts)


def report(cal: Calibration, current_k: float, market: str) -> str:
    lines = [f"reward calibration: {market}"]
    partial = False
    touch = 0
    for r in cal.weeks:
        ratio = "n/a" if r.ratio is None else f"{r.ratio:.2f}"
        sim = next(iter(r.sims.values()), None)
        cover = f"sampled {sim.snapshots}/{sim.minutes:g} min" if sim else "no samples"
        partial |= bool(sim and sim.coverage < 1)
        touch += sim.touch_minutes if sim else 0
        at = (f"  sim@k={current_k:g} ${r.sims[current_k].reward_usd:,.2f}"
              if current_k in r.sims else "")
        lines.append(f"  week {_day(r.week_start)}  budget ${r.budget_usd:,.0f}  {cover}  "
                     f"actual ${r.actual_usd:,.2f}{at}  ratio {ratio}  "
                     f"k interval {_fmt(r.intervals) if r.intervals else 'none (' + r.reason + ')'}")
        if r.intervals:
            values = [s.reward_usd for k, s in r.sims.items()
                      if any(lo - 1e-9 <= k <= hi + 1e-9 for lo, hi in r.intervals)]
            lines.append(f"    simulated reward over that k range: "
                         f"${min(values):,.2f} - ${max(values):,.2f} "
                         f"({min(values) / r.budget_usd:.2%} - {max(values) / r.budget_usd:.2%} "
                         f"of the market budget)")
    if cal.k:
        lines.append(f"intersection over {len(cal.weeks)} week(s): k in {_fmt(cal.k)} "
                     f"(midpoint of the widest piece "
                     f"{_midpoint(max(cal.k, key=lambda iv: iv[1] - iv[0])):g})")
    else:
        lines.append(f"no k interval: {cal.reason}")
    if partial:
        lines.append("partial depth coverage: minutes without a sample count as a zero share, "
                     "so the simulated reward, ratio and k are lower bounds")
    if touch:
        lines.append(f"our quote was at the touch in {touch} sampled minute(s): the sampled "
                     f"mid includes our own orders, so those distances are understated")
    if cal.d_curve:
        curve = "  ".join(f"{d:g}: ${v:,.0f}" for d, v in sorted(cal.d_curve.items()))
        lines.append(f"simulated reward per week by d_target (k midpoint): {curve}")
        if cal.suggested_d_target_bps is not None:
            lines.append(f"suggested d_target {cal.suggested_d_target_bps:g} bps "
                         f"(widest within the reward slack; reward-only, markout not modelled)")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None, now: Optional[float] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="maker.example.yaml")
    p.add_argument("--depth-csv", help="override replay.depth_csv")
    p.add_argument("--ticks", metavar="GLOB",
                   help="score against tickrec raw books instead of the binned CSV, "
                        "e.g. 'logs/ticks/*/ondo.raw.tsv.gz' (exact distances)")
    p.add_argument("--ledger", help="override maker.ledger")
    p.add_argument("--week", action="append", default=[], metavar="DATE",
                   help="a date inside a reward week (repeatable); default: last complete week")
    p.add_argument("--actual", type=float, help="actual weekly makerUSDC for the single week")
    p.add_argument("--actuals", metavar="FILE", help="CSV/JSON of week -> makerUSDC")
    p.add_argument("--market-budget", type=float, help="override the schedule-derived budget")
    p.add_argument("--k-min", type=float, default=0.0)
    p.add_argument("--k-max", type=float, default=5.0)
    p.add_argument("--k-step", type=float, default=0.25)
    p.add_argument("--current-k", type=float, default=0.0,
                   help="k the current d_target assumes (research default: 0 = flat in band)")
    p.add_argument("--d-slack", type=float, default=0.10,
                   help="reward fraction we may give up to widen d_target")
    p.add_argument("--json", dest="json_out", metavar="FILE")
    a = p.parse_args(argv)

    cfg, _ = load_maker_config(a.config)
    market = cfg["maker"]["market"]
    symbol = market.removesuffix("-USD.P")
    depth_csv = a.depth_csv or cfg["replay"]["depth_csv"]
    ledger_path = a.ledger or cfg["maker"]["ledger"]

    if a.actuals:
        actuals = load_actuals(a.actuals)
    elif a.actual is not None:
        if len(a.week) > 1:
            raise SystemExit("--actual takes one week; use --actuals for several")
        week = parse_week(a.week[0]) if a.week else last_complete_week(
            now if now is not None else dt.datetime.now(dt.UTC).timestamp())
        actuals = {week: a.actual}
    else:
        try:
            actuals = fetch_history()
        except Exception as exc:  # noqa: BLE001 - no credentials / offline: fall back
            raise SystemExit(f"could not fetch /v1/rewards/v2/history ({exc}); "
                             f"pass --actual or --actuals") from exc
        if not actuals:
            raise SystemExit("reward history returned no weekly makerUSDC rows; "
                             "pass --actual or --actuals")
    if a.week:
        wanted = {parse_week(w) for w in a.week}
        actuals = {w: v for w, v in actuals.items() if w in wanted}
        if not actuals:
            raise SystemExit("no --week overlaps the actual rewards given")

    orders = load_orders_from_db(ledger_path, market)
    weeks: List[WeekInput] = []
    for week in sorted(actuals):
        budget = a.market_budget or schedule_budget(
            cfg["replay"]["schedule_json"], week, cfg["window"]["eligible_count"]) or float(
            cfg["window"]["min_weekly_budget_usd"])
        snaps = (load_depth_raw(sorted(glob.glob(a.ticks)), market, week, week + WEEK) if a.ticks
                 else load_depth(depth_csv, symbol, week, week + WEEK))
        weeks.append(WeekInput(week, actuals[week], snaps, orders, budget))
    cal = calibrate(weeks, ks=_k_grid(a), current_k=a.current_k,
                    d_candidates=_d_candidates(cfg), d_slack=a.d_slack,
                    size_usd=float(cfg["quote"]["size_usd"]))
    print(report(cal, a.current_k, market))
    for w in weeks:
        line = _band_depth(depth_csv, symbol, w.week_start, w.week_start + WEEK)
        if line:
            print(line)
    if a.json_out:
        Path(a.json_out).write_text(json.dumps({
            "market": market, "current_k": a.current_k,
            "weeks": [{"week_start": _day(r.week_start), "actual_usd": r.actual_usd,
                       "budget_usd": r.budget_usd,
                       "coverage": {"snapshots": r.snapshots,
                                    "minutes": next(iter(r.sims.values())).minutes
                                    if r.sims else WEEK_MINUTES},
                       "intervals": r.intervals, "reason": r.reason, "ratio": r.ratio,
                       "sim_usd": {f"{k:g}": s.reward_usd for k, s in r.sims.items()}}
                      for r in cal.weeks],
            "k": cal.k, "reason": cal.reason,
            "suggested_d_target_bps": cal.suggested_d_target_bps,
            "d_curve": {f"{d:g}": v for d, v in cal.d_curve.items()}}, indent=2))
    return 0 if cal.k else 2


if __name__ == "__main__":
    raise SystemExit(main())
