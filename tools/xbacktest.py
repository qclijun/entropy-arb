#!/usr/bin/env python3
"""Replay recorded order books: trade each cross-venue spread back to its median.

Offline — reads only what tools/xcollect.py wrote. For every two venues that
list the same contract it rebuilds both legs' fill prices at `--notional`,
measures the spread against its rolling median, and replays the rule in
entropy_arb/cross/sim.py at each `--entry` threshold.

    .venv/bin/python tools/xbacktest.py                       # every recorded day
    .venv/bin/python tools/xbacktest.py --last 3 --entry 15,25
    .venv/bin/python tools/xbacktest.py --symbols NVDA --venues hl-io,arcus
    .venv/bin/python tools/xbacktest.py --fee hl-para=9 --csv out.csv

Columns: hours of two-sided data, level = median spread A over B, std/low/high
= the spread's deviation from its rolling median (RMS, 1st and 99th pct),
cost = crossing both books in and out at the notional plus all four taker
fees. All in bps. Then per entry threshold: rounds, USD per day, worst round.
Funding is not included.
"""
from __future__ import annotations

import argparse
import csv
import sys

import yaml
from dataclasses import replace
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entropy_arb.cross import sim, store  # noqa: E402
from entropy_arb.cross.symbols import Market, groups, load_aliases, pairs  # noqa: E402


def load_quotes(root: Path, days: list[str], market_id: str, p: sim.Params) -> dict[int, sim.Quote]:
    """ts -> quote for the ticks where this market could fill the notional on both sides."""
    out = {}
    for day in days:
        for ts, age_ms, bids, asks in store.read(root, day, market_id):
            if 0 <= age_ms <= p.max_age_ms:
                q = sim.quote(store.decode(bids), store.decode(asks), p.notional)
                if q:
                    out[ts] = q
    return out


def run_symbol(job) -> list[dict]:
    root, days, symbol, listings, fees, entries, p = job
    quotes = {m.id: load_quotes(root, days, m.id, p) for m in listings}
    rows = []
    for a, b in pairs(listings):
        s = sim.spreads(quotes[a.id], quotes[b.id], p)
        if not s.t:
            continue
        fee_rt = 2 * (fees[a.id] + fees[b.id])
        row = {"symbol": symbol, "a": a.id, "b": b.id, "fee_rt": fee_rt, **sim.describe(s, p)}
        for entry in entries:
            rounds = sim.simulate(quotes[a.id], quotes[b.id], s, entry, fee_rt, p)
            row[entry] = sim.summarize(rounds, row["hours"], p)
        rows.append(row)
    return rows


def main() -> None:
    d = sim.Params()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, default=ROOT / "logs" / "xbooks")
    ap.add_argument("--days", help="comma-separated UTC days (default: all recorded)")
    ap.add_argument("--last", type=int, help="only the most recent N recorded days")
    ap.add_argument("--symbols", help="comma-separated canonical symbols")
    ap.add_argument("--venues", help="comma-separated; keep pairs with both legs among these")
    ap.add_argument("--notional", type=float, default=d.notional, help="USD per leg")
    ap.add_argument("--entry", default="15,25", help="entry thresholds, net bps expected per round")
    ap.add_argument("--window", type=int, default=d.window, help="rolling-median seconds")
    ap.add_argument("--exit", type=float, default=d.exit_bps, dest="exit_bps")
    ap.add_argument("--stop", type=float, default=d.stop_bps, dest="stop_bps")
    ap.add_argument("--max-hold", type=int, default=d.max_hold, help="seconds")
    ap.add_argument("--lag", type=int, default=d.lag, help="ticks between seeing a book and trading it")
    ap.add_argument("--max-age-ms", type=int, default=d.max_age_ms)
    ap.add_argument("--max-level", type=float, default=500.0,
                    help="set aside pairs whose median spread exceeds this many bps: "
                         "they do not quote the same thing")
    ap.add_argument("--fee", action="append", default=[], metavar="VENUE=BPS",
                    help="set a venue's taker fee outright, ignoring --fees (repeatable)")
    ap.add_argument("--fees", type=Path, default=ROOT / "record" / "fees.yaml",
                    help="your accounts' fee discounts")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--csv", type=Path, help="also write every pair to this file")
    ap.add_argument("--jobs", type=int, default=8)
    args = ap.parse_args()

    days = args.days.split(",") if args.days else store.days(args.data)[-(args.last or 0):]
    if not days:
        sys.exit(f"no recorded days under {args.data}")
    markets: dict[str, Market] = {}
    for day in days:
        params, listed = store.read_manifest(args.data, day)
        markets.update({m.id: m for m in listed})
    p = replace(d, notional=args.notional, interval=params["interval"], window=args.window,
                exit_bps=args.exit_bps, stop_bps=args.stop_bps, max_hold=args.max_hold,
                lag=args.lag, max_age_ms=args.max_age_ms)
    if p.notional > params["depth_usd"]:
        sys.exit(f"--notional {p.notional:.0f} exceeds the recorded depth cap {params['depth_usd']:.0f}")

    override = dict(item.split("=") for item in args.fee)
    discount = (yaml.safe_load(args.fees.read_text()) or {}).get("discount") or {} if args.fees.exists() else {}
    off = lambda venue: next((float(v) for k, v in discount.items()  # noqa: E731
                              if venue == k or venue.startswith(k + "-")), 0.0)
    fees = {m.id: float(override[m.venue]) if m.venue in override
            else (m.fee_bps or 0.0) * (1 - off(m.venue)) for m in markets.values()}
    venues = set(args.venues.split(",")) if args.venues else None
    symbols = set(args.symbols.split(",")) if args.symbols else None
    entries = [float(x) for x in args.entry.split(",")]
    jobs = [(args.data, days, symbol, listings, fees, entries, p)
            for symbol, listings in groups(
                [m for m in markets.values() if not venues or m.venue in venues],
                load_aliases()).items()
            if not symbols or symbol in symbols]
    with Pool(min(args.jobs, len(jobs)) or 1) as pool:
        rows = [row for part in pool.imap_unordered(run_symbol, jobs) for row in part]

    apart = [r for r in rows if abs(r["level"]) > args.max_level]
    rows = sorted((r for r in rows if abs(r["level"]) <= args.max_level),
                  key=lambda r: -r[entries[0]]["usd_day"])

    print(f"{days[0]}..{days[-1]}  {len(rows)} pairs  ${p.notional:.0f}/leg  "
          f"median over {p.window}s  fill lag {p.lag} tick  stop {p.stop_bps:.0f}bp")
    head = f"{'symbol':10s} {'A':22s} {'B':22s} {'hours':>6s} {'level':>7s} {'std':>6s} " \
           f"{'low':>6s} {'high':>6s} {'cost':>6s}"
    print(head + "".join(f" | >={e:g}bp: n  $/day  worst" for e in entries))
    num = lambda v, w: f"{v:{w}.1f}" if v is not None else " " * (w - 1) + "-"  # noqa: E731
    for r in rows[:args.top]:
        line = (f"{r['symbol']:10s} {r['a']:22s} {r['b']:22s} {r['hours']:6.1f} {num(r['level'], 7)} "
                f"{num(r['dev_std'], 6)} {num(r['dev_low'], 6)} {num(r['dev_high'], 6)} "
                f"{r['cross'] + r['fee_rt']:6.1f}")
        for e in entries:
            x = r[e]
            line += f" | {x['rounds']:9d} {x['usd_day']:6.1f} {x['worst_usd']:6.1f}"
        print(line)
    if apart:
        print(f"\nset aside, median spread beyond {args.max_level:g}bp (different asset or unit?): "
              + ", ".join(f"{r['a']}~{r['b']} {r['level']:+.0f}" for r in apart))

    if args.csv:
        flat = [{**{k: v for k, v in r.items() if k not in entries},
                 **{f"{k}@{e:g}": v for e in entries for k, v in r[e].items()}} for r in rows + apart]
        with args.csv.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(flat[0]) if flat else [])
            w.writeheader()
            w.writerows(flat)


if __name__ == "__main__":
    main()
