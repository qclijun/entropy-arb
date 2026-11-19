"""One-command replay gate (spec 7.1 gate 1): baseline weekend + injected faults.

The baseline replays the recorded Ondo depth, public trades and Lighter book
through the real core and checks the invariants the spec makes non-negotiable:
the ledger always agrees with both simulated venues, a side never has two live
quotes, resting quotes obey the section-5 position rules, nothing rests after
the window close, and both legs are flat (or hedged) through the Sunday
switch. The fault scenarios replay short slices around one injected condition
each and assert the section 6.3 action and recovery.

This is a verification tool, not a strategy: it exits non-zero on any failed
check, and refuses a full-weekend claim unless the tape actually covers the
Friday open through the Monday cash close (use `--allow-partial` for a
documented partial tape).
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as dt
import json
import sys
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.core import Core
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.replay import (DepthRow, Fault, HedgeTop, Step, Trade, _ts, core_level,
                                      load_depth, load_hedge_book, load_trades, replay)
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.window import CASH_CLOSE, CASH_OPEN, ET, OPEN, Weekend, _at as _at_et, weekend_for


BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")
MAX_DEPTH_GAP_SEC = 300.0


@dataclass
class Tape:
    depth: List[DepthRow]
    trades: List[Trade]
    hedge: List[HedgeTop]

    def slice(self, start: float, end: float) -> "Tape":
        prior_depth = [x for x in self.depth if x[0] <= start][-1:]
        prior_hedge = [x for x in self.hedge if x[0] <= start][-1:]
        return Tape(
            prior_depth + [x for x in self.depth if start < x[0] < end],
            [x for x in self.trades if start <= x[0] < end],
            prior_hedge + [x for x in self.hedge if start < x[0] < end],
        )


@dataclass
class Run:
    scenario: str
    description: str
    cfg: Dict[str, Any]
    ledger: Ledger
    trace: List[Step]
    alerts: List[str]
    weekend: Weekend


@dataclass
class Scenario:
    name: str
    description: str
    cfg: Dict[str, Any]
    tape: Tape
    weekend: Weekend
    faults: Dict[float, Fault] = field(default_factory=dict)
    checks: Tuple[Callable[[Run], List[str]], ...] = ()


def _gate_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Loss limits are ticket 10's concern; the gate must keep quoting."""
    out = copy.deepcopy(cfg)
    out["risk"]["weekly_loss_usd"] = 1e9
    out["risk"]["total_loss_usd"] = 1e9
    return out


def load_tape(cfg: Dict[str, Any]) -> Tape:
    symbol = cfg["maker"]["market"].removesuffix("-USD.P")
    r = cfg["replay"]
    hmarket = f"lighter.{cfg['hedge']['market']}"
    return Tape(sorted(load_depth(r["depth_csv"], symbol, 0.0, float("inf")),
                       key=lambda x: x[0]),
                sorted(load_trades(r["trades_csv"], 0.0, float("inf")), key=lambda x: x[0]),
                sorted(load_hedge_book(r["hedge_book_csv"], 0.0, float("inf"), market_id=hmarket),
                       key=lambda x: x[0]))


def _depth_notional(row: Dict[str, str]) -> float:
    return sum(float(row[f"{side}_{b}"]) for side in ("bid", "ask") for b in BINS)


def _anchor(tape: Tape, lo: float, hi: float) -> float:
    """A liquid depth row to inject faults around."""
    for ts, row in tape.depth:
        if lo <= ts <= hi and _depth_notional(row) >= 20_000:
            return ts
    for ts, _ in tape.depth:
        if lo <= ts <= hi:
            return ts
    raise SystemExit("no depth row in the fault window")


def _next_depth(tape: Tape, after: float) -> float:
    return next(ts for ts, _ in tape.depth if ts > after)


def _risk(run: Run, trigger: str, active: bool = True) -> bool:
    return any(e["kind"] == "risk_level" and e["trigger"] == trigger and e["active"] == active
               for e in run.ledger.events("risk_level"))


def _quote_steps(run: Run, start: float, end: float) -> List[Step]:
    return [s for s in run.trace if start <= s.ts < end
            and s.open_bids + s.open_asks > s.unwind_orders]


def _flat_all(run: Run, start: float, end: float) -> bool:
    """Every step in [start, end] with a mid is inside the hedge dead zone."""
    h = run.cfg["sim_hedge"]
    seen = False
    for s in run.trace:
        if start <= s.ts <= end and s.mid:
            seen = True
            dead = max(h["min_qty"], h["min_notional_usd"] / s.mid)
            if abs(s.ondo_booked + s.hedge_booked) > dead + 1e-9:
                return False
    return seen


def integrity(run: Run) -> List[str]:
    """Invariants that must hold in every scenario."""
    out: List[str] = []
    if not run.trace:
        return ["no replay steps"]
    mismatch = max(max(abs(s.ondo_booked - s.ondo_venue), abs(s.hedge_booked - s.hedge_venue))
                   for s in run.trace)
    if mismatch > 1e-9:
        out.append(f"ledger/venue mismatch {mismatch:.3g}")
    doubles = sum(s.open_bids > 1 or s.open_asks > 1 for s in run.trace)
    if doubles:
        out.append(f"{doubles} steps with two orders on a side")
    bad = sum(s.bad_quotes for s in run.trace)
    if bad:
        out.append(f"{bad} resting quotes break the section-5 position rules")
    after = sum(s.open_bids + s.open_asks > s.unwind_orders for s in run.trace
                if s.ts >= run.weekend.close_ts)
    if after:
        out.append(f"{after} steps with weekend quotes after the close")
    h = run.cfg["sim_hedge"]
    switch = run.weekend.close_ts + run.cfg["window"]["t_end_buffer_sec"]
    naked = [s for s in run.trace if s.ts >= switch and s.mid and
             abs(s.ondo_booked + s.hedge_booked) > max(
                 h["min_qty"], h["min_notional_usd"] / s.mid) + 1e-9]
    if naked:
        s = naked[0]
        out.append(f"naked exposure {abs(s.ondo_booked + s.hedge_booked):.4g} at {_et(s.ts)}")
    return out


def _et(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, ET).strftime("%a %m-%d %H:%M ET")


def _metrics(run: Run) -> Dict[str, Any]:
    places = [e for e in run.ledger.events("intent") if e["action"] == "place"]
    quotes = [e for e in places if e["venue"] != "lighter" and not e.get("ioc")]
    hedges = [e for e in places if e["venue"] == "lighter"]
    fills = run.ledger.events("fill")
    ondo_fills = [e for e in fills if e["venue"] != "lighter"]
    bps = sorted(x for s in run.trace for x in s.quote_bps)
    def pct(p: float) -> Optional[float]:
        if not bps:
            return None
        return round(bps[min(len(bps) - 1, int(p * len(bps)))], 2)
    levels = [e for e in run.ledger.events("risk_level") if e["active"]]
    switch = run.weekend.close_ts + run.cfg["window"]["t_end_buffer_sec"]
    late = switch - 3 * 3600.0  # the depth collapse starts around 17:00 ET
    rest = []
    for side in ("buy", "sell"):
        ts = sorted(e["ts"] for e in quotes if e["side"] == side)
        rest += [b - a for a, b in zip(ts, ts[1:]) if b > a]
    rest.sort()
    max_pos_usd = max(abs(s.ondo_booked) * (s.mid or 0.0) for s in run.trace)
    def rp(p: float) -> Optional[float]:
        if not rest:
            return None
        return round(rest[min(len(rest) - 1, int(p * len(rest)))], 1)
    return {
        "scenario": run.scenario,
        "description": run.description,
        "steps": len(run.trace),
        "quotes": len(quotes),
        "hedges": len(hedges),
        "fills": len(fills),
        "ondo_fills": len(ondo_fills),
        "max_net_base": round(max(abs(s.ondo_booked + s.hedge_booked) for s in run.trace), 6),
        "max_position_usd": round(max_pos_usd, 2),
        "rest_p05_sec": rp(0.05),
        "rest_p50_sec": rp(0.50),
        "rest_min_sec": rest[0] if rest else None,
        "quote_bps_p05": pct(0.05),
        "quote_bps_p50": pct(0.50),
        "quote_bps_p95": pct(0.95),
        "quote_bps_max": pct(1.0),
        "quotes_last_3h": sum(late <= e["ts"] < switch for e in quotes),
        "fills_last_3h": sum(late <= e["ts"] < switch for e in fills),
        "ondo_fills_last_3h": sum(late <= e["ts"] < switch for e in ondo_fills),
        "risk_counts": {f"{t}/{level}": sum(e["trigger"] == t and e["level"] == level
                                            for e in levels)
                        for t, level in sorted({(e["trigger"], e["level"]) for e in levels})},
        "final_level": core_level(run.ledger),
    }


def _run(scenario: Scenario) -> Tuple[Run, List[str]]:
    ledger = Ledger(":memory:")
    alerts: List[str] = []

    async def alert(text: str) -> None:
        alerts.append(text)

    trace = asyncio.run(replay(scenario.cfg, "", scenario.tape.depth, scenario.tape.trades,
                               ledger, scenario.tape.hedge, weekend=scenario.weekend,
                               faults=scenario.faults, alert=alert))
    run = Run(scenario.name, scenario.description, scenario.cfg, ledger, trace, alerts,
              scenario.weekend)
    failures = integrity(run)
    for check in scenario.checks:
        failures += check(run)
    return run, failures


def _check_baseline(run: Run) -> List[str]:
    out: List[str] = []
    for e in run.ledger.events("risk_level"):
        if e["active"] and e["level"] in ("L2", "L3", "HALT"):
            out.append(f"baseline entered {e['level']} {e['trigger']}")
            break
    if not run.ledger.events("window_close"):
        out.append("baseline never closed the window")
    checks = run.ledger.events("window_check")
    if not checks or not checks[0]["ok"]:
        out.append("baseline 19:45 check did not pass")
    if len([e for e in run.ledger.events("intent") if e["venue"] != "lighter"
            and e["action"] == "place" and not e.get("ioc")]) < 10:
        out.append("baseline placed too few quotes")
    if not run.ledger.events("fill"):
        out.append("baseline had no fills")
    cap = run.cfg["quote"]["pos_cap_usd"] + run.cfg["quote"]["size_usd"]
    if any(abs(s.ondo_booked) * (s.mid or 0.0) > cap * 1.01 for s in run.trace):
        out.append("baseline exceeded the position cap by more than one quote")
    return out


def _check_stale(run: Run, t0: float, t1: float, cool: float) -> List[str]:
    out = []
    if not (_risk(run, "stale_book", True) and _risk(run, "stale_book", False)):
        out.append("stale_book did not trip and recover at L1")
    if _quote_steps(run, t0 + 120.0, t1):
        out.append("quoted while the book was stale")
    resume = t1 + 120.0 + cool + 5.0
    if not _quote_steps(run, resume, resume + 120.0):
        out.append("did not resume quoting after T_cool")
    return out


def _check_push(run: Run, t0: float, t1: float) -> List[str]:
    out = []
    if not (_risk(run, "push_down", True) and _risk(run, "push_down", False)):
        out.append("push_down did not trip and clear at L1")
    if _quote_steps(run, t0 + 12.0, t1):
        out.append("quoted during the private-stream outage")
    if not _quote_steps(run, t1 + 40.0, t1 + 180.0):
        out.append("did not resume quoting after reconnect + reconcile")
    return out


def _check_reject(run: Run) -> List[str]:
    out = []
    backs = [e for e in run.ledger.events("side_backoff")]
    if not backs:
        out.append("consecutive post-only rejects did not trigger a side backoff")
    if not any(e["result"] == "rejected_post_only"
               for e in run.ledger.events("place_result")):
        out.append("no post-only rejection was injected")
    if backs and not _quote_steps(run, backs[0]["until"] + 5.0, backs[0]["until"] + 180.0):
        out.append("did not resume quoting after the backoff")
    if backs:
        paused, other = backs[0]["side"], "asks" if backs[0]["side"] == "buy" else "bids"
        during = [s for s in run.trace if backs[0]["ts"] + 5.0 <= s.ts < backs[0]["until"]]
        if during and not any(getattr(s, "open_" + other) for s in during):
            out.append("the other side also stopped quoting during the backoff")
    return out


def _check_unknown(run: Run) -> List[str]:
    out = []
    unknown = [e for e in run.ledger.events("place_result") if e["result"] == "unknown"]
    if not unknown:
        out.append("no unknown place result")
    for e in unknown:
        places = [p for p in run.ledger.events("intent")
                  if p["action"] == "place" and p["coid"] == e["coid"]]
        if len(places) != 1:
            out.append(f"unknown order {e['coid']} was sent {len(places)} times")
    return out


def _check_hedge_fail(run: Run) -> List[str]:
    out = []
    if not _risk(run, "unhedged", True):
        out.append("unhedged exposure did not enter L2")
    if not _risk(run, "hedge_failed", True):
        out.append("persistent hedge failure did not enter L3")
    targets = run.ledger.events("close_target")
    if not targets:
        out.append("L3 did not set a close target")
    elif not any(t["target"] > 0 and not t["hedge_tradable"] for t in targets):
        out.append("L3 did not match a non-zero Lighter leg")
    if not any(a.startswith("[L2]") or a.startswith("[L3]") for a in run.alerts):
        out.append("L2/L3 was not alerted")
    if run.trace:
        s, h = run.trace[-1], run.cfg["sim_hedge"]
        dead = max(h["min_qty"], h["min_notional_usd"] / (s.mid or 1.0))
        if abs(s.ondo_booked + s.hedge_booked) > dead + 1e-9:
            out.append("L3 did not leave the legs matched")
    return out


def _check_sunday(run: Run, at: float) -> List[str]:
    out = []
    checks = run.ledger.events("window_check")
    if not checks or checks[0]["ok"]:
        out.append("19:45 check passed despite an unconfirmed hedge")
    elif not checks[0]["live_orders"]:
        out.append("19:45 check did not see the live hedge order")
    if not _risk(run, "weekend_close", True):
        out.append("19:45 check did not enter L3")
    switch = run.weekend.close_ts + run.cfg["window"]["t_end_buffer_sec"]
    if not _flat_all(run, at + 60.0, switch):
        out.append("legs were not matched from the L3 unwind through 20:00")
    return out


def build_scenarios(cfg: Dict[str, Any], tape: Tape, weekend: Weekend,
                    start: float, end: float) -> List[Scenario]:
    g = _gate_cfg(cfg)
    scenarios: List[Scenario] = []
    base_tape = tape.slice(start, end)
    scenarios.append(Scenario("baseline", "full available weekend tape", g, base_tape,
                              weekend, {}, (_check_baseline,)))

    lo = max(start + 3600.0, weekend.open_ts + 3600.0)
    hi = min(weekend.close_ts - 3600.0, end)
    t0 = _anchor(tape, lo, hi)
    t1 = _next_depth(tape, t0 + 120.0)
    mid = next(row for ts, row in tape.depth if ts == t0)["mid"]

    stale_depth = [x for x in tape.depth if not (t0 <= x[0] < t1 + 120.0)]
    stale_tape = Tape(stale_depth, tape.trades, tape.hedge).slice(t0 - 300.0, t1 + 420.0)
    scenarios.append(Scenario("stale-book", "remove depth for 2.5 min", g, stale_tape,
                              weekend, {},
                              (partial(_check_stale, t0=t0, t1=t1,
                                       cool=g["risk"]["t_cool_sec"]),)))

    def down(ondo: SimVenue, lighter: SimVenue, core: Core, ts: float) -> None:
        ondo.down_since = ts

    def up(ondo: SimVenue, lighter: SimVenue, core: Core, ts: float) -> None:
        ondo.down_since = None

    down_tape = tape.slice(t0 - 300.0, t1 + 300.0)
    scenarios.append(Scenario("push-down", "Ondo private stream down > 10 s", g, down_tape,
                              weekend, {t0: down, t1: up},
                              (partial(_check_push, t0=t0, t1=t1),)))

    def reject(ondo: SimVenue, lighter: SimVenue, core: Core, ts: float) -> None:
        ondo.inject_post_only_reject(6, side="buy")

    reject_tape = tape.slice(t0 - 300.0, t1 + 180.0)
    scenarios.append(Scenario("post-only-reject", "six post-only rejections", g, reject_tape,
                              weekend, {t0: reject}, (_check_reject,)))

    def unknown(ondo: SimVenue, lighter: SimVenue, core: Core, ts: float) -> None:
        ondo.inject_unknown(executed=True)

    unknown_tape = tape.slice(t0 - 300.0, t1 + 180.0)
    scenarios.append(Scenario("unknown-place", "place times out, order did execute", g,
                              unknown_tape, weekend, {t0: unknown}, (_check_unknown,)))

    t_pre = max(ts for ts, _ in tape.depth if ts < t0 - 30.0)

    def seed_hedge(ondo: SimVenue, lighter: SimVenue, core: Core, ts: float) -> None:
        ondo.inject_fill(g["maker"]["market"], "buy", float(mid), 1.0)

    def fill_and_fail(ondo: SimVenue, lighter: SimVenue, core: Core, ts: float) -> None:
        ondo.inject_fill(g["maker"]["market"], "buy", float(mid), 2.0)
        lighter.inject_error(10 ** 9)

    hedge_tape = tape.slice(t_pre - 300.0, t0 + 480.0)
    scenarios.append(Scenario("hedge-fail", "Lighter rejects every hedge IOC", g, hedge_tape,
                              weekend, {t_pre: seed_hedge, t0: fill_and_fail},
                              (_check_hedge_fail,)))

    # Sunday 19:45: fill just before the close, leave the hedge IOC unresolved.
    check = weekend.check_ts
    switch = weekend.close_ts + cfg["window"]["t_end_buffer_sec"]
    sunday_start = max(start, weekend.close_ts - 600.0)
    sunday_tape = tape.slice(sunday_start, switch + 180.0)
    fill_ts = max(t for t, _ in sunday_tape.depth if t < weekend.close_ts)
    fill_row = next(row for t, row in sunday_tape.depth if t == fill_ts)
    scfg = _gate_cfg(cfg)
    scfg["lifecycle"]["unknown_window_sec"] = check - fill_ts + 600.0

    def unresolved(ondo: SimVenue, lighter: SimVenue, *_args: Any) -> None:
        ondo.inject_fill(scfg["maker"]["market"], "buy", float(fill_row["mid"]),
                         2000.0 / float(fill_row["mid"]))
        lighter.inject_unknown(executed=False)

    scenarios.append(Scenario("sunday-check", "hedge IOC unknown at the 19:45 check", scfg,
                              sunday_tape, weekend, {fill_ts: unresolved},
                              (partial(_check_sunday, at=check),)))
    return scenarios


def _covers(times: Iterable[float], lo: float, hi: float,
            gap: Optional[float] = None) -> Tuple[bool, str]:
    inside = [t for t in times if lo <= t <= hi]
    if not inside:
        return False, "no rows"
    if inside[0] > lo + 300.0:
        return False, f"starts {inside[0] - lo:.0f}s after the open"
    if inside[-1] < hi - 300.0:
        return False, f"ends {hi - inside[-1]:.0f}s before the required close"
    if gap is not None:
        worst = max((b - a for a, b in zip(inside, inside[1:])), default=0.0)
        if worst > gap:
            return False, f"gap {worst / 60:.0f} min > {gap / 60:.0f} min"
    return True, f"{_et(inside[0])}..{_et(inside[-1])}"


def coverage(tape: Tape, weekend: Weekend, buffer_sec: float,
             max_gap_sec: float = MAX_DEPTH_GAP_SEC) -> Tuple[bool, str]:
    switch = weekend.close_ts + buffer_sec
    depth_ok, depth = _covers([t for t, _ in tape.depth], weekend.open_ts, switch,
                              max_gap_sec)
    hedge_ok, hedge = _covers([t for t, _, _ in tape.hedge], weekend.open_ts,
                              weekend.cash_close_ts)
    trades_ok, trades = _covers([t for t, _, _, _ in tape.trades], weekend.open_ts,
                                weekend.cash_close_ts)
    what = f"depth {depth}, hedge {hedge}, trades {trades}"
    return depth_ok and hedge_ok and trades_ok, what


def find_gaps(times: Iterable[float], lo: float, hi: float,
              max_gap_sec: float = MAX_DEPTH_GAP_SEC) -> List[Tuple[float, float]]:
    """Return [start, end] intervals within [lo, hi] that lack samples longer than `max_gap_sec`."""
    if hi <= lo:
        return []
    inside = sorted(t for t in times if lo <= t <= hi)
    if not inside:
        return [(lo, hi)] if (hi - lo) > max_gap_sec else []
    gaps: List[Tuple[float, float]] = []
    if inside[0] - lo > max_gap_sec:
        gaps.append((lo, inside[0]))
    for a, b in zip(inside, inside[1:]):
        if b - a > max_gap_sec:
            gaps.append((a, b))
    if hi - inside[-1] > max_gap_sec:
        gaps.append((inside[-1], hi))
    return gaps


def _fmt_gaps(gaps: List[Tuple[float, float]]) -> List[Dict[str, Any]]:
    return [{"start": a, "end": b, "start_et": _et(a), "end_et": _et(b),
             "minutes": round((b - a) / 60.0, 1)} for a, b in gaps]


def _session_minutes(times: Iterable[float], day_start: float, day_end: float,
                     rth_lo: float, rth_hi: float) -> Tuple[int, int]:
    """Count distinct sampled UTC minutes in [day_start, day_end) split into (rth, offhours)."""
    rth_cap = min(rth_hi, day_end)
    rth: set[int] = set()
    off: set[int] = set()
    for t in times:
        if not (day_start <= t < day_end):
            continue
        m = int(t // 60)
        if rth_lo <= t < rth_cap:
            rth.add(m)
        elif not (rth_lo <= t < rth_hi):
            off.add(m)
    return len(rth), len(off)


def tape_coverage_report(tape: Tape, window_cfg: Mapping[str, Any],
                         *, max_gap_sec: float = MAX_DEPTH_GAP_SEC,
                         now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Summarize weekend gate readiness and weekday (RTH + offhours) coverage and gaps."""
    depth_ts = [t for t, _ in tape.depth]
    trade_ts = [t for t, _, _, _ in tape.trades]
    hedge_ts = [t for t, _, _ in tape.hedge]
    all_ts = depth_ts + trade_ts + hedge_ts
    if not all_ts:
        return {"span": None, "weekends": [], "weekdays": [], "full_weekends": []}

    min_ts = min(all_ts)
    cutoff = max(all_ts) if now_ts is None else now_ts
    buf = float(window_cfg["t_end_buffer_sec"])

    weekends: List[Dict[str, Any]] = []
    wk = weekend_for(min_ts, window_cfg)
    while wk.open_ts <= max(max(all_ts), cutoff):
        base_full, summary = coverage(tape, wk, buf, max_gap_sec=max_gap_sec)
        switch = wk.close_ts + buf
        d_hi = min(switch, cutoff)
        h_hi = min(wk.cash_close_ts, cutoff)
        d_gaps = _fmt_gaps(find_gaps(depth_ts, wk.open_ts, d_hi, max_gap_sec))
        h_gaps = _fmt_gaps(find_gaps(hedge_ts, wk.open_ts, h_hi, max_gap_sec))
        full = base_full and not h_gaps
        weekends.append({
            "label": f"{_et(wk.open_ts)} -> {_et(wk.cash_close_ts)}",
            "trading_day": wk.trading_day.isoformat(),
            "open_ts": wk.open_ts,
            "close_ts": wk.close_ts,
            "switch_ts": switch,
            "cash_close_ts": wk.cash_close_ts,
            "full": full,
            "coverage_summary": summary,
            "depth_rows": sum(wk.open_ts <= t <= switch for t in depth_ts),
            "hedge_rows": sum(wk.open_ts <= t <= wk.cash_close_ts for t in hedge_ts),
            "trade_rows": sum(wk.open_ts <= t <= wk.cash_close_ts for t in trade_ts),
            "depth_gaps": d_gaps,
            "hedge_gaps": h_gaps,
        })
        wk = weekend_for(wk.cash_close_ts + 1.0, window_cfg)

    holidays = set(window_cfg.get("holidays") or ())
    min_day = dt.datetime.fromtimestamp(min_ts, ET).date()
    max_day = dt.datetime.fromtimestamp(cutoff, ET).date()
    weekdays: List[Dict[str, Any]] = []
    cur = min_day
    while cur <= max_day:
        if cur.weekday() < 5:
            day_start = _at_et(cur, dt.time(0, 0))
            full_end = (_at_et(cur, OPEN) if cur.weekday() == 4
                        else _at_et(cur + dt.timedelta(days=1), dt.time(0, 0)))
            day_end = min(full_end, cutoff)
            if day_end > max(day_start, min_ts):
                rth_lo, rth_hi = _at_et(cur, CASH_OPEN), _at_et(cur, CASH_CLOSE)
                d_rth, d_off = _session_minutes(depth_ts, day_start, day_end, rth_lo, rth_hi)
                h_rth, h_off = _session_minutes(hedge_ts, day_start, day_end, rth_lo, rth_hi)
                d_gaps = _fmt_gaps(find_gaps(depth_ts, day_start, day_end, max_gap_sec))
                h_gaps = _fmt_gaps(find_gaps(hedge_ts, day_start, day_end, max_gap_sec))
                complete = day_end >= full_end and not d_gaps and not h_gaps
                status = "OK" if complete else ("LIVE" if not d_gaps and not h_gaps else "GAP")
                weekdays.append({
                    "date": cur.isoformat(),
                    "holiday": cur.isoformat() in holidays,
                    "rth_depth_min": d_rth,
                    "offhours_depth_min": d_off,
                    "rth_hedge_min": h_rth,
                    "offhours_hedge_min": h_off,
                    "trade_rows": sum(day_start <= t < day_end for t in trade_ts),
                    "depth_gaps": d_gaps,
                    "hedge_gaps": h_gaps,
                    "complete": complete,
                    "status": status,
                })
        cur += dt.timedelta(days=1)

    return {
        "span": {"start": min_ts, "end": max(all_ts), "cutoff": cutoff,
                 "start_et": _et(min_ts), "end_et": _et(max(all_ts))},
        "weekends": weekends,
        "full_weekends": [w["label"] for w in weekends if w["full"]],
        "weekdays": weekdays,
    }


def _append_gap_lines(lines: List[str], item: Mapping[str, Any]) -> None:
    for kind, key in (("depth gap", "depth_gaps"), ("hedge gap", "hedge_gaps")):
        for g in item[key][:5]:
            lines.append(f"      {kind}: {g['start_et']} -> {g['end_et']} ({g['minutes']} min)")


def format_coverage_report(report: Mapping[str, Any]) -> str:
    span = report.get("span")
    if not span:
        return "coverage: empty tape"
    lines = [f"span: {span['start_et']} -> {span['end_et']}"]
    lines.append(f"weekends ({len(report['full_weekends'])}/{len(report['weekends'])} full):")
    for w in report["weekends"]:
        tag = "FULL" if w["full"] else "PARTIAL"
        lines.append(
            f"  [{tag:7s}] {w['label']} | depth {w['depth_rows']} ({len(w['depth_gaps'])} gaps), "
            f"hedge {w['hedge_rows']} ({len(w['hedge_gaps'])} gaps), trades {w['trade_rows']} "
            f"| {w['coverage_summary']}"
        )
        _append_gap_lines(lines, w)
    lines.append(f"weekdays ({len(report['weekdays'])} ET days):")
    for d in report["weekdays"]:
        tag = d.get("status") or ("OK" if d["complete"] else "GAP")
        hol = " [HOLIDAY]" if d["holiday"] else ""
        lines.append(
            f"  [{tag:4s}] {d['date']}{hol} | depth RTH {d['rth_depth_min']}m / off {d['offhours_depth_min']}m "
            f"| hedge RTH {d['rth_hedge_min']}m / off {d['offhours_hedge_min']}m "
            f"| trades {d['trade_rows']} | gaps d={len(d['depth_gaps'])} h={len(d['hedge_gaps'])}"
        )
        _append_gap_lines(lines, d)
    return "\n".join(lines)


def pick_weekend(tape: Tape, window_cfg: Mapping[str, Any], mode: str = "auto") -> Weekend:
    if not tape.depth:
        raise SystemExit("no depth rows in tape")
    first_ts = min(t for t, _ in tape.depth)
    if mode == "first":
        return weekend_for(first_ts, window_cfg)
    weekends = tape_coverage_report(tape, window_cfg)["weekends"]
    with_depth = [w for w in weekends if w["depth_rows"] > 0]
    if mode == "latest" and with_depth:
        return weekend_for(with_depth[-1]["open_ts"], window_cfg)
    full = [w for w in with_depth if w["full"]]
    if full:
        return weekend_for(full[-1]["open_ts"], window_cfg)
    return weekend_for(first_ts, window_cfg)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="maker.example.yaml")
    p.add_argument("--depth", help="override replay.depth_csv")
    p.add_argument("--trades", help="override replay.trades_csv")
    p.add_argument("--hedge-book", help="override replay.hedge_book_csv (file or xbooks dir)")
    p.add_argument("--start", help="ISO timestamp; default: selected by --weekend")
    p.add_argument("--end", help="ISO timestamp; default: the weekend's cash close + 1 h")
    p.add_argument("--weekend", choices=("auto", "first", "latest"), default="auto",
                   help="weekend selection when --start is omitted (auto=latest full, else first)")
    p.add_argument("--coverage", action="store_true",
                   help="print weekend and weekday coverage/gap diagnostics and exit")
    p.add_argument("--require-full", action="store_true",
                   help="with --coverage, exit non-zero unless at least one full weekend exists")
    p.add_argument("--only", help="comma-separated scenario names")
    p.add_argument("--json", help="write per-scenario metrics (or coverage report) here")
    p.add_argument("--allow-partial", action="store_true",
                   help="run even when the tape does not cover the whole weekend")
    a = p.parse_args()
    cfg, _ = load_maker_config(a.config)
    for flag, key in ((a.depth, "depth_csv"), (a.trades, "trades_csv"),
                      (a.hedge_book, "hedge_book_csv")):
        if flag:
            cfg["replay"][key] = flag
    tape = load_tape(cfg)
    if a.coverage:
        rep = tape_coverage_report(tape, cfg["window"], now_ts=dt.datetime.now(dt.UTC).timestamp())
        print(format_coverage_report(rep))
        if a.json:
            with open(a.json, "w") as f:
                json.dump(rep, f, indent=2, default=str)
        if a.require_full and not rep["full_weekends"]:
            sys.exit("no full weekend coverage found")
        return
    if a.start:
        start = _ts(a.start)
        weekend = weekend_for(start, cfg["window"])
    else:
        weekend = pick_weekend(tape, cfg["window"], a.weekend)
        start = max(min(t for t, _ in tape.depth), weekend.open_ts - 600.0)
    last = max([t for t, _ in tape.depth] + [t for t, _, _ in tape.hedge])
    end = _ts(a.end) if a.end else min(weekend.cash_close_ts + 3600.0, last)
    full, what = coverage(tape, weekend, cfg["window"]["t_end_buffer_sec"])
    print(f"coverage: {'full weekend' if full else 'PARTIAL'} ({what}); "
          f"weekend {_et(weekend.open_ts)} -> {_et(weekend.cash_close_ts)}")
    if not full and not a.allow_partial:
        sys.exit("refusing a full-weekend claim; rerun with --allow-partial or provide a full tape")
    scenarios = build_scenarios(cfg, tape, weekend, start, end)
    if a.only:
        wanted = {x.strip() for x in a.only.split(",")}
        scenarios = [s for s in scenarios if s.name in wanted]
    if not scenarios:
        sys.exit("no scenarios selected")
    rows, all_metrics, failed = [], [], 0
    for sc in scenarios:
        run, failures = _run(sc)
        failed += bool(failures)
        rows.append((sc.name, failures, _metrics(run)))
        all_metrics.append(rows[-1][2])
    print(f"{'scenario':20} {'result':6} details")
    for name, failures, m in rows:
        detail = "ok" if not failures else "; ".join(failures)
        print(f"{name:20} {'PASS' if not failures else 'FAIL':6} "
              f"{detail} | {m['steps']} steps, {m['quotes']} quotes, {m['fills']} fills, "
              f"{m['hedges']} hedges, final {m['final_level']}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(all_metrics, f, indent=2, default=str)
    if failed:
        sys.exit(f"{failed}/{len(rows)} scenarios failed")


if __name__ == "__main__":
    main()
