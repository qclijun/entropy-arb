"""Backtest the live maker config on recorded tape into a ledger file, for report.py.

Same pseudo-weekend mapping as session_gate.py (open..switch plays Fri 20:00..Sun 20:00, the
next ET day plays Monday). Loss limits stay as configured unless --no-loss-limits.

  .venv/bin/python .scratch/ondo-lp-maker-build/assets/backtest.py \
      --open "2026-11-24 18:30" --switch "2026-11-26 20:00" --tag tick001
"""
import argparse
import asyncio
import collections
import json
import os
import sqlite3
import sys

import yaml

from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.gate import _et, coverage, load_tape
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.replay import replay
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.venue import Fill

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from session_gate import et_ts, pseudo_weekend  # noqa: E402

ROOT = os.getcwd()
ASSETS = os.path.dirname(os.path.abspath(__file__))


def charge_ondo_fees(maker_bps: float, taker_bps: float) -> None:
    # SimVenue books fee 0; spec 2 (ondo-lp-maker-spec.md:34): maker 2 bps / taker 5 bps
    def _fill(self, o, px, q, *, push=True, rest_delay=0.0):
        r = o.req
        o.filled += q
        self._pos[r.market] += q if r.side == "buy" else -q
        bps = 0.0 if self.name != "ondo" else (maker_bps if r.post_only else taker_bps)
        f = Fill(f"{r.coid}:{len(self._fills) + 1}", r.coid, r.market, r.side, px, q, self.now,
                 fee=px * q * bps / 1e4)
        self._fills.append((self.now + rest_delay, f))
        if push:
            for cb in self._subs:
                cb(f)
    SimVenue._fill = _fill


def write_config(src: str, dst: str, ledger: str, no_loss_limits: bool) -> None:
    with open(src) as f:
        raw = yaml.safe_load(f)
    raw["maker"]["ledger"] = ledger
    raw["quote"]["t_stale_book_sec"] = 90.0  # minute depth tape; live is 5 s
    raw["replay"].update(depth_csv=f"{ROOT}/logs/ondo-depth.csv",
                         trades_csv=f"{ROOT}/logs/ondo-trades-SNDK.csv",
                         hedge_book_csv=f"{ROOT}/logs/lighter-book-SNDK.csv",
                         schedule_json=f"{ASSETS}/ondo-rewards-schedule-2026-11-28.json")
    if no_loss_limits:  # values are pre-scaling (base_usd); big enough either way
        raw["risk"]["weekly_loss_usd"] = raw["risk"]["total_loss_usd"] = 1e9
    with open(dst, "w") as f:
        yaml.safe_dump(raw, f, allow_unicode=True, sort_keys=False)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="live/config-maker.yaml")
    p.add_argument("--open", required=True)
    p.add_argument("--switch", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--no-loss-limits", action="store_true")
    p.add_argument("--ondo-maker-bps", type=float, default=2.0)
    p.add_argument("--ondo-taker-bps", type=float, default=5.0)
    a = p.parse_args()
    charge_ondo_fees(a.ondo_maker_bps, a.ondo_taker_bps)
    db = f"{ASSETS}/backtest-{a.tag}.db"
    cfg_path = f"{ASSETS}/backtest-{a.tag}.yaml"
    if os.path.exists(db):
        os.remove(db)  # a stale ledger would carry old cursors and inventory
    write_config(a.config, cfg_path, db, a.no_loss_limits)
    cfg, cfg_hash = load_maker_config(cfg_path)
    wk = pseudo_weekend(et_ts(a.open), et_ts(a.switch), cfg["window"])
    tape = load_tape(cfg)
    end = min(wk.cash_close_ts + 3600.0, max(t for t, _ in tape.depth))
    t = tape.slice(wk.open_ts - 600.0, end)
    full, what = coverage(tape, wk, cfg["window"]["t_end_buffer_sec"])
    alerts: list = []

    async def alert(text: str) -> None:
        alerts.append(text)

    ledger = Ledger(":memory:")  # live commits every append (fsync); one copy to disk at the end
    trace = asyncio.run(replay(cfg, cfg_hash, t.depth, t.trades, ledger, t.hedge,
                               weekend=wk, alert=alert))
    with sqlite3.connect(db) as disk:
        ledger._db.backup(disk)
    win = [s for s in trace if wk.open_ts <= s.ts < wk.close_ts]
    quoted = sum(1 for s in win if s.open_bids or s.open_asks)
    fills = collections.Counter(e["venue"] for e in ledger.events("fill"))
    risk = [(e["level"], e["trigger"], _et(e["ts"])) for e in ledger.events("risk_level")
            if e["active"] and e["level"] in ("L2", "L3", "HALT")]
    out = {"tag": a.tag, "config": cfg_path, "ledger": db, "coverage_full": full, "coverage": what,
           "open": _et(wk.open_ts), "close": _et(wk.close_ts), "cash_close": _et(wk.cash_close_ts),
           "window_steps": len(win), "quoted_step_share": quoted / len(win) if win else None,
           "fills": dict(fills), "l2_plus": risk, "alerts": alerts[:10],
           "final_ondo": trace[-1].ondo_booked if trace else None,
           "final_hedge": trace[-1].hedge_booked if trace else None}
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    with open(f"{ASSETS}/backtest-{a.tag}.json", "w") as f:
        json.dump(out, f, indent=2, ensure_ascii=False, default=str)


if __name__ == "__main__":
    main()
