#!/usr/bin/env python3
"""Ticket 06 price discovery: HY lead-lag, Hasbrouck IS, microprice/OFI predictiveness.

Reads VPS-synced tickrec days (arcus/lighter top CSVs + arcus.raw oracle frames),
splits into equity RTH (09:30-16:00 ET) and off-hours (04:00-20:00 ET ex-equity)
windows, and writes JSON results. Venue clocks: srv_ms (venue timestamp).
Exploratory: 2026-12-11 is the only full equity session in the synced data.
"""
from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entropy_arb.cross.discovery import (Top, hy_crosscorr, incremental_r2,  # noqa: E402
                                         information_share_windows, ofi_increment, ols, sample_ffill)

ET = ZoneInfo("America/New_York")
MARKETS = ["ANT-USD", "NVDA-USD", "SNDK-USD"]
CACHE = ROOT / "logs" / "discovery-cache"


PAIRS = (("arcus", "lighter"), ("arcus", "oracle"))


def load_tops(path: Path, clock: str = "srv") -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(clock_ms, logmid, micro_dev, OFI$ cumulative, spread_bps) from a tops CSV."""
    ts: List[int] = []
    logmid: List[float] = []
    micro: List[float] = []
    tops: List[Top] = []
    spread_bps: List[float] = []
    with open(path) as f:
        for r in csv.DictReader(f):
            try:
                b, a = float(r["bid"]), float(r["ask"])
                bs, asz = float(r["bid_sz"] or 0), float(r["ask_sz"] or 0)
                t = int(r["srv_ms"] if clock == "srv" else r["recv_ms"])
            except (TypeError, ValueError, KeyError):
                continue
            if b <= 0 or a <= b or bs <= 0 or asz <= 0:
                continue
            ts.append(t)
            mid = (a + b) / 2
            logmid.append(np.log(mid))
            micro.append(np.log((b * asz + a * bs) / (bs + asz) / mid))
            tops.append(Top(b, bs, a, asz))
            spread_bps.append((a - b) / mid * 1e4)
    ofi_cum = np.zeros(len(tops))
    s = 0.0
    for i in range(1, len(tops)):
        s += ofi_increment(tops[i - 1], tops[i]) * (tops[i].bid + tops[i].ask) / 2
        ofi_cum[i] = s
    return (np.asarray(ts, dtype=np.int64), np.asarray(logmid), np.asarray(micro), ofi_cum,
            np.asarray(spread_bps))


def load_oracle(day_dir: Path, markets: List[str]) -> Dict[str, Tuple[np.ndarray, np.ndarray]]:
    cache = CACHE / f"oracle-{day_dir.name}.npz"
    if cache.exists():
        z = np.load(cache)
        return {m: (z[f"{m}.ts"], z[f"{m}.px"]) for m in markets}
    CACHE.mkdir(parents=True, exist_ok=True)
    acc: Dict[str, List[Tuple[int, float]]] = {m: [] for m in markets}
    proc = subprocess.Popen(["gzip", "-dc", str(day_dir / "arcus.raw.tsv.gz")],
                            stdout=subprocess.PIPE, text=True, bufsize=1 << 20)
    assert proc.stdout is not None
    syms = {m.split("-")[0] for m in markets}
    for line in proc.stdout:
        if '"oraclePrices"' not in line:
            continue
        _, _, raw = line.rstrip("\n").split("\t", 2)
        if not any(f'"id":"{s}-USD"' in raw for s in syms):
            continue
        m = json.loads(raw)
        if m.get("channel") != "oraclePrices":
            continue
        c = m.get("contents") or {}
        prices = c.get("prices") or []
        if not prices or "price" not in prices[0]:
            continue
        market = m.get("id")
        if market in acc:
            if "oracleEpoch" in c:
                ts_ms = int(c["oracleEpoch"]) // 1000
            elif "epoch" in c:
                ts_ms = int(c["epoch"]) // 1_000_000
            else:
                continue
            acc[market].append((ts_ms, float(np.log(float(prices[0]["price"])))))
    proc.stdout.close()
    proc.wait()
    out: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    save: Dict[str, np.ndarray] = {}
    for m, rows in acc.items():
        rows.sort()
        ts = np.asarray([r[0] for r in rows], dtype=np.int64)
        px = np.asarray([r[1] for r in rows])
        out[m] = (ts, px)
        save[f"{m}.ts"], save[f"{m}.px"] = ts, px
    np.savez(cache, **save)  # type: ignore[arg-type]
    return out


def segment_windows(t_start_ms: int, t_end_ms: int) -> Dict[str, List[Tuple[int, int]]]:
    """Equity RTH and off-hours (04-20 ET ex-equity) windows overlapping the file range, UTC ms."""
    out: Dict[str, List[Tuple[int, int]]] = {"rth": [], "off": []}
    d0 = datetime.fromtimestamp(t_start_ms / 1000, ET).date() - timedelta(days=1)
    d1 = datetime.fromtimestamp(t_end_ms / 1000, ET).date() + timedelta(days=1)
    d = d0
    while d <= d1:
        if d.weekday() < 5:
            def ms(t: time) -> int:
                return int(datetime.combine(d, t, ET).timestamp() * 1000)
            eq = (ms(time(9, 30)), ms(time(16, 0)))
            for lo, hi in ((ms(time(4, 0)), eq[0]), (eq[1], ms(time(20, 0)))):
                a, b = max(lo, t_start_ms), min(hi, t_end_ms)
                if b - a >= 60_000:
                    out["off"].append((a, b))
            a, b = max(eq[0], t_start_ms), min(eq[1], t_end_ms)
            if b - a >= 60_000:
                out["rth"].append((a, b))
        d += timedelta(days=1)
    return out


def slice_series(ts: np.ndarray, *arrs: np.ndarray, w: Tuple[int, int]):
    i0 = np.searchsorted(ts, w[0], "left")
    i1 = np.searchsorted(ts, w[1], "right")
    return (ts[i0:i1],) + tuple(a[i0:i1] for a in arrs)




def hy_block(series: Dict[str, Tuple[np.ndarray, np.ndarray]], seg: str, windows) -> dict:
    res: Dict[str, object] = {}
    for pair in PAIRS:
        wins = []
        for w in windows[seg]:
            tx, lx = slice_series(series[pair[0]][0], series[pair[0]][1], w=w)
            ty, ly = slice_series(series[pair[1]][0], series[pair[1]][1], w=w)
            if len(tx) > 2 and len(ty) > 2:
                wins.append((tx, lx, ty, ly))
        lags, corr = hy_crosscorr(wins, max_lag_ms=5000, bin_ms=10)
        k = int(np.nanargmax(corr))
        block: Dict[str, object] = {
            "peak_lag_ms": int(lags[k]), "peak_corr": float(corr[k]),
            "corr_at_0": float(corr[lags == 0][0]),
            "corr_at_pm1s": {"-1000": float(corr[lags == -1000][0]), "+1000": float(corr[lags == 1000][0])},
            "n_windows": len(wins),
            "curve": {int(l): float(c) for l, c in zip(lags, corr)},
        }
        res[f"{pair[1]}->arcus"] = block
    return res


def info_share_block(series: Dict[str, Tuple[np.ndarray, np.ndarray]], seg: str, windows) -> dict:
    """Hasbrouck IS per pair; VECM rows built inside each window (no cross-join diffs)."""
    res: Dict[str, object] = {}
    for pair in PAIRS:
        wins = []
        for w in windows[seg]:
            grid = np.arange(w[0], w[1], 1000, dtype=np.float64)
            x = sample_ffill(series[pair[0]][0], series[pair[0]][1], grid)
            y = sample_ffill(series[pair[1]][0], series[pair[1]][1], grid)
            ok = ~np.isnan(x) & ~np.isnan(y)
            if ok.sum() > 100:
                wins.append((x[ok], y[ok]))
        if not wins:
            res[f"{pair[0]}/{pair[1]}"] = None
            continue
        (lo_x, hi_x), (lo_y, hi_y) = information_share_windows(wins)
        res[f"{pair[0]}/{pair[1]}"] = {"arcus": [lo_x, hi_x], pair[1]: [lo_y, hi_y]}
    return res


def predictive_block(arcus, lighter, oracle, seg: str, windows) -> dict:
    """100ms grid; base = micro_dev + OFI(1s $); adds: lighter basis dev (60s EMA removed), oracle dev."""
    ats, alog, amicro, aofi, aspread = arcus
    lts, llog = lighter
    ots, olog = oracle
    spread_medians: List[float] = []
    feats: Dict[int, List[np.ndarray]] = {h: [] for h in (100, 1000, 5000)}
    ys: Dict[int, List[np.ndarray]] = {h: [] for h in feats}
    for w in windows[seg]:
        grid = np.arange(w[0], w[1], 100, dtype=np.float64)
        if len(grid) < 1000:
            continue
        sp = sample_ffill(ats, aspread, grid)
        if np.isfinite(sp).sum() > 100:
            spread_medians.append(float(np.nanmedian(sp)))
        ma = sample_ffill(ats, alog, grid)
        mic = sample_ffill(ats, amicro, grid)
        ofi_now = sample_ffill(ats, aofi, grid)
        ofi_1s = ofi_now - sample_ffill(ats, aofi, grid - 1000)
        ml = sample_ffill(lts, llog, grid)
        ora = sample_ffill(ots, olog, grid)
        dev_l = ml - ma
        ema = np.full(len(grid), np.nan)
        cur = np.nan
        decay = np.exp(-0.1 / 60.0)
        for i, v in enumerate(dev_l):
            if np.isnan(v):
                continue
            cur = v if np.isnan(cur) else decay * cur + (1 - decay) * v
            ema[i] = cur
        dev_l_adj = dev_l - ema
        dev_o = ora - ma
        F = np.column_stack([mic, ofi_1s, dev_l_adj, dev_o])
        ok = ~np.isnan(F).any(axis=1) & ~np.isnan(ma)
        for h, steps in ((100, 1), (1000, 10), (5000, 50)):
            hh = steps
            good = ok[:-hh] & ~np.isnan(ma[hh:])
            if good.sum() < 1000:
                continue
            feats[h].append(F[:-hh][good])
            ys[h].append((ma[hh:] - ma[:-hh])[good])
    out: Dict[str, object] = {}
    for h in (100, 1000, 5000):
        if not feats[h]:
            out[str(h)] = None
            continue
        F = np.vstack(feats[h])
        y = np.concatenate(ys[h])
        base = F[:, :2]
        r2b, r2l = incremental_r2(y, base, F[:, 2:3])
        _, r2o = incremental_r2(y, base, F[:, 3:4])
        full = ols(y, np.column_stack([np.ones(len(y)), F]))
        coef = {n: float(c) for n, c in zip(("const", "micro", "ofi1s", "lighter_dev", "oracle_dev"), full["coef"])}
        tt = {n: float(c / s) if s and np.isfinite(s) else float("nan")
              for n, c, s in zip(("const", "micro", "ofi1s", "lighter_dev", "oracle_dev"), full["coef"], full["se"])}
        _, r2both = incremental_r2(y, base, F[:, 2:4])
        half = len(y) // 2
        def oos(cols) -> float:
            Xall = np.column_stack([np.ones(len(y)), F[:, cols]])
            fit = ols(y[:half], Xall[:half])
            pred = Xall[half:] @ fit["coef"]
            ss = float(((y[half:] - y[half:].mean()) ** 2).sum())
            return 1.0 - float(((y[half:] - pred) ** 2).sum()) / ss if ss > 0 else float("nan")
        sig_bps = {n: float(abs(full["coef"][i]) * F[:, i - 1].std() * 1e4)
                   for i, n in ((3, "lighter_dev"), (4, "oracle_dev"))}
        out[str(h)] = {"n": int(len(y)), "r2_base": r2b, "r2_plus_lighter": r2l,
                       "r2_plus_oracle": r2o, "r2_plus_both": r2both,
                       "oos_r2_base": oos([0, 1]), "oos_r2_plus_lighter": oos([0, 1, 2]),
                       "oos_r2_plus_oracle": oos([0, 1, 3]),
                       "signal_bps_1sd": sig_bps,
                       "median_spread_bps": float(np.median(spread_medians)) if spread_medians else float("nan"),
                       "coef": coef, "t": tt}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT / "logs" / "ticks-ant-vps"))
    ap.add_argument("--dates", nargs="+", default=["2026-12-10", "2026-12-11"])
    ap.add_argument("--markets", nargs="+", default=MARKETS)
    ap.add_argument("--out", default=str(ROOT / ".scratch" / "maker-edge" / "assets" / "06"))
    ap.add_argument("--clock", choices=["srv", "recv"], default="srv")
    args = ap.parse_args()
    root = Path(args.root)

    days = {d: root / d for d in args.dates}
    oracles = {d: load_oracle(p, args.markets) for d, p in days.items()}
    results: Dict[str, dict] = {}
    for market in args.markets:
        sym = market.split("-")[0]
        series: Dict[str, Tuple[np.ndarray, np.ndarray]] = {
            "arcus": (np.array([], dtype=np.int64), np.array([], dtype=float)),
            "lighter": (np.array([], dtype=np.int64), np.array([], dtype=float)),
            "oracle": (np.array([], dtype=np.int64), np.array([], dtype=float)),
        }
        arcus_full = None
        tmin = tmax = None
        for d, p in days.items():
            ats, alog, amic, aofi, aspread = load_tops(p / f"arcus.{sym}.csv", args.clock)
            lts, llog, _, _, _ = load_tops(p / f"lighter.{sym}.csv", args.clock)
            ots, olog = oracles[d][market]
            cur = {"arcus": (ats, alog), "lighter": (lts, llog), "oracle": (ots, olog)}
            for k, (t, v) in cur.items():
                t0, v0 = series[k]
                series[k] = (np.concatenate([np.asarray(t0), t]), np.concatenate([np.asarray(v0), v]))
            arcus_full = (ats, alog, amic, aofi, aspread) if arcus_full is None else (
                np.concatenate([arcus_full[0], ats]), np.concatenate([arcus_full[1], alog]),
                np.concatenate([arcus_full[2], amic]), np.concatenate([arcus_full[3], aofi]),
                np.concatenate([arcus_full[4], aspread]))
            tmin = ats[0] if tmin is None else min(tmin, ats[0])
            tmax = ats[-1] if tmax is None else max(tmax, ats[-1])
        assert arcus_full is not None and tmin is not None and tmax is not None
        windows = segment_windows(int(tmin), int(tmax))
        results[market] = {
            "windows": {s: [(int(a), int(b)) for a, b in ws] for s, ws in windows.items()},
            "hy": {}, "is": {}, "predictive": {}, "clock": args.clock,
        }
        for seg in ("rth", "off"):
            print(f"{market} {seg}: hy...", flush=True)
            results[market]["hy"][seg] = hy_block(series, seg, windows)
            print(f"{market} {seg}: is...", flush=True)
            results[market]["is"][seg] = info_share_block(series, seg, windows)
            print(f"{market} {seg}: predictive...", flush=True)
            results[market]["predictive"][seg] = predictive_block(
                arcus_full, series["lighter"], series["oracle"], seg, windows)
    outp = Path(args.out)
    outp.mkdir(parents=True, exist_ok=True)
    name = "discovery-20261212.json" if args.clock == "srv" else "discovery-recvclock-20261212.json"
    (outp / name).write_text(json.dumps(results, indent=1, default=float))
    print(f"wrote {outp / name}")


if __name__ == "__main__":
    main()
