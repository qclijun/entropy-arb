#!/usr/bin/env python3
"""Rank recorded candidate markets with the production tick replay instead of SNDK extrapolation.

Same policy (live config, $60/$240), same latency calibration (fast-cancel v4-mech-s90: E5
live/sim loss ratio 2.10x), same window (candidate recorder start -> latest common frame).
Rewards are scored exactly against the recorded full Ondo book once a minute (no 1-min bin
midpoints), so tick geometry and the policy's real resting distances both count.

Gate: replay SNDK with the config that live ran in the same window and compare its loss with
the live ledger. The E5 anchor is only applied if the same-window ratio lands within +-50% of it.

  uv run --no-project --with numpy --with pyyaml python3 rank_replay.py
"""
from __future__ import annotations

import asyncio
import bisect
import copy
import csv
import dataclasses
import datetime as dt
import json
import math
import sqlite3
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
FAST = HERE.parent / "fast-cancel"
sys.path[:0] = [str(ROOT), str(FAST), str(HERE)]

import replay_e5  # noqa: E402  (fast-cancel calibration harness: live_orders / strip_own)
from diag_lag import extract_live_e5_quantiles  # noqa: E402
from entropy_arb.maker import rewards as R  # noqa: E402
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.tick_replay import (  # noqa: E402
    LatencyModel, load_lighter_alive_ts, load_lighter_ticks, load_ondo_raw, run_tick_replay,
)
from scan20 import KS, _fmt_k, _solve_k_be  # noqa: E402

CST = dt.timezone(dt.timedelta(hours=8))
LIVE_DB = ROOT / "live/logs/maker-live.db"
DAY = "2026-12-06"
SNDK_DIR = ROOT / "logs/ticks" / DAY
CAND_DIR = ROOT / "logs/ticks-candidates" / DAY
W0 = dt.datetime(2026, 12, 6, 13, 20, tzinfo=CST).timestamp()  # recorder started 13:17:33
BUDGET_WK = 125000.0 / 20
WEEK_MIN = 7 * 24 * 60
E5_T0, E5_T1 = replay_e5.T0, replay_e5.T1
# fast-cancel/replay-e5-v4-output.txt, v4-mech-s90-strip vs live E5 over the same span
E5_LIVE_LOSS, E5_SIM_LOSS = 4.4072, 2.096
E5_ANCHOR = E5_LIVE_LOSS / E5_SIM_LOSS
OUT_TXT = HERE / "rank-replay-output.txt"
DB_DIR = HERE / "rank-replay-db"


def spec(sym: str) -> dict:
    p = json.loads((HERE / "probe20.json").read_text())
    om, ld = p["ondo_markets"][sym], p["lighter_details"][sym]
    return {
        "tick": float(om["quoteIncrement"]), "qty": float(om["baseIncrement"]),
        "h_qty": 10.0 ** -int(ld["size_decimals"]), "h_tick": 10.0 ** -int(ld["price_decimals"]),
        "h_min": float(ld["min_base_amount"]),
    }


def last_frame_ts(path: Path) -> float:
    last = 0.0
    with path.open() as f:
        for r in csv.DictReader(f):
            last = int(r["recv_ms"]) / 1000.0
    return last


def score_rewards(ledger: Ledger, market: str, books, w0: float, w1: float) -> tuple[dict, float]:
    """$/h per k: our band share against every other recorded level, sampled once a minute."""
    orders = [o if math.isfinite(o.end) else dataclasses.replace(o, end=w1)
              for o in R.load_orders(ledger, market, "ondo")]
    bts = [b[0] for b in books]
    tot = {k: 0.0 for k in KS}
    quoted = n = 0
    t = w0
    while t < w1:
        i = bisect.bisect_right(bts, t) - 1
        t_s, t = t, t + 60.0
        if i < 0 or not books[i][1] or not books[i][2]:
            continue
        bids, asks = books[i][1], books[i][2]
        mid = (max(bids) + min(asks)) / 2.0
        ours = R.live_quotes(orders, R.Snapshot(t_s, mid, {}, 0.0))
        n += 1
        quoted += len({sd for sd, _, _ in ours})
        for k in KS:
            val = 0.0
            for side, lvls in (("buy", bids), ("sell", asks)):
                oth, me = [0.0] * len(R.BANDS), [0.0] * len(R.BANDS)
                for px, q in lvls.items():
                    d = abs(px / mid - 1.0) * 1e4
                    b = R._index(R.BAND_EDGES, d)
                    if b is not None:
                        oth[b] += px * q * math.exp(-k * d)
                for sd, d, nq in ours:
                    b = R._index(R.BAND_EDGES, d)
                    if sd == side and b is not None:
                        me[b] += nq * math.exp(-k * d)
                val += sum(w * 0.5 * me[b] / (oth[b] + me[b])
                           for b, (_, _, w) in enumerate(R.BANDS) if oth[b] + me[b] > 0)
            tot[k] += val * BUDGET_WK / WEEK_MIN
    hours = (w1 - w0) / 3600.0
    return {k: v / hours for k, v in tot.items()}, quoted / (2.0 * max(1, n))


def run(job: tuple[str, str, float]) -> dict:
    sym, sizing, w1 = job
    s = spec(sym)
    cfg, h = load_maker_config(str(ROOT / "live/config-maker.yaml"))
    cfg = copy.deepcopy(cfg)
    if sizing == "e5":
        cfg["quote"]["size_usd"], cfg["quote"]["pos_cap_usd"] = 60.0, 240.0
    cfg["quote"]["t_stale_book_sec"] = 90
    market = f"{sym}-USD.P"
    cfg["maker"]["market"], cfg["hedge"]["market"] = market, sym
    cfg["window"]["eligible_markets"] = [sym]
    cfg["sim"].update(qty_step=s["qty"], price_tick=s["tick"])
    cfg["sim_hedge"].update(qty_step=s["h_qty"], price_tick=s["h_tick"], min_qty=s["h_min"])
    ondo_rtt_q, lighter_place_q, _, _ = extract_live_e5_quantiles(LIVE_DB, E5_T0, E5_T1)
    lat = dataclasses.replace(
        LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=False),
        step_clock=True, ondo_query_ms=replay_e5.RTT, reconcile_rest=True, lighter_rest_ms=200.0,
        ledger_append_ms=6.3, rng_seed=42,
        ondo_rtt_quantiles_ms=ondo_rtt_q, lighter_place_quantiles_ms=lighter_place_q,
    )
    ddir = SNDK_DIR if sym == "SNDK" else CAND_DIR
    books, trades = load_ondo_raw(ddir / "ondo.raw.tsv.gz", market=market, recv=True, t_min=W0, t_max=w1)
    if sym == "SNDK":  # live was quoting SNDK in this window: take its own orders out of the book
        replay_e5.T0, replay_e5.T1 = W0, w1
        books = replay_e5.strip_own(books, replay_e5.live_orders())
    ticks = load_lighter_ticks(ddir / f"lighter.{sym}.csv", recv_lag_ms=lat.lighter_ws_ms, t_min=W0, t_max=w1)
    alive = load_lighter_alive_ts(ddir / "lighter.raw.tsv.gz", t_min=W0 - 60.0, t_max=w1 + 60.0)
    DB_DIR.mkdir(exist_ok=True)
    path = DB_DIR / f"{sym}-{sizing}.db"
    path.unlink(missing_ok=True)
    ledger = Ledger(str(path))
    rep = asyncio.run(run_tick_replay(f"{sym}-{sizing}", cfg, h, books, trades, ticks, lat,
                                      t_min=W0, t_max=w1, ledger=ledger, lighter_alive_ts=alive))
    rew, uptime = score_rewards(ledger, market, books, W0, w1)
    ledger.close()
    return {"sym": sym, "sizing": sizing, "hours": (w1 - W0) / 3600.0, "fills": rep.fills,
            "notional": rep.ondo_notional, "loss": -rep.net_pnl, "places": rep.places, "cancels": rep.cancels,
            "bad": rep.bad_quotes, "l2": rep.risk_l2_plus, "recon": rep.reconcile_err, "rew": rew, "uptime": uptime}


def live_window_loss(w1: float) -> tuple[float, int, float]:
    """Live SNDK loss over [W0, w1]: fill cash flows minus fees, window inventory marked at w1 mids
    (same convention as the replay, which starts flat; the hedged opening position is ignored)."""
    def mid_at(path: Path) -> float:
        m = 0.0
        with path.open() as f:
            for r in csv.DictReader(f):
                if int(r["recv_ms"]) / 1000.0 > w1:
                    break
                if r["bid"] and r["ask"]:
                    m = (float(r["bid"]) + float(r["ask"])) / 2.0
        return m
    mids = {"ondo": mid_at(SNDK_DIR / "ondo.SNDK.csv"), "lighter": mid_at(SNDK_DIR / "lighter.SNDK.csv")}
    con = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    pnl, n_ondo, notional = 0.0, 0, 0.0
    for venue, data in con.execute("SELECT venue, data FROM events WHERE kind='fill' AND ts>=? AND ts<?", (W0, w1)):
        d = json.loads(data)
        sg = 1.0 if d["side"] == "buy" else -1.0
        px, q = float(d["px"]), float(d["qty"])
        pnl += sg * (mids[venue] - px) * q - float(d.get("fee") or 0.0)
        if venue == "ondo":
            n_ondo += 1
            notional += px * q
    return -pnl, n_ondo, notional


def main() -> None:
    w1 = min(last_frame_ts(SNDK_DIR / "ondo.SNDK.csv"),
             *(last_frame_ts(CAND_DIR / f"ondo.{s}.csv") for s in ("CRCL", "AMD", "XAG", "DRAM"))) - 5.0
    jobs = [("SNDK", "live", w1)] + [(s, "e5", w1) for s in ("SNDK", "CRCL", "AMD", "XAG", "DRAM")]
    with ProcessPoolExecutor(3) as ex:
        res = {(r["sym"], r["sizing"]): r for r in ex.map(run, jobs)}

    lines: list[str] = []
    P = lambda s="": (lines.append(s), print(s))  # noqa: E731
    fmt = lambda t: dt.datetime.fromtimestamp(t, CST).strftime("%m-%d %H:%M")  # noqa: E731
    P(f"# Tick-replay ranking | window {fmt(W0)} -> {fmt(w1)} CST ({(w1 - W0) / 3600:.2f} h) | budget ${BUDGET_WK:,.0f}/mkt/wk")
    live_loss, live_n, live_not = live_window_loss(w1)
    g = res[("SNDK", "live")]
    ratio = live_loss / g["loss"] if g["loss"] > 0 else float("nan")
    lo, hi = 0.5 * E5_ANCHOR, 1.5 * E5_ANCHOR
    gate = lo <= ratio <= hi
    P(f"\n## Gate: SNDK same-window live vs replay (live config $20/$60)")
    P(f"live: fills {live_n}, notional ${live_not:,.0f}, loss ${live_loss:.3f} | replay: fills {g['fills']}, "
      f"notional ${g['notional']:,.0f}, loss ${g['loss']:.3f}")
    P(f"live/replay loss ratio {ratio:.2f} vs E5 anchor {E5_ANCHOR:.2f} (pass band {lo:.2f}-{hi:.2f}) -> "
      f"{'PASS: anchor applied' if gate else 'FAIL: anchor not applied, ranking uses raw replay loss only'}")
    anchor = E5_ANCHOR if gate else 1.0

    P(f"\n## Ranking ($60/$240, live policy). Loss anchored x{anchor:.2f}; sorted by net $/h at k=2")
    P("| Sym | fills | notional | cost bps | loss/h | quote uptime | R k0 | R k1 | R k2 | R k3 | net k1 | net k2 | net k3 | k_BE | bad | L2+ |")
    P("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    rows = [r for (s, z), r in res.items() if z == "e5"]
    for r in rows:
        r["loss_h"] = r["loss"] * anchor / r["hours"]
        r["net"] = {k: r["rew"][k] - r["loss_h"] for k in KS}
    for r in sorted(rows, key=lambda r: -r["net"][2.0]):
        cost = r["loss"] / r["notional"] * 1e4 if r["notional"] else float("nan")
        P(f"| {r['sym']} | {r['fills']} | ${r['notional']:,.0f} | {cost:.2f} | ${r['loss_h']:.3f} | {r['uptime'] * 100:.1f}% | "
          + " | ".join(f"${r['rew'][k]:.3f}" for k in (0.0, 1.0, 2.0, 3.0)) + " | "
          + " | ".join(f"${r['net'][k]:+.3f}" for k in (1.0, 2.0, 3.0))
          + f" | {_fmt_k(_solve_k_be(r['rew'], r['loss_h']))} | {r['bad']} | {r['l2']} |")
    P(f"\nreconcile err max ${max(r['recon'] for r in res.values()):.4f}; places/cancels: "
      + ", ".join(f"{r['sym']}-{r['sizing']} {r['places']}/{r['cancels']}" for r in res.values()))
    OUT_TXT.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
