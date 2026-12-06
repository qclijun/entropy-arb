"""Measure unconditional & filled guard cancel lag, RTTs, L1 trips, and race losses (read-only).

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/diag_lag.py [replay.db ...]

Also exports `extract_live_e5_quantiles`, `load_e5_basis_timeline`, and `measure_guard_lag`
for Stage 1 / Stage 2 replay calibration in `replay_e5.py`.
"""
import bisect
import json
import math
import sqlite3
import statistics
import sys
from collections import Counter, deque
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from entropy_arb.maker.tick_replay import load_lighter_ticks, load_ondo_raw  # noqa: E402

T0, T1 = 1796475804.5, 1796515195.0
DAY = ROOT / "logs/ticks/2026-12-05"
LIVE_DB = ROOT / "live/logs/maker-live.db"


def quantile_grid(xs: Sequence[float], n_grid: int = 101) -> Tuple[float, ...]:
    s = sorted(xs)
    if not s:
        return ()
    if len(s) == 1:
        return (float(s[0]),) * n_grid
    out: List[float] = []
    m = len(s) - 1
    for i in range(n_grid):
        pos = (i / (n_grid - 1)) * m
        lo = int(math.floor(pos))
        hi = min(m, lo + 1)
        frac = pos - lo
        out.append(float(s[lo]) * (1.0 - frac) + float(s[hi]) * frac)
    return tuple(out)


def pct(xs: Sequence[float], q: float) -> float:
    if not xs:
        return float("nan")
    s = sorted(xs)
    return float(s[min(len(s) - 1, int(q * len(s)))])


def fit_e5_ondo_clock_offset(
    live_db: Path = LIVE_DB,
    t0: float = T0,
    t1: float = T1,
    one_way_min_ms: float = 64.5,
) -> Tuple[float, float]:
    """Estimate linear clock offset Δ(t) = t_utc - t_local = delta0_ms + slope_ms_per_hr * h_since_t0
    from the lower envelope of E5 Ondo (fill_push.ts - fill.ts) across 2-hour buckets."""
    c = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
    try:
        pushes: Dict[str, float] = {}
        for ts, data in c.execute(
            "select ts, data from events where venue='ondo' and kind='fill_push' and ts between ? and ?",
            (t0 - 5.0, t1 + 5.0),
        ):
            pid = json.loads(data or "{}").get("push_fill_id")
            if pid:
                pushes[pid] = ts
        pts: List[Tuple[float, float]] = []
        for ts, fid in c.execute(
            "select ts, fill_id from events where venue='ondo' and kind='fill' and ts between ? and ? order by seq",
            (t0, t1),
        ):
            if fid in pushes:
                pts.append(((ts - t0) / 3600.0, (pushes[fid] - ts) * 1000.0))
    finally:
        c.close()

    xs: List[float] = []
    ys: List[float] = []
    for h in range(0, 12, 2):
        sub = [v for th, v in pts if h <= th < h + 2]
        if len(sub) >= 5:
            xs.append(h + 1.0)
            ys.append(one_way_min_ms - min(sub))
    if len(xs) < 2:
        return (ys[0] if ys else 0.0), 0.0
    mx, my = statistics.mean(xs), statistics.mean(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom if denom > 0 else 0.0
    return my - slope * mx, slope


def extract_live_e5_quantiles(
    live_db: Path = LIVE_DB,
    t0: float = T0,
    t1: float = T1,
    n_grid: int = 101,
) -> Tuple[Tuple[float, ...], Tuple[float, ...], float, float]:
    """Return (ondo_rtt_q_ms, lighter_place_q_ms, init_ondo_pos, init_lighter_pos) from live DB."""
    c = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
    try:
        ondo_pl, ondo_ca, ondo_rtts = {}, {}, []
        for kind, ts, coid, data in c.execute(
            "select kind, ts, coid, data from events where venue='ondo' and ts between ? and ? "
            "and kind in ('intent','place_result','cancel_ack') order by seq",
            (t0, t1),
        ):
            d = json.loads(data or "{}")
            if kind == "intent" and d.get("action") == "place":
                ondo_pl[coid] = ts
            elif kind == "place_result" and coid in ondo_pl:
                ondo_rtts.append((ts - ondo_pl[coid]) * 1000.0)
            elif kind == "intent" and d.get("action") == "cancel":
                ondo_ca[coid] = ts
            elif kind == "cancel_ack" and coid in ondo_ca:
                ondo_rtts.append((ts - ondo_ca[coid]) * 1000.0)

        lt_pl, lt_rtts = {}, []
        for kind, ts, coid, data in c.execute(
            "select kind, ts, coid, data from events where venue='lighter' and ts between ? and ? "
            "and kind in ('intent','place_result') order by seq",
            (t0, t1),
        ):
            d = json.loads(data or "{}")
            if kind == "intent" and d.get("action") == "place":
                lt_pl[coid] = ts
            elif kind == "place_result" and coid in lt_pl:
                lt_rtts.append((ts - lt_pl[coid]) * 1000.0)

        def _inv(ven: str, mkt: str) -> float:
            pos = 0.0
            for kind, data in c.execute(
                "select kind, data from events where venue=? and market=? and ts < ? "
                "and kind in ('fill','reconcile_adjust') order by seq",
                (ven, mkt, t0),
            ):
                d = json.loads(data or "{}")
                q = float(d["qty"])
                pos += q if d["side"] == "buy" else -q
            return pos

        init_ondo = _inv("ondo", "SNDK-USD.P")
        init_lighter = _inv("lighter", "SNDK")
    finally:
        c.close()

    return (
        quantile_grid(ondo_rtts, n_grid=n_grid),
        quantile_grid(lt_rtts, n_grid=n_grid),
        init_ondo,
        init_lighter,
    )


def load_e5_basis_timeline(
    day_dir: Path = DAY,
    t0: float = T0,
    t1: float = T1,
) -> Tuple[List[float], List[float], List[float], int]:
    """Build cold-start 1s rolling median basis from T0 matching live/replay RiskGate."""
    books, _ = load_ondo_raw(day_dir / "ondo.raw.tsv.gz", recv=True, t_min=t0 - 10.0, t_max=t1 + 10.0)
    lt_ts, lt_bid, _, lt_ask, _ = load_lighter_ticks(
        day_dir / "lighter.SNDK.csv", t_min=t0 - 10.0, t_max=t1 + 10.0, recv_lag_ms=0.0,
    )
    ob_rec = sorted((fr[3], (max(fr[1]) + min(fr[2])) / 2.0) for fr in books if fr[1] and fr[2])
    ob_t = [x[0] for x in ob_rec]
    ob_m = [x[1] for x in ob_rec]
    lt_m = [(b + a) / 2.0 for b, a in zip(lt_bid, lt_ask)]

    t_g0 = int(t0)
    t_g1 = int(t1) + 5
    basis_q: deque = deque()
    med_b: List[float] = []
    oi = li = 0
    for tg in range(t_g0, t_g1):
        while oi + 1 < len(ob_t) and ob_t[oi + 1] <= tg:
            oi += 1
        while li + 1 < len(lt_ts) and lt_ts[li + 1] <= tg:
            li += 1
        if ob_t and lt_ts and ob_t[oi] <= tg and lt_ts[li] <= tg:
            basis_q.append((tg, (ob_m[oi] - lt_m[li]) / lt_m[li] * 1e4))
        while basis_q and tg - basis_q[0][0] > 3600:
            basis_q.popleft()
        med_b.append(statistics.median(v for _, v in basis_q) if len(basis_q) >= 60 else float("nan"))
    return lt_ts, lt_m, med_b, t_g0


def measure_guard_lag(
    db_path: Path,
    lt_ts: Sequence[float],
    lt_m: Sequence[float],
    med_b: Sequence[float],
    t_g0: int,
    t0: float = T0,
    t1: float = T1,
    clock_offset: Optional[Tuple[float, float]] = None,
) -> Dict[str, object]:
    """Compute unconditional & filled guard cancel lags, ack RTTs, L1 durations, and fills."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        orders: Dict[str, Dict[str, object]] = {}
        fills_by_coid: Dict[str, List[float]] = {}
        fill_cnt = 0
        fill_side = Counter()
        notional = 0.0
        ack_rtts: List[float] = []
        ca_sent: Dict[str, float] = {}

        for kind, ts, coid, data in conn.execute(
            "select kind, ts, coid, data from events where venue='ondo' and ts between ? and ? "
            "and kind in ('intent','place_result','cancel_ack','fill') order by seq",
            (t0, t1),
        ):
            d = json.loads(data or "{}")
            if kind == "intent" and d.get("action") == "place":
                orders[coid] = {
                    "t_pl": ts, "t_acc": None, "side": d["side"],
                    "px": float(d["px"]), "c_ts": None, "c_rsn": None,
                }
            elif kind == "place_result" and coid in orders and d.get("result") == "accepted":
                orders[coid]["t_acc"] = ts
            elif kind == "intent" and d.get("action") == "cancel":
                ca_sent[coid] = ts
                if coid in orders and orders[coid]["c_ts"] is None:
                    orders[coid]["c_ts"] = ts
                    orders[coid]["c_rsn"] = d.get("reason")
            elif kind == "cancel_ack" and coid in ca_sent:
                ack_rtts.append((ts - ca_sent[coid]) * 1000.0)
            elif kind == "fill":
                fill_cnt += 1
                fill_side[d["side"]] += 1
                notional += float(d["px"]) * float(d["qty"])
                fills_by_coid.setdefault(coid, []).append(ts)

        active: Dict[str, float] = {}
        l1_sec = Counter()
        for ts, data in conn.execute(
            "select ts, data from events where kind='risk_level' and ts between ? and ? order by seq",
            (t0, t1),
        ):
            d = json.loads(data or "{}")
            tr = d.get("trigger")
            if d.get("active"):
                active.setdefault(tr, ts)
            elif tr in active:
                l1_sec[tr] += ts - active.pop(tr)
        for tr, st in active.items():
            l1_sec[tr] += min(t1, ts if "ts" in locals() else t1) - st
    finally:
        conn.close()

    all_lags: List[float] = []
    buy_lags: List[float] = []
    sell_lags: List[float] = []
    filled_lags: List[float] = []
    filled_buy: List[float] = []
    filled_sell: List[float] = []
    guard_lost = 0
    touch_lost = 0
    true_guard_lost = 0
    true_touch_lost = 0

    def _is_true_lost(fts: float, c_ts: float) -> bool:
        if clock_offset is None:
            return fts >= c_ts
        d0, sl = clock_offset
        return (fts - (d0 + sl * ((fts - t0) / 3600.0)) / 1000.0) >= c_ts

    for coid, o in orders.items():
        rsn = o["c_rsn"]
        c_ts = o["c_ts"]
        if c_ts is None or rsn is None:
            continue
        assert isinstance(c_ts, float) and isinstance(rsn, str)
        fill_list = fills_by_coid.get(coid, [])
        lost = any(fts >= c_ts for fts in fill_list)
        true_lost = any(_is_true_lost(fts, c_ts) for fts in fill_list)
        if rsn in ("guard", "guard_fast"):
            guard_lost += int(lost)
            true_guard_lost += int(true_lost)
        elif rsn in ("touch", "touch_fast"):
            touch_lost += int(lost)
            true_touch_lost += int(true_lost)
            continue
        else:
            continue
        if rsn not in ("guard", "guard_fast"):
            continue

        t_lo = max(float(o["t_acc"] or o["t_pl"]), c_ts - 5.0)
        i_lo = max(0, bisect.bisect_left(lt_ts, t_lo) - 1)
        i_hi = min(len(lt_ts) - 1, bisect.bisect_right(lt_ts, c_ts + 0.1))
        sign = -1.0 if o["side"] == "buy" else 1.0
        px = float(o["px"])
        t_enter: Optional[float] = None
        in_br = False
        for i in range(i_lo, i_hi + 1):
            t_ev = max(t_lo, lt_ts[i])
            gi = int(t_ev) - t_g0
            if not (0 <= gi < len(med_b)):
                continue
            mb = med_b[gi]
            if mb != mb:
                continue
            fair = lt_m[i] * (1.0 + mb / 1e4)
            br = sign * (px - fair) / fair * 1e4 < 1.0 - 1e-9
            if br and not in_br and t_ev <= c_ts + 0.1:
                t_enter = t_ev
            in_br = br
        if t_enter is None:
            continue
        lag_ms = (c_ts - t_enter) * 1000.0
        all_lags.append(lag_ms)
        if o["side"] == "buy":
            buy_lags.append(lag_ms)
        else:
            sell_lags.append(lag_ms)
        if coid in fills_by_coid:
            filled_lags.append(lag_ms)
            if o["side"] == "buy":
                filled_buy.append(lag_ms)
            else:
                filled_sell.append(lag_ms)

    return {
        "fills": fill_cnt,
        "fills_buy": fill_side["buy"],
        "fills_sell": fill_side["sell"],
        "notional": notional,
        "guard_lost": guard_lost,
        "touch_lost": touch_lost,
        "true_guard_lost": true_guard_lost,
        "true_touch_lost": true_touch_lost,
        "ack_rtts": ack_rtts,
        "l1_min": {k: v / 60.0 for k, v in l1_sec.items()},
        "all_lags": all_lags,
        "buy_lags": buy_lags,
        "sell_lags": sell_lags,
        "filled_lags": filled_lags,
        "filled_buy": filled_buy,
        "filled_sell": filled_sell,
    }


def _fmt_row(label: str, xs: Sequence[float], include_p99: bool = True) -> str:
    if not xs:
        return f"  {label:<16} n=   0"
    p99 = f" p99={pct(xs, 0.99):+6.0f}" if include_p99 else ""
    return (
        f"  {label:<16} n={len(xs):4d} "
        f"p10={pct(xs, 0.10):+5.0f} p25={pct(xs, 0.25):+5.0f} p50={pct(xs, 0.50):+5.0f} "
        f"p75={pct(xs, 0.75):+5.0f} p90={pct(xs, 0.90):+5.0f} p95={pct(xs, 0.95):+5.0f}{p99} ms"
    )


def print_report(entries: Sequence[Tuple[str, Path, float, float]]) -> None:
    lt_ts, lt_m, med_b, t_g0 = load_e5_basis_timeline()
    clk_off = fit_e5_ondo_clock_offset()
    for name, path, t0, t1 in entries:
        is_live = path.resolve() == LIVE_DB.resolve()
        m = measure_guard_lag(path, lt_ts, lt_m, med_b, t_g0, t0=t0, t1=t1, clock_offset=clk_off if is_live else None)
        l1 = ", ".join(f"{k}:{v:.1f}m" for k, v in sorted(m["l1_min"].items())) or "none"  # type: ignore[union-attr]
        acks = m["ack_rtts"]  # type: ignore[assignment]
        lost_str = f"lost(guard={m['guard_lost']}, touch={m['touch_lost']})"
        if is_live:
            lost_str += f" true_lost(guard={m['true_guard_lost']}, touch={m['true_touch_lost']})"
        print(
            f"== {name} ({path.name}) ==\n"
            f"  fills={m['fills']} (B:{m['fills_buy']}/S:{m['fills_sell']}) notional=${m['notional']:,.0f} "
            f"{lost_str} "
            f"ack_p50/p90={pct(acks, 0.5):.0f}/{pct(acks, 0.9):.0f} ms  L1=[{l1}]"
        )
        print(_fmt_row("ALL guard", m["all_lags"], include_p99=True))  # type: ignore[arg-type]
        print(_fmt_row("ALL buy", m["buy_lags"], include_p99=True))  # type: ignore[arg-type]
        print(_fmt_row("ALL sell", m["sell_lags"], include_p99=True))  # type: ignore[arg-type]
        print(_fmt_row("FILLED guard", m["filled_lags"], include_p99=False))  # type: ignore[arg-type]
        print(_fmt_row("FILLED buy", m["filled_buy"], include_p99=False))  # type: ignore[arg-type]
        print(_fmt_row("FILLED sell", m["filled_sell"], include_p99=False))  # type: ignore[arg-type]


if __name__ == "__main__":
    entries: List[Tuple[str, Path, float, float]] = [("LIVE E5", LIVE_DB, T0, T1)]
    for p_str in sys.argv[1:]:
        p = Path(p_str)
        entries.append((p.stem, p, 0.0, 1e18))
    print_report(entries)
