"""Go-live gate arithmetic for a regression pair (ticket cross-live 07). Pure — no I/O.

Gate ①: the 1s replay at lag 1, net of funding, is positive over >= 50 rounds.
Gate ②: >= 3 days of paper, net of funding positive, $/day within ±50% of the
same period's 1s replay.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from . import sim

NY = ZoneInfo("America/New_York")
RTH = (4 * 3600, 20 * 3600)      # arcus regularTradingHours, seconds of the New York day


def in_rth(t: int) -> bool:
    """US equity session (arcus regularTradingHours 04:00–20:00 New York), Mon–Fri."""
    # shortcut: exchange holidays count as session days; add a holiday list if a report spans one.
    d = datetime.fromtimestamp(t, NY)
    return d.weekday() < 5 and RTH[0] <= d.hour * 3600 + d.minute * 60 + d.second < RTH[1]


def round_funding(r: sim.Round, notional: float, rates_a: Mapping[int, float],
                  rates_b: Mapping[int, float]) -> float:
    """USD received (+) / paid (-) over a round: A holds `side`, B the opposite, `notional` each,
    charged at every hourly settlement T with t_in <= T < t_out. Positive rates: longs pay."""
    # shortcut: notional stands in for position x mark (a few bps off), and a missing hour counts 0.
    first = -(-r.t_in // 3600) * 3600
    return -notional * r.side * sum(rates_a.get(t, 0.0) - rates_b.get(t, 0.0)
                                    for t in range(first, r.t_out, 3600))


def first_leg_fills(rounds: list[sim.Round], q: Mapping[int, sim.Quote], *, is_a: bool,
                    cap_bps: float, delay: int = 1) -> dict[str, dict[str, int]]:
    """Would the first leg's IOC fill whole on the book `delay` seconds after it is sent? Live sends
    it on the tick the replay fills on (t_in / t_out), capped `cap_bps` past that tick's depth price
    (execute.Trader / Executor); it lands ~0.3–1s later, so a second later is the far end."""
    out = {k: {"orders": 0, "missed": 0, "unknown": 0} for k in ("open", "close")}
    for r in rounds:
        for kind, t in (("open", r.t_in), ("close", r.t_out)):
            if kind == "close" and r.reason == "open":
                continue                                  # still held: no close was sent
            sell_a = (r.side < 0) == (kind == "open")     # as execute.Trader._legs
            buy = not sell_a if is_a else sell_a
            n = out[kind]
            n["orders"] += 1
            later = q.get(t + delay)
            if later is None:
                n["unknown"] += 1
            elif (later[3] > q[t][3] * (1 + cap_bps / 1e4) if buy
                  else later[2] < q[t][2] * (1 - cap_bps / 1e4)):
                n["missed"] += 1
    return out


def match_rounds(paper: list[dict], replay: list[sim.Round], tol: int = 5) -> list[tuple[int, int]]:
    """(paper index, replay index): in paper order, each paper round takes the nearest unused
    same-side replay round opened within `tol` s."""
    used: set[int] = set()
    out = []
    for i, pr in enumerate(paper):
        near = [(abs(r.t_in - pr["t_in"]), j) for j, r in enumerate(replay)
                if j not in used and r.side == pr["side"] and abs(r.t_in - pr["t_in"]) <= tol]
        if near:
            used.add(min(near)[1])
            out.append((i, min(near)[1]))
    return out


def gate1(rounds: int, net_usd: float) -> bool:
    return rounds >= 50 and net_usd > 0


def gate2(days: float, paper_usd_day: float, replay_usd_day: float) -> bool:
    return days >= 3 and paper_usd_day > 0 and abs(paper_usd_day - replay_usd_day) <= 0.5 * abs(replay_usd_day)
