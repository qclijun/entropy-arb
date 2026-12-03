#!/usr/bin/env python3
"""Go-live gates ① and ② for one regression pair (回归配对), from the 1s collector's books.

    .venv/bin/python tools/xgate.py replay --symbol ANT                 # gate ①
    .venv/bin/python tools/xgate.py replay --since 2026-12-01T16:15:00Z --entry 15
    .venv/bin/python tools/xgate.py paper --ledger logs/xlive/ANT.sqlite  # gate ②

replay: the 1s replay at each --lag and --entry, split into the US session (arcus
regularTradingHours 04:00–20:00 New York, Mon–Fri) and off-hours by open time, net
of funding; plus how often the first leg's IOC (capped 3bp past its depth price on
the signal tick, as tools/xlive.py sends it) would not fill whole on the book a
second later. Gate ①: lag 1 at an entry, net > 0 over >= 50 rounds.

paper: each paper run in the ledger (start .. stop) against the 1s replay of the
same seconds with the run's own parameters, round by round (same side, open within
--tol seconds), both net of funding. Gate ②: >= 3 days, paper net $/day positive and
within ±50% of the replay's.

Funding: hourly settlements from arcus /v1/fundingRates and lighter /api/v1/fundings,
positive = longs pay, on the notional per leg for each hour a round spans.
"""
from __future__ import annotations

import argparse
import dataclasses
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entropy_arb.cross import execute, gate, sim, store  # noqa: E402
from entropy_arb.cross.backtest import load_fee_discounts, replay_pair, resolve_fees  # noqa: E402
from entropy_arb.cross.quotes import cache_dir_for, day_start_ts, load_quotes  # noqa: E402
from entropy_arb.cross.symbols import Market, groups, load_aliases  # noqa: E402
from entropy_arb.cross.venues import ARCUS_API  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from venue_costs import _get, lighter_funding  # noqa: E402

DATA = ROOT / "logs" / "xbooks-1s"


def ts_arg(text: str) -> int:
    return int(text) if text.isdigit() else int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


def utc(t: float) -> str:
    return time.strftime("%m-%d %H:%M", time.gmtime(t))


def pair_of(data: Path, symbol: str, venues: list[str]) -> tuple[Market, Market, float]:
    """The pair's listings on `venues`, A first by market id as the replay orders them, and its round-trip fee."""
    markets = {m.id: m for day in store.days(data) for m in store.read_manifest(data, day)[1] if m.venue in venues}
    listings = groups(list(markets.values()), load_aliases(), {symbol}).get(symbol, [])
    if sorted(m.venue for m in listings) != sorted(venues):
        sys.exit(f"{symbol}: need one listing on each of {venues} under {data}, found {[m.id for m in listings]}")
    a, b = listings
    fees = resolve_fees(listings, load_fee_discounts())
    return a, b, 2 * (fees[a.id] + fees[b.id])


def funding(m: Market, start: int, end: int) -> dict[int, float]:
    """Hourly settlement time -> rate (positive: longs pay) over [start, end]."""
    if m.venue == "arcus":
        got = _get(f"{ARCUS_API}/fundingRates?market={m.native}")
        if got["total"] > len(got["fundingRates"]):
            sys.exit(f"arcus fundingRates for {m.native} is paged ({got['total']} rows): add paging")
        rates = {int(r["time"]) // 1_000_000: float(r["fundingRate"]) for r in got["fundingRates"]}
    elif m.venue == "lighter":
        rates = dict(lighter_funding("lighter", int(m.native), start - 3600, end + 3600))
    else:
        sys.exit(f"no funding history for {m.venue}")
    rates = {t: r for t, r in rates.items() if start <= t <= end}
    hours = range(-(-start // 3600) * 3600, end + 1, 3600)
    if missing := [t for t in hours if t not in rates and t < time.time() - 600]:
        print(f"warning: {m.id} funding missing at {len(missing)} hours, first {utc(missing[0])} UTC "
              "(counted as 0)", file=sys.stderr)
    return rates


def replay(data: Path, a: Market, b: Market, fee_rt: float, entries: list[float], p: sim.Params,
           since: int, until: int, quotes: Optional[tuple[dict, dict]] = None):
    """The 1s replay from `since` (flat, center warmed on the window before) to `until`."""
    days = [d for d in store.days(data) if store.day_of(since - p.window) <= d <= store.day_of(until)]
    qa, qb = quotes or tuple(load_quotes(data, days, m.id, p, cache_dir=cache_dir_for(data)) for m in (a, b))
    cut = [{t: q for t, q in qs.items() if t <= until} for qs in (qa, qb)]
    return replay_pair(a.base, a.id, b.id, cut[0], cut[1], fee_rt, entries, p, start_ts=since), (qa, qb)


def cmd_replay(args: argparse.Namespace) -> None:
    a, b, fee_rt = pair_of(args.data, args.symbol, args.venues)
    p = dataclasses.replace(sim.Params(), interval=1, notional=args.notional, window=args.window,
                            exit_bps=args.exit_bps, stop_bps=args.stop_bps, max_hold=args.max_hold)
    days = store.days(args.data)
    since = args.since or day_start_ts(days[0])
    until = args.until or day_start_ts(days[-1]) + 86399
    rates = (funding(a, since, until), funding(b, since, until))
    first_is_a = a.venue == args.first
    quotes = None
    print(f"# {a.id} ~ {b.id}  {utc(since)} .. {utc(until)} UTC  fee_rt {fee_rt:.3f}bp  ${p.notional:.0f}/leg  window {p.window}s  "
          f"exit {p.exit_bps:g}  stop {p.stop_bps:g}  max_hold {p.max_hold}s  first leg {args.first}\n")
    print("| lag | entry | session | hours | rounds | wins | usd | funding | net | net $/day | worst | exits |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    verdicts, fills = [], []
    for lag in args.lags:
        rep, quotes = replay(args.data, a, b, fee_rt, args.entry, dataclasses.replace(p, lag=lag),
                             since, until, quotes)
        if rep is None:
            sys.exit("no paired ticks in range")
        ticks = rep.spreads.t
        for entry in args.entry:
            rounds = rep.rounds[entry]
            fund = [gate.round_funding(r, p.notional, *rates) for r in rounds]
            for name, keep in (("all", lambda t: True), ("RTH", gate.in_rth),
                               ("off", lambda t: not gate.in_rth(t))):
                pick = [i for i, r in enumerate(rounds) if keep(r.t_in)]
                hours = sum(map(keep, ticks)) * p.interval / 3600
                s = sim.summarize([rounds[i] for i in pick], hours, p)
                f = sum(fund[i] for i in pick)
                net = s["usd"] + f
                print(f"| {lag} | {entry:g} | {name} | {hours:.1f} | {s['rounds']} | {s['wins']} | "
                      f"{s['usd']:.2f} | {f:+.2f} | {net:.2f} | {net / hours * 24 if hours else 0:.2f} | "
                      f"{s['worst_usd']:.2f} | {s['exits']} |")
                if lag == 1 and name == "all":
                    verdicts.append((entry, s["rounds"], net, gate.gate1(s["rounds"], net)))
            if lag == 1:
                q_first = quotes[0] if first_is_a else quotes[1]
                fills.append((entry, gate.first_leg_fills(rounds, q_first, is_a=first_is_a,
                                                              cap_bps=execute.Executor.FIRST_CAP_BPS)))
    print(f"\n## first leg ({args.first}) IOC, {execute.Executor.FIRST_CAP_BPS:g}bp cap, "
          "book 1s after it is sent (lag 1)\n")
    print("| entry | opens | missed | unknown | closes | missed | unknown |")
    print("|---|---|---|---|---|---|---|")
    for entry, legs in fills:
        o, c = legs["open"], legs["close"]
        print(f"| {entry:g} | {o['orders']} | {o['missed']} | {o['unknown']} | "
              f"{c['orders']} | {c['missed']} | {c['unknown']} |")
    print("\n## gate ① (lag 1, net of funding > 0, >= 50 rounds)\n")
    for entry, n, net, ok in verdicts:
        print(f"- entry {entry:g}: {n} rounds, net ${net:.2f} -> {'PASS' if ok else 'fail'}")


def runs(ledger: Ledger) -> list[tuple[dict, float, list[dict]]]:
    """(start event, end time, paper rounds) per paper run; a run without a stop ends at its last event."""
    out: list[tuple[dict, float, list[dict]]] = []
    cur: Optional[dict] = None
    rounds: list[dict] = []
    last = 0.0
    for e in ledger.events():
        if e["kind"] == "start":
            if cur:
                out.append((cur, last, rounds))
            cur, rounds = (e, []) if e.get("mode") == "paper" else (None, [])
        elif cur and e["kind"] == "round" and e.get("paper"):
            rounds.append(e)
        elif cur and e["kind"] == "stop":
            out.append((cur, e["ts"], rounds))
            cur = None
        last = e["ts"]
    if cur:
        out.append((cur, last, rounds))
    return out


def cmd_paper(args: argparse.Namespace) -> None:
    if not args.ledger.exists():
        sys.exit(f"no ledger {args.ledger}")
    ledger = Ledger(str(args.ledger))
    found = runs(ledger)
    ledger.close()
    if not found:
        sys.exit(f"no paper runs in {args.ledger}")
    a, b, _ = pair_of(args.data, found[0][0]["market"], [found[0][0][k].split(".")[0] for k in ("a", "b")])
    rates = (funding(a, int(found[0][0]["ts"]), int(found[-1][1])),
             funding(b, int(found[0][0]["ts"]), int(found[-1][1])))
    tot = {"days": 0.0, "paper": 0.0, "replay": 0.0, "pn": 0, "rn": 0, "matched": 0}
    for start, end, paper in found:
        if (start["a"], start["b"]) != (a.id, b.id):
            sys.exit(f"run at {utc(start['ts'])} trades {start['a']}~{start['b']}, not {a.id}~{b.id}")
        p = sim.Params(**start["params"])
        since, until = int(start["ts"]) + 1, int(end)       # the run's first tick .. its last
        rep, _ = replay(args.data, a, b, start["fee_rt_bps"], [start["entry_bps"]], p, since, until)
        replayed = [r for r in (rep.rounds[start["entry_bps"]] if rep else []) if r.reason != "open"]
        paper_r = [sim.Round(e["t_in"], e["t_out"], e["side"], e["pnl_bps"], e["reason"]) for e in paper]
        pf = [e["usd"] + gate.round_funding(r, p.notional, *rates) for e, r in zip(paper, paper_r)]
        rf = [r.pnl_bps / 1e4 * p.notional + gate.round_funding(r, p.notional, *rates) for r in replayed]
        pairs = gate.match_rounds(paper, replayed, args.tol)
        days = (until - since) / 86400
        print(f"## run {utc(since)} .. {utc(until)} UTC ({days * 24:.1f}h, entry {start['entry_bps']:g})\n")
        print(f"paper {len(paper)} rounds net ${sum(pf):.2f}; replay {len(replayed)} rounds net "
              f"${sum(rf):.2f}; matched {len(pairs)} (same side, open within {args.tol}s)\n")
        if args.rounds and (paper or replayed):
            print("| paper open | side | paper net $ | replay open | replay net $ |")
            print("|---|---|---|---|---|")
            got = dict(pairs)
            back = {j: i for i, j in pairs}
            for i, e in enumerate(paper):
                j = got.get(i)
                print(f"| {utc(e['t_in'])}:{e['t_in'] % 60:02d} | {e['side']:+d} | {pf[i]:.2f} | "
                      + (f"{replayed[j].t_in - e['t_in']:+d}s | {rf[j]:.2f} |" if j is not None else "- | - |"))
            for j, r in enumerate(replayed):
                if j not in back:
                    print(f"| - | {r.side:+d} | - | {utc(r.t_in)}:{r.t_in % 60:02d} | {rf[j]:.2f} |")
            print()
        tot["days"] += days
        tot["paper"] += sum(pf)
        tot["replay"] += sum(rf)
        tot["pn"] += len(paper)
        tot["rn"] += len(replayed)
        tot["matched"] += len(pairs)
    d = tot["days"] or 1e-9
    pd, rd = tot["paper"] / d, tot["replay"] / d
    print(f"## gate ② ({tot['days']:.2f} days of paper)\n")
    print(f"- paper {tot['pn']} rounds, net ${tot['paper']:.2f} = ${pd:.2f}/day")
    print(f"- replay {tot['rn']} rounds, net ${tot['replay']:.2f} = ${rd:.2f}/day; matched {tot['matched']}")
    print(f"- {'PASS' if gate.gate2(tot['days'], pd, rd) else 'fail'} "
          "(>= 3 days, paper net $/day > 0 and within ±50% of the replay's)")


def main() -> None:
    d = sim.Params()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="gate ①: lags, sessions, funding, first-leg fills")
    r.add_argument("--symbol", default="ANT")
    r.add_argument("--entry", type=lambda s: [float(x) for x in s.split(",")], default=[5.0, 10.0, 15.0, 20.0, 25.0])
    r.add_argument("--lags", type=lambda s: [int(x) for x in s.split(",")], default=[1, 2, 3, 5])
    r.add_argument("--notional", type=float, default=500.0)
    r.add_argument("--window", type=int, default=d.window)
    r.add_argument("--exit", type=float, default=d.exit_bps, dest="exit_bps")
    r.add_argument("--stop", type=float, default=d.stop_bps, dest="stop_bps")
    r.add_argument("--max-hold", type=int, default=d.max_hold)
    r.add_argument("--since", type=ts_arg, help="UTC ISO time or epoch; default the first recorded day")
    r.add_argument("--until", type=ts_arg, help="default the end of the last recorded day")
    r.add_argument("--first", default="lighter", help="venue whose IOC goes first")
    r.add_argument("--venues", type=lambda s: s.split(","), default=["arcus", "lighter"],
                   help="the pair's two venues (funding is fetched for arcus and lighter only)")
    pp = sub.add_parser("paper", help="gate ②: paper ledger vs the 1s replay of the same seconds")
    pp.add_argument("--ledger", type=Path, default=ROOT / "logs" / "xlive" / "ANT.sqlite")
    pp.add_argument("--tol", type=int, default=5, help="seconds between matched opens")
    pp.add_argument("--rounds", action="store_true", help="list every round")
    for x in (r, pp):
        x.add_argument("--data", type=Path, default=DATA)
    args = ap.parse_args()
    cmd_replay(args) if args.cmd == "replay" else cmd_paper(args)


if __name__ == "__main__":
    main()
