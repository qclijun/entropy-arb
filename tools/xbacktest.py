#!/usr/bin/env python3
"""Replay recorded order books: trade each cross-venue spread back to its median.

Offline — reads only what tools/xcollect.py wrote. For every two venues that
list the same contract it rebuilds both legs' fill prices at `--notional`,
measures the spread against its rolling median (warmed up over `--window`
seconds before the first requested day by default), and replays the rule in
entropy_arb/cross/sim.py at each `--entry` threshold.

    .venv/bin/python tools/xbacktest.py                       # every recorded day
    .venv/bin/python tools/xbacktest.py --last 3 --entry 15,25
    .venv/bin/python tools/xbacktest.py --symbols NVDA --venues hl-io,arcus
    .venv/bin/python tools/xbacktest.py --fee hl-para=9 --csv out.csv
    .venv/bin/python tools/xbacktest.py --out logs/xviz/runs/manual/result.json

Columns: hours of two-sided data, level = median spread A over B, std/low/high
= the spread's deviation from its rolling median (RMS, 1st and 99th pct),
cost = crossing both books in and out at the notional plus all four taker
fees. All in bps. Then per entry threshold: rounds, USD per day, worst round.
Funding is not included.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from multiprocessing import Pool
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entropy_arb.cross import sim, store  # noqa: E402
from entropy_arb.cross.backtest import (  # noqa: E402
    FEES_PATH,
    SymbolJob,
    entry_key,
    load_fee_discounts,
    resolve_fees,
    run_symbol,
)
from entropy_arb.cross.quotes import (  # noqa: E402
    DEFAULT_DATA_ROOT,
    DEFAULT_QUOTE_CACHE,
    atomic_write,
)
from entropy_arb.cross.symbols import Market, groups, load_aliases  # noqa: E402


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    def _dump(tmp_path: Path) -> None:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, allow_nan=False)
            f.write("\n")

    atomic_write(path, _dump)


def main() -> None:
    d = sim.Params()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA_ROOT)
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
    ap.add_argument("--fees", type=Path, default=FEES_PATH,
                    help="your accounts' fee discounts")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--csv", type=Path, help="also write every pair to this file")
    ap.add_argument("--out", type=Path, help="write full backtest result with parameter snapshot as JSON")
    ap.add_argument("--no-warmup", action="store_true",
                    help="disable pre-range window-second center warmup")
    ap.add_argument("--cache-dir", type=Path, default=None,
                    help="Parquet quote cache directory")
    ap.add_argument("--jobs", type=int, default=8)
    args = ap.parse_args()

    raw_days = args.days.split(",") if args.days else store.days(args.data)[-(args.last or 0):]
    days = sorted({day.strip() for day in raw_days if day.strip()})
    if not days:
        sys.exit(f"no recorded days under {args.data}")
    markets: dict[str, Market] = {}
    manifest_params: dict[str, Any] = {}
    for day in days:
        manifest_params, listed = store.read_manifest(args.data, day)
        markets.update({m.id: m for m in listed})
    p = replace(
        d,
        notional=args.notional,
        interval=int(manifest_params["interval"]),
        window=args.window,
        exit_bps=args.exit_bps,
        stop_bps=args.stop_bps,
        max_hold=args.max_hold,
        lag=args.lag,
        max_age_ms=args.max_age_ms,
    )
    depth_usd = float(manifest_params["depth_usd"])
    if p.notional > depth_usd:
        sys.exit(f"--notional {p.notional:.0f} exceeds the recorded depth cap {depth_usd:.0f}")

    overrides: dict[str, float] = {}
    for item in args.fee:
        venue, sep, val = item.partition("=")
        if not sep:
            ap.error(f"invalid --fee {item!r}, expected VENUE=BPS")
        overrides[venue] = float(val)
    discounts = load_fee_discounts(args.fees)
    fees = resolve_fees(markets.values(), discounts, overrides)

    venues = set(args.venues.split(",")) if args.venues else None
    symbols = set(args.symbols.split(",")) if args.symbols else None
    entries = [float(x) for x in args.entry.split(",") if x.strip()]
    if not entries:
        ap.error("--entry must contain at least one threshold")

    warmup = not args.no_warmup
    cache_dir = (
        args.cache_dir
        if args.cache_dir is not None
        else (
            DEFAULT_QUOTE_CACHE
            if args.data.resolve() == DEFAULT_DATA_ROOT.resolve()
            else args.data.parent / "xcache" / "quotes"
        )
    )
    jobs = [
        SymbolJob(
            root=args.data,
            days=tuple(days),
            symbol=symbol,
            listings=tuple(listings),
            fees=fees,
            entries=tuple(entries),
            params=p,
            cache_dir=cache_dir,
            warmup=warmup,
        )
        for symbol, listings in groups(
            [m for m in markets.values() if not venues or m.venue in venues],
            load_aliases(),
        ).items()
        if not symbols or symbol in symbols
    ]

    total = len(jobs)
    print(
        f"[0/{total}] starting {days[0]}..{days[-1]} ({total} symbols, warmup={'on' if warmup else 'off'})",
        file=sys.stderr,
        flush=True,
    )
    all_rows: list[dict[str, Any]] = []
    if jobs:
        with Pool(max(1, min(args.jobs, total))) as pool:
            for done, res in enumerate(pool.imap_unordered(run_symbol, jobs), start=1):
                all_rows.extend(res.rows)
                print(f"[{done}/{total}] {res.symbol}: {len(res.rows)} pairs", file=sys.stderr, flush=True)

    primary = entries[0]
    primary_key = entry_key(primary)
    apart = sorted(
        (r for r in all_rows if r["level"] is not None and abs(r["level"]) > args.max_level),
        key=lambda r: (r["a"], r["b"]),
    )
    rows = sorted(
        (r for r in all_rows if r["level"] is None or abs(r["level"]) <= args.max_level),
        key=lambda r: (-r["entries"][primary_key]["usd_day"], r["a"], r["b"]),
    )

    if args.out:
        payload = {
            "schema_version": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "data_root": str(args.data),
            "days": days,
            "params": {
                "notional": p.notional,
                "interval": p.interval,
                "window": p.window,
                "min_fill": p.min_fill,
                "exit_bps": p.exit_bps,
                "stop_bps": p.stop_bps,
                "max_hold": p.max_hold,
                "lag": p.lag,
                "max_age_ms": p.max_age_ms,
                "entries": entries,
                "primary_entry": primary,
                "primary_entry_key": primary_key,
                "max_level": args.max_level,
                "depth_usd": depth_usd,
                "warmup": warmup,
                "symbols": sorted(symbols) if symbols is not None else None,
                "venues": sorted(venues) if venues is not None else None,
                "fee_discounts": discounts,
                "fee_overrides": overrides,
            },
            "summary": {
                "symbols": total,
                "pairs_ranked": len(rows),
                "pairs_apart": len(apart),
                "pairs_total": len(rows) + len(apart),
                "total_rounds": sum(r["entries"][primary_key]["rounds"] for r in rows),
                "total_usd": sum(r["entries"][primary_key]["usd"] for r in rows),
                "total_usd_day": sum(r["entries"][primary_key]["usd_day"] for r in rows),
            },
            "rows": rows,
            "apart": apart,
        }
        _write_json_atomic(args.out, payload)

    out_note = f" -> {args.out}" if args.out else ""
    print(f"[{total}/{total}] done: {len(rows)} ranked, {len(apart)} apart{out_note}", file=sys.stderr, flush=True)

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
            x = r["entries"][entry_key(e)]
            line += f" | {x['rounds']:9d} {x['usd_day']:6.1f} {x['worst_usd']:6.1f}"
        print(line)
    if apart:
        print(f"\nset aside, median spread beyond {args.max_level:g}bp (different asset or unit?): "
              + ", ".join(f"{r['a']}~{r['b']} {r['level']:+.0f}" for r in apart))

    if args.csv:
        flat = [
            {
                **{k: v for k, v in r.items() if k not in {"id", "venue_a", "venue_b", "entries"}},
                **{f"{k}@{entry_key(e)}": v for e in entries for k, v in r["entries"][entry_key(e)].items()},
            }
            for r in rows + apart
        ]
        with args.csv.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(flat[0]) if flat else [])
            w.writeheader()
            w.writerows(flat)


if __name__ == "__main__":
    main()
