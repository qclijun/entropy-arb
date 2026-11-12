"""Replay sampled Ondo depth + public trades through the maker core on SimVenue.

    python3 tools/ondo_lp.py trades --market SNDK-USD.P --days 7 --out logs/ondo-trades-SNDK.csv
    python3 -m entropy_arb.maker.replay --config maker.yaml \
        --start 2026-11-08T11:00:00+00:00 --end 2026-11-08T12:00:00+00:00

Exits non-zero if the ledger's inventory ever differs from the venue position.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import sys
from typing import Any, Dict, List, Tuple

from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.core import Core, record_run
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.venue import MarketMeta

DepthRow = Tuple[float, Dict[str, str]]
Trade = Tuple[float, float, float, str]  # ts, px, notional, aggressor side
Trace = List[Tuple[float, float, float]]  # ts, ledger inventory, venue position


async def replay(cfg: Dict[str, Any], cfg_hash: str, depth: List[DepthRow],
                 trades: List[Trade], ledger: Ledger) -> Trace:
    market, s = cfg["maker"]["market"], cfg["sim"]
    sim = SimVenue({market: MarketMeta(s["qty_step"], s["min_notional_usd"], s["price_tick"])})
    # depth before a trade at the same instant; indices keep the two row types apart
    events = sorted([(ts, 0, i) for i, (ts, _) in enumerate(depth)]
                    + [(t[0], 1, i) for i, t in enumerate(trades)])
    if not events:
        return []
    now = events[0][0]
    core = Core(sim, ledger, cfg, clock=lambda: now)
    record_run(ledger, now, cfg, cfg_hash)
    trace: Trace = []
    for ts, kind, i in events:
        now = ts
        if kind == 0:
            sim.set_depth(market, depth[i][1], ts)
        else:
            _, px, notional, aggressor = trades[i]
            sim.on_trade(market, ts=ts, px=px, notional=notional, aggressor=aggressor)
        await core.step()
        trace.append((ts, ledger.inventory(market, sim.name), await sim.position(market)))
    return trace


def _ts(iso: str) -> float:
    return dt.datetime.fromisoformat(iso).timestamp()


def load_depth(path: str, symbol: str, start: float, end: float) -> List[DepthRow]:
    with open(path) as f:
        return [(t, r) for r in csv.DictReader(f)
                if r["market"] == symbol and start <= (t := _ts(r["time_utc"])) < end]


def load_trades(path: str, start: float, end: float) -> List[Trade]:
    with open(path) as f:
        return [(t, float(r["price"]), float(r["notional"]), r["aggressor"])
                for r in csv.DictReader(f) if start <= (t := float(r["ts"])) < end]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True)
    p.add_argument("--start", required=True, help="ISO time with offset")
    p.add_argument("--end", required=True)
    a = p.parse_args()
    cfg, cfg_hash = load_maker_config(a.config)
    start, end = _ts(a.start), _ts(a.end)
    depth = load_depth(cfg["replay"]["depth_csv"], cfg["maker"]["market"].removesuffix("-USD.P"), start, end)
    trades = load_trades(cfg["replay"]["trades_csv"], start, end)
    ledger = Ledger(cfg["maker"]["ledger"])
    trace = asyncio.run(replay(cfg, cfg_hash, depth, trades, ledger))
    places = [e for e in ledger.events("intent") if e["action"] == "place"]
    worst = max((abs(b - v) for _, b, v in trace), default=0.0)
    print(f"{len(depth)} depth rows, {len(trades)} trades -> {len(places)} orders, "
          f"{len(ledger.events('fill'))} fills; final inventory ledger "
          f"{trace[-1][1] if trace else 0:.3f} venue {trace[-1][2] if trace else 0:.3f}; "
          f"max mismatch {worst:.2e}")
    sys.exit(1 if worst > 1e-9 else 0)


if __name__ == "__main__":
    main()
