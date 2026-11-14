"""Weekly report (spec 7.6): itemised P&L, reward vs simulation, risk events, metadata.

The report window is the reward week (Tuesday 00:00 UTC to Tuesday), so the
week's `makerUSDC` and its P&L cover the same days. The P&L items are the same
loss basis the risk gate uses (spec 6.3): fills' cash flow and open positions at
the current mark, minus fees, funding and the conservative exit cost -- rewards
are listed separately and never netted against a loss.

The passive leg's trading P&L is "inventory P&L"; the hedge leg's is split into
"basis P&L" (its P&L against the hedge-venue mid at each IOC) and "hedge
slippage" (how far each hedge fill printed from that mid). The split needs the
mid on the hedge intent, which the hedger records; a ledger from before that
change still reconciles, with the slippage left inside the basis line and counted
in `slippage_unattributed`.

Read-only: no order calls, no state changes, and a missing reward or simulation
only blanks that line.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from entropy_arb.maker import rewards
from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.loss import Leg, last_prices, net_value

Key = Tuple[str, str]


@dataclass(frozen=True)
class RiskEvent:
    ts: float
    trigger: str
    level: str
    active: bool
    value: Optional[float]
    threshold: Optional[float]


@dataclass(frozen=True)
class RunInfo:
    ts: float
    instance: str
    config_hash: str
    commit: str


@dataclass(frozen=True)
class Report:
    week_start: float
    week_end: float
    market: str
    inventory_pnl: float        # passive (Ondo) leg: cash + open position at the mark
    basis_pnl: float            # hedge leg against the hedge-venue mid at each IOC
    hedge_slippage: float       # hedge fills' distance from that mid, positive = cost
    fees: Mapping[str, float]   # venue -> paid
    funding: Mapping[str, float]  # venue -> paid
    exit_cost: float            # conservative cost to flatten both legs now
    net_value: float            # same figure from `loss.net_value` (the reference)
    reward_usd: Optional[float]
    simulated_usd: Optional[float]
    ratio: Optional[float]      # actual / simulated
    recalibrate: bool           # actual below half the simulation (spec 7.4)
    risk_events: Tuple[RiskEvent, ...]
    runs: Tuple[RunInfo, ...]
    slippage_unattributed: int  # hedge fills whose intent carried no mid
    simulated_coverage: Optional[float]  # sampled minutes / week minutes behind `simulated_usd`

    @property
    def components_total(self) -> float:
        """Sum of the itemised contributions; must equal `net_value`."""
        return (self.inventory_pnl + self.basis_pnl - self.hedge_slippage
                - sum(self.fees.values()) - sum(self.funding.values()) - self.exit_cost)

    @property
    def difference(self) -> float:
        return self.components_total - self.net_value

    @property
    def loss(self) -> float:
        """Net trading loss on the spec 6.3 basis: max(0, -P&L)."""
        return max(0.0, -self.net_value)

    @property
    def net_with_reward(self) -> float:
        return self.net_value + (self.reward_usd or 0.0)


def _in_window(event: Mapping[str, Any], start: float, end: float) -> bool:
    return start <= float(event["ts"]) < end


def _hedge_mids(ledger: Ledger, hedge_venue: str) -> Dict[str, float]:
    """Client order id -> hedge-venue mid at the IOC's send time."""
    out: Dict[str, float] = {}
    for e in ledger.events("intent"):
        if e.get("venue") == hedge_venue and e.get("mid") is not None and e.get("coid"):
            out[e["coid"]] = float(e["mid"])
    return out


def build(ledger: Ledger, *, week_start: float, week_end: float, legs: Sequence[Leg],
          hedge_venue: str, marks: Optional[Mapping[Key, Optional[float]]] = None,
          reward_usd: Optional[float] = None, simulated_usd: Optional[float] = None,
          simulated_coverage: Optional[float] = None) -> Report:
    """Itemise the reward week's P&L from the ledger; cross-check against `net_value`.

    Each boundary is marked at the last fill before it, so a position carried
    through the window keeps its mark-to-market move; an explicit `marks` price
    wins at the window end (and fills a missing start mark). The itemised sum is
    the difference of two `loss.net_value` snapshots, so the accounting walk is
    not duplicated here.
    """
    legs = list(legs)
    keys = [(leg.venue, leg.market) for leg in legs]
    passive = [key for key in keys if key[0] != hedge_venue]
    hedge_key = next((key for key in keys if key[0] == hedge_venue), None)
    if hedge_key is None or len(passive) != 1:
        raise ValueError(f"legs must be one {hedge_venue} hedge and one passive venue")
    ondo_key = passive[0]
    override = {key: value for key, value in (marks or {}).items() if value is not None}
    start_last = last_prices(ledger, legs, before=week_start)
    end_last = last_prices(ledger, legs, before=week_end)
    start_marks = {key: start_last[key] if start_last[key] is not None else override.get(key)
                   for key in keys}
    end_marks = {key: override[key] if key in override else end_last[key] for key in keys}
    start = net_value(ledger, start_marks, legs, before=week_start)
    end = net_value(ledger, end_marks, legs, before=week_end)

    mids = _hedge_mids(ledger, hedge_venue)
    slippage = 0.0
    unattributed = 0
    for e in ledger.events("fill"):
        if not _in_window(e, week_start, week_end) or (e.get("venue"), e.get("market")) != hedge_key:
            continue
        mid = mids.get(e.get("coid") or "")
        if not mid:
            unattributed += 1
            continue
        sign = 1 if e["side"] == "buy" else -1
        slippage += sign * (float(e["px"]) - mid) * float(e["qty"])  # paid over mid = cost

    hedge_pnl = end.legs[hedge_key].trading_pnl - start.legs[hedge_key].trading_pnl
    reward = None if reward_usd is None else float(reward_usd)
    simulated = None if simulated_usd is None else float(simulated_usd)
    ratio = reward / simulated if reward is not None and simulated and simulated > 0 else None
    return Report(
        week_start=week_start, week_end=week_end, market=ondo_key[1],
        inventory_pnl=end.legs[ondo_key].trading_pnl - start.legs[ondo_key].trading_pnl,
        basis_pnl=hedge_pnl + slippage,
        hedge_slippage=slippage,
        fees={v: end.fees_by_venue.get(v, 0.0) - start.fees_by_venue.get(v, 0.0)
              for v in (leg.venue for leg in legs)},
        funding={v: end.funding_by_venue.get(v, 0.0) - start.funding_by_venue.get(v, 0.0)
                 for v in (leg.venue for leg in legs)},
        exit_cost=end.exit_cost - start.exit_cost, net_value=end.net_value - start.net_value,
        reward_usd=reward, simulated_usd=simulated, ratio=ratio,
        recalibrate=bool(reward is not None and simulated is not None and reward < simulated / 2),
        risk_events=_risk_events(ledger, week_start, week_end, ondo_key[1]),
        runs=_runs(ledger, week_start, week_end), slippage_unattributed=unattributed,
        simulated_coverage=None if simulated_coverage is None else float(simulated_coverage))


def _risk_events(ledger: Ledger, start: float, end: float,
                 market: str) -> Tuple[RiskEvent, ...]:
    """Risk changes in the window for this market (a ledger may hold several markets)."""
    return tuple(RiskEvent(float(e["ts"]), str(e["trigger"]), str(e.get("level")),
                           bool(e.get("active")), _num(e.get("value")), _num(e.get("threshold")))
                 for e in ledger.events("risk_level")
                 if _in_window(e, start, end) and e.get("market") in (None, market))


def _runs(ledger: Ledger, start: float, end: float) -> Tuple[RunInfo, ...]:
    return tuple(RunInfo(float(e["ts"]), str(e.get("instance")), str(e.get("config_hash")),
                         str(e.get("commit")))
                 for e in ledger.events("run") if _in_window(e, start, end))


def _num(value: Any) -> Optional[float]:
    return None if value is None else float(value)


def _stamp(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d %H:%MZ")


@dataclass
class _TriggerStat:
    level: str
    trigger: str
    on: int = 0
    off: int = 0
    peak: Optional[float] = None
    limit: Optional[float] = None


def _risk_section(events: Sequence[RiskEvent]) -> List[str]:
    """One line per (level, trigger); L2+ events also listed one by one."""
    if not events:
        return ["  risk events (0)"]
    levels: Dict[str, int] = {}
    for e in events:
        levels[e.level] = levels.get(e.level, 0) + 1
    head = ", ".join(f"{name} {levels[name]}" for name in ("L1", "L2", "L3", "HALT")
                     if name in levels)
    lines = [f"  risk events ({len(events)}: {head})"]
    groups: Dict[Tuple[str, str], _TriggerStat] = {}
    for e in events:
        stat = groups.setdefault((e.level, e.trigger), _TriggerStat(e.level, e.trigger))
        if e.active:
            stat.on += 1
        else:
            stat.off += 1
        if e.value is not None:
            stat.peak = e.value if stat.peak is None else max(stat.peak, e.value)
        stat.limit = e.threshold if e.threshold is not None else stat.limit
    for (level, trigger), g in sorted(groups.items()):
        extra = f" max {g.peak:g}" if g.peak is not None else ""
        extra += f" limit {g.limit:g}" if g.limit is not None else ""
        lines.append(f"    {level} {trigger}: {g.on} on / {g.off} off{extra}")
    for e in events:
        if e.level in ("L2", "L3", "HALT"):
            value = "" if e.value is None else f" value {e.value:g}"
            lines.append(f"    {_stamp(e.ts)}  {e.level} {e.trigger} "
                         f"{'on' if e.active else 'off'}{value}")
    return lines


def render(r: Report, current_k: float) -> str:
    def line(label: str, usd: float) -> str:
        return f"  {label:<30} {(0.0 if abs(usd) < 0.005 else usd):+11.2f}"

    lines = [f"weekly report: {r.market}",
             f"  window {_stamp(r.week_start)} -> {_stamp(r.week_end)} (reward week)"]
    lines.append(line("inventory P&L (passive leg)", r.inventory_pnl))
    lines.append(line("basis P&L (hedge leg)", r.basis_pnl))
    lines.append(line("hedge slippage (cost)", -r.hedge_slippage))
    for venue, paid in r.fees.items():
        lines.append(line(f"{venue} fees", -paid))
    for venue, paid in r.funding.items():
        lines.append(line(f"{venue} funding", -paid))
    lines.append(line("exit cost (conservative)", -r.exit_cost))
    lines.append("  " + "-" * 42)
    lines.append(line("net trading P&L", r.components_total))
    agree = "agrees" if abs(r.difference) < 1e-6 else f"DISAGREES by {r.difference:+.2f}"
    lines.append(f"  (sum of the items above; ledger reference {r.net_value:+.2f}, {agree})")
    lines.append(line("net trading loss max(0, -P&L)", r.loss))
    if r.reward_usd is not None:
        lines.append(line("reward actual", r.reward_usd))
    else:
        lines.append(f"  {'reward actual':<30} {'n/a':>11}  (pass --actual or --actuals)")
    if r.simulated_usd is not None:
        cover = (f"  (depth tape {r.simulated_coverage:.0%} of the week: lower bound)"
                 if r.simulated_coverage is not None and r.simulated_coverage < 1 else "")
        lines.append(line(f"reward simulated @k={current_k:g}", r.simulated_usd) + cover)
    else:
        lines.append(f"  {'reward simulated':<30} {'n/a':>11}  (no depth samples / budget)")
    if r.ratio is not None:
        flag = "  [RED] below half the simulation: recalibrate k (the strategy keeps running)" \
            if r.recalibrate else ""
        lines.append(f"  {'actual / simulated':<30} {r.ratio:>11.2f}{flag}")
    lines.append(line("net P&L with reward", r.net_with_reward))
    if r.slippage_unattributed:
        lines.append(f"  note: {r.slippage_unattributed} hedge fill(s) had no mid on their intent; "
                     f"their slippage stays inside the basis line")
    lines += _risk_section(r.risk_events)
    lines.append(f"  runs ({len(r.runs)})")
    for run in r.runs:
        lines.append(f"    {_stamp(run.ts)}  {run.instance} config {run.config_hash[:12]} "
                     f"commit {run.commit[:12]}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None, now: Optional[float] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="maker.example.yaml")
    p.add_argument("--week", metavar="DATE",
                   help="a date inside the reward week; default: the last complete week")
    p.add_argument("--ledger", help="override maker.ledger")
    p.add_argument("--depth-csv", help="override replay.depth_csv")
    p.add_argument("--actual", type=float, help="actual weekly makerUSDC")
    p.add_argument("--actuals", metavar="FILE", help="CSV/JSON of week -> makerUSDC")
    p.add_argument("--current-k", type=float, default=0.0,
                   help="k the reward simulation assumes (research default: 0 = flat in band)")
    p.add_argument("--market-budget", type=float, help="override the schedule-derived budget")
    p.add_argument("--ondo-mark", type=float,
                   help="end-of-window mark for the passive leg (default: last fill before the end)")
    p.add_argument("--lighter-mark", type=float,
                   help="end-of-window mark for the hedge leg (default: last fill before the end)")
    p.add_argument("--json", dest="json_out", metavar="FILE")
    a = p.parse_args(argv)

    cfg, _ = load_maker_config(a.config)
    market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    ledger_path = a.ledger or cfg["maker"]["ledger"]
    depth_csv = a.depth_csv or cfg["replay"]["depth_csv"]
    week = (rewards.parse_week(a.week) if a.week
            else rewards.last_complete_week(now if now is not None else dt.datetime.now(dt.UTC)
                                            .timestamp()))
    if not Path(ledger_path).exists():
        raise SystemExit(f"no ledger at {ledger_path}")
    legs = (Leg("ondo", market, cfg["loss"]["ondo_exit_bps"]),
            Leg("lighter", hedge_market, cfg["loss"]["hedge_exit_bps"]))
    marks = {("ondo", market): a.ondo_mark, ("lighter", hedge_market): a.lighter_mark}

    if a.actuals:
        reward = rewards.load_actuals(a.actuals).get(week)
        if reward is None:
            raise SystemExit(f"no reward for week {_stamp(week)} in {a.actuals}")
    elif a.actual is not None:
        reward = a.actual
    else:
        try:
            reward = rewards.fetch_history().get(week)
        except Exception as exc:  # noqa: BLE001 - no credentials / offline: leave the line blank
            reward = None
            print(f"reward history unavailable ({exc}); continuing without it", flush=True)
    simulated = coverage = None
    snapshots = (rewards.load_depth(depth_csv, market.removesuffix("-USD.P"), week, week + rewards.WEEK)
                 if Path(depth_csv).exists() else [])
    if snapshots:
        budget = a.market_budget or rewards.schedule_budget(
            cfg["replay"]["schedule_json"], week, cfg["window"]["eligible_count"]) or float(
            cfg["window"]["min_weekly_budget_usd"])
        orders = rewards.load_orders_from_db(ledger_path, market)
        sim = rewards.simulate(snapshots, orders, a.current_k, budget)
        simulated, coverage = sim.reward_usd, sim.coverage

    led = Ledger(ledger_path)
    try:
        r = build(led, week_start=week, week_end=week + rewards.WEEK, legs=legs,
                  hedge_venue="lighter", marks=marks, reward_usd=reward,
                  simulated_usd=simulated, simulated_coverage=coverage)
    finally:
        led.close()
    print(render(r, a.current_k))
    if a.json_out:
        Path(a.json_out).write_text(json.dumps({
            "market": market, "week_start": _stamp(r.week_start),
            "week_end": _stamp(r.week_end),
            "inventory_pnl": r.inventory_pnl, "basis_pnl": r.basis_pnl,
            "hedge_slippage": r.hedge_slippage, "fees": r.fees, "funding": r.funding,
            "exit_cost": r.exit_cost, "net_value": r.net_value,
            "components_total": r.components_total, "difference": r.difference,
            "loss": r.loss, "reward_usd": r.reward_usd, "simulated_usd": r.simulated_usd,
            "ratio": r.ratio, "recalibrate": r.recalibrate,
            "simulated_coverage": r.simulated_coverage,
            "net_with_reward": r.net_with_reward,
            "slippage_unattributed": r.slippage_unattributed,
            "risk_events": [e.__dict__ for e in r.risk_events],
            "runs": [run.__dict__ for run in r.runs]}, indent=2))
    return 0 if abs(r.difference) < 1e-6 else 1


if __name__ == "__main__":
    raise SystemExit(main())
