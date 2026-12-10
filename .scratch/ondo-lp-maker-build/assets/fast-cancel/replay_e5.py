"""E5 tick replay calibration ladder and fast cancel off vs on, against the live E5 ledger.

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/replay_e5.py [variant ...]

Variants are cumulative calibration steps (see VARIANTS); default runs all of them.

E5 = live run 12-05 21:03:24 CST ($60/$240, commit 138802d) up to the end of the 12-05
tick file (12-06 08:00 CST). Writes one ledger per variant next to this file and prints
the replay report plus latency.py's per-reason cancel table for each, then the live one.
"""
import asyncio
import copy
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from diag_lag import (  # noqa: E402
    extract_live_e5_quantiles,
    fit_e5_ondo_clock_offset,
    load_e5_basis_timeline,
    measure_guard_lag,
    quantile_grid,
)
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.tick_replay import (  # noqa: E402
    LatencyModel,
    load_lighter_alive_ts,
    load_lighter_ticks,
    load_ondo_raw,
    run_tick_replay,
)

HERE = Path(__file__).resolve().parent
E5_DAY, E5_T0, E5_T1 = ROOT / "logs/ticks/2026-12-05", 1796475804.5, 1796515195.0
# SEG=<name>: segment -> (tick day, t0, t1, size_usd, pos_cap_usd). The step-lag residual stays the
# E5 fit, so any other segment is an out-of-sample check of the E5-calibrated model.
SEGMENTS = {
    "e5": (E5_DAY, E5_T0, E5_T1, 60.0, 240.0),
    "s8": (ROOT / "logs/ticks/2026-12-06", 1796526753.0, 1796590742.0, 20.0, 60.0),  # 12-06 11:12:33 -> 12-07 04:59:02 CST
}
SEG = os.environ.get("SEG", "e5")
DAY, T0, T1, SIZE_USD, CAP_USD = SEGMENTS[SEG]
LIVE_DB = ROOT / "live/logs/maker-live.db"
RTT = 133.0  # LatencyModel.ondo_rtt_ms, matches live cancel ack p50 ~140 ms
# name -> (recorded receive times, LatencyModel overrides, cfg quote overrides, fast cancel, mech, clock_align)
VARIANTS = {
    "v0-legacy": (False, {}, {}, False, False, False),
    "v1-recv": (True, {}, {}, False, False, False),                                            # books seen at recv
    "v2-query": (True, {"ondo_query_ms": RTT}, {}, False, False, False),                       # + query_order RTT
    "v3-ledger": (True, {"ondo_query_ms": RTT, "ledger_append_ms": 6.3}, {}, False, False, False),  # + disk commits
    "v3-ledger-fast": (True, {"ondo_query_ms": RTT, "ledger_append_ms": 6.3}, {}, True, False, False),
    "v4-mech": (True, {
        "step_clock": True, "ondo_query_ms": RTT, "reconcile_rest": True,
        "lighter_rest_ms": 200.0, "ledger_append_ms": 6.3, "rng_seed": 42,
    }, {}, False, True, False),
    "v4-mech-s90": (True, {
        "step_clock": True, "ondo_query_ms": RTT, "reconcile_rest": True,
        "lighter_rest_ms": 200.0, "ledger_append_ms": 6.3, "rng_seed": 42,
    }, {"t_stale_book_sec": 90}, False, True, False),
    "v5-clock-s90-off": (False, {
        "ondo_ws_ms": 105.0, "step_clock": True, "ondo_query_ms": RTT, "reconcile_rest": True,
        "lighter_rest_ms": 200.0, "ledger_append_ms": 6.3, "rng_seed": 42,
    }, {"t_stale_book_sec": 90}, False, True, True),
    "v5-clock-s90-on": (False, {
        "ondo_ws_ms": 105.0, "step_clock": True, "ondo_query_ms": RTT, "reconcile_rest": True,
        "lighter_rest_ms": 200.0, "ledger_append_ms": 6.3, "rng_seed": 42,
    }, {"t_stale_book_sec": 90}, True, True, True),
    "v6-lag-off": (False, {
        "ondo_ws_ms": 105.0, "step_clock": True, "ondo_query_ms": RTT, "reconcile_rest": True,
        "lighter_rest_ms": 200.0, "ledger_append_ms": 6.3, "rng_seed": 42,
        "step_lag_quantiles_ms": "residual_from_v5",
    }, {"t_stale_book_sec": 90}, False, True, True),
    "v6-lag-on": (False, {
        "ondo_ws_ms": 105.0, "step_clock": True, "ondo_query_ms": RTT, "reconcile_rest": True,
        "lighter_rest_ms": 200.0, "ledger_append_ms": 6.3, "rng_seed": 42,
        "step_lag_quantiles_ms": "residual_from_v5",
    }, {"t_stale_book_sec": 90}, True, True, True),
}
STRIP = "-strip"  # suffix: remove the live run's own resting orders from the recorded book


def residual_lag_quantiles(v5_db: Path) -> tuple[float, ...]:
    """Non-negative quantile difference max(0, Q_live_all_guard - Q_v5_all_guard) on a 101-point grid."""
    lt_ts, lt_m, med_b, t_g0 = load_e5_basis_timeline(E5_DAY, E5_T0, E5_T1)
    m_live = measure_guard_lag(LIVE_DB, lt_ts, lt_m, med_b, t_g0, E5_T0, E5_T1)
    m_v5 = measure_guard_lag(v5_db, lt_ts, lt_m, med_b, t_g0, 0.0, 1e18)
    ql = quantile_grid(m_live["all_lags"], 101)  # type: ignore[arg-type]
    qv = quantile_grid(m_v5["all_lags"], 101)  # type: ignore[arg-type]
    return tuple(min(3500.0, max(0.0, a - b)) for a, b in zip(ql, qv))


def shift_ondo_clock(books, trades, t0: float, delta0_ms: float, slope_ms_per_hr: float):
    """Shift Ondo UTC exchange timestamps into host local time: t_local = t_utc - Δ(t)."""
    def _d(ts: float) -> float:
        return (delta0_ms + slope_ms_per_hr * ((ts - t0) / 3600.0)) / 1000.0

    b_out = [((fr[0] - _d(fr[0])), fr[1], fr[2]) + tuple(fr[3:]) for fr in books]
    t_out = [(tr[0] - _d(tr[0]), tr[1], tr[2], tr[3]) for tr in trades]
    return b_out, t_out


def live_orders():
    """[(start, end, side, px, qty, fills)] for every live Ondo order: accepted -> final."""
    c = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    o = {}
    for kind, ts, coid, data in c.execute(
            "select kind, ts, coid, data from events where venue='ondo' and ts between ? and ? and kind in "
            "('intent','place_result','fill','order_final') order by seq", (T0 - 60, T1 + 60)):
        d = json.loads(data or "{}")
        if kind == "intent" and d.get("action") == "place":
            o[coid] = [None, T1 + 60, d["side"], d["px"], d["qty"], []]
        elif coid not in o:
            continue
        elif kind == "place_result" and d.get("result") == "accepted":
            o[coid][0] = ts
        elif kind == "fill":
            o[coid][5].append((ts, d["qty"]))
        elif kind == "order_final":
            o[coid][1] = ts
    return sorted(tuple(v) for v in o.values() if v[0] is not None)


def strip_own(books, orders):
    """Subtract the live orders resting at each frame's time (remaining qty) from that frame."""
    out, i, active = [], 0, []
    for fr in books:
        ts = fr[0]
        while i < len(orders) and orders[i][0] <= ts:
            active.append(orders[i])
            i += 1
        active = [a for a in active if a[1] > ts]
        if active:
            bids, asks = dict(fr[1]), dict(fr[2])
            for _, _, side, px, qty, fills in active:
                rem = qty - sum(q for t, q in fills if t <= ts)
                lvl = bids if side == "buy" else asks
                if px in lvl and rem > 0:
                    left = lvl[px] - rem
                    if left > 1e-9:
                        lvl[px] = left
                    else:
                        del lvl[px]
            fr = (ts, bids, asks) + tuple(fr[3:])
        out.append(fr)
    return out


def _fmt_cfg(spec):
    recv, over, qover, fast, mech, clock_align = spec
    clean = {k: (f"<len={len(v)}>" if isinstance(v, tuple) else v) for k, v in over.items()}
    return f"recv={recv}, fast={fast}, mech={mech}, clock_align={clock_align}, quote={qover}, lat={clean}"


def run(name: str):
    strip = name.endswith(STRIP)
    recv, over, qover, fast, mech, clock_align = VARIANTS[name.removesuffix(STRIP)]
    cfg, h = load_maker_config(str(ROOT / "live/config-maker.yaml"))
    cfg = copy.deepcopy(cfg)
    cfg["quote"]["size_usd"], cfg["quote"]["pos_cap_usd"] = SIZE_USD, CAP_USD  # the segment's live sizing
    cfg["quote"].update(qover)
    over = dict(over)
    init_ondo, init_lighter, alive_ts = 0.0, 0.0, None
    if mech:
        ondo_rtt_q, lighter_place_q, init_ondo, init_lighter = extract_live_e5_quantiles(LIVE_DB, T0, T1)  # measured per segment
        over["ondo_rtt_quantiles_ms"] = ondo_rtt_q
        over["lighter_place_quantiles_ms"] = lighter_place_q
        alive_ts = load_lighter_alive_ts(DAY / "lighter.raw.tsv.gz", t_min=T0 - 60.0, t_max=T1 + 60.0)
    if over.get("step_lag_quantiles_ms") == "residual_from_v5":
        over["step_lag_quantiles_ms"] = residual_lag_quantiles(HERE / "replay-e5-v5-clock-s90-off-strip.db")
    lat = dataclasses.replace(LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=fast), **over)
    books, trades = load_ondo_raw(DAY / "ondo.raw.tsv.gz", recv=recv)
    if clock_align:
        d0_ms, slope_ms = fit_e5_ondo_clock_offset(LIVE_DB, T0, T1)  # measured per segment
        books, trades = shift_ondo_clock(books, trades, T0, d0_ms, slope_ms)
    if strip:
        books = strip_own(books, live_orders())
    lt_recv = lat.lighter_ws_ms if (recv or clock_align) else None
    ticks = load_lighter_ticks(DAY / "lighter.SNDK.csv", recv_lag_ms=lt_recv)
    path = HERE / (f"replay-e5-{name}.db" if SEG == "e5" else f"replay-{SEG}-{name}.db")
    path.unlink(missing_ok=True)
    ledger = Ledger(str(path))
    rep = asyncio.run(run_tick_replay(
        name, cfg, h, books, trades, ticks, lat,
        t_min=T0, t_max=T1, ledger=ledger,
        init_ondo_pos=init_ondo, init_lighter_pos=init_lighter, lighter_alive_ts=alive_ts,
    ))
    ledger.close()
    rew = {k: sum(v) / 3600 for k, v in rep.block_rew.items()}  # notional*exp(-k d)*sec, per hour of quoting
    return name, path, (f"fills {rep.fills}  notional ${rep.ondo_notional:,.0f}  net ${rep.net_pnl:.3f}  "
                        f"cost/$10k ${rep.cost_per_10k:.3f}  places {rep.places}  cancels {rep.cancels}  "
                        f"quoted {rep.quoted_sec / 3600:.2f}h  R(k) score/h "
                        + " ".join(f"k{k}:{v:,.0f}" for k, v in rew.items())
                        + f"  recon_err ${rep.reconcile_err:.4f}  L2+ {rep.risk_l2_plus}  bad {rep.bad_quotes}")


def table(db: Path, since: float, until: float) -> str:
    return subprocess.run([sys.executable, str(HERE / "latency.py"), str(db), "--since", str(since),
                           "--until", str(until)], capture_output=True, text=True, check=True).stdout


if __name__ == "__main__":
    names = sys.argv[1:] or list(VARIANTS)
    with ProcessPoolExecutor(min(len(names), 2)) as ex:  # ~2.4 GB each; the session memcg caps at 12 GB
        results = list(ex.map(run, names))
    for name, path, line in results:
        print(f"== replay {name} ({_fmt_cfg(VARIANTS[name.removesuffix(STRIP)])})\n{line}\n{table(path, 0, 1e18)}")
    print(f"== live {SEG} ledger\n{table(LIVE_DB, T0, T1)}")
