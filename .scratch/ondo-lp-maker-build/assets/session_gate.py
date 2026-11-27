"""Run the ticket-11 replay gate on any span of tape by mapping it onto a pseudo weekend.

open .. switch plays Fri 20:00 .. Sun 20:00 (close = switch - t_end_buffer, check = switch - 15 min,
no-taker from switch - 20 h); the next ET day after the switch plays Monday (09:30 / deadline / 16:00).
shortcut: weekday Ondo prices follow the cash market, not the weekend oracle; this checks mechanics
and quote placement on real books, not weekend economics.

  .venv/bin/python .scratch/ondo-lp-maker-build/assets/session_gate.py \
      --open "2026-11-24 18:30" --switch "2026-11-26 20:00" --json out.json
"""
import argparse
import datetime as dt
import json
import os
import sys

from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.gate import _et, _metrics, _run, build_scenarios, coverage, load_tape
from entropy_arb.maker.window import CASH_CLOSE, CASH_OPEN, ET, Weekend, _at, parse_hhmm

ROOT = os.getcwd()


def pseudo_weekend(open_ts: float, switch_ts: float, w: dict) -> Weekend:
    day = dt.datetime.fromtimestamp(switch_ts, ET).date() + dt.timedelta(days=1)
    return Weekend(open_ts=open_ts, close_ts=switch_ts - w["t_end_buffer_sec"],
                   check_ts=switch_ts - 900.0, sunday_ts=switch_ts - 20 * 3600.0,
                   trading_open_ts=_at(day, CASH_OPEN),
                   unwind_deadline_ts=_at(day, parse_hhmm(w["t_unwind_deadline_et"])),
                   cash_close_ts=_at(day, CASH_CLOSE), trading_day=day)


def et_ts(text: str) -> float:
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=ET).timestamp()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="live/config-maker.yaml")
    p.add_argument("--open", required=True, help="ET 'YYYY-MM-DD HH:MM'")
    p.add_argument("--switch", required=True, help="ET 'YYYY-MM-DD HH:MM' (plays Sun 20:00)")
    p.add_argument("--stale", type=float, default=90.0, help="t_stale_book_sec; minute tape needs 90")
    p.add_argument("--schedule", default=".scratch/ondo-lp-maker-build/assets/"
                                         "ondo-rewards-schedule-2026-11-28.json")
    p.add_argument("--set", action="append", default=[], help="diagnostic override sec.key=value")
    p.add_argument("--only")
    p.add_argument("--json")
    a = p.parse_args()
    cfg, _ = load_maker_config(a.config)
    cfg["replay"].update(depth_csv=f"{ROOT}/logs/ondo-depth.csv",
                         trades_csv=f"{ROOT}/logs/ondo-trades-SNDK.csv",
                         hedge_book_csv=f"{ROOT}/logs/lighter-book-SNDK.csv",
                         schedule_json=os.path.abspath(a.schedule))
    cfg["quote"]["t_stale_book_sec"] = a.stale
    for kv in a.set:
        k, v = kv.split("=", 1)
        sec, key = k.split(".")
        cfg[sec][key] = type(cfg[sec][key])(float(v))
    wk = pseudo_weekend(et_ts(a.open), et_ts(a.switch), cfg["window"])
    tape = load_tape(cfg)
    start = wk.open_ts - 600.0
    end = min(wk.cash_close_ts + 3600.0, max(t for t, _ in tape.depth))
    full, what = coverage(tape, wk, cfg["window"]["t_end_buffer_sec"])
    print(f"coverage: {'full' if full else 'PARTIAL'} ({what}); "
          f"session {_et(wk.open_ts)} -> close {_et(wk.close_ts)} -> cash close {_et(wk.cash_close_ts)}")
    scenarios = build_scenarios(cfg, tape, wk, start, end)
    if a.only:
        scenarios = [s for s in scenarios if s.name in set(a.only.split(","))]
    rows, failed = [], 0
    for sc in scenarios:
        run, failures = _run(sc)
        failed += bool(failures)
        m = _metrics(run)
        rows.append(m | {"failures": failures})
        print(f"{sc.name:18} {'FAIL' if failures else 'PASS':5} {'; '.join(failures) or 'ok'} | "
              f"{m['steps']} steps, {m['quotes']} quotes, {m['ondo_fills']} ondo fills, "
              f"{m['hedges']} hedges, bps p50/max {m['quote_bps_p50']}/{m['quote_bps_max']}, "
              f"risk {m['risk_counts']}, final {m['final_level']}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rows, f, indent=2, default=str)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
