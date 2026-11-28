"""Chart-ready view models for the xviz pages: every number the browser shows is computed here.

Pure functions over a backtest result JSON (`tools/xbacktest.py --out`) or a
`backtest.PairReplay`; the browser only draws what these return.
"""
from __future__ import annotations

from dataclasses import fields
from typing import Any, Mapping, Optional

from entropy_arb.cross import sim
from entropy_arb.cross.backtest import PairReplay

SMALL_ROUNDS = 10        # fewer rounds than this is a small sample
SMALL_HOURS = 48.0       # less valid data than this is a small sample
FUNDING_HOLD_MIN = 60.0  # average hold at or past this makes the missing funding matter
GAP_S = 180              # ticks further apart than this are not joined by a line
FOCUS_PAD_S = 1800       # seconds shown either side of a focused round


def _r(x: Optional[float], nd: int = 3) -> Optional[float]:
    return None if x is None else round(x, nd)


def flags(rounds: int, hours: float, hold_min: float, exits: Mapping[str, int]) -> dict[str, bool]:
    """Small-sample and funding warnings shared by the ranking and the pair detail."""
    return {
        "small": rounds < SMALL_ROUNDS or hours < SMALL_HOURS,
        "funding_warn": hold_min >= FUNDING_HOLD_MIN or exits.get("time", 0) > 0,
    }


def params_from(run_params: Mapping[str, Any]) -> sim.Params:
    """The `sim.Params` a result JSON was run with."""
    return sim.Params(**{f.name: run_params[f.name] for f in fields(sim.Params)})


def ranking(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Ranked pairs at the run's primary entry threshold only (never the best of several)."""
    key = result["params"]["primary_entry_key"]
    rows = []
    for r in result["rows"]:
        e = r["entries"][key]
        rows.append({
            "id": r["id"], "symbol": r["symbol"], "a": r["a"], "b": r["b"],
            "venue_a": r["venue_a"], "venue_b": r["venue_b"],
            "hours": r["hours"], "rounds": e["rounds"], "wins": e["wins"],
            "usd": e["usd"], "usd_day": e["usd_day"], "worst_usd": e["worst_usd"],
            "hold_min": e["hold_min"],
            **flags(e["rounds"], r["hours"], e["hold_min"], e["exits"]),
        })
    rows.sort(key=lambda x: (-x["usd_day"], x["a"], x["b"]))
    return rows


def kpis(rounds: list[sim.Round], hours: float, p: sim.Params) -> dict[str, Any]:
    """`sim.summarize` plus win rate, ex-best and the warning flags."""
    summ = sim.summarize(rounds, hours, p)
    usd = [r.pnl_bps / 1e4 * p.notional for r in rounds]
    ex_best = summ["usd"] - max(usd) if usd else 0.0
    return {
        **summ,
        "hours": hours,
        "win_rate": summ["wins"] / summ["rounds"] * 100 if summ["rounds"] else 0.0,
        "ex_best_usd": ex_best,
        "ex_best_usd_day": ex_best / hours * 24 if hours else 0.0,
        **flags(summ["rounds"], hours, summ["hold_min"], summ["exits"]),
    }


SERIES = ("t", "mid", "center", "sell", "buy", "band_hi", "band_lo",
          "dev", "dev_sell", "dev_buy", "cum_usd", "pnl_bar")


def pair_detail(rep: PairReplay, entry: float, p: sim.Params) -> dict[str, Any]:
    """Three-pane series on one shared time axis, rounds with focus ranges, and KPIs."""
    s, rounds = rep.spreads, rep.rounds[entry]
    usd_at = {r.t_out: r.pnl_bps / 1e4 * p.notional for r in rounds}   # one close per tick
    cols: dict[str, list[Any]] = {k: [] for k in SERIES}
    idx: dict[int, int] = {}
    cum = 0.0
    for i, t in enumerate(s.t):
        if i and t - s.t[i - 1] > GAP_S:      # an all-null row breaks every line across the gap
            for k in SERIES:
                cols[k].append(s.t[i - 1] + 1 if k == "t" else None)
        c, mid, sell, buy = s.center[i], s.mid[i], s.sell[i], s.buy[i]
        bar = usd_at.get(t)
        cum += bar or 0.0
        half = buy - sell + rep.fee_rt + entry   # dev must reach this to enter either way
        idx[t] = len(cols["t"])
        row = {
            "t": t, "mid": _r(mid), "center": _r(c), "sell": _r(sell), "buy": _r(buy),
            "band_hi": _r(half) if c is not None else None,
            "band_lo": _r(-half) if c is not None else None,
            "dev": _r(mid - c) if c is not None else None,
            "dev_sell": _r(sell - c) if c is not None else None,
            "dev_buy": _r(buy - c) if c is not None else None,
            "cum_usd": _r(cum, 2), "pnl_bar": _r(bar, 2),
        }
        for k in SERIES:
            cols[k].append(row[k])

    out_rounds = []
    cum = 0.0
    for n, r in enumerate(rounds, 1):
        u = r.pnl_bps / 1e4 * p.notional
        cum += u
        out_rounds.append({
            "idx": n, "t_in": r.t_in, "t_out": r.t_out, "side": r.side, "reason": r.reason,
            "pnl_bps": _r(r.pnl_bps, 2), "pnl_usd": _r(u, 2), "cum_usd": _r(cum, 2),
            "hold_min": _r((r.t_out - r.t_in) / 60, 1),
            "dev_in": cols["dev"][idx[r.t_in]], "dev_out": cols["dev"][idx[r.t_out]],
            "focus": [r.t_in - FOCUS_PAD_S, r.t_out + FOCUS_PAD_S],
        })

    return {
        "id": f"{rep.a}~{rep.b}", "symbol": rep.symbol, "a": rep.a, "b": rep.b,
        "entry": entry, "fee_rt": rep.fee_rt,
        "stats": rep.stats,
        "kpi": kpis(rounds, rep.stats["hours"], p),
        "series": cols,
        "rounds": out_rounds,
    }
