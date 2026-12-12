"""H1 strategy layer on the L2 queue replay: ALO quotes on Arcus during Arcus RTH, inventory
netted on Arcus and hedged on Lighter (taker, fixed delay) beyond a limit; six-way PnL split.

Fair value = Arcus microprice + k * (Lighter mid - Arcus mid - basis), basis = time-weighted EMA
of (Lighter mid - Arcus mid) with time constant basis_tau_s (the two venues sit a few bp apart, so
only Lighter's departure from that level is a lead). k = 0 ignores the leader; k = 1 leans fully on
Lighter, which leads ANT by < 1 s. Hedges take at most the Lighter top size per
Lighter frame (no deeper levels; the remainder waits for the next frame). Bid = fair rounded down to the tick, ask =
fair rounded up, each kept one tick inside the opposite touch (ALO). Quotes are refreshed on
every Arcus book event seen (engine time + feed delay).

Six components (USD, sum = total PnL marked to mid at the end):
  spread   Σ arcus fills (mid at fill − px) · dir · qty
  adverse  Σ arcus fills (mid at fill+30s − mid at fill) · dir · qty      (negative = adverse)
  fees     arcus maker + lighter taker fees (negative)
  funding  hourly rate × signed notional, per venue (negative = paid)
  hedge    Σ lighter fills (lighter mid at fill − px) · dir · qty         (crossing cost, negative)
  inventory  total − the five above (moves of carried inventory beyond 30 s, and the hedge leg)
"""
from __future__ import annotations

import bisect
import csv
import math
from array import array
from dataclasses import dataclass, field
from functools import partial
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from entropy_arb.cross.arcus_l2 import Event, Rebuilder
from entropy_arb.cross.l2sim import Sim, lognormal_sampler

ET = timezone(timedelta(hours=-5))   # shortcut: EST only (Dec–Mar); use zoneinfo once runs span DST


def in_arcus_rth(ts_us: int) -> bool:
    t = datetime.fromtimestamp(ts_us / 1e6, ET)
    return t.weekday() < 5 and 4 <= t.hour < 20      # 04:00–20:00 ET; holidays not excluded


class LighterTops:
    """Lighter top of book from tickrec's `lighter.<SYM>.csv` (srv_ms = Lighter frame time)."""

    def __init__(self, paths: Iterable[str]) -> None:
        self.ts, self.bid, self.ask = array("q"), array("d"), array("d")
        self.bid_sz, self.ask_sz = array("d"), array("d")
        for p in paths:
            with open(p) as f:
                for r in csv.DictReader(f):
                    if r["bid"] and r["ask"] and r["srv_ms"]:
                        self.ts.append(int(r["srv_ms"]) * 1000)
                        self.bid.append(float(r["bid"])); self.ask.append(float(r["ask"]))
                        self.bid_sz.append(float(r["bid_sz"] or 0)); self.ask_sz.append(float(r["ask_sz"] or 0))

    def at(self, ts_us: int) -> Optional[Tuple[float, float, float, float, int]]:
        """(bid, ask, bid size, ask size, frame index) of the last frame at or before ts_us."""
        i = bisect.bisect_right(self.ts, ts_us) - 1
        return (self.bid[i], self.ask[i], self.bid_sz[i], self.ask_sz[i], i) if i >= 0 else None


@dataclass
class Params:
    latency_us: int                   # feed = entry = cancel delay on Arcus
    queue: str                        # 'averse' | 'prop'
    k: float                          # weight on the Lighter lead
    quote_usd: float = 500.0
    limit_usd: float = 2000.0         # net exposure that triggers a Lighter hedge
    target_usd: float = 1000.0        # hedge back down to this
    gross_usd: float = 4000.0         # max |Arcus position|: stop quoting the side that grows it
    tick: float = 0.001
    basis_tau_s: float = 60.0
    hedge_delay_us: int = 300_000     # Lighter Standard taker speed bump (01)
    lighter_fee_bps: float = 0.0
    arcus_maker_fee_bps: float = 0.0
    arcus_funding_h: float = 0.0      # hourly rate, longs pay when positive
    lighter_funding_h: float = 0.0
    sample_seed: Optional[int] = None   # when set, feed/entry/cancel delays are lognormal draws (median = latency_us)
    sample_sigma: float = 0.33          # Arcus REST RTT fit (07); fixed delays when sample_seed is None


@dataclass
class Run:
    p: Params
    sim: Sim = field(init=False)
    pos_a: float = 0.0
    pos_l: float = 0.0
    cash: float = 0.0
    hedges: List[Tuple[int, float, float, float]] = field(default_factory=list)   # ts, qty(+buy), px, mid
    pending_hedge: List[Tuple[int, float]] = field(default_factory=list)          # due ts, qty
    seen_fills: int = 0
    basis: Optional[float] = None
    basis_us: int = 0
    funding: float = 0.0
    last_fund_us: Optional[int] = None
    l_idx: int = -1                    # Lighter frame whose top we last took from
    l_left: List[float] = field(default_factory=lambda: [0.0, 0.0])   # its untaken [ask, bid] size
    max_backlog_usd: float = 0.0       # largest due-but-unfilled hedge (top size too thin)

    def __post_init__(self) -> None:
        sampler = None
        if self.p.sample_seed is not None:
            med = {k: float(self.p.latency_us) for k in ("feed", "entry", "cancel")}
            sampler = lognormal_sampler(self.p.sample_seed * 100_000 + self.p.latency_us,
                                        med, self.p.sample_sigma)
        self.sim = Sim(self.p.latency_us, self.p.latency_us, self.p.latency_us, self.p.queue, sampler=sampler)

    def strategy(self, now: int, rb: Rebuilder, sim: Sim, lt: LighterTops) -> None:
        b, bs, a, as_ = rb.book.top()
        lq = lt.at(now)
        if None in (b, bs, a, as_) or lq is None or not in_arcus_rth(now):
            sim.requote(now, "buy", None); sim.requote(now, "sell", None)
            return
        assert b is not None and a is not None and bs is not None and as_ is not None
        mid = (a + b) / 2
        micro = (b * as_ + a * bs) / (bs + as_)
        gap = (lq[0] + lq[1]) / 2 - mid
        if self.basis is None:
            self.basis = gap
        else:
            w = 1 - math.exp(-max(0, now - self.basis_us) / (self.p.basis_tau_s * 1e6))
            self.basis += w * (gap - self.basis)
        self.basis_us = now
        fair = micro + self.p.k * (gap - self.basis)
        t = self.p.tick
        bid = min(math.floor((fair - 1e-12) / t) * t, a - t)
        ask = max(math.ceil((fair + 1e-12) / t) * t, b + t)
        gross = self.pos_a * mid
        sim.requote(now, "buy", (round(bid, 6), self.p.quote_usd / bid) if gross < self.p.gross_usd else None)
        sim.requote(now, "sell", (round(ask, 6), self.p.quote_usd / ask) if gross > -self.p.gross_usd else None)

    def after_event(self, now: int, lt: LighterTops) -> None:
        for f in self.sim.fills[self.seen_fills:]:
            q = f.qty if f.side == "buy" else -f.qty
            self.pos_a += q
            self.cash -= q * f.px + f.px * f.qty * self.p.arcus_maker_fee_bps / 1e4
        self.seen_fills = len(self.sim.fills)
        mid = self.sim.mid_at(now)
        lq = lt.at(now)
        if mid is None or lq is None:
            return
        if lq[4] != self.l_idx:                              # new Lighter frame: its top is available again
            self.l_idx, self.l_left = lq[4], [lq[3], lq[2]]
        due = [h for h in self.pending_hedge if h[0] <= now]
        self.pending_hedge = [h for h in self.pending_hedge if h[0] > now]
        backlog = 0.0
        for d, q in due:              # Lighter taker, only up to the top size; the rest waits for the next frame
            side = 0 if q > 0 else 1
            take = math.copysign(min(abs(q), self.l_left[side]), q)
            self.l_left[side] -= abs(take)
            if abs(q - take) > 1e-12:
                self.pending_hedge.append((d, q - take))
                backlog += abs(q - take) * mid
            if take == 0:
                continue
            px = lq[1] if q > 0 else lq[0]
            self.pos_l += take
            self.cash -= take * px + abs(take) * px * self.p.lighter_fee_bps / 1e4
            self.hedges.append((now, take, px, (lq[0] + lq[1]) / 2))
        self.max_backlog_usd = max(self.max_backlog_usd, backlog)
        net = (self.pos_a + self.pos_l + sum(q for _, q in self.pending_hedge)) * mid
        if abs(net) > self.p.limit_usd or (not in_arcus_rth(now) and abs(net) > 1e-9):
            keep = math.copysign(self.p.target_usd, net) if in_arcus_rth(now) else 0.0
            self.pending_hedge.append((now + self.p.hedge_delay_us, -(net - keep) / mid))
        if self.last_fund_us is not None and now // 3_600_000_000 != self.last_fund_us // 3_600_000_000:
            self.funding -= self.pos_a * mid * self.p.arcus_funding_h + self.pos_l * mid * self.p.lighter_funding_h
        self.last_fund_us = now

    def split(self, end_us: int, lt: LighterTops, horizon_s: float = 30.0) -> Dict[str, float]:
        mid_a = self.sim.mid_at(end_us) or 0.0
        lq = lt.at(end_us)
        mid_l = (lq[0] + lq[1]) / 2 if lq else mid_a
        total = self.cash + self.pos_a * mid_a + self.pos_l * mid_l + self.funding
        spread = adverse = 0.0
        for f in self.sim.fills:
            d = 1 if f.side == "buy" else -1
            m0 = self.sim.mid_at(f.ts_us) or f.px
            m1 = self.sim.mid_at(f.ts_us + int(horizon_s * 1e6)) or m0
            spread += (m0 - f.px) * d * f.qty
            adverse += (m1 - m0) * d * f.qty
        fees = -sum(f.px * f.qty for f in self.sim.fills) * self.p.arcus_maker_fee_bps / 1e4 \
            - sum(abs(q) * px for _, q, px, _ in self.hedges) * self.p.lighter_fee_bps / 1e4
        hedge = sum((m - px) * q for _, q, px, m in self.hedges)
        out = {"total": total, "spread": spread, "adverse": adverse, "fees": fees,
               "funding": self.funding, "hedge": hedge}
        out["inventory"] = total - sum(v for k, v in out.items() if k != "total")
        out.update(fills=float(len(self.sim.fills)), maker_usd=sum(f.px * f.qty for f in self.sim.fills),
                   hedge_usd=sum(abs(q) * px for _, q, px, _ in self.hedges), rejected=float(self.sim.rejected),
                   end_pos_a_usd=self.pos_a * mid_a, end_pos_l_usd=self.pos_l * mid_l,
                   max_backlog_usd=self.max_backlog_usd,
                   end_unhedged_usd=sum(q for _, q in self.pending_hedge) * mid_a)
        return out


def run_all(evs: Iterable[Tuple[Event, Rebuilder]], params: List[Params], lt: LighterTops) -> Tuple[List[Run], int]:
    """One pass over the events drives every configuration."""
    runs = [Run(p) for p in params]
    mids: Tuple[array, array] = (array("q"), array("d"))
    for r in runs:                                     # one shared mid series, not one per config
        r.sim.mids, r.sim.record_mids = mids, False
    callbacks = [(r, partial(r.strategy, lt=lt)) for r in runs]   # built once, not per event
    last = 0
    for ev, rb in evs:
        if not (rb.valid or ev.kind == "trade") or ev.ts_us is None:
            continue
        last = ev.ts_us
        if ev.kind == "book":
            b, _, a, _ = rb.book.top()
            if b is not None and a is not None:
                mids[0].append(ev.ts_us); mids[1].append((a + b) / 2)
        for r, cb in callbacks:
            r.sim.on_event(ev, rb, cb)
            r.after_event(ev.ts_us, lt)
    return runs, last
