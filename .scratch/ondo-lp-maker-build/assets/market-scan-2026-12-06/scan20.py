#!/usr/bin/env python3
"""Read-only 20-Market Panorama Scan: Ondo Official Whitelist x Lighter Hedge x Volume/Fee Calibration.

Usage:
  uv run --no-project --with numpy python3 scan20.py [--reuse]
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
OUT_DIR = Path(__file__).resolve().parent
PROBE_PATH = OUT_DIR / "probe20.json"
RAW_OUT_PATH = OUT_DIR / "scan20-raw-output.txt"
DEPTH_CSV = ROOT / "logs" / "ondo-depth.csv"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from entropy_arb.maker import rewards as m_rewards

UTC = dt.timezone.utc
CST = dt.timezone(dt.timedelta(hours=8))
BPS = 1e4
WEEKLY_POOL_USD = 125000.0
ELIGIBLE_20 = [
    "US500", "US100", "DRAM", "SOXL", "MU", "TSLA", "NVDA", "SPCX", "INTC", "META",
    "AMD", "COIN", "MSTR", "SNDK", "CRCL", "XAU", "XAG", "WTI", "BTC", "ETH",
]
CAT_MAP = {
    "US500": "Index", "US100": "Index",
    "DRAM": "ETF", "SOXL": "ETF",
    "XAU": "Comm", "XAG": "Comm", "WTI": "Comm",
    "BTC": "Crypto", "ETH": "Crypto",
}
WKD3_START = 1796432700.0  # 2026-12-04 20:05 ET / 2026-12-05 01:05 UTC

# Verified Live E5 SNDK anchor (2026-12-05 21:03 -> 12-06 08:09 CST, 11.10h, $60 clip)
LIVE_SNDK_FILL_NOTL_H = 9361.0 / 11.10  # $843.33 / h
LIVE_SNDK_COST_BPS = 4.71
ONDO_DISC_FEE_BPS = 1.40
ONDO_BASE_FEE_BPS = 2.00
LIVE_SNDK_KBE = (2.59, 2.85)  # stage3 live-anchored k_BE (clean / all)
D_MIN, D_TARGET, D_MAX = 2.0, 3.0, 4.5  # live quote.d_min/d_target/d_max_bps

ONDO_API = "https://api.ondoperps.xyz"
LIGHTER_API = "https://mainnet.zklighter.elliot.ai/api/v1"
BINS = m_rewards.BINS
KS = (0.0, 0.5, 1.0, 2.0, 3.0)


def _iso_to_ts(s: Any) -> Optional[float]:
    if not isinstance(s, str):
        return None
    s_clean = s.strip()
    if s_clean.endswith("Z"):
        head, _, frac = s_clean[:-1].partition(".")
        t = time.strptime(head, "%Y-%m-%dT%H:%M:%S")
        return calendar.timegm(t) + int((frac + "000000")[:6]) / 1e6
    try:
        return dt.datetime.fromisoformat(s_clean).timestamp()
    except ValueError:
        return None


def _get_json(url: str, timeout: float = 15.0, retries: int = 2) -> Any:
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}")


def _agg_book_orders(payload: Mapping[str, Any]) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
    bids_d: Dict[float, float] = defaultdict(float)
    asks_d: Dict[float, float] = defaultdict(float)
    for o in payload.get("bids") or []:
        px = float(o.get("price") or 0.0)
        sz = float(o.get("remaining_base_amount") or o.get("size") or 0.0)
        if px > 0 and sz > 0:
            bids_d[px] += sz
    for o in payload.get("asks") or []:
        px = float(o.get("price") or 0.0)
        sz = float(o.get("remaining_base_amount") or o.get("size") or 0.0)
        if px > 0 and sz > 0:
            asks_d[px] += sz
    return sorted(bids_d.items(), reverse=True), sorted(asks_d.items())


def _vwap_half_spread_bps(bids: Sequence[Tuple[float, float]], asks: Sequence[Tuple[float, float]], usd: float) -> Optional[float]:
    if not bids or not asks:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2.0
    if mid <= 0:
        return None

    def walk(lvls: Sequence[Tuple[float, float]]) -> Optional[float]:
        rem = usd
        base = 0.0
        for px, sz in lvls:
            lvl_not = px * sz
            if lvl_not >= rem:
                base += rem / px
                rem = 0.0
                break
            base += sz
            rem -= lvl_not
        if rem > 1e-6 or base <= 0:
            return None
        return usd / base

    vw_buy = walk(asks)
    vw_sell = walk(bids)
    if vw_buy is None or vw_sell is None:
        return None
    return ((vw_buy - vw_sell) / (2.0 * mid)) * BPS


def capture_probe20() -> Dict[str, Any]:
    t_cap = time.time()
    sched = _get_json(f"{ONDO_API}/v1/rewards/v2/schedule")
    mkts_raw = _get_json(f"{ONDO_API}/v1/markets")
    vol_raw = _get_json(f"{ONDO_API}/v1/perps/volume")
    oi_raw = _get_json(f"{ONDO_API}/v1/perps/open_interest")

    ondo_mkts: Dict[str, Any] = {}
    for m in mkts_raw["result"]["perps"]["tradingPairs"]:
        sym = str(m["market"]).replace("-USD.P", "")
        if sym in ELIGIBLE_20:
            ondo_mkts[sym] = m

    ondo_vol: Dict[str, float] = {}
    for v in vol_raw.get("result") or []:
        sym = str(v["market"]).replace("-USD.P", "")
        if sym in ELIGIBLE_20:
            ondo_vol[sym] = float(v.get("quoteVolume") or 0.0)

    ondo_oi: Dict[str, float] = {}
    for o in oi_raw.get("result") or []:
        sym = str(o["market"]).replace("-USD.P", "")
        if sym in ELIGIBLE_20:
            ondo_oi[sym] = float(o.get("notionalValue") or 0.0)

    ondo_trades_summary: Dict[str, Any] = {}
    for sym in ELIGIBLE_20:
        url = f"{ONDO_API}/v1/perps/trades?{urllib.parse.urlencode({'market': f'{sym}-USD.P', 'limit': 1000})}"
        try:
            tr_d = _get_json(url)
            raw_list = tr_d.get("result") or []
            parsed: List[Tuple[float, float]] = []
            for r in raw_list:
                ts = _iso_to_ts(r.get("time"))
                if ts is None or ts < WKD3_START:
                    continue
                px = float(r.get("price") or 0.0)
                sz = float(r.get("size") or 0.0)
                notl = float(r.get("cost") or (px * sz))
                if notl > 0:
                    parsed.append((ts, notl))
            if parsed:
                t_min = min(x[0] for x in parsed)
                t_max = max(x[0] for x in parsed)
                # If truncated at limit=1000, use window from t_min to now; else full weekend elapsed
                t_base = t_min if len(raw_list) >= 1000 else WKD3_START
                hrs = max(1e-3, (time.time() - t_base) / 3600.0)
                notls = [x[1] for x in parsed]
                ondo_trades_summary[sym] = {
                    "raw_count": len(raw_list),
                    "wkd_count": len(parsed),
                    "span_h": round(hrs, 3),
                    "trades_per_h": round(len(parsed) / hrs, 3),
                    "recent_vol_h": round(sum(notls) / hrs, 2),
                    "med_trade_usd": round(float(np.median(notls)), 2),
                    "p90_trade_usd": round(float(np.percentile(notls, 90)), 2),
                    "sweeps_500_h": round(sum(1 for n in notls if n >= 500.0) / hrs, 3),
                    "t_min": t_min,
                    "t_max": t_max,
                }
            else:
                hrs = max(1.0, (time.time() - WKD3_START) / 3600.0)
                ondo_trades_summary[sym] = {
                    "raw_count": len(raw_list), "wkd_count": 0, "span_h": round(hrs, 3),
                    "trades_per_h": 0.0, "recent_vol_h": 0.0, "med_trade_usd": 0.0,
                    "p90_trade_usd": 0.0, "sweeps_500_h": 0.0,
                }
        except Exception as exc:
            ondo_trades_summary[sym] = {"error": str(exc)}
        time.sleep(0.05)

    # Lighter metadata + 3x5s snapshots across all 20
    lt_det_raw = _get_json(f"{LIGHTER_API}/orderBookDetails")
    lt_details: Dict[str, Any] = {}
    for d in lt_det_raw.get("order_book_details") or []:
        if d.get("market_type", "perp") == "perp":
            sym = str(d.get("symbol") or "").upper()
            if sym in ELIGIBLE_20:
                lt_details[sym] = d

    lt_snaps: Dict[str, List[Dict[str, Any]]] = {sym: [] for sym in ELIGIBLE_20}
    for round_idx in range(3):
        t_r0 = time.time()
        for sym in ELIGIBLE_20:
            info = lt_details.get(sym)
            if not info:
                continue
            mid_id = int(info["market_id"])
            try:
                url = f"{LIGHTER_API}/orderBookOrders?{urllib.parse.urlencode({'market_id': mid_id, 'limit': 50})}"
                ob = _get_json(url)
                bids, asks = _agg_book_orders(ob)
                if bids and asks and bids[0][0] < asks[0][0]:
                    mid = (bids[0][0] + asks[0][0]) / 2.0
                    spr_bps = (asks[0][0] - bids[0][0]) / mid * BPS
                    top_not = min(bids[0][0] * bids[0][1], asks[0][0] * asks[0][1])
                    lt_snaps[sym].append({
                        "ts": time.time(),
                        "bid0": bids[0][0], "bid0_sz": bids[0][1],
                        "ask0": asks[0][0], "ask0_sz": asks[0][1],
                        "mid": mid, "spread_bps": spr_bps, "top_notional": top_not,
                        "vw_half_60": _vwap_half_spread_bps(bids, asks, 60.0),
                        "vw_half_600": _vwap_half_spread_bps(bids, asks, 600.0),
                        "vw_half_2000": _vwap_half_spread_bps(bids, asks, 2000.0),
                    })
                else:
                    lt_snaps[sym].append({"ts": time.time(), "error": "empty_or_crossed"})
            except Exception as exc:
                lt_snaps[sym].append({"ts": time.time(), "error": str(exc)})
            time.sleep(0.05)
        if round_idx < 2:
            dt_r = time.time() - t_r0
            if dt_r < 5.0:
                time.sleep(5.0 - dt_r)

    out = {
        "captured_at": t_cap,
        "captured_cst": dt.datetime.fromtimestamp(t_cap, CST).isoformat(),
        "schedule": sched,
        "ondo_markets": ondo_mkts,
        "ondo_volume_24h": ondo_vol,
        "ondo_oi": ondo_oi,
        "ondo_trades_summary": ondo_trades_summary,
        "lighter_details": lt_details,
        "lighter_snapshots": lt_snaps,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PROBE_PATH.write_text(json.dumps(out, indent=2))
    return out


def grid_quotes(s: m_rewards.Snapshot, tick: float, usd: float) -> List[Tuple[str, float, float]]:
    """Live-policy resting distance per side on Ondo's price grid: strictly behind the touch,
    within [d_min, d_max], nearest d_target; a side with no such price is not quoted."""
    tick_bps = tick / s.mid * BPS
    n_lo, n_hi = max(0, int(D_MIN / tick_bps) - 1), int(math.ceil(D_MAX / tick_bps)) + 2
    out: List[Tuple[str, float, float]] = []
    steps = s.mid / tick
    for side, base, sg in (("buy", math.floor(steps + 1e-6) * tick, -1), ("sell", math.ceil(steps - 1e-6) * tick, 1)):
        ds = [abs(base + sg * n * tick - s.mid) / s.mid * BPS for n in range(n_lo, n_hi)]
        # spread_bps is stored to 0.01 bp: anything within that of the half-spread is the touch itself
        ok = [d for d in ds if D_MIN <= d <= D_MAX and d > s.spread_bps / 2.0 + 0.01]
        if ok:
            out.append((side, min(ok, key=lambda d: abs(d - D_TARGET)), usd))
    return out


def _solve_k_be(r_curve: Mapping[float, float], target_loss_h: float) -> Optional[float]:
    if target_loss_h <= 0:
        return 0.0
    ks = sorted(r_curve.keys())
    vals = [r_curve[k] for k in ks]
    if vals[0] >= target_loss_h:
        return 0.0
    for i in range(len(ks) - 1):
        if vals[i] <= target_loss_h <= vals[i + 1]:
            frac = (target_loss_h - vals[i]) / max(1e-12, vals[i + 1] - vals[i])
            return ks[i] + frac * (ks[i + 1] - ks[i])
    return None


def _fmt_k(v: Optional[float]) -> str:
    return f"{v:.2f}" if v is not None else ">3.0"


def _fmt_vw(v: float) -> str:
    return f"{v:.2f}bp" if v < 999 else ">50lv"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reuse", action="store_true", help="Reuse cached probe20.json")
    args = parser.parse_args()

    if args.reuse and PROBE_PATH.exists():
        probe = json.loads(PROBE_PATH.read_text())
    else:
        probe = capture_probe20()

    # Verify Week 6 pool & single-market budget
    sched_res = (probe.get("schedule") or {}).get("result") or {}
    cur_wk = sched_res.get("currentWeekNumber")
    weeks = sched_res.get("weeks") or []
    wk_obj = next((w for w in weeks if w.get("weekNumber") == cur_wk), weeks[-1] if weeks else {})
    pool_usdc = float(wk_obj.get("makerPoolUSDC") or WEEKLY_POOL_USD)
    mkt_budget_wk = pool_usdc / len(ELIGIBLE_20)

    # Load Wkd3 ondo-depth.csv for all 20 eligible markets
    depth_by_mkt: Dict[str, List[m_rewards.Snapshot]] = defaultdict(list)
    with open(DEPTH_CSV) as fh:
        for r in csv.DictReader(fh):
            sym = r["market"]
            if sym not in ELIGIBLE_20 or not r.get("mid"):
                continue
            ts = _iso_to_ts(r["time_utc"])
            if ts is None or ts < WKD3_START:
                continue
            mid = float(r["mid"])
            if mid <= 0:
                continue
            dep = {f"{s}_{col}": float(r.get(f"{s}_{col}") or 0.0) for s in ("bid", "ask") for col, _, _ in BINS}
            depth_by_mkt[sym].append(m_rewards.Snapshot(ts, mid, dep, float(r.get("spread_bps") or 0.0)))

    rows: List[Dict[str, Any]] = []
    for sym in ELIGIBLE_20:
        snaps = sorted(depth_by_mkt[sym], key=lambda x: x.ts)
        rets: List[float] = []
        for i in range(1, len(snaps)):
            dt_s = snaps[i].ts - snaps[i - 1].ts
            if 45.0 <= dt_s <= 75.0:
                rb = math.log(snaps[i].mid / snaps[i - 1].mid) * BPS / math.sqrt(dt_s / 60.0)
                if abs(rb) < 500.0:
                    rets.append(rb)
        sigma = float(np.std(rets)) if rets else 1.0
        o_mid = float(np.median([s.mid for s in snaps])) if snaps else 0.0
        o_spr = float(np.median([s.spread_bps for s in snaps])) if snaps else 0.0
        d02_k = float(np.median([
            sum(s.depth[f"{sd}_{c}"] for sd in ("bid", "ask") for c, _, hi in BINS if hi <= 2.0) for s in snaps
        ])) / 1e3 if snaps else 0.0
        d05_k = float(np.median([
            sum(s.depth[f"{sd}_{c}"] for sd in ("bid", "ask") for c, _, hi in BINS if hi <= 5.0) for s in snaps
        ])) / 1e3 if snaps else 0.0
        tick = float((probe["ondo_markets"].get(sym) or {}).get("quoteIncrement") or 0.01)
        grid = [grid_quotes(s, tick, 1.0) for s in snaps]
        dists = [d for q in grid for _, d, _ in q]
        d_eff = float(np.median(dists)) if dists else float("nan")
        q_up = sum(len(q) for q in grid) / (2.0 * max(1, len(grid)))

        r60_curve: Dict[float, float] = {}
        r2k_curve: Dict[float, float] = {}
        n_m = max(1, len(snaps))
        for kv in KS:
            s60 = m_rewards.simulate_quotes(snaps, lambda s: grid_quotes(s, tick, 60.0), kv, mkt_budget_wk, minutes=n_m)
            s2k = m_rewards.simulate_quotes(snaps, lambda s: grid_quotes(s, tick, 2000.0), kv, mkt_budget_wk, minutes=n_m)
            r60_curve[kv] = s60.reward_usd / 168.0
            r2k_curve[kv] = s2k.reward_usd / 168.0

        # Lighter probe data
        lt_det = probe["lighter_details"].get(sym) or {}
        lt_sns_all = probe["lighter_snapshots"].get(sym) or []
        lt_sns = [s for s in lt_sns_all if "mid" in s]
        changed = len({(round(s["bid0"], 6), round(s["ask0"], 6), round(s["bid0_sz"], 4), round(s["ask0_sz"], 4)) for s in lt_sns}) > 1
        l_spr = float(np.median([s["spread_bps"] for s in lt_sns])) if lt_sns else float("inf")
        l_top = float(np.median([s["top_notional"] for s in lt_sns])) if lt_sns else 0.0
        vw60s = [s["vw_half_60"] for s in lt_sns if s.get("vw_half_60") is not None]
        vw600s = [s["vw_half_600"] for s in lt_sns if s.get("vw_half_600") is not None]
        vw2ks = [s["vw_half_2000"] for s in lt_sns if s.get("vw_half_2000") is not None]
        vw60 = float(np.median(vw60s)) if vw60s else float("inf")
        vw600 = float(np.median(vw600s)) if vw600s else float("inf")
        vw2k = float(np.median(vw2ks)) if vw2ks else float("inf")
        l_vol24_m = float(lt_det.get("daily_quote_token_volume") or 0.0) / 1e6
        l_tr = int(lt_det.get("daily_trades_count") or 0)
        sz_dec = int(lt_det.get("size_decimals") or 0)

        # Ondo metadata + volume + trades
        om = probe["ondo_markets"].get(sym) or {}
        o_qinc = float(om.get("quoteIncrement") or 0.01)
        o_binc = float(om.get("baseIncrement") or 0.001)
        o_tick_bps = (o_qinc / o_mid * BPS) if o_mid > 0 else 0.0
        mi = om.get("marginInfo")
        max_lev = int(float((mi[0] if isinstance(mi, list) and mi else (mi or {})).get("maxLeverage") or om.get("defaultLeverage") or 0))
        ratio_step = o_binc * (10 ** sz_dec)
        aligned = (ratio_step >= 1.0 - 1e-6) and abs(ratio_step - round(ratio_step)) < 1e-4

        o_vol24 = float(probe["ondo_volume_24h"].get(sym) or 0.0)
        o_oi_v = float(probe["ondo_oi"].get(sym) or 0.0)
        tr_sum = probe["ondo_trades_summary"].get(sym) or {}
        turnover_24 = o_vol24 / max(10000.0, d05_k * 1e3)
        r2 = r60_curve[2.0]

        rows.append({
            "sym": sym, "cat": CAT_MAP.get(sym, "Stock"),
            "active": changed, "n_ok": len(lt_sns), "l_spr": l_spr, "l_top": l_top,
            "vw60": vw60, "vw600": vw600, "vw2k": vw2k, "l_vol24_m": l_vol24_m, "l_tr": l_tr,
            "sz_dec": sz_dec, "lt_id": int(lt_det["market_id"]) if lt_det.get("market_id") is not None else -1,
            "n_snaps": len(snaps), "o_mid": o_mid, "o_spr": o_spr, "d_eff": d_eff, "q_up": q_up,
            "d02_k": d02_k, "d05_k": d05_k, "sigma": sigma,
            "r60_curve": r60_curve, "r2k_curve": r2k_curve, "r2": r2, "r2_2k": r2k_curve[2.0],
            "o_vol24": o_vol24, "o_vol_h": o_vol24 / 24.0, "o_oi_usd": o_oi_v,
            "tr_per_h": float(tr_sum.get("trades_per_h") or 0.0),
            "med_tr_usd": float(tr_sum.get("med_trade_usd") or 0.0),
            "p90_tr_usd": float(tr_sum.get("p90_trade_usd") or 0.0),
            "sweeps_500_h": float(tr_sum.get("sweeps_500_h") or 0.0),
            "span_h": float(tr_sum.get("span_h") or 0.0),
            "raw_tr_cnt": int(tr_sum.get("raw_count") or 0),
            "turnover_24": turnover_24,
            "o_qinc": o_qinc, "o_binc": o_binc, "o_tick_bps": o_tick_bps, "max_lev": max_lev,
            "aligned": aligned, "o_state": om.get("tradingState"), "o_mfee_bps": float(om.get("makerFee") or 0.0002) * BPS,
        })

    ref_sndk = next(r for r in rows if r["sym"] == "SNDK")
    sigma_sndk = max(1e-9, ref_sndk["sigma"])
    turn_sndk = max(1e-9, ref_sndk["turnover_24"])
    vol_sndk = max(1e-9, ref_sndk["o_vol24"])
    residual_sndk = max(0.0, LIVE_SNDK_COST_BPS - ONDO_DISC_FEE_BPS - (ref_sndk["vw60"] if ref_sndk["vw60"] < 999 else 1.0))

    for r in rows:
        r["net"] = {k: float("-inf") for k in KS}
        if r["vw60"] >= 999:
            r["c_unit"] = float("inf")
            r["n_fill_A"] = 0.0
            r["n_fill_B"] = 0.0
            r["cap_A"] = False
            r["cap_B"] = False
            r["fee_h_A"] = float("inf")
            r["fee_h_A_base"] = float("inf")
            r["loss_h_A"] = float("inf")
            r["loss_h_B"] = float("inf")
            r["rho_A"] = float("inf")
            r["rho_B"] = float("inf")
            r["kbe_A"] = None
            r["kbe_B"] = None
            r["kbe_fee"] = None
            r["kbe_2k"] = None
        else:
            c_unit = ONDO_DISC_FEE_BPS + r["vw60"] + residual_sndk * (r["sigma"] / sigma_sndk)
            cap_v = 0.5 * r["o_vol_h"]
            raw_A = LIVE_SNDK_FILL_NOTL_H * (r["turnover_24"] / turn_sndk)
            raw_B = LIVE_SNDK_FILL_NOTL_H * (r["o_vol24"] / vol_sndk)
            n_fill_A = min(cap_v, raw_A)
            n_fill_B = min(cap_v, raw_B)
            r["c_unit"] = c_unit
            r["n_fill_A"] = n_fill_A
            r["n_fill_B"] = n_fill_B
            r["cap_A"] = raw_A > cap_v + 1e-6
            r["cap_B"] = raw_B > cap_v + 1e-6
            r["fee_h_A"] = n_fill_A * ONDO_DISC_FEE_BPS / BPS
            r["fee_h_A_base"] = n_fill_A * ONDO_BASE_FEE_BPS / BPS
            r["loss_h_A"] = n_fill_A * c_unit / BPS
            r["loss_h_B"] = n_fill_B * c_unit / BPS
            r["rho_A"] = r["loss_h_A"] / max(1e-9, r["r2"])
            r["rho_B"] = r["loss_h_B"] / max(1e-9, r["r2"])
            r["kbe_A"] = _solve_k_be(r["r60_curve"], r["loss_h_A"])
            r["kbe_B"] = _solve_k_be(r["r60_curve"], r["loss_h_B"])
            r["kbe_fee"] = _solve_k_be(r["r60_curve"], r["fee_h_A"])
            # $2,000/side: fills scale with size, hedge cost uses the $2k Lighter walk
            c_2k = ONDO_DISC_FEE_BPS + r["vw2k"] + residual_sndk * (r["sigma"] / sigma_sndk)
            r["kbe_2k"] = _solve_k_be(r["r2k_curve"], n_fill_A * (2000.0 / 60.0) * c_2k / BPS) if r["vw2k"] < 999 else None
            r["net"] = {k: r["r60_curve"][k] - r["loss_h_A"] for k in KS}

        # Hard risk / execution flags
        flags: List[str] = []
        if r["cat"] == "Crypto":
            flags.append("24/7_Crypto")
        if r["q_up"] < 0.5:
            flags.append(f"GridUptime{r['q_up'] * 100:.0f}%")
        if r["vw60"] >= 999 or r["vw60"] > 2.0:
            flags.append("ThinLtBook")
        if r["turnover_24"] > turn_sndk * 2.0:
            flags.append("HighTurnover")
        if r["o_vol24"] < 5e5:
            flags.append("UltraLowOndoVol")
        if not r["aligned"]:
            flags.append("QtyUnaligned")
        r["flags"] = ",".join(flags) if flags else "CLEAN"

    rows.sort(key=lambda r: -r["net"][2.0])
    # Self-check: the screen must reproduce SNDK's live break-even before its ordering means anything
    kbe_sndk = ref_sndk["kbe_A"]
    gate_ok = kbe_sndk is not None and LIVE_SNDK_KBE[0] - 0.5 <= kbe_sndk <= LIVE_SNDK_KBE[1] + 0.5

    out_lines: List[str] = []
    def P(s: str = "") -> None:
        out_lines.append(s)
        print(s)

    P("=" * 116)
    P(f"20-MARKET OFFICIAL WHITELIST SCAN | Captured: {probe['captured_cst']} | Week {cur_wk} MakerPool=${pool_usdc:,.0f} (${mkt_budget_wk:,.0f}/mkt/wk)")
    P(f"SNDK Live E5 Reference Anchor: FillRate=${LIVE_SNDK_FILL_NOTL_H:.1f}/h ($60/clip), Cost={LIVE_SNDK_COST_BPS:.2f}bp = 1.40bp fee + {ref_sndk['vw60']:.2f}bp Lt + {residual_sndk:.2f}bp adv/drift")
    P("=" * 116)
    P(f"SELF-CHECK: SNDK screen k_BE_A = {_fmt_k(kbe_sndk)} vs live {LIVE_SNDK_KBE[0]:.2f}-{LIVE_SNDK_KBE[1]:.2f} (tol 0.5) -> "
      + ("PASS" if gate_ok else "FAIL: SCREEN ONLY. Loss is still extrapolated from SNDK; use rank_replay.py for recorded markets"))

    P("\n## TABLE 1: ALL 20 WHITELISTED MARKETS — PANORAMA SCORECARD (sorted by Model A net $/h at k=2)")
    P("| Rank | Sym | Cat | Lighter | L1 Spr | L1 Top$ | VW60 | VW600 | VW2k | Lt 24hVol | Ondo 0-5bp | Ondo Spr | tick bp | grid d med | grid uptime | sigma | R(k=2)/h | R_$2k(k=2)/h |")
    P("| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for rk, r in enumerate(rows, 1):
        st_s = f"{'Act' if r['active'] else 'Stt'}({r['n_ok']}/3)"
        P(
            f"| {rk:4d} | {r['sym']:5s} | {r['cat']:6s} | {st_s:8s} | {r['l_spr']:5.2f} | ${r['l_top']:6,.0f} | "
            f"{_fmt_vw(r['vw60']):>6s} | {_fmt_vw(r['vw600']):>6s} | {_fmt_vw(r['vw2k']):>6s} | ${r['l_vol24_m']:7.2f}M | "
            f"${r['d05_k']:6.1f}k | {r['o_spr']:6.2f}bp | {r['o_tick_bps']:4.2f} | {r['d_eff']:4.2f} | {r['q_up'] * 100:5.1f}% | "
            f"{r['sigma']:5.2f} | ${r['r2']:6.4f} | ${r['r2_2k']:6.4f} |"
        )

    P("\n## TABLE 2: ONDO WEEKEND VOLUME, SWEEP RATE & SNDK-ANCHORED LOSS (AT $60/CLIP, $6,250/WK)")
    P("| Rank | Sym | Ondo 24hVol | Ondo Vol/h | Tr/h | Med/p90 Tr$ | Sweep>=500/h | Turn/24h | EstFill A/B ($/h) | UnitCost(1.4/2.0bp) | FeeFloor/h(1.4bp) | Loss A/B ($/h) | Net_A k1/k2/k3 ($/h) | Rho_A(k=2) | kBE_A | kBE_B | kBE_Fee | kBE_$2k | Flags |")
    P("| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for rk, r in enumerate(rows, 1):
        fa = f"${r['n_fill_A']:.0f}{'*' if r['cap_A'] else ''}"
        fb = f"${r['n_fill_B']:.0f}{'*' if r['cap_B'] else ''}"
        uc = f"{r['c_unit']:.2f}/{r['c_unit']+0.60:.2f}" if r["c_unit"] < 999 else "N/A"
        ff = f"${r['fee_h_A']:.3f}" if r["fee_h_A"] < 999 else "N/A"
        la = f"${r['loss_h_A']:.3f}" if r["loss_h_A"] < 999 else "N/A"
        lb = f"${r['loss_h_B']:.3f}" if r["loss_h_B"] < 999 else "N/A"
        ra = f"{r['rho_A']:.2f}x" if r["rho_A"] < 999 else "inf"
        P(
            f"| {rk:4d} | {r['sym']:5s} | ${r['o_vol24']/1e6:6.3f}M | ${r['o_vol_h']:7,.0f} | {r['tr_per_h']:6.1f} | "
            f"${r['med_tr_usd']:4.0f}/${r['p90_tr_usd']:5.0f} | {r['sweeps_500_h']:6.2f} | {r['turnover_24']:6.2f}x | "
            f"{fa:>6s}/{fb:<6s} | {uc:>11s} | {ff:>9s} | {la:>7s}/{lb:<7s} | "
            + ("/".join(f"{r['net'][k]:+.3f}" for k in (1.0, 2.0, 3.0)) if r["net"][2.0] > -1e9 else "N/A")
            + f" | {ra:>7s} | "
            f"{_fmt_k(r['kbe_A']):>5s} | {_fmt_k(r['kbe_B']):>5s} | {_fmt_k(r['kbe_fee']):>7s} | {_fmt_k(r['kbe_2k']):>7s} | {r['flags']} |"
        )

    P("\n## TABLE 3: CONTRACT SPECS & OPERATIONAL READINESS")
    P("| Sym | State | Ondo OI | qInc (tick bps) | bInc | maxLev | mFee bps | Lt ID | Lt szDec | QtyAligned | Snaps | Ondo 0-2bp |")
    P("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: |")
    for r in rows:
        P(
            f"| {r['sym']:5s} | {str(r['o_state']):7s} | ${r['o_oi_usd']/1e3:7.1f}k | {r['o_qinc']:6g} ({r['o_tick_bps']:4.2f}) | {r['o_binc']:6g} | "
            f"{r['max_lev']:4d}x | {r['o_mfee_bps']:5.2f} | {r['lt_id']:5d} | {r['sz_dec']:5d} | "
            f"{'YES' if r['aligned'] else 'NO':^10s} | {r['n_snaps']:5d} | ${r['d02_k']:5.1f}k |"
        )

    RAW_OUT_PATH.write_text("\n".join(out_lines) + "\n")
    P(f"\nSaved {RAW_OUT_PATH} and {PROBE_PATH}")


if __name__ == "__main__":
    main()
