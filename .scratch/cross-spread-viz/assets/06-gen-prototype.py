#!/usr/bin/env python3
"""Generate a self-contained single-file UI prototype (.scratch/cross-spread-viz/assets/06-ui-prototype.html)
using real market data and real entropy_arb.cross.sim calculations (no mock numbers for data/charts).

Throwaway prototype for wayfinder issue 06 (页面与交互原型).
"""
from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import xbacktest  # noqa: E402
from entropy_arb.cross import sim, store  # noqa: E402
from entropy_arb.cross.symbols import Market, groups, load_aliases, pairs  # noqa: E402

DATA_ROOT = ROOT / "logs" / "xbooks"
FEES_PATH = ROOT / "record" / "fees.yaml"
OUT_HTML = Path(__file__).resolve().parent / "06-ui-prototype.html"

TARGET_SYMBOLS = ["SNDK", "ANT", "MU", "NVDA", "AMD", "CRCL"]
DETAIL_PAIR_IDS = [
    "arcus.SNDK~lighter.SNDK",
    "arcus.ANT~lighter.ANT",
    "arcus.MU~lighter.MU",
]
PRESETS: list[tuple[str, str, dict[str, Any]]] = [
    ("default", "默认 (entry=15bp, 2h, stop=30bp)", {"entry": 15.0, "window": 7200, "stop_bps": 30.0, "max_hold": 86400, "exit_bps": 0.0}),
    ("entry25", "高阈值 (entry=25bp, 2h, stop=30bp)", {"entry": 25.0, "window": 7200, "stop_bps": 30.0, "max_hold": 86400, "exit_bps": 0.0}),
    ("win1h", "短中枢 (entry=15bp, 1h, stop=30bp)", {"entry": 15.0, "window": 3600, "stop_bps": 30.0, "max_hold": 86400, "exit_bps": 0.0}),
    ("tight", "紧止损短持 (entry=15bp, stop=20bp, 2h持仓)", {"entry": 15.0, "window": 7200, "stop_bps": 20.0, "max_hold": 7200, "exit_bps": 0.0}),
]


def _r2(val: float | None) -> float | None:
    return None if val is None else round(val, 2)


def load_fees(markets: dict[str, Market]) -> dict[str, float]:
    discount = (yaml.safe_load(FEES_PATH.read_text()) or {}).get("discount") or {} if FEES_PATH.exists() else {}
    off = lambda venue: next((float(v) for k, v in discount.items() if venue == k or venue.startswith(k + "-")), 0.0)
    return {m.id: (m.fee_bps or 0.0) * (1 - off(m.venue)) for m in markets.values()}


def downsample_detail(
    qa: dict[int, sim.Quote],
    qb: dict[int, sim.Quote],
    s: sim.Spreads,
    rounds: list[sim.Round],
    entry: float,
    fee_rt: float,
    p: sim.Params,
    target_pts: int = 1600,
) -> dict[str, Any]:
    """Build exact downsampled chart series & round records computed purely by Python."""
    n = len(s.t)
    t_to_idx = {ts: i for i, ts in enumerate(s.t)}
    must_keep: set[int] = {0, n - 1}
    for i in range(1, n):
        if s.t[i] - s.t[i - 1] > 60:
            must_keep.add(i - 1)
            must_keep.add(i)
    for r in rounds:
        if r.t_in in t_to_idx:
            must_keep.add(t_to_idx[r.t_in])
        if r.t_out in t_to_idx:
            must_keep.add(t_to_idx[r.t_out])

    step = max(1, n // target_pts)
    keep = sorted(must_keep | set(range(0, n, step)))

    # Build cumulative PnL timeline at every round close
    round_rows = []
    cum = 0.0
    cum_events: list[tuple[int, float]] = []
    for idx, r in enumerate(rounds, 1):
        pnl_usd = r.pnl_bps / 1e4 * p.notional
        cum += pnl_usd
        cum_events.append((r.t_out, cum))
        i_in = t_to_idx.get(r.t_in, 0)
        i_out = t_to_idx.get(r.t_out, n - 1)
        c_in = s.center[i_in]
        c_out = s.center[i_out]
        round_rows.append({
            "idx": idx,
            "t_in": r.t_in,
            "t_out": r.t_out,
            "side": r.side,
            "side_label": "卖 A 买 B" if r.side < 0 else "买 A 卖 B",
            "reason": r.reason,
            "pnl_bps": round(r.pnl_bps, 2),
            "pnl_usd": round(pnl_usd, 2),
            "cum_usd": round(cum, 2),
            "hold_min": round((r.t_out - r.t_in) / 60.0, 1),
            "mid_in": round(s.mid[i_in], 2),
            "mid_out": round(s.mid[i_out], 2),
            "center_in": _r2(c_in),
            "center_out": _r2(c_out),
            "dev_in": _r2(s.mid[i_in] - c_in) if c_in is not None else None,
            "dev_out": _r2(s.mid[i_out] - c_out) if c_out is not None else None,
        })

    # Compute stepwise cumulative PnL aligned with kept series points
    ev_ptr = 0
    running_cum = 0.0
    t_arr: list[int] = []
    mid_arr: list[float] = []
    sell_arr: list[float] = []
    buy_arr: list[float] = []
    center_arr: list[float | None] = []
    band_hi_arr: list[float | None] = []
    band_lo_arr: list[float | None] = []
    dev_arr: list[float | None] = []
    dev_sell_arr: list[float | None] = []
    dev_buy_arr: list[float | None] = []
    dev_band_arr: list[float] = []
    cross_arr: list[float] = []
    cum_arr: list[float] = []

    for i in keep:
        ts = s.t[i]
        while ev_ptr < len(cum_events) and cum_events[ev_ptr][0] <= ts:
            running_cum = cum_events[ev_ptr][1]
            ev_ptr += 1
        cross_i = s.buy[i] - s.sell[i]
        c_i = s.center[i]
        total_band = cross_i + fee_rt + entry
        t_arr.append(ts)
        mid_arr.append(round(s.mid[i], 2))
        sell_arr.append(round(s.sell[i], 2))
        buy_arr.append(round(s.buy[i], 2))
        center_arr.append(_r2(c_i))
        band_hi_arr.append(round(c_i + total_band, 2) if c_i is not None else None)
        band_lo_arr.append(round(c_i - total_band, 2) if c_i is not None else None)
        dev_arr.append(round(s.mid[i] - c_i, 2) if c_i is not None else None)
        dev_sell_arr.append(round(s.sell[i] - c_i, 2) if c_i is not None else None)
        dev_buy_arr.append(round(s.buy[i] - c_i, 2) if c_i is not None else None)
        dev_band_arr.append(round(total_band, 2))
        cross_arr.append(round(cross_i, 2))
        cum_arr.append(round(running_cum, 2))

    desc = sim.describe(s, p)
    summ = sim.summarize(rounds, desc["hours"], p)
    return {
        "summary": {
            "hours": round(desc["hours"], 1),
            "level": _r2(desc["level"]),
            "dev_std": _r2(desc["dev_std"]),
            "cross": _r2(desc["cross"]),
            "fee_rt": round(fee_rt, 2),
            "rounds": summ["rounds"],
            "wins": summ["wins"],
            "win_rate": round(summ["wins"] / summ["rounds"] * 100, 1) if summ["rounds"] else 0.0,
            "usd": round(summ["usd"], 2),
            "usd_day": round(summ["usd_day"], 2),
            "worst_usd": round(summ["worst_usd"], 2),
            "hold_min": round(summ["hold_min"], 1),
            "exits": summ["exits"],
            "raw_points": n,
            "shown_points": len(keep),
        },
        "series": {
            "t": t_arr,
            "mid": mid_arr,
            "sell": sell_arr,
            "buy": buy_arr,
            "center": center_arr,
            "band_hi": band_hi_arr,
            "band_lo": band_lo_arr,
            "dev": dev_arr,
            "dev_sell": dev_sell_arr,
            "dev_buy": dev_buy_arr,
            "dev_band": dev_band_arr,
            "cross": cross_arr,
            "cum_usd": cum_arr,
        },
        "rounds": round_rows,
    }


def compute_health(today: str, all_days: list[str]) -> dict[str, Any]:
    """Compute real collection health statistics from today's CSVs and day manifests."""
    _, listed = store.read_manifest(DATA_ROOT, today)
    venue_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "markets": 0, "rows": 0, "valid": 0, "neg1": 0, "stale": 0, "shallow": 0,
        "ages": [], "hour_rows": Counter(), "hour_valid": Counter(),
    })
    market_rows: list[dict[str, Any]] = []
    min_ts, max_ts = None, None
    all_hours: set[int] = set()

    for m in listed:
        vs = venue_stats[m.venue]
        vs["markets"] += 1
        rows = valid = neg1 = stale = shallow = 0
        ages: list[int] = []
        last_ts = None
        last_age = None
        for ts, age_ms, bids, asks in store.read(DATA_ROOT, today, m.id):
            rows += 1
            last_ts, last_age = ts, age_ms
            if min_ts is None or ts < min_ts:
                min_ts = ts
            if max_ts is None or ts > max_ts:
                max_ts = ts
            hr = (ts % 86400) // 3600
            all_hours.add(hr)
            vs["rows"] += 1
            vs["hour_rows"][hr] += 1
            if age_ms < 0:
                neg1 += 1
                vs["neg1"] += 1
            elif age_ms > 5000:
                stale += 1
                vs["stale"] += 1
                ages.append(age_ms)
                vs["ages"].append(age_ms)
            else:
                ages.append(age_ms)
                vs["ages"].append(age_ms)
                if sim.quote(store.decode(bids), store.decode(asks), 2000.0):
                    valid += 1
                    vs["valid"] += 1
                    vs["hour_valid"][hr] += 1
                else:
                    shallow += 1
                    vs["shallow"] += 1
        ages_sorted = sorted(ages)
        p50 = ages_sorted[len(ages_sorted) // 2] if ages_sorted else None
        p95 = ages_sorted[min(len(ages_sorted) - 1, int(0.95 * len(ages_sorted)))] if ages_sorted else None
        cov = round(valid / rows * 100, 1) if rows else 0.0
        market_rows.append({
            "id": m.id, "venue": m.venue, "base": m.base,
            "rows": rows, "valid": valid, "cov": cov,
            "neg1": neg1, "stale": stale, "shallow": shallow,
            "p50": p50, "p95": p95, "max_age": ages_sorted[-1] if ages_sorted else None,
            "last_ts": last_ts, "last_age": last_age,
        })

    hours_sorted = sorted(all_hours)
    venues_out = []
    for venue in sorted(venue_stats):
        vs = venue_stats[venue]
        ages_sorted = sorted(vs["ages"])
        p50 = ages_sorted[len(ages_sorted) // 2] if ages_sorted else None
        p95 = ages_sorted[min(len(ages_sorted) - 1, int(0.95 * len(ages_sorted)))] if ages_sorted else None
        max_a = ages_sorted[-1] if ages_sorted else None
        cov = round(vs["valid"] / vs["rows"] * 100, 1) if vs["rows"] else 0.0
        hourly = [
            round(vs["hour_valid"][h] / vs["hour_rows"][h] * 100, 1) if vs["hour_rows"][h] else None
            for h in hours_sorted
        ]
        venues_out.append({
            "venue": venue,
            "markets": vs["markets"],
            "rows": vs["rows"],
            "valid": vs["valid"],
            "cov": cov,
            "neg1": vs["neg1"],
            "stale": vs["stale"],
            "shallow": vs["shallow"],
            "p50": p50,
            "p95": p95,
            "max_age": max_a,
            "hourly": hourly,
        })

    # Recent days manifest counts for timeline context
    days_meta = []
    for d in all_days:
        _, dm = store.read_manifest(DATA_ROOT, d)
        days_meta.append({
            "day": d,
            "markets": len(dm),
            "note": "仅录半天/停机" if d in ("2026-11-20", "2026-11-21") else ("今日明文追加中" if d == today else "已压缩"),
        })

    degraded = sorted(market_rows, key=lambda r: (r["cov"], -r["neg1"], -r["stale"]))[:16]
    total_rows = sum(v["rows"] for v in venues_out)
    total_valid = sum(v["valid"] for v in venues_out)
    return {
        "today": today,
        "min_ts": min_ts,
        "max_ts": max_ts,
        "total_markets": len(listed),
        "total_rows": total_rows,
        "overall_cov": round(total_valid / total_rows * 100, 1) if total_rows else 0.0,
        "hours": hours_sorted,
        "venues": venues_out,
        "degraded": degraded,
        "all_markets": sorted(market_rows, key=lambda r: (r["venue"], r["cov"], r["id"])),
        "days": days_meta,
    }


def main() -> None:
    all_days = store.days(DATA_ROOT)
    sub_days = all_days[-3:]
    today = sub_days[-1]
    markets: dict[str, Market] = {}
    day_params: dict[str, Any] = {}
    for d in sub_days:
        day_params, listed = store.read_manifest(DATA_ROOT, d)
        markets.update({m.id: m for m in listed})

    fees = load_fees(markets)
    aliases = load_aliases()
    by_sym = groups(list(markets.values()), aliases, set(TARGET_SYMBOLS))
    p_def = replace(sim.Params(), interval=day_params.get("interval", 10))

    # Load quotes once for target symbols across sub_days
    quotes_all: dict[str, dict[int, sim.Quote]] = {}
    for ms in by_sym.values():
        for m in ms:
            quotes_all[m.id] = xbacktest.load_quotes(DATA_ROOT, sub_days, m.id, p_def)

    # Compute ranking pairs across TARGET_SYMBOLS
    ranking_raw: list[dict[str, Any]] = []
    pair_objs: dict[str, tuple[str, Market, Market, float]] = {}
    for sym, ms in by_sym.items():
        for a, b in pairs(ms):
            pid = f"{a.id}~{b.id}"
            qa, qb = quotes_all[a.id], quotes_all[b.id]
            s = sim.spreads(qa, qb, p_def)
            if not s.t:
                continue
            fee_rt = 2 * (fees[a.id] + fees[b.id])
            desc = sim.describe(s, p_def)
            r15 = sim.simulate(qa, qb, s, 15.0, fee_rt, p_def)
            r25 = sim.simulate(qa, qb, s, 25.0, fee_rt, p_def)
            s15 = sim.summarize(r15, desc["hours"], p_def)
            s25 = sim.summarize(r25, desc["hours"], p_def)
            row = {
                "id": pid,
                "symbol": sym,
                "a": a.id,
                "b": b.id,
                "venue_a": a.venue,
                "venue_b": b.venue,
                "hours": round(desc["hours"], 1),
                "level": _r2(desc["level"]),
                "dev_std": _r2(desc["dev_std"]),
                "dev_low": _r2(desc["dev_low"]),
                "dev_high": _r2(desc["dev_high"]),
                "cross": _r2(desc["cross"]),
                "fee_rt": round(fee_rt, 2),
                "has_detail": pid in DETAIL_PAIR_IDS,
                "r15": {
                    "rounds": s15["rounds"], "wins": s15["wins"],
                    "usd": round(s15["usd"], 2), "usd_day": round(s15["usd_day"], 2),
                    "worst_usd": round(s15["worst_usd"], 2), "hold_min": round(s15["hold_min"], 1),
                    "exits": s15["exits"],
                },
                "r25": {
                    "rounds": s25["rounds"], "wins": s25["wins"],
                    "usd": round(s25["usd"], 2), "usd_day": round(s25["usd_day"], 2),
                    "worst_usd": round(s25["worst_usd"], 2), "hold_min": round(s25["hold_min"], 1),
                    "exits": s25["exits"],
                },
            }
            ranking_raw.append(row)
            pair_objs[pid] = (sym, a, b, fee_rt)

    ranking_raw.sort(key=lambda r: -r["r15"]["usd_day"])
    top_ids = {r["id"] for r in ranking_raw[:14]} | set(DETAIL_PAIR_IDS)
    ranking = [r for r in ranking_raw if r["id"] in top_ids][:16]
    # Guarantee all 3 detail pairs are in ranking
    present = {r["id"] for r in ranking}
    for pid in DETAIL_PAIR_IDS:
        if pid not in present:
            found = next(r for r in ranking_raw if r["id"] == pid)
            ranking[-1] = found
            present.add(pid)
    ranking.sort(key=lambda r: -r["r15"]["usd_day"])
    kept_pids = [r["id"] for r in ranking]

    # Compute real 4-preset details for DETAIL_PAIR_IDS
    details: dict[str, Any] = {}
    for pid in DETAIL_PAIR_IDS:
        sym, a, b, fee_rt = pair_objs[pid]
        qa, qb = quotes_all[a.id], quotes_all[b.id]
        presets_out = {}
        for key, label, cfg in PRESETS:
            p = replace(
                p_def,
                window=cfg["window"],
                stop_bps=cfg["stop_bps"],
                max_hold=cfg["max_hold"],
                exit_bps=cfg["exit_bps"],
            )
            s = sim.spreads(qa, qb, p)
            rounds = sim.simulate(qa, qb, s, cfg["entry"], fee_rt, p)
            d = downsample_detail(qa, qb, s, rounds, cfg["entry"], fee_rt, p)
            d["preset"] = {"key": key, "label": label, **cfg}
            presets_out[key] = d
        details[pid] = {
            "id": pid, "symbol": sym, "a": a.id, "b": b.id, "fee_rt": round(fee_rt, 2),
            "presets": presets_out,
        }

    # Build real live & live_replay (last 20 ticks of today) for the 16 kept pairs
    needed_mkts = {pair_objs[pid][1].id for pid in kept_pids} | {pair_objs[pid][2].id for pid in kept_pids}
    raw_today: dict[str, dict[int, tuple[int, sim.Quote | None]]] = {}
    common_ticks: set[int] = set()
    for mid in needed_mkts:
        m_map: dict[int, tuple[int, sim.Quote | None]] = {}
        for ts, age_ms, bids, asks in store.read(DATA_ROOT, today, mid):
            qt = sim.quote(store.decode(bids), store.decode(asks), p_def.notional) if 0 <= age_ms <= p_def.max_age_ms else None
            m_map[ts] = (age_ms, qt)
        raw_today[mid] = m_map
        common_ticks |= set(m_map.keys())
    tail_ticks = sorted(common_ticks)[-20:]

    # Precompute spreads on sub_days for kept pairs for exact center / mid lookup
    spread_lookup: dict[str, dict[int, tuple[float, float, float, float | None]]] = {}
    for pid in kept_pids:
        _, a, b, _ = pair_objs[pid]
        s = sim.spreads(quotes_all[a.id], quotes_all[b.id], p_def)
        spread_lookup[pid] = {
            s.t[i]: (s.mid[i], s.sell[i], s.buy[i], s.center[i])
            for i in range(len(s.t))
        }

    live_replay: list[dict[str, Any]] = []
    for tick in tail_ticks:
        frame_rows = []
        for pid in kept_pids:
            sym, a, b, fee_rt = pair_objs[pid]
            age_a, qa_t = raw_today[a.id].get(tick, (-1, None))
            age_b, qb_t = raw_today[b.id].get(tick, (-1, None))
            sp = spread_lookup[pid].get(tick)
            if sp is not None:
                mid, sell, buy, center = sp
                cross = buy - sell
                if center is not None:
                    dev = mid - center
                    # Net edge after cross and round-trip fee
                    edge_short_a = dev - cross - fee_rt
                    edge_long_a = -dev - cross - fee_rt
                    net_edge = max(edge_short_a, edge_long_a)
                    direction = "卖 A 买 B" if edge_short_a >= edge_long_a else "买 A 卖 B"
                    status = "可入场" if net_edge >= 15.0 else "观察中"
                else:
                    dev = net_edge = None
                    direction = "—"
                    status = "中枢预热中"
            else:
                mid = sell = buy = center = cross = dev = net_edge = None
                direction = "—"
                status = "盘口陈旧/缺深"
            frame_rows.append({
                "id": pid, "symbol": sym, "a": a.id, "b": b.id,
                "ts": tick,
                "mid": _r2(mid), "center": _r2(center), "dev": _r2(dev),
                "sell": _r2(sell), "buy": _r2(buy), "cross": _r2(cross),
                "fee_rt": round(fee_rt, 2),
                "net_edge": _r2(net_edge),
                "direction": direction,
                "age_a": age_a, "age_b": age_b,
                "bid_a": round(qa_t[0], 4) if qa_t else None,
                "ask_a": round(qa_t[1], 4) if qa_t else None,
                "bid_b": round(qb_t[0], 4) if qb_t else None,
                "ask_b": round(qb_t[1], 4) if qb_t else None,
                "status": status,
            })
        live_replay.append({"ts": tick, "rows": frame_rows})

    health = compute_health(today, all_days)

    payload = {
        "meta": {
            "generated_from": f"{sub_days[0]}..{sub_days[-1]}",
            "today": today,
            "notional": p_def.notional,
            "interval": p_def.interval,
            "window": p_def.window,
            "stop_bps": p_def.stop_bps,
            "max_hold": p_def.max_hold,
            "max_age_ms": p_def.max_age_ms,
            "detail_ids": DETAIL_PAIR_IDS,
            "presets": [{"key": k, "label": l, **c} for k, l, c in PRESETS],
        },
        "ranking": ranking,
        "live_replay": live_replay,
        "details": details,
        "health": health,
    }

    html = HTML_TEMPLATE.replace("__PROTO_DATA_JSON__", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    OUT_HTML.write_text(html, encoding="utf-8")

    # Summary check
    print(f"Wrote {OUT_HTML} ({OUT_HTML.stat().st_size / 1024:.1f} KiB)")
    print(f"Ranking pairs: {len(ranking)}, Live replay frames: {len(live_replay)}")
    for pid in DETAIL_PAIR_IDS:
        ex = {k: v["summary"]["exits"] for k, v in details[pid]["presets"].items()}
        pts = {k: f"{v['summary']['shown_points']}/{v['summary']['raw_points']}" for k, v in details[pid]["presets"].items()}
        print(f"  {pid}: exits={ex} pts={pts}")
    print(f"Health today={today}: markets={health['total_markets']}, cov={health['overall_cov']}%, venues={[v['venue'] for v in health['venues']]}")


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>跨所价差回归 · 页面与交互原型 (工单 06)</title>
<style>
  :root {
    --bg: #f4f6f9;
    --surface: #ffffff;
    --surface-2: #f8fafc;
    --border: #e2e8f0;
    --border-strong: #cbd5e1;
    --text: #0f172a;
    --muted: #64748b;
    --primary: #2563eb;
    --primary-weak: #eff6ff;
    --green: #16a34a;
    --green-weak: #dcfce7;
    --red: #dc2626;
    --red-weak: #fee2e2;
    --amber: #d97706;
    --amber-weak: #fef3c7;
    --purple: #7c3aed;
    --purple-weak: #f3e8ff;
    --cyan: #0891b2;
    --rose: #e11d48;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans SC", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 13px; line-height: 1.45; }
  body { padding-bottom: 72px; }
  button, input, select { font: inherit; color: inherit; }
  button { cursor: pointer; }
  .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
  .muted { color: var(--muted); }

  /* Prototype disclaimer banner */
  .proto-banner {
    background: #1e293b; color: #e2e8f0; padding: 6px 14px; font-size: 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  }
  .proto-banner .tag {
    background: #f59e0b; color: #111827; font-weight: 700; padding: 1px 7px; border-radius: 4px; font-size: 11px; margin-right: 8px;
  }
  .proto-banner .warn-pill {
    background: #334155; color: #fde68a; padding: 2px 8px; border-radius: 4px; font-size: 11px;
  }

  /* Shared micro components */
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; }
  .btn {
    border: 1px solid var(--border-strong); background: var(--surface); padding: 5px 10px;
    border-radius: 6px; font-size: 12px; font-weight: 500; transition: background .12s;
  }
  .btn:hover { background: var(--surface-2); }
  .btn-primary { background: var(--primary); color: #fff; border-color: var(--primary); }
  .btn-primary:hover { background: #1d4ed8; }
  .btn-danger { background: var(--red-weak); color: var(--red); border-color: #fecaca; }
  .btn-sm { padding: 3px 8px; font-size: 11.5px; }
  .btn.active { background: var(--primary-weak); color: var(--primary); border-color: #93c5fd; font-weight: 600; }

  .badge { display: inline-flex; align-items: center; gap: 4px; padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .badge-green { background: var(--green-weak); color: #166534; }
  .badge-red { background: var(--red-weak); color: #991b1b; }
  .badge-amber { background: var(--amber-weak); color: #92400e; }
  .badge-blue { background: var(--primary-weak); color: #1e40af; }
  .badge-purple { background: var(--purple-weak); color: #5b21b6; }
  .badge-gray { background: #e2e8f0; color: #334155; }

  .dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
  .dot-green { background: var(--green); }
  .dot-amber { background: var(--amber); }
  .dot-red { background: var(--red); }

  /* Tables */
  table.data-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  table.data-table th {
    text-align: left; font-weight: 600; color: var(--muted); font-size: 11.5px;
    padding: 8px 10px; border-bottom: 1px solid var(--border); background: var(--surface-2);
    position: sticky; top: 0; z-index: 1; white-space: nowrap;
  }
  table.data-table td { padding: 7px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  table.data-table tr.clickable:hover { background: #f1f5f9; cursor: pointer; }
  table.data-table tr.selected { background: var(--primary-weak); }
  .num { text-align: right; font-family: var(--mono); font-variant-numeric: tabular-nums; }
  .pos { color: var(--green); font-weight: 600; }
  .neg { color: var(--red); font-weight: 600; }

  /* Chart Engine */
  .chart-shell { display: flex; flex-direction: column; gap: 6px; }
  .chart-toolbar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    padding: 6px 10px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px;
  }
  .chart-legend {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; font-size: 11.5px;
    padding: 5px 10px; background: var(--surface); border: 1px solid var(--border); border-radius: 6px;
  }
  .legend-item { display: inline-flex; align-items: center; gap: 4px; font-family: var(--mono); }
  .swatch { width: 12px; height: 3px; border-radius: 2px; display: inline-block; }
  .pane-wrap {
    position: relative; background: var(--surface); border: 1px solid var(--border); border-radius: 6px; overflow: hidden;
  }
  .pane-title {
    position: absolute; top: 5px; left: 10px; font-size: 11px; font-weight: 600; color: var(--muted);
    background: rgba(255,255,255,.88); padding: 1px 6px; border-radius: 4px; pointer-events: none; z-index: 2;
  }
  canvas.uplot-sim { display: block; width: 100%; cursor: crosshair; }

  .marker-key { display: flex; flex-wrap: wrap; gap: 10px; font-size: 11.5px; color: var(--muted); padding: 2px 4px; }

  /* Logs */
  .log-box {
    background: #0f172a; color: #cbd5e1; font-family: var(--mono); font-size: 11.5px;
    padding: 10px 12px; border-radius: 6px; height: 170px; overflow-y: auto; line-height: 1.5;
  }
  .progress-track { height: 8px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }
  .progress-fill { height: 100%; background: var(--primary); transition: width .2s; }

  /* Variant A: Top-nav 4-page workspace + Right Drawer */
  .a-header {
    background: var(--surface); border-bottom: 1px solid var(--border); padding: 0 18px;
    display: flex; align-items: center; justify-content: space-between; gap: 16px; min-height: 48px;
  }
  .a-brand { font-weight: 700; font-size: 14px; display: flex; align-items: center; gap: 8px; }
  .a-tabs { display: flex; gap: 4px; }
  .a-tab {
    border: none; background: transparent; padding: 13px 14px; font-weight: 600; color: var(--muted);
    border-bottom: 2px solid transparent;
  }
  .a-tab.active { color: var(--primary); border-bottom-color: var(--primary); }
  .a-main { max-width: 1440px; margin: 14px auto; padding: 0 16px; }
  .a-detail-grid { display: grid; grid-template-columns: 1fr 310px; gap: 14px; align-items: start; }
  .a-detail-grid.drawer-closed { grid-template-columns: 1fr; }
  .kpi-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px; margin-bottom: 12px; }
  .kpi-box { background: var(--surface); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; }
  .kpi-label { font-size: 11px; color: var(--muted); }
  .kpi-val { font-size: 16px; font-weight: 700; font-family: var(--mono); margin-top: 2px; }

  /* Variant B: 3-column Quant Terminal */
  .b-shell { display: grid; grid-template-columns: 68px 1fr; min-height: calc(100vh - 104px); }
  .b-rail {
    background: #0f172a; color: #94a3b8; display: flex; flex-direction: column; align-items: center; padding: 10px 6px; gap: 8px;
  }
  .b-rail-btn {
    width: 56px; padding: 8px 4px; border-radius: 6px; border: none; background: transparent; color: #94a3b8;
    font-size: 11px; font-weight: 600; text-align: center;
  }
  .b-rail-btn.active { background: #1e293b; color: #f8fafc; box-shadow: inset 2px 0 0 #3b82f6; }
  .b-workspace { display: grid; grid-template-columns: 300px 1fr; min-height: calc(100vh - 104px); }
  .b-master {
    background: var(--surface); border-right: 1px solid var(--border); display: flex; flex-direction: column;
    max-height: calc(100vh - 104px);
  }
  .b-master-list { overflow-y: auto; flex: 1; }
  .b-pair-item {
    padding: 8px 10px; border-bottom: 1px solid var(--border); cursor: pointer; display: flex;
    justify-content: space-between; align-items: center; gap: 6px;
  }
  .b-pair-item:hover { background: var(--surface-2); }
  .b-pair-item.active { background: var(--primary-weak); border-left: 3px solid var(--primary); padding-left: 7px; }
  .b-detail { padding: 10px 14px; display: flex; flex-direction: column; gap: 8px; min-width: 0; }
  .b-param-bar {
    background: var(--surface); border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px;
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  }

  /* Variant C: Single-page Console + Collapsible Bottom Workbench */
  .c-shell { max-width: 1460px; margin: 12px auto; padding: 0 16px; display: flex; flex-direction: column; gap: 12px; }
  .c-sentinel {
    background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px;
  }
  .c-pills { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .c-venue-pill {
    border: 1px solid var(--border); background: var(--surface-2); border-radius: 999px;
    padding: 4px 10px; font-size: 12px; display: inline-flex; align-items: center; gap: 6px;
  }
  .c-venue-pill.active { border-color: var(--primary); background: var(--primary-weak); }
  .c-two-col { display: grid; grid-template-columns: 1.25fr 0.75fr; gap: 12px; align-items: start; }
  .c-dock {
    position: fixed; left: 16px; right: 16px; bottom: 56px; z-index: 30;
    background: var(--surface); border: 1px solid var(--border-strong); border-radius: 10px;
    box-shadow: 0 -6px 24px rgba(15,23,42,.12);
  }
  .c-dock-bar {
    height: 36px; padding: 0 12px; display: flex; align-items: center; justify-content: space-between;
    background: #f8fafc; border-radius: 10px; cursor: pointer;
  }
  .c-dock.open .c-dock-bar { border-bottom: 1px solid var(--border); border-radius: 10px 10px 0 0; }
  .c-dock-body { padding: 10px 14px; max-height: 240px; overflow-y: auto; }

  /* Heat grid */
  .heat-cell {
    display: inline-block; min-width: 34px; text-align: center; padding: 2px 4px; border-radius: 4px;
    font-family: var(--mono); font-size: 11px;
  }

  /* Bottom floating prototype switcher (prototype/UI.md) */
  #proto-switcher {
    position: fixed; bottom: 10px; left: 50%; transform: translateX(-50%); z-index: 999;
    background: #0f172a; color: #f8fafc; border: 1px solid #334155; border-radius: 999px;
    padding: 5px 10px; display: flex; align-items: center; gap: 10px;
    box-shadow: 0 10px 28px rgba(15,23,42,.35); font-size: 12.5px;
  }
  #proto-switcher button {
    background: #1e293b; color: #f8fafc; border: 1px solid #475569; border-radius: 999px;
    width: 28px; height: 26px; display: inline-flex; align-items: center; justify-content: center;
    font-weight: 700;
  }
  #proto-switcher button:hover { background: #334155; }
  #proto-switcher .label { font-weight: 600; white-space: nowrap; }
  #proto-switcher .hint { font-size: 11px; color: #94a3b8; }

  .fallback-box {
    background: #fffbeb; border: 1px solid #fde68a; border-radius: 8px; padding: 14px; margin-bottom: 12px;
  }
  .preset-card {
    width: 100%; text-align: left; padding: 8px 10px; border: 1px solid var(--border);
    border-radius: 6px; background: var(--surface-2); margin-bottom: 6px;
  }
  .preset-card.active { border-color: var(--primary); background: var(--primary-weak); }
</style>
</head>
<body>

<div class="proto-banner">
  <div>
    <span class="tag">PROTOTYPE · 工单 06</span>
    <span>跨所价差回归可视化原型（数据来自 <code>logs/xbooks</code> 真实回测；全量重跑为桩模拟；第一阶段只读）</span>
  </div>
  <div style="display:flex;gap:8px;align-items:center;">
    <span class="warn-pill">⚠ 样本内调参 · 不计资金费</span>
    <span class="muted" id="meta-summary" style="color:#cbd5e1;"></span>
  </div>
</div>

<div id="app"></div>

<div id="proto-switcher" role="navigation" aria-label="原型变体切换">
  <button id="sw-prev" title="上一个变体 (←)">←</button>
  <span class="label" id="sw-label"></span>
  <button id="sw-next" title="下一个变体 (→)">→</button>
  <span class="hint">← / → 切换</span>
</div>

<script>
window.__PROTO_DATA__ = __PROTO_DATA_JSON__;
</script>
<script>
(function () {
  "use strict";
  const D = window.__PROTO_DATA__;
  const META = D.meta;

  const VARIANTS = [
    { key: "A", name: "四页工作台 + 右侧调参抽屉" },
    { key: "B", name: "三栏量化终端 + 偏离归零三联图" },
    { key: "C", name: "单页聚焦总控台 + 底部调参工作台" },
  ];

  // Global prototype state (in memory only)
  const S = {
    variant: getInitialVariant(),
    // Shared selection across variants so switching feels natural
    selectedPair: META.detail_ids[0],
    presetKey: "default",
    replayIdx: D.live_replay.length - 1,
    replayTimer: null,
    // Rerun stub state
    rerun: {
      status: "idle", // idle | running | done | cancelled
      progress: 0,
      total: 209,
      timer: null,
      logs: [
        "[ready] 全量重跑将另起子进程执行 tools/xbacktest.py --out logs/xviz/runs/<run-id>/",
      ],
      params: { notional: 2000, entry: "15,25", window: 7200, stop_bps: 30, max_hold: 86400, exit_bps: 0, days: META.generated_from },
      runs: [
        { id: "run-20261128-0900", days: META.generated_from, entry: "15,25", window: 7200, stop_bps: 30, pairs: 209, elapsed: "6.4s", status: "done" },
      ],
    },
    // Variant A specific state
    a: {
      page: "ranking", // ranking | live | health | rerun | detail
      backPage: "ranking",
      search: "",
      sortKey: "usd_day15",
      drawerOpen: true,
      layers: { mid: true, center: true, sellBuy: true, band: true, markers: true },
    },
    // Variant B specific state
    b: {
      rail: "terminal", // terminal | health | rerun
      masterTab: "ranking", // ranking | live
      search: "",
      bottomTab: "rounds", // rounds | books | logs
      layers: { sellBuy: true, band: true, markers: true },
    },
    // Variant C specific state
    c: {
      view: "console", // console | deep
      healthVenue: null, // null or venue name
      sortMode: "backtest", // backtest | live_edge | entry_only
      search: "",
      zeroed: true, // toggle between 绝对价差 vs 偏离归零
      layers: { sellBuy: false, center: true, band: true, markers: true }, // clean by default
      dockOpen: false,
      dockTab: "tune", // tune | rerun
    },
    // Chart state
    chart: {
      viewStart: 0,
      viewEnd: null, // null = full
      hoverIdx: null,
      highlightRound: null,
    },
  };

  function getInitialVariant() {
    try {
      const p = new URLSearchParams(window.location.search).get("variant");
      if (p && VARIANTS.some(v => v.key === p.toUpperCase())) return p.toUpperCase();
    } catch (_) {}
    return "A";
  }

  function setVariant(key) {
    S.variant = key;
    try {
      const url = new URL(window.location.href);
      url.searchParams.set("variant", key);
      window.history.replaceState(null, "", url.toString());
    } catch (_) {}
    render();
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, ch => (
      ch === "&" ? "&amp;" : ch === "<" ? "&lt;" : ch === ">" ? "&gt;" : ch === '"' ? "&quot;" : "&#39;"
    ));
  }

  function fmtTs(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    const mm = String(d.getUTCMonth() + 1).padStart(2, "0");
    const dd = String(d.getUTCDate()).padStart(2, "0");
    const hh = String(d.getUTCHours()).padStart(2, "0");
    const mi = String(d.getUTCMinutes()).padStart(2, "0");
    const ss = String(d.getUTCSeconds()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}:${ss}`;
  }

  function fmtNum(v, dec = 1) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    return Number(v).toFixed(dec);
  }

  function fmtSigned(v, dec = 1) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    const n = Number(v);
    return (n > 0 ? "+" : "") + n.toFixed(dec);
  }

  function getDetail(pairId, presetKey) {
    const p = D.details[pairId];
    if (!p) return null;
    return p.presets[presetKey] || p.presets.default;
  }

  function getLiveMap() {
    const frame = D.live_replay[S.replayIdx] || D.live_replay[D.live_replay.length - 1];
    const m = {};
    for (const r of frame.rows) m[r.id] = r;
    return { ts: frame.ts, rows: frame.rows, map: m };
  }

  function toggleReplay() {
    if (S.replayTimer) {
      clearInterval(S.replayTimer);
      S.replayTimer = null;
      render();
      return;
    }
    S.replayIdx = 0;
    render();
    S.replayTimer = setInterval(() => {
      if (S.replayIdx >= D.live_replay.length - 1) {
        clearInterval(S.replayTimer);
        S.replayTimer = null;
        render();
        return;
      }
      S.replayIdx += 1;
      render();
    }, 900);
  }

  function startRerunStub() {
    if (S.rerun.timer) clearInterval(S.rerun.timer);
    const r = S.rerun;
    r.status = "running";
    r.progress = 0;
    const p = r.params;
    r.logs = [
      `[spawn] .venv/bin/python tools/xbacktest.py --days ${p.days} --notional ${p.notional} --entry ${p.entry} --window ${p.window} --stop ${p.stop_bps} --max-hold ${p.max_hold} --out logs/xviz/runs/run-stub/result.json`,
      `[pool] forked 8 workers (缓存命中历史报价)`,
    ];
    render();
    r.timer = setInterval(() => {
      if (r.status !== "running") { clearInterval(r.timer); r.timer = null; return; }
      r.progress = Math.min(r.total, r.progress + 35);
      const pct = Math.round(r.progress / r.total * 100);
      r.logs.push(`[stderr] processed ${r.progress}/${r.total} pairs (${pct}%) ...`);
      if (r.progress >= r.total) {
        clearInterval(r.timer);
        r.timer = null;
        r.status = "done";
        const id = "run-" + new Date().toISOString().slice(11, 19).replace(/:/g, "");
        r.logs.push(`[done] wrote logs/xviz/runs/${id}/result.json (桩模拟结束)`);
        r.runs.unshift({
          id, days: p.days, entry: p.entry, window: p.window, stop_bps: p.stop_bps,
          pairs: r.total, elapsed: "2.4s (桩)", status: "done",
        });
      }
      render();
    }, 450);
  }

  function cancelRerunStub() {
    if (S.rerun.timer) clearInterval(S.rerun.timer);
    S.rerun.timer = null;
    S.rerun.status = "cancelled";
    S.rerun.logs.push("[sigterm] 用户取消：已向子进程发送 SIGTERM");
    render();
  }

  function selectPair(pid) {
    S.selectedPair = pid;
    S.chart.viewStart = 0;
    S.chart.viewEnd = null;
    S.chart.hoverIdx = null;
    S.chart.highlightRound = null;
  }

  function selectPreset(key) {
    S.presetKey = key;
    S.chart.viewStart = 0;
    S.chart.viewEnd = null;
    S.chart.hoverIdx = null;
    S.chart.highlightRound = null;
    const cfg = META.presets.find(x => x.key === key);
    if (cfg) {
      S.rerun.params.entry = String(cfg.entry);
      S.rerun.params.window = cfg.window;
      S.rerun.params.stop_bps = cfg.stop_bps;
      S.rerun.params.max_hold = cfg.max_hold;
      S.rerun.params.exit_bps = cfg.exit_bps;
    }
    render();
  }

  function focusRound(roundIdx) {
    const det = getDetail(S.selectedPair, S.presetKey);
    if (!det) return;
    const rd = det.rounds.find(x => x.idx === roundIdx);
    if (!rd) return;
    const tArr = det.series.t;
    const loT = rd.t_in - 1800;
    const hiT = rd.t_out + 1800;
    let i0 = 0, i1 = tArr.length - 1;
    for (let i = 0; i < tArr.length; i++) {
      if (tArr[i] >= loT) { i0 = i; break; }
    }
    for (let i = tArr.length - 1; i >= 0; i--) {
      if (tArr[i] <= hiT) { i1 = i; break; }
    }
    if (i1 - i0 < 12) {
      i0 = Math.max(0, i0 - 15);
      i1 = Math.min(tArr.length - 1, i1 + 15);
    }
    S.chart.viewStart = i0;
    S.chart.viewEnd = i1;
    S.chart.highlightRound = roundIdx;
    render();
  }

  function zoomRange(hours) {
    const det = getDetail(S.selectedPair, S.presetKey);
    if (!det) return;
    const tArr = det.series.t;
    if (!hours) {
      S.chart.viewStart = 0;
      S.chart.viewEnd = tArr.length - 1;
      S.chart.highlightRound = null;
      render();
      return;
    }
    const cutoff = tArr[tArr.length - 1] - hours * 3600;
    let i0 = 0;
    for (let i = 0; i < tArr.length; i++) {
      if (tArr[i] >= cutoff) { i0 = i; break; }
    }
    S.chart.viewStart = i0;
    S.chart.viewEnd = tArr.length - 1;
    render();
  }

  // ---------- Lightweight Multi-Pane Linked Canvas Chart Engine ----------
  let activeChartControllers = [];

  function drawLinkedPanes(containerId, det, paneConfigs) {
    const root = document.getElementById(containerId);
    if (!root || !det) return;
    const ser = det.series;
    const n = ser.t.length;
    const iStart = Math.max(0, Math.min(n - 2, S.chart.viewStart || 0));
    const iEnd = Math.max(iStart + 2, Math.min(n - 1, S.chart.viewEnd == null ? n - 1 : S.chart.viewEnd));
    const count = iEnd - iStart + 1;

    // Build index lookup for round markers inside visible range
    const tToShownIdx = new Map();
    for (let i = iStart; i <= iEnd; i++) tToShownIdx.set(ser.t[i], i);
    function nearestIdx(ts) {
      if (tToShownIdx.has(ts)) return tToShownIdx.get(ts);
      // binary search in [iStart, iEnd]
      let lo = iStart, hi = iEnd;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (ser.t[mid] < ts) lo = mid + 1;
        else hi = mid;
      }
      if (lo > iStart && Math.abs(ser.t[lo - 1] - ts) < Math.abs(ser.t[lo] - ts)) return lo - 1;
      return lo;
    }

    const pad = { l: 54, r: 16, t: 22, b: 22 };
    const dragState = { active: false, startX: 0, curX: 0, paneW: 1 };
    const paneObjs = [];

    function idxToX(i, w) {
      return pad.l + ((i - iStart) / Math.max(1, count - 1)) * (w - pad.l - pad.r);
    }
    function xToIdx(x, w) {
      const ratio = (x - pad.l) / Math.max(1, w - pad.l - pad.r);
      return Math.max(iStart, Math.min(iEnd, Math.round(iStart + ratio * (count - 1))));
    }

    function updateLegend(idx) {
      const leg = root.querySelector(".chart-legend");
      if (!leg) return;
      const k = idx == null ? iEnd : Math.max(iStart, Math.min(iEnd, idx));
      const cVal = ser.center[k];
      const devVal = ser.dev[k];
      leg.innerHTML =
        `<span class="legend-item"><b>${fmtTs(ser.t[k])} UTC</b></span>` +
        `<span class="legend-item"><i class="swatch" style="background:#2563eb"></i>mid ${fmtNum(ser.mid[k], 2)}bp</span>` +
        `<span class="legend-item"><i class="swatch" style="background:#d97706"></i>中枢 ${fmtNum(cVal, 2)}bp</span>` +
        `<span class="legend-item"><i class="swatch" style="background:#111827"></i>偏离 ${fmtSigned(devVal, 2)}bp</span>` +
        `<span class="legend-item"><i class="swatch" style="background:#0891b2"></i>卖A买B ${fmtNum(ser.sell[k], 2)}</span>` +
        `<span class="legend-item"><i class="swatch" style="background:#e11d48"></i>买A卖B ${fmtNum(ser.buy[k], 2)}</span>` +
        `<span class="legend-item"><i class="swatch" style="background:#9333ea"></i>阈值带 ±${fmtNum(ser.dev_band[k], 1)}bp</span>` +
        `<span class="legend-item muted">吃盘口 ${fmtNum(ser.cross[k], 2)} · 累计 $${fmtNum(ser.cum_usd[k], 1)}</span>`;
    }

    function renderPane(pObj) {
      const { canvas, cfg } = pObj;
      const dpr = window.devicePixelRatio || 1;
      const w = canvas.parentElement.clientWidth || 720;
      const h = cfg.height;
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      canvas.style.width = w + "px";
      canvas.style.height = h + "px";
      dragState.paneW = w;

      const ctx = canvas.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      // Compute Y bounds across visible indices
      let yMin = Infinity, yMax = -Infinity;
      for (const sDef of cfg.series) {
        if (sDef.type === "band") {
          for (let i = iStart; i <= iEnd; i++) {
            const a = sDef.lo[i], b = sDef.hi[i];
            if (a != null) { if (a < yMin) yMin = a; if (a > yMax) yMax = a; }
            if (b != null) { if (b < yMin) yMin = b; if (b > yMax) yMax = b; }
          }
        } else if (sDef.vals) {
          for (let i = iStart; i <= iEnd; i++) {
            const v = sDef.vals[i];
            if (v != null) { if (v < yMin) yMin = v; if (v > yMax) yMax = v; }
          }
        }
      }
      if (cfg.includeZero) {
        yMin = Math.min(yMin, 0);
        yMax = Math.max(yMax, 0);
      }
      if (!Number.isFinite(yMin) || yMin === yMax) { yMin = -10; yMax = 10; }
      const yPad = (yMax - yMin) * 0.08 || 1;
      yMin -= yPad;
      yMax += yPad;
      const yToY = v => pad.t + ((yMax - v) / (yMax - yMin)) * (h - pad.t - pad.b);

      // Grid lines (Y)
      ctx.strokeStyle = "#f1f5f9";
      ctx.lineWidth = 1;
      ctx.fillStyle = "#64748b";
      ctx.font = "10.5px ui-monospace, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      const ticksY = 4;
      for (let k = 0; k <= ticksY; k++) {
        const val = yMin + (k / ticksY) * (yMax - yMin);
        const y = yToY(val);
        ctx.beginPath();
        ctx.moveTo(pad.l, y);
        ctx.lineTo(w - pad.r, y);
        ctx.stroke();
        ctx.fillText(val.toFixed(1), pad.l - 6, y);
      }

      // Grid lines (X timestamps)
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      const xTicks = Math.max(2, Math.min(6, Math.floor((w - pad.l - pad.r) / 130)));
      for (let k = 0; k <= xTicks; k++) {
        const idx = Math.round(iStart + (k / xTicks) * (iEnd - iStart));
        const x = idxToX(idx, w);
        ctx.strokeStyle = "#f1f5f9";
        ctx.beginPath();
        ctx.moveTo(x, pad.t);
        ctx.lineTo(x, h - pad.b);
        ctx.stroke();
        ctx.fillStyle = "#64748b";
        ctx.fillText(fmtTs(ser.t[idx]).slice(0, 11), x, h - pad.b + 5);
      }

      // Zero baseline if requested
      if (cfg.zeroLine && yMin < 0 && yMax > 0) {
        const y0 = yToY(0);
        ctx.save();
        ctx.strokeStyle = "#d97706";
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1.3;
        ctx.beginPath();
        ctx.moveTo(pad.l, y0);
        ctx.lineTo(w - pad.r, y0);
        ctx.stroke();
        ctx.restore();
      }

      // Highlight selected round time span
      if (S.chart.highlightRound != null) {
        const rd = det.rounds.find(x => x.idx === S.chart.highlightRound);
        if (rd && rd.t_out >= ser.t[iStart] && rd.t_in <= ser.t[iEnd]) {
          const x1 = idxToX(nearestIdx(rd.t_in), w);
          const x2 = idxToX(nearestIdx(rd.t_out), w);
          ctx.fillStyle = "rgba(37, 99, 235, 0.08)";
          ctx.fillRect(Math.min(x1, x2) - 2, pad.t, Math.abs(x2 - x1) + 4, h - pad.t - pad.b);
        }
      }

      // Draw series (bands first, then lines)
      for (const sDef of cfg.series) {
        if (sDef.type === "band") {
          ctx.save();
          ctx.fillStyle = sDef.fill || "rgba(245, 158, 11, 0.10)";
          // Segment by null or time gap > 180s
          let segStart = null;
          const flushBand = (a, b) => {
            if (b <= a) return;
            ctx.beginPath();
            for (let i = a; i <= b; i++) {
              const x = idxToX(i, w), y = yToY(sDef.hi[i]);
              if (i === a) ctx.moveTo(x, y); else ctx.lineTo(x, y);
            }
            for (let i = b; i >= a; i--) {
              ctx.lineTo(idxToX(i, w), yToY(sDef.lo[i]));
            }
            ctx.closePath();
            ctx.fill();
            // Dotted band edges
            ctx.strokeStyle = sDef.stroke || "rgba(217, 119, 6, 0.55)";
            ctx.setLineDash([2, 3]);
            ctx.lineWidth = 1;
            for (const arr of [sDef.hi, sDef.lo]) {
              ctx.beginPath();
              for (let i = a; i <= b; i++) {
                const x = idxToX(i, w), y = yToY(arr[i]);
                if (i === a) ctx.moveTo(x, y); else ctx.lineTo(x, y);
              }
              ctx.stroke();
            }
          };
          for (let i = iStart; i <= iEnd; i++) {
            const ok = sDef.hi[i] != null && sDef.lo[i] != null && (i === iStart || ser.t[i] - ser.t[i - 1] <= 180);
            if (ok && segStart == null) segStart = i;
            else if (!ok && segStart != null) { flushBand(segStart, i - 1); segStart = (sDef.hi[i] != null && sDef.lo[i] != null) ? i : null; }
          }
          if (segStart != null) flushBand(segStart, iEnd);
          ctx.restore();
          continue;
        }

        if (sDef.type === "line") {
          ctx.save();
          ctx.strokeStyle = sDef.color;
          ctx.lineWidth = sDef.width || 1.4;
          if (sDef.dash) ctx.setLineDash(sDef.dash);
          ctx.beginPath();
          let penDown = false;
          for (let i = iStart; i <= iEnd; i++) {
            const v = sDef.vals[i];
            const gap = i > iStart && (ser.t[i] - ser.t[i - 1] > 180);
            if (v == null) { penDown = false; continue; }
            const x = idxToX(i, w), y = yToY(v);
            if (!penDown || gap) { ctx.moveTo(x, y); penDown = true; }
            else { ctx.lineTo(x, y); }
          }
          ctx.stroke();
          ctx.restore();
        }
      }

      // Optional per-round PnL bars (used in Variant B Pane 3)
      if (cfg.roundBars) {
        const y0 = yToY(0);
        for (const r of det.rounds) {
          if (r.t_out < ser.t[iStart] || r.t_out > ser.t[iEnd]) continue;
          const x = idxToX(nearestIdx(r.t_out), w);
          const yv = yToY(r.pnl_usd);
          ctx.fillStyle = r.pnl_usd >= 0 ? "rgba(22, 163, 74, 0.72)" : "rgba(220, 38, 38, 0.78)";
          ctx.fillRect(x - 3, Math.min(y0, yv), 6, Math.max(2, Math.abs(yv - y0)));
        }
      }

      // Entry / exit markers
      if (cfg.markers) {
        const zeroed = !!cfg.zeroed;
        for (const r of det.rounds) {
          if (r.t_out < ser.t[iStart] || r.t_in > ser.t[iEnd]) continue;
          const isHl = S.chart.highlightRound === r.idx;
          const inOk = r.t_in >= ser.t[iStart] && r.t_in <= ser.t[iEnd];
          const outOk = r.t_out >= ser.t[iStart] && r.t_out <= ser.t[iEnd];
          const yInVal = zeroed ? r.dev_in : r.mid_in;
          const yOutVal = zeroed ? r.dev_out : r.mid_out;
          const xIn = inOk ? idxToX(nearestIdx(r.t_in), w) : null;
          const xOut = outOk ? idxToX(nearestIdx(r.t_out), w) : null;
          const yIn = (inOk && yInVal != null) ? yToY(yInVal) : null;
          const yOut = (outOk && yOutVal != null) ? yToY(yOutVal) : null;

          // Round connector
          if (xIn != null && xOut != null && yIn != null && yOut != null) {
            ctx.save();
            ctx.strokeStyle = isHl ? "#2563eb" : "rgba(100,116,139,0.45)";
            ctx.lineWidth = isHl ? 2 : 1;
            ctx.setLineDash([2, 2]);
            ctx.beginPath();
            ctx.moveTo(xIn, yIn);
            ctx.lineTo(xOut, yOut);
            ctx.stroke();
            ctx.restore();
          }

          // Entry triangle
          if (xIn != null && yIn != null) {
            ctx.save();
            ctx.fillStyle = r.side < 0 ? "#7c3aed" : "#2563eb";
            const sz = isHl ? 7 : 5;
            ctx.beginPath();
            if (r.side < 0) {
              ctx.moveTo(xIn, yIn + sz);
              ctx.lineTo(xIn - sz, yIn - sz);
              ctx.lineTo(xIn + sz, yIn - sz);
            } else {
              ctx.moveTo(xIn, yIn - sz);
              ctx.lineTo(xIn - sz, yIn + sz);
              ctx.lineTo(xIn + sz, yIn + sz);
            }
            ctx.closePath();
            ctx.fill();
            ctx.restore();
          }

          // Exit glyph by reason: revert=●, stop=✕, time=■, open=○
          if (xOut != null && yOut != null) {
            ctx.save();
            const sz = isHl ? 6 : 4.5;
            if (r.reason === "revert") {
              ctx.fillStyle = "#16a34a";
              ctx.beginPath();
              ctx.arc(xOut, yOut, sz, 0, Math.PI * 2);
              ctx.fill();
            } else if (r.reason === "stop") {
              ctx.strokeStyle = "#dc2626";
              ctx.lineWidth = isHl ? 2.8 : 2.1;
              ctx.beginPath();
              ctx.moveTo(xOut - sz, yOut - sz); ctx.lineTo(xOut + sz, yOut + sz);
              ctx.moveTo(xOut + sz, yOut - sz); ctx.lineTo(xOut - sz, yOut + sz);
              ctx.stroke();
            } else if (r.reason === "time") {
              ctx.fillStyle = "#d97706";
              ctx.fillRect(xOut - sz, yOut - sz, sz * 2, sz * 2);
            } else {
              ctx.strokeStyle = "#64748b";
              ctx.lineWidth = 1.8;
              ctx.beginPath();
              ctx.arc(xOut, yOut, sz, 0, Math.PI * 2);
              ctx.stroke();
            }
            ctx.restore();
          }
        }
      }

      // Drag zoom overlay
      if (dragState.active) {
        const x1 = Math.min(dragState.startX, dragState.curX);
        const x2 = Math.max(dragState.startX, dragState.curX);
        ctx.fillStyle = "rgba(37, 99, 235, 0.16)";
        ctx.fillRect(x1, pad.t, x2 - x1, h - pad.t - pad.b);
        ctx.strokeStyle = "rgba(37, 99, 235, 0.7)";
        ctx.lineWidth = 1;
        ctx.strokeRect(x1, pad.t, x2 - x1, h - pad.t - pad.b);
      }

      // Synced crosshair
      if (S.chart.hoverIdx != null && S.chart.hoverIdx >= iStart && S.chart.hoverIdx <= iEnd) {
        const hx = idxToX(S.chart.hoverIdx, w);
        ctx.save();
        ctx.strokeStyle = "rgba(15, 23, 42, 0.45)";
        ctx.setLineDash([3, 3]);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(hx, pad.t);
        ctx.lineTo(hx, h - pad.b);
        ctx.stroke();
        ctx.restore();
      }
    }

    const canvases = root.querySelectorAll("canvas.uplot-sim");
    canvases.forEach((canvas, idx) => {
      const pObj = { canvas, cfg: paneConfigs[idx] };
      paneObjs.push(pObj);

      canvas.addEventListener("mousedown", e => {
        const rect = canvas.getBoundingClientRect();
        dragState.active = true;
        dragState.startX = e.clientX - rect.left;
        dragState.curX = dragState.startX;
      });
      canvas.addEventListener("mousemove", e => {
        const rect = canvas.getBoundingClientRect();
        const x = e.clientX - rect.left;
        if (dragState.active) {
          dragState.curX = x;
        }
        S.chart.hoverIdx = xToIdx(x, rect.width);
        updateLegend(S.chart.hoverIdx);
        paneObjs.forEach(renderPane);
      });
      canvas.addEventListener("mouseleave", () => {
        if (!dragState.active) {
          S.chart.hoverIdx = null;
          updateLegend(null);
          paneObjs.forEach(renderPane);
        }
      });
      canvas.addEventListener("dblclick", () => zoomRange(null));
    });

    const onWinUp = () => {
      if (!dragState.active) return;
      dragState.active = false;
      const dx = Math.abs(dragState.curX - dragState.startX);
      if (dx > 10) {
        const a = xToIdx(Math.min(dragState.startX, dragState.curX), dragState.paneW);
        const b = xToIdx(Math.max(dragState.startX, dragState.curX), dragState.paneW);
        if (b - a >= 8) {
          S.chart.viewStart = a;
          S.chart.viewEnd = b;
          S.chart.highlightRound = null;
        }
      }
      paneObjs.forEach(renderPane);
    };
    window.addEventListener("mouseup", onWinUp);
    activeChartControllers.push(() => window.removeEventListener("mouseup", onWinUp));

    updateLegend(S.chart.hoverIdx);
    paneObjs.forEach(renderPane);
  }

  // ---------- Shared Domain HTML Snippets ----------
  function renderChartToolbar(det, extraHtml = "") {
    const tArr = det.series.t;
    const i0 = S.chart.viewStart || 0;
    const i1 = S.chart.viewEnd == null ? tArr.length - 1 : S.chart.viewEnd;
    return `
      <div class="chart-toolbar">
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
          <span class="muted" style="font-size:11.5px;">区间 <span class="mono">${fmtTs(tArr[i0])} ~ ${fmtTs(tArr[i1])}</span> (${i1 - i0 + 1}/${tArr.length} 点)</span>
          <button class="btn btn-sm" data-zoom="">全量</button>
          <button class="btn btn-sm" data-zoom="24">24h</button>
          <button class="btn btn-sm" data-zoom="6">6h</button>
          <button class="btn btn-sm" data-zoom="">重置缩放</button>
          <span class="muted" style="font-size:11px;">(在任意图拖动缩放 · 双击还原)</span>
        </div>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">${extraHtml}</div>
      </div>
      <div class="chart-legend"></div>
      <div class="marker-key">
        <span>入场：<b style="color:#7c3aed">▼</b> 卖A买B / <b style="color:#2563eb">▲</b> 买A卖B</span>
        <span>出场：<b style="color:#16a34a">●</b> revert 回归 / <b style="color:#dc2626">✕</b> stop 止损 / <b style="color:#d97706">■</b> time 超时 / <b style="color:#64748b">○</b> open 未平</span>
      </div>`;
  }

  function renderRoundsTable(rounds) {
    if (!rounds.length) return `<div class="muted" style="padding:14px;">该参数下无触发回合。</div>`;
    return `
      <div style="max-height:300px;overflow:auto;">
        <table class="data-table">
          <thead><tr>
            <th>#</th><th>入场 UTC</th><th>出场 UTC</th><th>方向</th><th>出场原因</th>
            <th class="num">入场偏离</th><th class="num">净PnL(bp)</th><th class="num">净PnL($)</th><th class="num">累计($)</th><th class="num">持仓(分)</th>
          </tr></thead>
          <tbody>
            ${rounds.map(r => {
              const reasonBadge = r.reason === "revert" ? "badge-green" : r.reason === "stop" ? "badge-red" : r.reason === "time" ? "badge-amber" : "badge-gray";
              const hl = S.chart.highlightRound === r.idx ? "selected" : "";
              return `<tr class="clickable ${hl}" data-focus-round="${r.idx}" title="点击聚焦该回合前后 30 分钟">
                <td class="mono">${r.idx}</td>
                <td class="mono">${fmtTs(r.t_in)}</td>
                <td class="mono">${fmtTs(r.t_out)}</td>
                <td><span class="badge ${r.side < 0 ? "badge-purple" : "badge-blue"}">${r.side_label}</span></td>
                <td><span class="badge ${reasonBadge}">${r.reason}</span></td>
                <td class="num">${fmtSigned(r.dev_in, 1)}</td>
                <td class="num ${r.pnl_bps >= 0 ? "pos" : "neg"}">${fmtSigned(r.pnl_bps, 1)}</td>
                <td class="num ${r.pnl_usd >= 0 ? "pos" : "neg"}">${fmtSigned(r.pnl_usd, 2)}</td>
                <td class="num">${fmtSigned(r.cum_usd, 1)}</td>
                <td class="num">${fmtNum(r.hold_min, 1)}</td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>`;
  }

  function renderFallbackNotice(pairId) {
    const row = D.ranking.find(r => r.id === pairId);
    const title = row ? `${row.symbol} (${row.a} ~ ${row.b})` : pairId;
    return `
      <div class="fallback-box">
        <b>原型说明：</b>${esc(title)} 未内嵌全历史降采样曲线（本单文件原型仅预计算 3 个代表性回归配对的 4 组完整曲线，以把 HTML 控制在 ~1 MB）。
        正式实现会通过服务进程 <code>asyncio.to_thread</code> 按需现算任意配对（全历史约 0.6 s）。
        <div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;">
          <span>一键切到内嵌真实曲线配对：</span>
          ${META.detail_ids.map(id => `<button class="btn btn-sm btn-primary" data-pick-detail="${id}">${esc(id)}</button>`).join("")}
        </div>
      </div>`;
  }

  function renderHealthContent(compactVenueFilter = null) {
    const h = D.health;
    const covColor = c => c >= 98 ? "#dcfce7;color:#166534" : c >= 90 ? "#fef3c7;color:#92400e" : "#fee2e2;color:#991b1b";
    const mkts = compactVenueFilter ? h.all_markets.filter(m => m.venue === compactVenueFilter) : h.degraded;
    return `
      <div class="kpi-strip">
        <div class="kpi-box"><div class="kpi-label">今日 UTC</div><div class="kpi-val">${esc(h.today)}</div></div>
        <div class="kpi-box"><div class="kpi-label">活跃市场数</div><div class="kpi-val">${h.total_markets}</div></div>
        <div class="kpi-box"><div class="kpi-label">今日总采样行</div><div class="kpi-val">${h.total_rows.toLocaleString()}</div></div>
        <div class="kpi-box"><div class="kpi-label">有效报价覆盖率</div><div class="kpi-val ${h.overall_cov >= 95 ? "pos" : ""}">${h.overall_cov}%</div></div>
        <div class="kpi-box"><div class="kpi-label">最近落盘 (UTC)</div><div class="kpi-val" style="font-size:13px;">${fmtTs(h.max_ts)}</div></div>
      </div>

      <div class="card" style="margin-bottom:12px;overflow:hidden;">
        <div style="padding:8px 12px;border-bottom:1px solid var(--border);font-weight:700;">场所覆盖率与年龄分布（今日实测 · 未加人工阈值，详见 Map Not-Yet-Specified）</div>
        <div style="overflow-x:auto;">
          <table class="data-table">
            <thead><tr>
              <th>场所</th><th class="num">市场数</th><th class="num">总行</th><th class="num">有效行</th><th class="num">覆盖率</th>
              <th class="num">断流(-1)</th><th class="num">超龄(&gt;5s)</th><th class="num">缺深度</th>
              <th class="num">p50(ms)</th><th class="num">p95(ms)</th><th class="num">max(ms)</th>
              ${h.hours.map(hr => `<th class="num">${String(hr).padStart(2, "0")}h</th>`).join("")}
            </tr></thead>
            <tbody>
              ${h.venues.map(v => `<tr>
                <td><b>${esc(v.venue)}</b></td>
                <td class="num">${v.markets}</td>
                <td class="num">${v.rows.toLocaleString()}</td>
                <td class="num">${v.valid.toLocaleString()}</td>
                <td class="num"><span class="heat-cell" style="background:${covColor(v.cov)}">${v.cov}%</span></td>
                <td class="num ${v.neg1 > 0 ? "neg" : ""}">${v.neg1}</td>
                <td class="num ${v.stale > 0 ? "neg" : ""}">${v.stale}</td>
                <td class="num">${v.shallow}</td>
                <td class="num">${v.p50 ?? "—"}</td>
                <td class="num">${v.p95 ?? "—"}</td>
                <td class="num">${v.max_age ?? "—"}</td>
                ${v.hourly.map(val => `<td class="num">${val == null ? "—" : `<span class="heat-cell" style="background:${covColor(val)}">${val.toFixed(0)}%</span>`}</td>`).join("")}
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>

      <div style="display:grid;grid-template-columns:1.3fr 0.7fr;gap:12px;align-items:start;">
        <div class="card" style="overflow:hidden;">
          <div style="padding:8px 12px;border-bottom:1px solid var(--border);font-weight:700;">
            ${compactVenueFilter ? `${esc(compactVenueFilter)} 全部市场明细` : "今日覆盖率最低前 16 个市场"}
          </div>
          <div style="max-height:280px;overflow:auto;">
            <table class="data-table">
              <thead><tr>
                <th>市场</th><th class="num">覆盖率</th><th class="num">行</th><th class="num">-1</th>
                <th class="num">超龄</th><th class="num">缺深度</th><th class="num">p95(ms)</th><th class="num">末次age</th>
              </tr></thead>
              <tbody>
                ${mkts.map(m => `<tr>
                  <td class="mono"><b>${esc(m.id)}</b></td>
                  <td class="num"><span class="heat-cell" style="background:${covColor(m.cov)}">${m.cov}%</span></td>
                  <td class="num">${m.rows}</td>
                  <td class="num ${m.neg1 ? "neg" : ""}">${m.neg1}</td>
                  <td class="num ${m.stale ? "neg" : ""}">${m.stale}</td>
                  <td class="num">${m.shallow}</td>
                  <td class="num">${m.p95 ?? "—"}</td>
                  <td class="num">${m.last_age ?? "—"}</td>
                </tr>`).join("")}
              </tbody>
            </table>
          </div>
        </div>
        <div class="card" style="overflow:hidden;">
          <div style="padding:8px 12px;border-bottom:1px solid var(--border);font-weight:700;">历史采集天数（11-18 起）</div>
          <div style="max-height:280px;overflow:auto;">
            <table class="data-table">
              <thead><tr><th>UTC 日</th><th class="num">市场数</th><th>状态/备注</th></tr></thead>
              <tbody>
                ${h.days.slice().reverse().map(d => `<tr>
                  <td class="mono">${esc(d.day)}</td>
                  <td class="num">${d.markets}</td>
                  <td>${d.note.includes("停机") ? `<span class="badge badge-amber">${esc(d.note)}</span>` : esc(d.note)}</td>
                </tr>`).join("")}
              </tbody>
            </table>
          </div>
        </div>
      </div>`;
  }

  function renderRerunContent() {
    const r = S.rerun;
    const p = r.params;
    const pct = Math.round(r.progress / r.total * 100);
    return `
      <div style="display:grid;grid-template-columns:360px 1fr;gap:14px;align-items:start;">
        <div class="card" style="padding:12px;">
          <div style="font-weight:700;margin-bottom:8px;">全量重跑参数（走子进程 <code>tools/xbacktest.py --out</code>）</div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
            <label>日期范围<input class="btn" style="width:100%;" data-rp="days" value="${esc(p.days)}"></label>
            <label>每腿金额 ($)<input class="btn" style="width:100%;" data-rp="notional" value="${p.notional}"></label>
            <label>入场阈值 (bp)<input class="btn" style="width:100%;" data-rp="entry" value="${esc(p.entry)}"></label>
            <label>中枢窗口 (s)<input class="btn" style="width:100%;" data-rp="window" value="${p.window}"></label>
            <label>止损 (bp)<input class="btn" style="width:100%;" data-rp="stop_bps" value="${p.stop_bps}"></label>
            <label>最长持仓 (s)<input class="btn" style="width:100%;" data-rp="max_hold" value="${p.max_hold}"></label>
          </div>
          <div style="margin-top:10px;display:flex;gap:8px;">
            <button class="btn btn-primary" id="btn-run-stub" ${r.status === "running" ? "disabled" : ""}>▶ 启动全量重跑 (桩)</button>
            <button class="btn btn-danger" id="btn-cancel-stub" ${r.status !== "running" ? "disabled" : ""}>■ 取消子进程</button>
          </div>
          <div class="muted" style="font-size:11px;margin-top:8px;">
            同一时刻只跑 1 个重跑任务；结果 JSON 落 <code>logs/xviz/runs/&lt;run-id&gt;/</code>。
          </div>
        </div>
        <div class="card" style="padding:12px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
            <b>子进程状态与 stderr 进度流（桩模拟）</b>
            <span class="badge ${r.status === "running" ? "badge-blue" : r.status === "done" ? "badge-green" : r.status === "cancelled" ? "badge-red" : "badge-gray"}">${r.status} · ${pct}%</span>
          </div>
          <div class="progress-track" style="margin-bottom:8px;"><div class="progress-fill" style="width:${pct}%"></div></div>
          <div class="log-box">${r.logs.map(l => `<div>${esc(l)}</div>`).join("")}</div>
          <div style="margin-top:10px;font-weight:700;font-size:12px;">历史 Run 记录</div>
          <table class="data-table" style="margin-top:4px;">
            <thead><tr><th>Run ID</th><th>日期</th><th>entry</th><th class="num">window</th><th class="num">stop</th><th class="num">配对</th><th>耗时</th><th>状态</th></tr></thead>
            <tbody>
              ${r.runs.map(x => `<tr>
                <td class="mono">${esc(x.id)}</td><td class="mono">${esc(x.days)}</td><td class="mono">${esc(x.entry)}</td>
                <td class="num">${x.window}s</td><td class="num">${x.stop_bps}bp</td><td class="num">${x.pairs}</td>
                <td class="mono">${esc(x.elapsed)}</td><td><span class="badge badge-green">${esc(x.status)}</span></td>
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>`;
  }

  function renderRankingTable(rows) {
    const q = (S.a.search || "").trim().toUpperCase();
    let list = rows.filter(r => !q || r.id.toUpperCase().includes(q) || r.symbol.toUpperCase().includes(q));
    if (S.a.sortKey === "usd_day25") list = list.slice().sort((x, y) => y.r25.usd_day - x.r25.usd_day);
    else if (S.a.sortKey === "rounds15") list = list.slice().sort((x, y) => y.r15.rounds - x.r15.rounds);
    else list = list.slice().sort((x, y) => y.r15.usd_day - x.r15.usd_day);

    return `
      <div class="card" style="overflow:hidden;">
        <div style="padding:10px 12px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
          <div style="display:flex;gap:8px;align-items:center;">
            <b>回测结果排行</b>
            <span class="badge badge-gray">${META.generated_from} · $${META.notional}/腿 · 止损 ${META.stop_bps}bp</span>
            <span class="badge badge-amber">样本内 · 不计资金费</span>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            <input class="btn" id="a-search" placeholder="筛选标的 / 场所..." value="${esc(S.a.search)}" style="width:170px;">
            <select class="btn" id="a-sort">
              <option value="usd_day15" ${S.a.sortKey === "usd_day15" ? "selected" : ""}>按 15bp $/天</option>
              <option value="usd_day25" ${S.a.sortKey === "usd_day25" ? "selected" : ""}>按 25bp $/天</option>
              <option value="rounds15" ${S.a.sortKey === "rounds15" ? "selected" : ""}>按 15bp 回合数</option>
            </select>
          </div>
        </div>
        <div style="overflow-x:auto;">
          <table class="data-table">
            <thead><tr>
              <th>标的</th><th>回归配对 (A ~ B)</th><th class="num">小时</th><th class="num">中位水平</th>
              <th class="num">偏离std</th><th class="num">成本(盘口+费)</th>
              <th class="num">&ge;15bp 回合</th><th class="num">&ge;15bp $/天</th><th class="num">&ge;15bp 最差</th>
              <th class="num">&ge;25bp $/天</th><th>原型曲线</th>
            </tr></thead>
            <tbody>
              ${list.map(r => `
                <tr class="clickable ${S.selectedPair === r.id ? "selected" : ""}" data-open-a-detail="${r.id}">
                  <td><b>${esc(r.symbol)}</b></td>
                  <td class="mono">${esc(r.a)} ~ ${esc(r.b)}</td>
                  <td class="num">${r.hours}</td>
                  <td class="num">${fmtSigned(r.level, 1)}</td>
                  <td class="num">${fmtNum(r.dev_std, 1)}</td>
                  <td class="num">${fmtNum(r.cross + r.fee_rt, 1)}</td>
                  <td class="num">${r.r15.rounds}</td>
                  <td class="num ${r.r15.usd_day >= 0 ? "pos" : "neg"}">${fmtSigned(r.r15.usd_day, 1)}</td>
                  <td class="num ${r.r15.worst_usd < 0 ? "neg" : ""}">${fmtSigned(r.r15.worst_usd, 1)}</td>
                  <td class="num ${r.r25.usd_day >= 0 ? "pos" : "neg"}">${fmtSigned(r.r25.usd_day, 1)}</td>
                  <td>${r.has_detail ? `<span class="badge badge-blue">完整曲线</span>` : `<span class="muted">汇总</span>`}</td>
                </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>`;
  }

  function renderLiveTable(clickAttr) {
    const live = getLiveMap();
    return `
      <div class="card" style="overflow:hidden;">
        <div style="padding:10px 12px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
          <div style="display:flex;gap:8px;align-items:center;">
            <span class="dot ${S.replayTimer ? "dot-amber" : "dot-green"}"></span>
            <b>近实时监控（每 10 s 尾随当日 CSV + SSE 推送，仅算瞬时偏离，不维护虚拟持仓）</b>
            <span class="badge badge-gray mono">UTC ${fmtTs(live.ts)} · 帧 ${S.replayIdx + 1}/${D.live_replay.length}</span>
          </div>
          <button class="btn btn-primary btn-sm" id="btn-replay">${S.replayTimer ? "⏸ 暂停 SSE 回放" : "▶ 模拟 10s SSE 推送"}</button>
        </div>
        <div style="overflow-x:auto;">
          <table class="data-table">
            <thead><tr>
              <th>状态</th><th>回归配对</th><th class="num">中间价价差</th><th class="num">中枢</th>
              <th class="num">偏离</th><th class="num">吃盘口+费</th><th class="num">扣费净偏离(15bp线)</th>
              <th>建议方向</th><th class="num">A age_ms</th><th class="num">B age_ms</th>
            </tr></thead>
            <tbody>
              ${live.rows.map(r => {
                const sb = r.status === "可入场" ? "badge-green" : r.status === "观察中" ? "badge-blue" : r.status === "中枢预热中" ? "badge-amber" : "badge-red";
                return `<tr class="clickable ${S.selectedPair === r.id ? "selected" : ""}" ${clickAttr}="${r.id}">
                  <td><span class="badge ${sb}">${esc(r.status)}</span></td>
                  <td class="mono"><b>${esc(r.symbol)}</b> · ${esc(r.a)}~${esc(r.b)}</td>
                  <td class="num">${fmtNum(r.mid, 2)}</td>
                  <td class="num">${fmtNum(r.center, 2)}</td>
                  <td class="num">${fmtSigned(r.dev, 2)}</td>
                  <td class="num">${r.cross != null ? fmtNum(r.cross + r.fee_rt, 2) : "—"}</td>
                  <td class="num ${r.net_edge != null && r.net_edge >= 15 ? "pos" : ""}">${fmtSigned(r.net_edge, 2)}</td>
                  <td>${esc(r.direction)}</td>
                  <td class="num ${r.age_a < 0 || r.age_a > 5000 ? "neg" : ""}">${r.age_a}</td>
                  <td class="num ${r.age_b < 0 || r.age_b > 5000 ? "neg" : ""}">${r.age_b}</td>
                </tr>`;
              }).join("")}
            </tbody>
          </table>
        </div>
      </div>`;
  }

  // ========== VARIANT A: 4-Page Workspace + Right Tuning Drawer ==========
  function renderVariantA(app) {
    const page = S.a.page;
    const det = getDetail(S.selectedPair, S.presetKey);
    const defDet = getDetail(S.selectedPair, "default");

    let body = "";
    if (page === "ranking") body = renderRankingTable(D.ranking);
    else if (page === "live") body = renderLiveTable("data-open-a-live");
    else if (page === "health") body = renderHealthContent();
    else if (page === "rerun") body = renderRerunContent();
    else if (page === "detail") {
      const backLbl = S.a.backPage === "live" ? "← 返回近实时监控" : "← 返回回测排行";
      if (!det) {
        body = `<div style="margin-bottom:10px;"><button class="btn" id="a-back">${backLbl}</button></div>` + renderFallbackNotice(S.selectedPair);
      } else {
        const sm = det.summary;
        const dm = defDet.summary;
        const L = S.a.layers;
        body = `
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
              <button class="btn" id="a-back">${backLbl}</button>
              <b style="font-size:15px;" class="mono">${esc(S.selectedPair)}</b>
              <span class="badge badge-blue">${esc(det.preset.label)}</span>
              <span class="badge badge-amber">样本内 · 不计资金费</span>
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              <select class="btn" id="a-pair-switch">
                ${META.detail_ids.map(id => `<option value="${id}" ${id === S.selectedPair ? "selected" : ""}>${esc(id)}</option>`).join("")}
              </select>
              <button class="btn" id="a-toggle-drawer">${S.a.drawerOpen ? "收起右侧调参抽屉 ▸" : "◂ 展开右侧调参抽屉"}</button>
            </div>
          </div>

          <div class="kpi-strip">
            <div class="kpi-box"><div class="kpi-label">日均收益 ($/天)</div><div class="kpi-val ${sm.usd_day >= 0 ? "pos" : "neg"}">${fmtSigned(sm.usd_day, 1)}</div></div>
            <div class="kpi-box"><div class="kpi-label">总盈亏 ($)</div><div class="kpi-val ${sm.usd >= 0 ? "pos" : "neg"}">${fmtSigned(sm.usd, 2)}</div></div>
            <div class="kpi-box"><div class="kpi-label">回合数 / 胜率</div><div class="kpi-val">${sm.rounds} / ${sm.win_rate}%</div></div>
            <div class="kpi-box"><div class="kpi-label">最差单笔 ($)</div><div class="kpi-val neg">${fmtSigned(sm.worst_usd, 2)}</div></div>
            <div class="kpi-box"><div class="kpi-label">均持仓 / 成本</div><div class="kpi-val">${sm.hold_min}m / ${fmtNum(sm.cross + sm.fee_rt, 1)}bp</div></div>
            <div class="kpi-box"><div class="kpi-label">出场构成</div><div class="kpi-val" style="font-size:12px;">${Object.entries(sm.exits).map(([k, v]) => `${k}:${v}`).join(" · ") || "—"}</div></div>
          </div>

          <div class="a-detail-grid ${S.a.drawerOpen ? "" : "drawer-closed"}">
            <div style="min-width:0;display:flex;flex-direction:column;gap:10px;">
              <div class="chart-shell" id="a-charts">
                ${renderChartToolbar(det, `
                  <label><input type="checkbox" data-alayer="mid" ${L.mid ? "checked" : ""}> mid</label>
                  <label><input type="checkbox" data-alayer="center" ${L.center ? "checked" : ""}> 中枢</label>
                  <label><input type="checkbox" data-alayer="sellBuy" ${L.sellBuy ? "checked" : ""}> 卖/买可成交</label>
                  <label><input type="checkbox" data-alayer="band" ${L.band ? "checked" : ""}> 阈值带</label>
                  <label><input type="checkbox" data-alayer="markers" ${L.markers ? "checked" : ""}> 进出场标记</label>
                `)}
                <div class="pane-wrap"><span class="pane-title">价差 &amp; 中枢 &amp; 可成交双轨 &amp; 入场阈值带 (bp)</span><canvas class="uplot-sim"></canvas></div>
                <div class="pane-wrap"><span class="pane-title">吃盘口成本 (bp) &amp; 累计已实现盈亏 ($)</span><canvas class="uplot-sim"></canvas></div>
              </div>
              <div class="card" style="overflow:hidden;">
                <div style="padding:8px 12px;border-bottom:1px solid var(--border);font-weight:700;">回合明细（点击任意一行聚焦图表）</div>
                ${renderRoundsTable(det.rounds)}
              </div>
            </div>

            ${S.a.drawerOpen ? `
              <aside class="card" style="padding:12px;position:sticky;top:12px;">
                <div style="font-weight:700;margin-bottom:8px;">单配对调参抽屉（切换即调用真实 sim 预计算）</div>
                ${META.presets.map(pr => `
                  <button class="preset-card ${S.presetKey === pr.key ? "active" : ""}" data-preset="${pr.key}">
                    <div style="font-weight:600;font-size:12px;">${esc(pr.label)}</div>
                    <div class="muted" style="font-size:11px;">entry=${pr.entry}bp · window=${pr.window}s · stop=${pr.stop_bps}bp · max_hold=${pr.max_hold}s</div>
                  </button>`).join("")}
                <div style="margin-top:10px;padding:8px;background:var(--surface-2);border-radius:6px;font-size:12px;">
                  <div><b>相对默认参数变化：</b></div>
                  <div class="mono" style="margin-top:4px;">
                    $/天: ${fmtSigned(sm.usd_day - dm.usd_day, 1)}<br>
                    回合: ${sm.rounds - dm.rounds >= 0 ? "+" : ""}${sm.rounds - dm.rounds}<br>
                    胜率: ${fmtSigned(sm.win_rate - dm.win_rate, 1)}%
                  </div>
                </div>
                <div class="badge badge-amber" style="margin-top:10px;white-space:normal;border-radius:6px;padding:6px 8px;">
                  注意：改参数仅算当前单一配对（样本内），且未计资金费。
                </div>
                <button class="btn btn-primary" id="a-to-rerun" style="width:100%;margin-top:10px;">带当前参数去全量重跑 →</button>
              </aside>` : ""}
          </div>`;
      }
    }

    app.innerHTML = `
      <header class="a-header">
        <div class="a-brand"><span>跨所价差回归</span><span class="badge badge-gray">变体 A · 四页工作台</span></div>
        <nav class="a-tabs">
          <button class="a-tab ${page === "ranking" || (page === "detail" && S.a.backPage === "ranking") ? "active" : ""}" data-apage="ranking">回测排行</button>
          <button class="a-tab ${page === "live" || (page === "detail" && S.a.backPage === "live") ? "active" : ""}" data-apage="live">近实时监控</button>
          <button class="a-tab ${page === "health" ? "active" : ""}" data-apage="health">采集健康</button>
          <button class="a-tab ${page === "rerun" ? "active" : ""}" data-apage="rerun">全量重跑</button>
        </nav>
        <div class="muted" style="font-size:11.5px;">127.0.0.1:8765 · 只读</div>
      </header>
      <main class="a-main">${body}</main>`;

    // Bind A events
    app.querySelectorAll("[data-apage]").forEach(b => b.onclick = () => { S.a.page = b.dataset.apage; render(); });
    app.querySelectorAll("[data-open-a-detail]").forEach(tr => tr.onclick = () => {
      S.a.backPage = "ranking"; selectPair(tr.dataset.openADetail); S.a.page = "detail"; render();
    });
    app.querySelectorAll("[data-open-a-live]").forEach(tr => tr.onclick = () => {
      S.a.backPage = "live"; selectPair(tr.dataset.openALive); S.a.page = "detail"; render();
    });
    const backBtn = app.querySelector("#a-back");
    if (backBtn) backBtn.onclick = () => { S.a.page = S.a.backPage; render(); };
    const srch = app.querySelector("#a-search");
    if (srch) srch.oninput = e => { S.a.search = e.target.value; render(); };
    const srt = app.querySelector("#a-sort");
    if (srt) srt.onchange = e => { S.a.sortKey = e.target.value; render(); };
    const drw = app.querySelector("#a-toggle-drawer");
    if (drw) drw.onclick = () => { S.a.drawerOpen = !S.a.drawerOpen; render(); };
    const psw = app.querySelector("#a-pair-switch");
    if (psw) psw.onchange = e => { selectPair(e.target.value); render(); };
    const toRr = app.querySelector("#a-to-rerun");
    if (toRr) toRr.onclick = () => { S.a.page = "rerun"; render(); };
    app.querySelectorAll("[data-alayer]").forEach(cb => cb.onchange = e => {
      S.a.layers[cb.dataset.alayer] = e.target.checked; render();
    });

    if (page === "detail" && det) {
      const s = det.series;
      const L = S.a.layers;
      const p1Series = [];
      if (L.band) p1Series.push({ type: "band", lo: s.band_lo, hi: s.band_hi });
      if (L.sellBuy) {
        p1Series.push({ type: "line", vals: s.sell, color: "#0891b2", width: 1 });
        p1Series.push({ type: "line", vals: s.buy, color: "#e11d48", width: 1 });
      }
      if (L.center) p1Series.push({ type: "line", vals: s.center, color: "#d97706", width: 1.5, dash: [5, 4] });
      if (L.mid) p1Series.push({ type: "line", vals: s.mid, color: "#2563eb", width: 1.6 });

      drawLinkedPanes("a-charts", det, [
        { height: 320, series: p1Series, markers: L.markers, zeroed: false },
        {
          height: 125, includeZero: true,
          series: [
            { type: "line", vals: s.cross, color: "#64748b", width: 1.1 },
            { type: "line", vals: s.cum_usd, color: "#16a34a", width: 1.7 },
          ],
        },
      ]);
    }
  }

  // ========== VARIANT B: 3-Column Quant Terminal + Deviation-Zeroed 3-Pane Chart ==========
  function renderVariantB(app) {
    const rail = S.b.rail;
    const det = getDetail(S.selectedPair, S.presetKey);
    const live = getLiveMap();

    let rightPane = "";
    if (rail === "health") {
      rightPane = `<div style="padding:14px;">${renderHealthContent()}</div>`;
    } else if (rail === "rerun") {
      rightPane = `<div style="padding:14px;">${renderRerunContent()}</div>`;
    } else {
      const q = (S.b.search || "").trim().toUpperCase();
      const masterRows = D.ranking.filter(r => !q || r.id.toUpperCase().includes(q) || r.symbol.toUpperCase().includes(q));
      const curLive = live.map[S.selectedPair];
      let detailHtml = "";
      if (!det) {
        detailHtml = renderFallbackNotice(S.selectedPair);
      } else {
        const sm = det.summary;
        const L = S.b.layers;
        let bottomContent = "";
        if (S.b.bottomTab === "rounds") bottomContent = renderRoundsTable(det.rounds);
        else if (S.b.bottomTab === "books") {
          bottomContent = curLive ? `
            <div style="padding:10px;display:grid;grid-template-columns:repeat(4,1fr);gap:10px;font-size:12px;">
              <div><div class="muted">A 腿 (${esc(curLive.a)})</div><div class="mono">bid ${curLive.bid_a ?? "—"} / ask ${curLive.ask_a ?? "—"}<br>age ${curLive.age_a} ms</div></div>
              <div><div class="muted">B 腿 (${esc(curLive.b)})</div><div class="mono">bid ${curLive.bid_b ?? "—"} / ask ${curLive.ask_b ?? "—"}<br>age ${curLive.age_b} ms</div></div>
              <div><div class="muted">实时偏离 / 中枢</div><div class="mono">${fmtSigned(curLive.dev, 2)} bp / ${fmtNum(curLive.center, 2)} bp</div></div>
              <div><div class="muted">扣费净偏离 / 状态</div><div class="mono">${fmtSigned(curLive.net_edge, 2)} bp (${esc(curLive.status)})</div></div>
            </div>` : `<div class="muted" style="padding:10px;">无实时盘口</div>`;
        } else {
          bottomContent = `<div style="padding:10px;"><div class="log-box" style="height:130px;">${S.rerun.logs.map(l => `<div>${esc(l)}</div>`).join("")}</div></div>`;
        }

        detailHtml = `
          <div class="b-param-bar">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <b class="mono">${esc(S.selectedPair)}</b>
              <span class="badge ${sm.usd_day >= 0 ? "badge-green" : "badge-red"} mono">${fmtSigned(sm.usd_day, 1)} $/天 · ${sm.rounds}回合 · 胜率${sm.win_rate}%</span>
              <span class="badge badge-amber">样本内</span>
            </div>
            <div style="display:flex;gap:4px;align-items:center;flex-wrap:wrap;">
              ${META.presets.map(pr => `<button class="btn btn-sm ${S.presetKey === pr.key ? "active" : ""}" data-preset="${pr.key}">${esc(pr.key === "default" ? "默认15bp" : pr.key === "entry25" ? "25bp" : pr.key === "win1h" ? "1h中枢" : "紧止损")}</button>`).join("")}
              <button class="btn btn-sm btn-primary" id="b-quick-run">${S.rerun.status === "running" ? "重跑中..." : "▶ 重跑全量"}</button>
              <button class="btn btn-sm" id="btn-replay">${S.replayTimer ? "⏸ SSE回放" : "▶ 模拟10s推送"}</button>
            </div>
          </div>

          <div class="chart-shell" id="b-charts">
            ${renderChartToolbar(det, `
              <label><input type="checkbox" data-blayer="sellBuy" ${L.sellBuy ? "checked" : ""}> 可成交双轨</label>
              <label><input type="checkbox" data-blayer="band" ${L.band ? "checked" : ""}> 入场阈值带</label>
              <label><input type="checkbox" data-blayer="markers" ${L.markers ? "checked" : ""}> 进出场标记</label>
            `)}
            <div class="pane-wrap"><span class="pane-title">Pane 1 · 绝对价差 &amp; 中枢 &amp; 可成交双轨 (bp)</span><canvas class="uplot-sim"></canvas></div>
            <div class="pane-wrap"><span class="pane-title">Pane 2 · 偏离归零视图 (mid - 中枢，0 线为中枢，对称阈值带 + 进出场标记)</span><canvas class="uplot-sim"></canvas></div>
            <div class="pane-wrap"><span class="pane-title">Pane 3 · 单回合盈亏柱 &amp; 累计 PnL ($)</span><canvas class="uplot-sim"></canvas></div>
          </div>

          <div class="card" style="overflow:hidden;">
            <div style="display:flex;gap:4px;padding:6px 10px;border-bottom:1px solid var(--border);background:var(--surface-2);">
              <button class="btn btn-sm ${S.b.bottomTab === "rounds" ? "active" : ""}" data-btab="rounds">回合明细 (${det.rounds.length})</button>
              <button class="btn btn-sm ${S.b.bottomTab === "books" ? "active" : ""}" data-btab="books">实时两腿盘口</button>
              <button class="btn btn-sm ${S.b.bottomTab === "logs" ? "active" : ""}" data-btab="logs">重跑进度 (${S.rerun.status})</button>
            </div>
            ${bottomContent}
          </div>`;
      }

      rightPane = `
        <div class="b-workspace">
          <aside class="b-master">
            <div style="padding:8px;border-bottom:1px solid var(--border);display:flex;flex-direction:column;gap:6px;">
              <div style="display:flex;gap:4px;">
                <button class="btn btn-sm ${S.b.masterTab === "ranking" ? "active" : ""}" style="flex:1;" data-bmaster="ranking">回测排行</button>
                <button class="btn btn-sm ${S.b.masterTab === "live" ? "active" : ""}" style="flex:1;" data-bmaster="live">近实时 (frame ${S.replayIdx + 1})</button>
              </div>
              <input class="btn btn-sm" id="b-search" placeholder="过滤配对 (↑/↓ 切换)" value="${esc(S.b.search)}">
            </div>
            <div class="b-master-list">
              ${masterRows.map(r => {
                const lv = live.map[r.id];
                const rightBadge = S.b.masterTab === "ranking"
                  ? `<span class="mono ${r.r15.usd_day >= 0 ? "pos" : "neg"}">${fmtSigned(r.r15.usd_day, 1)}$/d</span>`
                  : `<span class="badge ${lv && lv.status === "可入场" ? "badge-green" : "badge-gray"} mono">${lv && lv.net_edge != null ? fmtSigned(lv.net_edge, 1) + "bp" : "—"}</span>`;
                return `<div class="b-pair-item ${S.selectedPair === r.id ? "active" : ""}" data-bpick="${r.id}">
                  <div style="min-width:0;">
                    <div style="font-weight:700;font-size:12px;">${esc(r.symbol)} ${r.has_detail ? `<span class="badge badge-blue" style="font-size:10px;">曲线</span>` : ""}</div>
                    <div class="mono muted" style="font-size:11px;overflow:hidden;text-overflow:ellipsis;">${esc(r.a)}~${esc(r.b)}</div>
                  </div>
                  <div style="text-align:right;font-size:11.5px;">${rightBadge}<div class="muted mono" style="font-size:10px;">${r.r15.rounds}笔</div></div>
                </div>`;
              }).join("")}
            </div>
          </aside>
          <section class="b-detail">${detailHtml}</section>
        </div>`;
    }

    app.innerHTML = `
      <div class="b-shell">
        <nav class="b-rail">
          <div style="font-size:10px;color:#64748b;margin-bottom:4px;">变体 B</div>
          <button class="b-rail-btn ${rail === "terminal" ? "active" : ""}" data-brail="terminal">研究台</button>
          <button class="b-rail-btn ${rail === "health" ? "active" : ""}" data-brail="health">采集健康</button>
          <button class="b-rail-btn ${rail === "rerun" ? "active" : ""}" data-brail="rerun">重跑队列</button>
        </nav>
        <div style="min-width:0;">${rightPane}</div>
      </div>`;

    app.querySelectorAll("[data-brail]").forEach(b => b.onclick = () => { S.b.rail = b.dataset.brail; render(); });
    app.querySelectorAll("[data-bmaster]").forEach(b => b.onclick = () => { S.b.masterTab = b.dataset.bmaster; render(); });
    app.querySelectorAll("[data-bpick]").forEach(el => el.onclick = () => { selectPair(el.dataset.bpick); render(); });
    app.querySelectorAll("[data-btab]").forEach(b => b.onclick = () => { S.b.bottomTab = b.dataset.btab; render(); });
    app.querySelectorAll("[data-blayer]").forEach(cb => cb.onchange = e => { S.b.layers[cb.dataset.blayer] = e.target.checked; render(); });
    const bs = app.querySelector("#b-search");
    if (bs) bs.oninput = e => { S.b.search = e.target.value; render(); };
    const bq = app.querySelector("#b-quick-run");
    if (bq) bq.onclick = () => { startRerunStub(); S.b.bottomTab = "logs"; };

    if (rail === "terminal" && det) {
      const s = det.series;
      const L = S.b.layers;
      const p1 = [
        { type: "line", vals: s.center, color: "#d97706", width: 1.4, dash: [4, 4] },
        { type: "line", vals: s.mid, color: "#2563eb", width: 1.5 },
      ];
      if (L.sellBuy) {
        p1.push({ type: "line", vals: s.sell, color: "#0891b2", width: 1 });
        p1.push({ type: "line", vals: s.buy, color: "#e11d48", width: 1 });
      }
      const p2 = [
        { type: "line", vals: s.dev, color: "#111827", width: 1.6 },
      ];
      if (L.band) {
        p2.unshift({ type: "band", lo: s.dev_band.map(v => -v), hi: s.dev_band });
      }
      if (L.sellBuy) {
        p2.push({ type: "line", vals: s.dev_sell, color: "#0891b2", width: 1 });
        p2.push({ type: "line", vals: s.dev_buy, color: "#e11d48", width: 1 });
      }
      drawLinkedPanes("b-charts", det, [
        { height: 165, series: p1, markers: false },
        { height: 220, series: p2, markers: L.markers, zeroed: true, zeroLine: true, includeZero: true },
        { height: 115, series: [{ type: "line", vals: s.cum_usd, color: "#16a34a", width: 1.7 }], roundBars: true, includeZero: true, zeroLine: true },
      ]);
    }
  }

  // ========== VARIANT C: Single-Page Console + Collapsible Bottom Workbench ==========
  function renderVariantC(app) {
    const h = D.health;
    const live = getLiveMap();
    let mainHtml = "";

    if (S.c.view === "console") {
      // Unified Backtest + Live Table
      const q = (S.c.search || "").trim().toUpperCase();
      let combined = D.ranking.map(r => ({ ...r, lv: live.map[r.id] }));
      if (q) combined = combined.filter(r => r.id.toUpperCase().includes(q) || r.symbol.toUpperCase().includes(q));
      if (S.c.sortMode === "entry_only") combined = combined.filter(r => r.lv && r.lv.status === "可入场");
      if (S.c.sortMode === "live_edge" || S.c.sortMode === "entry_only") {
        combined.sort((a, b) => ((b.lv && b.lv.net_edge) || -999) - ((a.lv && a.lv.net_edge) || -999));
      } else {
        combined.sort((a, b) => b.r15.usd_day - a.r15.usd_day);
      }

      mainHtml = `
        <div class="c-sentinel">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
            <div class="c-pills">
              <b style="font-size:12px;">采集健康哨兵 (${esc(h.today)} · 总覆盖 ${h.overall_cov}%)：</b>
              ${h.venues.map(v => {
                const dotCls = v.cov >= 98 ? "dot-green" : v.cov >= 90 ? "dot-amber" : "dot-red";
                return `<button class="c-venue-pill ${S.c.healthVenue === v.venue ? "active" : ""}" data-cvenue="${esc(v.venue)}">
                  <span class="dot ${dotCls}"></span>
                  <b>${esc(v.venue)}</b>
                  <span class="mono">${v.cov}%</span>
                  <span class="muted mono">(${v.markets}市 · p95 ${v.p95 ?? "—"}ms)</span>
                </button>`;
              }).join("")}
            </div>
            <span class="muted" style="font-size:11.5px;">点击任一场所胶囊就地展开市场与小时健康明细</span>
          </div>
          ${S.c.healthVenue ? `<div style="margin-top:10px;border-top:1px solid var(--border);padding-top:10px;">${renderHealthContent(S.c.healthVenue)}</div>` : ""}
        </div>

        <div class="card" style="overflow:hidden;">
          <div style="padding:10px 12px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
              <b>统一总控台（历史回测 + 近实时偏离并排）</b>
              <button class="btn btn-sm ${S.c.sortMode === "backtest" ? "active" : ""}" data-csort="backtest">按回测 $/天</button>
              <button class="btn btn-sm ${S.c.sortMode === "live_edge" ? "active" : ""}" data-csort="live_edge">按实时净偏离</button>
              <button class="btn btn-sm ${S.c.sortMode === "entry_only" ? "active" : ""}" data-csort="entry_only">仅看可入场</button>
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              <input class="btn btn-sm" id="c-search" placeholder="筛选配对..." value="${esc(S.c.search)}" style="width:150px;">
              <span class="badge badge-gray mono">UTC ${fmtTs(live.ts)}</span>
              <button class="btn btn-sm btn-primary" id="btn-replay">${S.replayTimer ? "⏸ 暂停SSE" : "▶ 模拟10s推送"}</button>
            </div>
          </div>
          <div style="overflow-x:auto;">
            <table class="data-table">
              <thead><tr>
                <th>回归配对</th><th class="num">15bp $/天</th><th class="num">回合 / 胜率</th><th class="num">成本(bp)</th>
                <th>实时状态</th><th class="num">实时偏离</th><th class="num">扣费净偏离</th><th>方向</th><th class="num">A/B age(ms)</th><th>操作</th>
              </tr></thead>
              <tbody>
                ${combined.length ? combined.map(r => {
                  const lv = r.lv || {};
                  const wr = r.r15.rounds ? Math.round(r.r15.wins / r.r15.rounds * 100) : 0;
                  const sb = lv.status === "可入场" ? "badge-green" : lv.status === "观察中" ? "badge-blue" : "badge-red";
                  return `<tr class="clickable ${S.selectedPair === r.id ? "selected" : ""}" data-cdeep="${r.id}">
                    <td class="mono"><b>${esc(r.symbol)}</b> · ${esc(r.a)}~${esc(r.b)}</td>
                    <td class="num ${r.r15.usd_day >= 0 ? "pos" : "neg"}">${fmtSigned(r.r15.usd_day, 1)}</td>
                    <td class="num">${r.r15.rounds} / ${wr}%</td>
                    <td class="num">${fmtNum(r.cross + r.fee_rt, 1)}</td>
                    <td><span class="badge ${sb}">${esc(lv.status || "—")}</span></td>
                    <td class="num">${fmtSigned(lv.dev, 2)}</td>
                    <td class="num ${lv.net_edge != null && lv.net_edge >= 15 ? "pos" : ""}">${fmtSigned(lv.net_edge, 2)}</td>
                    <td>${esc(lv.direction || "—")}</td>
                    <td class="num">${lv.age_a ?? "—"} / ${lv.age_b ?? "—"}</td>
                    <td>${r.has_detail ? `<span class="badge badge-blue">深挖 →</span>` : `<span class="muted">汇总</span>`}</td>
                  </tr>`;
                }).join("") : `<tr><td colspan="10" class="muted" style="text-align:center;padding:18px;">当前时刻无净偏离 ≥ 15bp 的可入场回归配对（可点「按实时净偏离」查看全部）。</td></tr>`}
              </tbody>
            </table>
          </div>
        </div>`;
    } else {
      // Deep-dive view
      const det = getDetail(S.selectedPair, S.presetKey);
      const defDet = getDetail(S.selectedPair, "default");
      if (!det) {
        mainHtml = `<div><button class="btn" id="c-back">← 返回总控台</button></div>` + renderFallbackNotice(S.selectedPair);
      } else {
        const sm = det.summary;
        const dm = defDet.summary;
        const L = S.c.layers;
        mainHtml = `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <button class="btn" id="c-back">← 返回总控台</button>
              <b class="mono" style="font-size:15px;">${esc(S.selectedPair)}</b>
              <select class="btn btn-sm" id="c-pair-switch">
                ${META.detail_ids.map(id => `<option value="${id}" ${id === S.selectedPair ? "selected" : ""}>${esc(id)}</option>`).join("")}
              </select>
              <span class="badge badge-amber">样本内 · 不计资金费</span>
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              <button class="btn btn-sm ${!S.c.zeroed ? "active" : ""}" data-czero="0">绝对价差</button>
              <button class="btn btn-sm ${S.c.zeroed ? "active" : ""}" data-czero="1">偏离归零</button>
              <button class="btn btn-sm ${L.sellBuy ? "active" : ""}" data-clayer="sellBuy">可成交双轨 (${L.sellBuy ? "开" : "关"})</button>
              <button class="btn btn-sm ${L.band ? "active" : ""}" data-clayer="band">阈值带 (${L.band ? "开" : "关"})</button>
              <button class="btn btn-sm ${L.markers ? "active" : ""}" data-clayer="markers">标记 (${L.markers ? "开" : "关"})</button>
            </div>
          </div>

          <div class="chart-shell" id="c-charts">
            ${renderChartToolbar(det, `<span class="badge badge-blue">${esc(det.preset.label)}</span>`)}
            <div class="pane-wrap"><span class="pane-title">${S.c.zeroed ? "偏离归零单主图 (mid - 中枢，可选叠可成交双轨)" : "绝对价差单主图 (mid & 中枢，可选叠可成交双轨)"}</span><canvas class="uplot-sim"></canvas></div>
          </div>

          <div class="c-two-col">
            <div class="card" style="overflow:hidden;">
              <div style="padding:8px 12px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;">
                <b>回合明细</b>
                <span class="mono muted" style="font-size:11.5px;">${Object.entries(sm.exits).map(([k, v]) => `${k}:${v}`).join(" · ") || "—"}</span>
              </div>
              ${renderRoundsTable(det.rounds)}
            </div>
            <div class="card" style="padding:12px;">
              <div style="font-weight:700;margin-bottom:8px;">默认参数 vs 当前试算 Diff（仅本配对）</div>
              <table class="data-table">
                <thead><tr><th>指标</th><th class="num">默认(15bp)</th><th class="num">当前试算</th><th class="num">差值</th></tr></thead>
                <tbody>
                  <tr><td>日均 ($/天)</td><td class="num">${fmtNum(dm.usd_day, 1)}</td><td class="num">${fmtNum(sm.usd_day, 1)}</td><td class="num">${fmtSigned(sm.usd_day - dm.usd_day, 1)}</td></tr>
                  <tr><td>总盈亏 ($)</td><td class="num">${fmtNum(dm.usd, 2)}</td><td class="num">${fmtNum(sm.usd, 2)}</td><td class="num">${fmtSigned(sm.usd - dm.usd, 2)}</td></tr>
                  <tr><td>回合数</td><td class="num">${dm.rounds}</td><td class="num">${sm.rounds}</td><td class="num">${sm.rounds - dm.rounds >= 0 ? "+" : ""}${sm.rounds - dm.rounds}</td></tr>
                  <tr><td>胜率 (%)</td><td class="num">${dm.win_rate}%</td><td class="num">${sm.win_rate}%</td><td class="num">${fmtSigned(sm.win_rate - dm.win_rate, 1)}%</td></tr>
                  <tr><td>最差单笔 ($)</td><td class="num">${fmtNum(dm.worst_usd, 2)}</td><td class="num">${fmtNum(sm.worst_usd, 2)}</td><td class="num">${fmtSigned(sm.worst_usd - dm.worst_usd, 2)}</td></tr>
                  <tr><td>均持仓 (分)</td><td class="num">${dm.hold_min}</td><td class="num">${sm.hold_min}</td><td class="num">${fmtSigned(sm.hold_min - dm.hold_min, 1)}</td></tr>
                </tbody>
              </table>
              <div style="margin-top:8px;font-size:11.5px;" class="muted">通过底部可收起工作台切换预设参数或发起全量重跑。</div>
            </div>
          </div>`;
      }
    }

    // Bottom collapsible two-tab workbench
    const dockBody = S.c.dockOpen ? `
      <div class="c-dock-body">
        <div style="display:flex;gap:6px;margin-bottom:8px;">
          <button class="btn btn-sm ${S.c.dockTab === "tune" ? "active" : ""}" data-cdocktab="tune">单配对试算预设</button>
          <button class="btn btn-sm ${S.c.dockTab === "rerun" ? "active" : ""}" data-cdocktab="rerun">全量重跑 (桩)</button>
        </div>
        ${S.c.dockTab === "tune" ? `
          <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px;">
            ${META.presets.map(pr => `
              <button class="preset-card ${S.presetKey === pr.key ? "active" : ""}" data-preset="${pr.key}" style="margin:0;">
                <div style="font-weight:700;font-size:12px;">${esc(pr.label)}</div>
                <div class="muted" style="font-size:11px;">window=${pr.window}s · stop=${pr.stop_bps}bp · max_hold=${pr.max_hold}s</div>
              </button>`).join("")}
          </div>` : renderRerunContent()}
      </div>` : "";

    app.innerHTML = `
      <div class="c-shell" style="${S.c.dockOpen ? "padding-bottom:250px;" : "padding-bottom:46px;"}">
        ${mainHtml}
      </div>
      <div class="c-dock ${S.c.dockOpen ? "open" : ""}">
        <div class="c-dock-bar" id="c-dock-toggle">
          <div style="display:flex;gap:10px;align-items:center;">
            <b>⚙ 底部调参 &amp; 重跑工作台</b>
            <span class="badge badge-blue">${esc(S.presetKey)}</span>
            <span class="badge badge-gray">重跑: ${S.rerun.status} (${Math.round(S.rerun.progress / S.rerun.total * 100)}%)</span>
          </div>
          <span class="btn btn-sm">${S.c.dockOpen ? "收起 ▼" : "展开调参 / 重跑 ▲"}</span>
        </div>
        ${dockBody}
      </div>`;

    app.querySelectorAll("[data-cvenue]").forEach(b => b.onclick = () => {
      S.c.healthVenue = S.c.healthVenue === b.dataset.cvenue ? null : b.dataset.cvenue; render();
    });
    app.querySelectorAll("[data-csort]").forEach(b => b.onclick = () => { S.c.sortMode = b.dataset.csort; render(); });
    app.querySelectorAll("[data-cdeep]").forEach(tr => tr.onclick = () => { selectPair(tr.dataset.cdeep); S.c.view = "deep"; render(); });
    const cs = app.querySelector("#c-search");
    if (cs) cs.oninput = e => { S.c.search = e.target.value; render(); };
    const cb = app.querySelector("#c-back");
    if (cb) cb.onclick = () => { S.c.view = "console"; render(); };
    const cps = app.querySelector("#c-pair-switch");
    if (cps) cps.onchange = e => { selectPair(e.target.value); render(); };
    app.querySelectorAll("[data-czero]").forEach(b => b.onclick = () => { S.c.zeroed = b.dataset.czero === "1"; render(); });
    app.querySelectorAll("[data-clayer]").forEach(b => b.onclick = () => { S.c.layers[b.dataset.clayer] = !S.c.layers[b.dataset.clayer]; render(); });
    app.querySelector("#c-dock-toggle").onclick = () => { S.c.dockOpen = !S.c.dockOpen; render(); };
    app.querySelectorAll("[data-cdocktab]").forEach(b => b.onclick = () => { S.c.dockTab = b.dataset.cdocktab; S.c.dockOpen = true; render(); });

    if (S.c.view === "deep") {
      const det = getDetail(S.selectedPair, S.presetKey);
      if (det) {
        const s = det.series;
        const L = S.c.layers;
        const series = [];
        if (S.c.zeroed) {
          if (L.band) series.push({ type: "band", lo: s.dev_band.map(v => -v), hi: s.dev_band });
          if (L.sellBuy) {
            series.push({ type: "line", vals: s.dev_sell, color: "#0891b2", width: 1 });
            series.push({ type: "line", vals: s.dev_buy, color: "#e11d48", width: 1 });
          }
          series.push({ type: "line", vals: s.dev, color: "#111827", width: 1.6 });
          drawLinkedPanes("c-charts", det, [{ height: 390, series, markers: L.markers, zeroed: true, zeroLine: true, includeZero: true }]);
        } else {
          if (L.band) series.push({ type: "band", lo: s.band_lo, hi: s.band_hi });
          if (L.sellBuy) {
            series.push({ type: "line", vals: s.sell, color: "#0891b2", width: 1 });
            series.push({ type: "line", vals: s.buy, color: "#e11d48", width: 1 });
          }
          if (L.center) series.push({ type: "line", vals: s.center, color: "#d97706", width: 1.4, dash: [4, 4] });
          series.push({ type: "line", vals: s.mid, color: "#2563eb", width: 1.6 });
          drawLinkedPanes("c-charts", det, [{ height: 390, series, markers: L.markers, zeroed: false }]);
        }
      }
    }
  }

  // ---------- Main Render & Global Bindings ----------
  function render() {
    while (activeChartControllers.length) activeChartControllers.pop()();
    const app = document.getElementById("app");
    document.getElementById("meta-summary").textContent = `${META.generated_from} · ${D.ranking.length} 对展示`;

    // Focus preservation for text inputs
    const activeId = document.activeElement && document.activeElement.id;
    const selStart = document.activeElement && document.activeElement.selectionStart;

    if (S.variant === "A") renderVariantA(app);
    else if (S.variant === "B") renderVariantB(app);
    else renderVariantC(app);

    if (activeId) {
      const el = document.getElementById(activeId);
      if (el && (el.tagName === "INPUT" || el.tagName === "SELECT")) {
        el.focus();
        if (typeof selStart === "number" && el.setSelectionRange) {
          try { el.setSelectionRange(selStart, selStart); } catch (_) {}
        }
      }
    }

    // Bind shared event handlers
    app.querySelectorAll("[data-preset]").forEach(b => b.onclick = () => selectPreset(b.dataset.preset));
    app.querySelectorAll("[data-focus-round]").forEach(tr => tr.onclick = () => focusRound(Number(tr.dataset.focusRound)));
    app.querySelectorAll("[data-zoom]").forEach(b => b.onclick = () => zoomRange(b.dataset.zoom ? Number(b.dataset.zoom) : null));
    app.querySelectorAll("[data-pick-detail]").forEach(b => b.onclick = () => { selectPair(b.dataset.pickDetail); render(); });
    const repBtn = app.querySelector("#btn-replay");
    if (repBtn) repBtn.onclick = toggleReplay;
    const runBtn = app.querySelector("#btn-run-stub");
    if (runBtn) runBtn.onclick = startRerunStub;
    const cancelBtn = app.querySelector("#btn-cancel-stub");
    if (cancelBtn) cancelBtn.onclick = cancelRerunStub;
    app.querySelectorAll("[data-rp]").forEach(inp => inp.oninput = e => {
      S.rerun.params[inp.dataset.rp] = e.target.value;
    });

    // Update bottom switcher
    const idx = VARIANTS.findIndex(v => v.key === S.variant);
    const vInfo = VARIANTS[idx];
    document.getElementById("sw-label").textContent = `${vInfo.key} · ${vInfo.name} (${idx + 1}/${VARIANTS.length})`;
  }

  document.getElementById("sw-prev").onclick = () => {
    const i = VARIANTS.findIndex(v => v.key === S.variant);
    setVariant(VARIANTS[(i - 1 + VARIANTS.length) % VARIANTS.length].key);
  };
  document.getElementById("sw-next").onclick = () => {
    const i = VARIANTS.findIndex(v => v.key === S.variant);
    setVariant(VARIANTS[(i + 1) % VARIANTS.length].key);
  };

  window.addEventListener("keydown", e => {
    const t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      document.getElementById("sw-prev").click();
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      document.getElementById("sw-next").click();
    } else if (S.variant === "B" && S.b.rail === "terminal" && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
      e.preventDefault();
      const q = (S.b.search || "").trim().toUpperCase();
      const list = D.ranking.filter(r => !q || r.id.toUpperCase().includes(q) || r.symbol.toUpperCase().includes(q));
      if (!list.length) return;
      const cur = list.findIndex(r => r.id === S.selectedPair);
      const next = e.key === "ArrowDown" ? (cur + 1) % list.length : (cur - 1 + list.length) % list.length;
      selectPair(list[next].id);
      render();
    }
  });

  window.addEventListener("resize", () => render());
  render();
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
