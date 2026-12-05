"""Hedge-cost Stage 3 offline verification suite (read-only).

    PYTHONPATH=. uv run --no-project --with numpy --with pyyaml --with python-dotenv \
        python3 .scratch/ondo-lp-maker-build/assets/phase3/phase3.py [DAY]

Pre-registered Acceptance Gates (locked prior to running):
  - Cost Gate:   Per-$10k Ondo fill cost reduction dC >= X = $0.50 / $10k (+0.50 bps)
                 AND bootstrap 95% CI strictly > 0 (does not cross 0).
  - Reward Gate: Time-weighted 0-5 bps resting notional R(k=0) drop <= Y = 2.0%
                 (R(k=0) >= 98.0% of Baseline) AND R(k=1.0) >= 100.0%.
  - Integrity:   bad_quotes == 0, |booked - venue_pos| == 0,
                 |ledger_pnl - venue_pnl| <= $0.01, zero spurious L2/L3/HALT.
"""
from __future__ import annotations

import asyncio
import bisect
import copy
import csv
import datetime as dt
import json
import multiprocessing
import sqlite3
import sys
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
OUT_DIR = Path(__file__).resolve().parent
DAY = sys.argv[1] if len(sys.argv) > 1 else "2026-12-05"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.replay import (  # noqa: E402
    load_depth,
    load_hedge_book,
    load_trades,
    replay,
)
from entropy_arb.maker.tick_replay import (  # noqa: E402
    LatencyModel,
    load_lighter_ticks,
    load_ondo_raw,
    run_tick_replay,
)
from entropy_arb.maker.window import ET, weekend_for  # noqa: E402

RNG = np.random.default_rng(7)
B = 2000
B_BLK = 500
GATE_X_USD_PER_10K = 0.50
GATE_Y_REW_DROP_PCT = 2.0


def ci(x, stat=np.mean, n=B):
    arr = np.asarray(x, float)
    if len(arr) == 0:
        return (float("nan"),) * 3
    idx = RNG.integers(0, len(arr), (n, len(arr)))
    boots = np.array([stat(arr[i]) for i in idx])
    return float(stat(arr)), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def wmean_ci(x, w, n=B):
    arr, wt = np.asarray(x, float), np.asarray(w, float)
    if len(arr) == 0 or wt.sum() <= 0:
        return (float("nan"),) * 3
    idx = RNG.integers(0, len(arr), (n, len(arr)))
    boots = (arr[idx] * wt[idx]).sum(1) / wt[idx].sum(1)
    return float((arr * wt).sum() / wt.sum()), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def fmt(t, d=2):
    return f"{t[0]:+.{d}f} [{t[1]:+.{d}f}, {t[2]:+.{d}f}]"


def fmt_u(t, d=2):
    return f"{t[0]:.{d}f} [{t[1]:.{d}f}, {t[2]:.{d}f}]"


out: List[str] = []
P = out.append

P(f"# 对冲成本 阶段 3 离线验证原始输出（{DAY}，只读）")
P("")
P("## 0. 事先登记的验收门槛（Pre-Registered Acceptance Gates）")
P(f"- 成本门槛：每 $10k Ondo 成交总成本下降 ΔC >= **${GATE_X_USD_PER_10K:.2f}/$10k**（+0.50 bps），且 bootstrap 95% CI 下界 > 0（不跨 0）。")
P(f"- 奖励门槛：0–5 bps 时间加权挂单名义额（k=0）下降 <= **{GATE_Y_REW_DROP_PCT:.1f}%**（即 `R(k=0) >= 98.0%`），且 `R(k=1.0) >= 100.0%`。")
P("- 账务与风控门槛：`bad_quotes == 0`、`|booked - venue_pos| == 0`、`|ledger_pnl - venue_pnl| <= $0.01`、零误触发 L2/L3/HALT。")

# ---------------------------------------------------------------- Suite 1: Raw-frame latency-modeled Core replay
P("")
P("## 1. 套件一：阶段 0 毫秒原始帧 × 同一套 Core 带延迟模型回放（样本内 50% 调参 vs 样本外 50% 检验）")

raw_ondo_path = ROOT / f"logs/ticks/{DAY}/ondo.raw.tsv.gz"
raw_lighter_path = ROOT / f"logs/ticks/{DAY}/lighter.SNDK.csv"
all_ondo_books, all_ondo_trades = load_ondo_raw(raw_ondo_path)
all_lt_ticks = load_lighter_ticks(raw_lighter_path)
print(
    f"[phase3] loaded raw: {len(all_ondo_books)} ondo books, {len(all_ondo_trades)} trades, {len(all_lt_ticks[0])} lighter ticks",
    file=sys.stderr,
    flush=True,
)

lo_t = max(all_ondo_books[0][0], all_lt_ticks[0][0]) + 1.0
hi_t = min(all_ondo_books[-1][0], all_lt_ticks[0][-1]) - 5.0
mid_t = (lo_t + hi_t) / 2.0
P(f"- 覆盖区间：`[{lo_t:.1f}, {hi_t:.1f}]`（总跨度 {(hi_t - lo_t)/60:.1f} min；"
  f"样本内 Tune `{(mid_t - lo_t)/60:.1f} min`，样本外 OOS `{(hi_t - mid_t)/60:.1f} min`）；"
  f"Ondo 深度帧 {len(all_ondo_books)}、Ondo 成交 {len(all_ondo_trades)}、Lighter tick {len(all_lt_ticks[0])}。")

base_cfg, base_hash = load_maker_config(str(ROOT / "live/config-maker.yaml"))


def make_cfg(
    *,
    direct_push: bool,
    proxy: str,
    fair_center: bool,
    fair_source: str = "mid",
    gc: float = 1.0,
    gp: float = 2.0,
    band_usd: float = 0.0,
    alarm_usd: Optional[float] = None,
) -> Tuple[Dict[str, Any], str]:
    c = copy.deepcopy(base_cfg)
    c["maker"]["ledger"] = ":memory:"
    c["quote"]["fair_center"] = fair_center
    c["quote"]["fair_source"] = fair_source
    c["quote"]["guard_cancel_bps"] = gc
    c["quote"]["guard_place_bps"] = gp
    c["hedge"]["direct_push_hedge"] = direct_push
    c["hedge"]["proxy"] = proxy
    c["hedge"]["band_usd"] = band_usd
    if alarm_usd is not None:
        c["risk"]["unhedged_alarm_usd"] = alarm_usd
    return c, base_hash


POLICIES = [
    ("Baseline", dict(direct_push=False, proxy="", fair_center=False, gc=1.0, gp=2.0), False),
    ("Group A (FastLat+Proxy)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=False, gc=1.0, gp=2.0), True),
    ("Group B1 (FV-mid 1.0/2.0)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=True, fair_source="mid", gc=1.0, gp=2.0), True),
    ("Group B2 (FV-mid 1.5/2.5)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=True, fair_source="mid", gc=1.5, gp=2.5), True),
    ("Group B3 (FV-mic 1.0/2.0)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=True, fair_source="microprice", gc=1.0, gp=2.0), True),
    ("Group B4 (FV-mic 1.5/2.5)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=True, fair_source="microprice", gc=1.5, gp=2.5), True),
    ("Group C1 (B1 + band $25)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=True, fair_source="mid", gc=1.0, gp=2.0, band_usd=25.0, alarm_usd=100.0), True),
    ("Group C2 (B1 + band $40)", dict(direct_push=True, proxy="http://127.0.0.1:7898", fair_center=True, fair_source="mid", gc=1.0, gp=2.0, band_usd=40.0, alarm_usd=100.0), True),
]


def _run_s1_policy(args: Tuple[int, float, float]):
    idx, t_a, t_b = args
    pname, kw, urgent = POLICIES[idx]
    cfg, chash = make_cfg(**kw)
    lat = LatencyModel.for_cfg(cfg, urgent_wake=urgent)
    rep = asyncio.run(run_tick_replay(
        pname, cfg, chash, all_ondo_books, all_ondo_trades, all_lt_ticks, lat, t_min=t_a, t_max=t_b,
    ))
    return idx, rep


def run_suite1_window(label: str, t_a: float, t_b: float):
    P("")
    P(f"### 1.{label}（`[{t_a:.1f}, {t_b:.1f}]`，{(t_b - t_a)/60:.1f} min）")
    ctx = multiprocessing.get_context("fork")
    with ProcessPoolExecutor(max_workers=len(POLICIES), mp_context=ctx) as ex:
        res = list(ex.map(_run_s1_policy, [(i, t_a, t_b) for i in range(len(POLICIES))]))
    res.sort(key=lambda x: x[0])
    reps = [r for _, r in res]
    print(f"[phase3] finished Suite 1.{label}: fills={[r.fills for r in reps]}", file=sys.stderr, flush=True)
    b_rep = reps[0]
    nb = min(len(r.block_tot) for r in reps)
    valid_idx = np.array([i for i in range(nb) if b_rep.block_tot[i] > 60.0])
    blk_picks = RNG.integers(0, len(valid_idx), (B_BLK, len(valid_idx)))

    P("| 策略 | 成交/对冲 | 名义额$ | 净损益$ | $/10k成本 | edge | latency | exec | fee | R(k=0) [95% CI] | R(k=1.0) [95% CI] | bad | <1bp% | int-push p50 | TOT p50 | 对账差$ | L2+ |")
    P("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    b_loss = max(1e-9, -b_rep.net_pnl)
    gate_notes = []
    exp_notes = []
    for r in reps:
        r_ci = {}
        r_pts = {}
        for k in (0.0, 1.0):
            arr = np.array(r.block_rew[k])[valid_idx]
            barr = np.array(b_rep.block_rew[k])[valid_idx]
            pt = arr.sum() / barr.sum() * 100.0 if barr.sum() > 0 else 0.0
            boots = arr[blk_picks].sum(1) / barr[blk_picks].sum(1) * 100.0
            r_pts[k] = pt
            r_ci[k] = f"{pt:5.1f}% [{np.percentile(boots,2.5):5.1f},{np.percentile(boots,97.5):5.1f}]"
        if r.is_fills:
            w = np.array([f["w"] for f in r.is_fills])
            ed = np.average([f["edge"] for f in r.is_fills], weights=w)
            la = np.average([f["latency"] for f in r.is_fills], weights=w)
            ex_c = np.average([f["execution"] for f in r.is_fills], weights=w)
            fe = np.average([f["fee"] for f in r.is_fills], weights=w)
        else:
            ed = la = ex_c = fe = 0.0
        ip50 = np.median(r.lat_int_push) * 1000 if r.lat_int_push else 0.0
        tp50 = np.median(r.lat_tot) * 1000 if r.lat_tot else 0.0
        st1 = r.stale_lt_1bp_sec / max(1e-9, r.total_side_sec) * 100.0
        P(f"| {r.name} | {r.fills}/{r.hedges} | {r.ondo_notional:6.1f} | {r.net_pnl:+.4f} | "
          f"{r.cost_per_10k:+6.2f} | {ed:+5.2f} | {la:+5.2f} | {ex_c:+5.2f} | {fe:+5.2f} | "
          f"{r_ci[0.0]} | {r_ci[1.0]} | {r.bad_quotes} | {st1:4.2f}% | "
          f"{ip50:5.1f}ms | {tp50:5.1f}ms | {r.reconcile_err:.2e} | {r.risk_l2_plus} |")
        if r is not b_rep:
            dc = b_rep.cost_per_10k - r.cost_per_10k
            rew_ok = (r_pts[0.0] >= 100.0 - GATE_Y_REW_DROP_PCT) and (r_pts[1.0] >= 100.0)
            int_ok = (r.bad_quotes == 0) and (r.reconcile_err <= 0.01) and (r.risk_l2_plus == 0)
            gate_notes.append(
                f"{r.name}: ΔC={dc:+.2f}$/10k, Rew={'PASS' if rew_ok else 'FAIL'}({r_pts[0.0]:.1f}%/{r_pts[1.0]:.1f}%), "
                f"Int={'PASS' if int_ok else 'FAIL'}"
            )
            r_loss = -r.net_pnl
            loss_red = (b_loss - r_loss) / b_loss * 100.0
            l_per_r0 = r_loss / max(1e-9, r_pts[0.0] / 100.0)
            b_per_r0 = b_loss
            r0_red = (b_per_r0 - l_per_r0) / b_per_r0 * 100.0
            exp_notes.append(f"{r.name}: loss_red={loss_red:+.1f}%, loss/R0=${l_per_r0:.4f}({r0_red:+.1f}%)")
    P(f"- 相对 Baseline 对比与门控：`" + " | ".join(gate_notes) + "`")
    P(f"- 次要探索指标（总亏损额变化 & 单位 0–5bps 奖励成本，不替代 ΔC 主门槛）：`" + " | ".join(exp_notes) + "`")
    return reps


reps_tune = run_suite1_window("1 Tune（前半窗口）", lo_t, mid_t)
reps_oos = run_suite1_window("2 OOS Test（后半窗口）", mid_t, hi_t)
reps_full = run_suite1_window("3 Full Window（完整窗口）", lo_t, hi_t)

# ---------------------------------------------------------------- Suite 2: Live-Fill Counterfactual Latency Replay
P("")
P("## 2. 套件二：实盘历史成交配对延迟反事实检验（`maker-live.db` × 1s / 毫秒盘口）")
db = sqlite3.connect(f"file:{ROOT}/live/logs/maker-live.db?mode=ro", uri=True)
EV = [(s, t, k, v, c, f, json.loads(d) if d else {})
      for s, t, k, v, c, f, d in db.execute("select seq,ts,kind,venue,coid,fill_id,data from events order by seq")]
live_fills = [dict(seq=s, ts=t, coid=c, fid=f, **d) for s, t, k, v, c, f, d in EV if k == "fill" and v == "ondo"]
pushes = {d.get("push_fill_id"): dict(ts=t, coid=c, **d) for s, t, k, v, c, f, d in EV if k == "fill_push"}

t1s, b1s, a1s, m1s = [], [], [], []
with (ROOT / f"logs/xbooks-1s/{DAY}/lighter.SNDK.csv").open() as f:
    for r in csv.DictReader(f):
        if r["bids"] and r["asks"]:
            b = float(r["bids"].split("|")[0].split(":")[0])
            a = float(r["asks"].split("|")[0].split(":")[0])
            if a > b > 0:
                t1s.append(float(r["ts"]))
                b1s.append(b)
                a1s.append(a)
                m1s.append((a + b) / 2.0)
t1s, b1s, a1s, m1s = map(np.array, (t1s, b1s, a1s, m1s))


def b1_at(t):
    i = int(np.searchsorted(t1s, t, side="right")) - 1
    if i < 0 or t - t1s[i] > 5.0:
        return None
    return float(b1s[i]), float(a1s[i]), float(m1s[i])


cov_1s = [o for o in live_fills if t1s[0] + 5 <= o["ts"] <= t1s[-1] - 10]
c3, c1, c0, w_1s = [], [], [], []
for o in cov_1s:
    s = 1.0 if o["side"] == "buy" else -1.0
    m_ref = b1_at(o["ts"])[2]
    b3 = b1_at(o["ts"] + 3.0)
    b1 = b1_at(o["ts"] + 1.0)
    b0 = b1_at(o["ts"])
    p3 = b3[0] if s > 0 else b3[1]
    p1 = b1[0] if s > 0 else b1[1]
    p0 = b0[0] if s > 0 else b0[1]
    # cost positive = cost in $/10k (negative PnL)
    c3.append(-s * (p3 - m_ref) / m_ref * 1e4)
    c1.append(-s * (p1 - m_ref) / m_ref * 1e4)
    c0.append(-s * (p0 - m_ref) / m_ref * 1e4)
    w_1s.append(o["px"] * o["qty"])
c3, c1, c0, w_1s = map(np.array, (c3, c1, c0, w_1s))
dc_31 = wmean_ci(c3 - c1, w_1s)
dc_31_pass = "PASS" if (dc_31[0] >= GATE_X_USD_PER_10K and dc_31[1] > 0) else "FAIL"
P(f"- **1s 盘口配对（n={len(cov_1s)} 笔实盘成交）**："
  f"+3s 提速前成本 `{fmt_u(wmean_ci(c3, w_1s))}` bps，"
  f"+1s 提速后成本 `{fmt_u(wmean_ci(c1, w_1s))}` bps，"
  f"+0s 理论下界 `{fmt_u(wmean_ci(c0, w_1s))}` bps；"
  f"**+3s → +1s 节省 ΔC = `{fmt(dc_31)}` $/10k**（门槛 >= ${GATE_X_USD_PER_10K:.2f} 且 CI > 0 -> **{dc_31_pass}**），"
  f"+1s → +0s 剩余理论空间 `{fmt(wmean_ci(c1 - c0, w_1s))}` $/10k。")

lt_ms, lb_ms, _, la_ms, _ = all_lt_ticks
lm_ms = (np.array(lb_ms) + np.array(la_ms)) / 2.0
lt_arr, lb_arr, la_arr = np.array(lt_ms), np.array(lb_ms), np.array(la_ms)


def ms_top(t):
    i = int(np.searchsorted(lt_arr, t, side="right")) - 1
    return float(lb_arr[max(0, i)]), float(la_arr[max(0, i)]), float(lm_ms[max(0, i)])


cov_ms = [o for o in live_fills if lt_arr[0] + 2 <= o["ts"] <= lt_arr[-1] - 10]
m_pre, m_keep, m_grpa, w_ms = [], [], [], []
for o in cov_ms:
    s = 1.0 if o["side"] == "buy" else -1.0
    m0 = ms_top(o["ts"])[2]
    b_pre = ms_top(o["ts"] + 3.063)
    b_keep = ms_top(o["ts"] + 0.850)
    b_grpa = ms_top(o["ts"] + 0.405)  # 15ms ws + 7ms dispatch + 83ms proxy sendTx + 300ms taker
    m_pre.append(-s * ((b_pre[0] if s > 0 else b_pre[1]) - m0) / m0 * 1e4)
    m_keep.append(-s * ((b_keep[0] if s > 0 else b_keep[1]) - m0) / m0 * 1e4)
    m_grpa.append(-s * ((b_grpa[0] if s > 0 else b_grpa[1]) - m0) / m0 * 1e4)
    w_ms.append(o["px"] * o["qty"])
m_pre, m_keep, m_grpa, w_ms = map(np.array, (m_pre, m_keep, m_grpa, w_ms))
dc_pg_ms = wmean_ci(m_pre - m_grpa, w_ms)
dc_pg_ms_pass = "PASS" if (dc_pg_ms[0] >= GATE_X_USD_PER_10K and dc_pg_ms[1] > 0) else "FAIL"
P(f"- **毫秒盘口精确延迟配对（n={len(cov_ms)} 笔实盘成交）**："
  f"Pre(3.063s) `{fmt_u(wmean_ci(m_pre, w_ms))}` bps，"
  f"Keepalive(0.850s) `{fmt_u(wmean_ci(m_keep, w_ms))}` bps，"
  f"Group A(0.405s) `{fmt_u(wmean_ci(m_grpa, w_ms))}` bps；"
  f"**Pre → Group A 节省 ΔC = `{fmt(dc_pg_ms)}` $/10k**（-> **{dc_pg_ms_pass}**），"
  f"Keepalive → Group A 节省 ΔC = `{fmt(wmean_ci(m_keep - m_grpa, w_ms))}` $/10k。")

# Also run millisecond counterfactual on ALL Ondo public trades in the ms window!
pub_cov = [t for t in all_ondo_trades if lt_arr[0] + 2 <= t[0] <= lt_arr[-1] - 10]
p_pre, p_keep, p_grpa, w_pub = [], [], [], []
for ts, px, notl, agg in pub_cov:
    s = -1.0 if agg == "buy" else 1.0  # maker side
    m0 = ms_top(ts)[2]
    b_pre = ms_top(ts + 3.063)
    b_keep = ms_top(ts + 0.850)
    b_grpa = ms_top(ts + 0.405)
    p_pre.append(-s * ((b_pre[0] if s > 0 else b_pre[1]) - m0) / m0 * 1e4)
    p_keep.append(-s * ((b_keep[0] if s > 0 else b_keep[1]) - m0) / m0 * 1e4)
    p_grpa.append(-s * ((b_grpa[0] if s > 0 else b_grpa[1]) - m0) / m0 * 1e4)
    w_pub.append(notl)
p_pre, p_keep, p_grpa, w_pub = map(np.array, (p_pre, p_keep, p_grpa, w_pub))
dc_pg_pub = wmean_ci(p_pre - p_grpa, w_pub)
dc_pg_pub_pass = "PASS" if (dc_pg_pub[0] >= GATE_X_USD_PER_10K and dc_pg_pub[1] > 0) else "FAIL"
P(f"- **毫秒盘口全市场公开成交配对（n={len(pub_cov)} 笔）**："
  f"Pre(3.063s) `{fmt_u(wmean_ci(p_pre, w_pub))}` bps，"
  f"Keepalive(0.850s) `{fmt_u(wmean_ci(p_keep, w_pub))}` bps，"
  f"Group A(0.405s) `{fmt_u(wmean_ci(p_grpa, w_pub))}` bps；"
  f"Pre → Group A 节省 `{fmt(dc_pg_pub)}` $/10k（-> **{dc_pg_pub_pass}**），"
  f"Keepalive → Group A 节省 `{fmt(wmean_ci(p_keep - p_grpa, w_pub))}` $/10k。")

# Lighter mid adverse markout curve around live Ondo fills (positive = adverse move against maker in bps).
curve_1s = []
for dt_s in (-2.0, -1.0, 0.0, 0.5, 1.0, 2.0, 3.0, 5.0):
    vals = np.array([
        -(1.0 if o["side"] == "buy" else -1.0)
        * (b1_at(o["ts"] + dt_s)[2] - b1_at(o["ts"])[2]) / b1_at(o["ts"])[2] * 1e4
        for o in cov_1s
    ])
    curve_1s.append(f"{dt_s:+.1f}s: `{fmt(wmean_ci(vals, w_1s))}`")
P(f"- **1s Lighter mid Markout 逆向漂移曲线（n={len(cov_1s)}，正=不利成本 bps）**：" + "，".join(curve_1s))

curve_ms = []
for dt_s in (-1.0, -0.5, 0.0, 0.1, 0.2, 0.405, 0.85, 1.0, 2.0, 3.063, 5.0):
    vals = np.array([
        -(1.0 if o["side"] == "buy" else -1.0)
        * (ms_top(o["ts"] + dt_s)[2] - ms_top(o["ts"])[2]) / ms_top(o["ts"])[2] * 1e4
        for o in cov_ms
    ])
    lbl_s = f"{dt_s:+.3f}s" if abs(dt_s) not in (0.0, 0.5, 1.0, 2.0, 5.0) else f"{dt_s:+.1f}s"
    curve_ms.append(f"{lbl_s}: `{fmt(wmean_ci(vals, w_ms))}`")
P(f"- **毫秒 Lighter mid Markout 逆向漂移曲线（n={len(cov_ms)}，正=不利成本 bps）**：" + "，".join(curve_ms))
print(f"[phase3] finished Suite 2: 1s={len(cov_1s)}, ms={len(cov_ms)}, pub={len(pub_cov)}", file=sys.stderr, flush=True)

# ---------------------------------------------------------------- Suite 3: Multi-Weekend Historical Core Replay
P("")
P("## 3. 套件三：多周末历史完整回放（`replay.replay` 同一套 Core 代码）")

ex_cfg, ex_hash = load_maker_config(str(ROOT / "maker.example.yaml"))
ex_cfg["maker"]["ledger"] = ":memory:"
ex_cfg["quote"]["t_stale_book_sec"] = 90.0

WEEKENDS = [
    ("Wkd1 (11-20~11-22, 未入池)", dt.datetime(2026, 11, 20, 19, 55, tzinfo=ET), dt.datetime(2026, 11, 22, 20, 5, tzinfo=ET)),
    ("Tune Wkd2 (11-27~11-29)", dt.datetime(2026, 11, 27, 19, 55, tzinfo=ET), dt.datetime(2026, 11, 29, 20, 5, tzinfo=ET)),
    ("OOS  Wkd3 (12-04~12-05)", dt.datetime(2026, 12, 4, 19, 55, tzinfo=ET), dt.datetime(2026, 12, 5, 20, 5, tzinfo=ET)),
]

S3_POLICIES = [
    ("Baseline", dict(fair_center=False, fair_source="mid", gc=1.0, gp=2.0, band_usd=0.0)),
    ("Group B1 (FV 1/2)", dict(fair_center=True, fair_source="mid", gc=1.0, gp=2.0, band_usd=0.0)),
    ("Group B2 (FV 1.5/2.5)", dict(fair_center=True, fair_source="mid", gc=1.5, gp=2.5, band_usd=0.0)),
    ("Group B3 (FV-mic 1/2)", dict(fair_center=True, fair_source="microprice", gc=1.0, gp=2.0, band_usd=0.0)),
    ("Group C (FV+band $800)", dict(fair_center=True, fair_source="mid", gc=1.0, gp=2.0, band_usd=800.0)),
]


def _s3_bad_split(trace: List[Any], led: Ledger, t_min_rest_sec: float) -> Tuple[int, int]:
    """Return (legacy_bad, real_bad) separating age<t_min_rest_sec snapshot jumps from real/at-touch violations."""
    place_ts = sorted(
        float(e["ts"]) for e in led.events("intent")
        if e["venue"] == "ondo" and e["action"] == "place" and not e.get("ioc")
    )
    leg_bad = 0
    real_bad = 0
    for st in trace:
        if st.bad_quotes <= 0:
            continue
        leg_bad += st.bad_quotes
        i = bisect.bisect_right(place_ts, st.ts + 1e-12) - 1
        age = (st.ts - place_ts[i]) if i >= 0 else float("inf")
        at_touch = any(abs(d) <= 0.01 for d in st.quote_bps)
        if at_touch or age >= t_min_rest_sec - 1e-9:
            real_bad += st.bad_quotes
    return leg_bad, real_bad


def _s3_fill_costs(fill_events: List[Dict[str, Any]], end_om: float, end_lm: float, ondo_fee_bps: float = 1.40):
    ondo_events = [e for e in fill_events if e["venue"] == "ondo"]
    n_o = len(ondo_events)
    if n_o == 0:
        return np.array([], float), np.array([], float)
    seq_to_idx = {e["seq"]: i for i, e in enumerate(ondo_events)}
    fill_pnl = np.zeros(n_o, float)
    fill_notl = np.array([float(e["px"]) * float(e["qty"]) for e in ondo_events], float)
    lots: Deque[List[Any]] = deque()
    for e in sorted(fill_events, key=lambda x: (x["ts"], x["seq"])):
        px = float(e["px"])
        qty = float(e["qty"])
        s_dir = 1.0 if e["side"] == "buy" else -1.0
        fee = float(e.get("fee") or 0.0)
        idx = seq_to_idx.get(e["seq"]) if e["venue"] == "ondo" else None
        if idx is not None:
            fee += px * qty * ondo_fee_bps / 1e4
        fee_sh = fee / qty if qty > 0 else 0.0
        rem = qty
        while rem > 1e-12 and lots and lots[0][1] * s_dir < 0:
            dq = min(rem, lots[0][0])
            pnl_dq = lots[0][1] * (px - lots[0][2]) * dq - (lots[0][3] + fee_sh) * dq
            oi = lots[0][4]
            if oi is not None and idx is not None:
                fill_pnl[oi] += 0.5 * pnl_dq
                fill_pnl[idx] += 0.5 * pnl_dq
            elif oi is not None:
                fill_pnl[oi] += pnl_dq
            elif idx is not None:
                fill_pnl[idx] += pnl_dq
            rem -= dq
            lots[0][0] -= dq
            if lots[0][0] < 1e-12:
                lots.popleft()
        if rem > 1e-12:
            lots.append([rem, s_dir, px, fee_sh, idx])
    for rem, s_dir, px, fee_sh, oi in lots:
        ref = end_om if oi is not None else end_lm
        pnl_dq = s_dir * (ref - px) * rem - fee_sh * rem
        if oi is not None:
            fill_pnl[oi] += pnl_dq
        elif n_o > 0:
            # Spread residual lighter rounding remainder proportionally across Ondo notional.
            fill_pnl += pnl_dq * (fill_notl / fill_notl.sum())
    cost_bps = -fill_pnl / fill_notl * 1e4
    return cost_bps, fill_notl


P("| 周末窗口 | 策略 | 成交 | 名义额$ | 净损益$ | $/10k成本 | ΔC vs Base [成交级95%CI] | R(k=0) [1h块CI] | R(k=1.0) [1h块CI] | bad(leg/real) | 对账差 | 门控 |")
P("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")

pooled_oos: Dict[str, Dict[str, Any]] = {
    pname: dict(fills=0, notl=0.0, pnl=0.0, bad=0, real_bad=0, pos_diff=0.0, costs=[], wts=[], a0=[], a1=[])
    for pname, _ in S3_POLICIES
}

for wlabel, wstart_dt, wend_dt in WEEKENDS:
    t_ws, t_we = wstart_dt.timestamp(), wend_dt.timestamp()
    wk = weekend_for(t_ws + 3600.0, ex_cfg["window"])
    depth_rows = load_depth(str(ROOT / "logs/ondo-depth.csv"), "SNDK", t_ws, t_we)
    trade_rows = load_trades(str(ROOT / "logs/ondo-trades-SNDK.csv"), t_ws, t_we)
    hbook_rows = load_hedge_book(str(ROOT / "logs/lighter-book-SNDK.csv"), t_ws, t_we)
    if not (depth_rows and hbook_rows):
        continue
    b_r0 = b_r1 = None
    b_c10k = 0.0
    b_costs = np.array([], float)
    b_wts = np.array([], float)
    for pname, pkw in S3_POLICIES:
        cfg = copy.deepcopy(ex_cfg)
        cfg["quote"]["fair_center"] = pkw["fair_center"]
        cfg["quote"]["fair_source"] = pkw["fair_source"]
        cfg["quote"]["guard_cancel_bps"] = pkw["gc"]
        cfg["quote"]["guard_place_bps"] = pkw["gp"]
        cfg["hedge"]["band_usd"] = pkw["band_usd"]
        led = Ledger(":memory:")
        trace = asyncio.run(replay(cfg, ex_hash, depth_rows, trade_rows, led, hbook_rows, weekend=wk))
        # Hourly blocks for 0-5 bps score from trace
        blk_r0: Dict[int, float] = defaultdict(float)
        blk_r1: Dict[int, float] = defaultdict(float)
        for st in trace:
            if not (wk.open_ts <= st.ts < wk.close_ts):
                continue
            hi = int((st.ts - wk.open_ts) // 3600)
            for d_bps in st.quote_bps:
                if d_bps <= 5.0 + 1e-9:
                    blk_r0[hi] += 1.0
                    blk_r1[hi] += float(np.exp(-1.0 * d_bps))
        all_hrs = sorted(set(range(int((min(trace[-1].ts, wk.close_ts) - wk.open_ts) // 3600) + 1)))
        a0 = np.array([blk_r0[h] for h in all_hrs])
        a1 = np.array([blk_r1[h] for h in all_hrs])
        if b_r0 is None:
            b_r0, b_r1 = a0, a1
        idx_h = RNG.integers(0, len(all_hrs), (B_BLK, len(all_hrs)))
        r0_pt = a0.sum() / b_r0.sum() * 100.0 if b_r0.sum() > 0 else 0.0
        r1_pt = a1.sum() / b_r1.sum() * 100.0 if b_r1.sum() > 0 else 0.0
        r0_b = a0[idx_h].sum(1) / np.maximum(b_r0[idx_h].sum(1), 1e-9) * 100.0
        r1_b = a1[idx_h].sum(1) / np.maximum(b_r1[idx_h].sum(1), 1e-9) * 100.0

        all_fill_evs = led.events("fill")
        fills_o = [e for e in all_fill_evs if e["venue"] == "ondo"]
        notl_o = sum(float(e["px"]) * float(e["qty"]) for e in fills_o)
        cash = sum((-float(e["px"]) if e["side"] == "buy" else float(e["px"])) * float(e["qty"])
                   - float(e.get("fee") or 0.0) for e in all_fill_evs)
        # Ondo maker fee 1.4 bps wasn't charged by SimVenue; include explicit 1.4 bps fee for apples-to-apples cost
        cash -= notl_o * 1.40 / 1e4
        end_om = next((st.mid for st in reversed(trace) if st.mid), hbook_rows[-1][1])
        end_lm = (hbook_rows[-1][1] + hbook_rows[-1][2]) / 2.0
        bo = led.inventory(cfg["maker"]["market"], "ondo")
        bl = led.inventory(cfg["hedge"]["market"], "lighter")
        pnl = cash + bo * end_om + bl * end_lm
        c10k = (-pnl / (notl_o / 10_000.0)) if notl_o > 0 else 0.0
        bad, real_bad = _s3_bad_split(trace, led, float(cfg["lifecycle"]["t_min_rest_sec"]))
        pos_diff = abs(bo - trace[-1].ondo_venue) + abs(bl - trace[-1].hedge_venue)
        f_costs, f_wts = _s3_fill_costs(all_fill_evs, end_om, end_lm)
        if pname == "Baseline":
            b_c10k, b_costs, b_wts = c10k, f_costs, f_wts
            dc_str = "— (ref)"
            gate_str = "BASE" if real_bad == 0 else f"BASE(real_bad={real_bad})"
        else:
            dc_pt = b_c10k - c10k
            if len(b_costs) >= 10 and len(f_costs) >= 10:
                ib = RNG.integers(0, len(b_costs), (B, len(b_costs)))
                ic = RNG.integers(0, len(f_costs), (B, len(f_costs)))
                db = ((b_costs[ib] * b_wts[ib]).sum(1) / b_wts[ib].sum(1)) - ((f_costs[ic] * f_wts[ic]).sum(1) / f_wts[ic].sum(1))
                dc_lo, dc_hi = float(np.percentile(db, 2.5)), float(np.percentile(db, 97.5))
                dc_str = f"{dc_pt:+.2f} [{dc_lo:+.2f},{dc_hi:+.2f}]"
                cost_ok = (dc_pt >= GATE_X_USD_PER_10K) and (dc_lo > 0)
            else:
                dc_str = f"{dc_pt:+.2f} (n<10)"
                cost_ok = False
            rew_ok = (r0_pt >= 100.0 - GATE_Y_REW_DROP_PCT) and (r1_pt >= 100.0)
            int_ok = (real_bad == 0) and (pos_diff == 0)
            gate_str = "PASS" if (cost_ok and rew_ok and int_ok) else f"FAIL({'C' if not cost_ok else ''}{'R' if not rew_ok else ''}{'I' if not int_ok else ''})"
        if not wlabel.startswith("Wkd1"):
            po = pooled_oos[pname]
            po["fills"] += len(fills_o)
            po["notl"] += notl_o
            po["pnl"] += pnl
            po["bad"] += bad
            po["real_bad"] += real_bad
            po["pos_diff"] = max(po["pos_diff"], pos_diff)
            po["costs"].append(f_costs)
            po["wts"].append(f_wts)
            po["a0"].append(a0)
            po["a1"].append(a1)
        P(f"| {wlabel} | {pname} | {len(fills_o)} | {notl_o:,.0f} | {pnl:+.2f} | {c10k:+6.2f} | "
          f"{dc_str} | "
          f"{r0_pt:5.1f}% [{np.percentile(r0_b,2.5):5.1f},{np.percentile(r0_b,97.5):5.1f}] | "
          f"{r1_pt:5.1f}% [{np.percentile(r1_b,2.5):5.1f},{np.percentile(r1_b,97.5):5.1f}] | "
          f"{bad}/{real_bad} | {pos_diff:.2e} | {gate_str} |")
    print(f"[phase3] finished Suite 3 {wlabel}", file=sys.stderr, flush=True)

# Pooled Active summary across Wkd2 + Wkd3
if pooled_oos["Baseline"]["notl"] > 0:
    pb = pooled_oos["Baseline"]
    pb_a0 = np.concatenate(pb["a0"])
    pb_a1 = np.concatenate(pb["a1"])
    pb_costs = np.concatenate(pb["costs"])
    pb_wts = np.concatenate(pb["wts"])
    pb_c10k = -pb["pnl"] / (pb["notl"] / 10_000.0)
    idx_ph = RNG.integers(0, len(pb_a0), (B_BLK, len(pb_a0)))
    for pname, _ in S3_POLICIES:
        po = pooled_oos[pname]
        c10k = (-po["pnl"] / (po["notl"] / 10_000.0)) if po["notl"] > 0 else 0.0
        a0 = np.concatenate(po["a0"])
        a1 = np.concatenate(po["a1"])
        r0_pt = a0.sum() / pb_a0.sum() * 100.0
        r1_pt = a1.sum() / pb_a1.sum() * 100.0
        r0_b = a0[idx_ph].sum(1) / np.maximum(pb_a0[idx_ph].sum(1), 1e-9) * 100.0
        r1_b = a1[idx_ph].sum(1) / np.maximum(pb_a1[idx_ph].sum(1), 1e-9) * 100.0
        f_costs = np.concatenate(po["costs"])
        f_wts = np.concatenate(po["wts"])
        if pname == "Baseline":
            dc_str = "— (ref)"
            gate_str = "BASE" if po["real_bad"] == 0 else f"BASE(real_bad={po['real_bad']})"
        else:
            dc_pt = pb_c10k - c10k
            if len(pb_costs) >= 10 and len(f_costs) >= 10:
                ib = RNG.integers(0, len(pb_costs), (B, len(pb_costs)))
                ic = RNG.integers(0, len(f_costs), (B, len(f_costs)))
                db = ((pb_costs[ib] * pb_wts[ib]).sum(1) / pb_wts[ib].sum(1)) - ((f_costs[ic] * f_wts[ic]).sum(1) / f_wts[ic].sum(1))
                dc_lo, dc_hi = float(np.percentile(db, 2.5)), float(np.percentile(db, 97.5))
                dc_str = f"{dc_pt:+.2f} [{dc_lo:+.2f},{dc_hi:+.2f}]"
                cost_ok = (dc_pt >= GATE_X_USD_PER_10K) and (dc_lo > 0)
            else:
                dc_str = f"{dc_pt:+.2f} (n<10)"
                cost_ok = False
            rew_ok = (r0_pt >= 100.0 - GATE_Y_REW_DROP_PCT) and (r1_pt >= 100.0)
            int_ok = (po["real_bad"] == 0) and (po["pos_diff"] == 0)
            gate_str = "PASS" if (cost_ok and rew_ok and int_ok) else f"FAIL({'C' if not cost_ok else ''}{'R' if not rew_ok else ''}{'I' if not int_ok else ''})"
        P(f"| Pooled Active (Wkd2+3) | {pname} | {po['fills']} | {po['notl']:,.0f} | {po['pnl']:+.2f} | {c10k:+6.2f} | "
          f"{dc_str} | "
          f"{r0_pt:5.1f}% [{np.percentile(r0_b,2.5):5.1f},{np.percentile(r0_b,97.5):5.1f}] | "
          f"{r1_pt:5.1f}% [{np.percentile(r1_b,2.5):5.1f},{np.percentile(r1_b,97.5):5.1f}] | "
          f"{po['bad']}/{po['real_bad']} | {po['pos_diff']:.2e} | {gate_str} |")
P("")
P("- 注 1：套件三 `ΔC vs Base [成交级95%CI]` 采用逐笔 FIFO 配对（含跨场所对冲及同所反向净额平仓）的非配对名义额加权自助法 95% CI（因各策略成交路径与笔数不同）。")
P("- 注 2：`Wkd1 (11-20~11-22)` 时 `SNDK-USD.P` 尚未入选 Ondo 奖励计划（`eligibility` 返回未入池且 0–5 bps 盘口深度为 0），故全组 0 挂单；`bad(leg/real)` 中 `leg` 为 1 分钟粗粒度跳变且 `age < t_min_rest_sec (5s)` 期间尚未到可撤最小停留时间的临时越界，`real` 为 `age >= 5s` 或触价（`at_touch`）的真实违规。")
P("- 注 3：`logs/lighter-book-SNDK.csv` 仅记录买一/卖一价格而不含档位挂单量（`SimVenue` 默认对称档位量 1.0），因此在套件三中 `Group B3 (FV-mic)` 与 `Group B1 (FV-mid)` 完全等价；真实微观价（`microprice`）效果以套件一毫秒盘口为准。")

# ---------------------------------------------------------------- Suite 4: Live Post-Keepalive Audit
P("")
P("## 4. 套件四：实盘最新运行审计（`warm_signer` 连接保活生效前后）")
hedges_live = []
by_c = {}
for s, t, k, v, c, f, d in EV:
    if v != "lighter" or not c or "-hedge-" not in c:
        continue
    if k == "intent" and d.get("action") == "place":
        by_c[c] = dict(seq=s, coid=c, intent=t, mid=d["mid"], fills=[], pr={}, final=None)
        hedges_live.append(by_c[c])
    elif c in by_c:
        if k == "place_result":
            by_c[c]["pr"] = d
            by_c[c]["result"] = t
        elif k == "fill":
            by_c[c]["fills"].append(dict(ts=t, px=d["px"], qty=d["qty"]))
        elif k == "order_final":
            by_c[c]["final"] = t

pending_live = sorted([o for o in live_fills if o["fid"] in pushes], key=lambda o: pushes[o["fid"]]["ts"])
pi = 0
cold_tls, warm_tls = defaultdict(list), defaultdict(list)
for h_ev in hedges_live:
    trig = []
    while pi < len(pending_live) and pushes[pending_live[pi]["fid"]]["ts"] <= h_ev["intent"]:
        trig.append(pending_live[pi])
        pi += 1
    if not trig or not h_ev["fills"] or "t_send" not in h_ev["pr"]:
        continue
    last_o = trig[-1]
    t_lf = min(f["ts"] for f in h_ev["fills"])
    t_s = h_ev["pr"]["t_send"]
    t_a = h_ev["pr"].get("t_tx_ack", t_s)
    num = int(h_ev["coid"].rsplit("-", 1)[1])
    tgt = warm_tls if num >= 3357 else cold_tls
    tgt["int_push"].append(h_ev["intent"] - pushes[last_o["fid"]]["ts"])
    tgt["ack_send"].append(t_a - t_s)
    tgt["lf_ack"].append(t_lf - t_a)
    tgt["tot"].append(t_lf - last_o["ts"])
    if h_ev["final"]:
        tgt["fin_lf"].append(h_ev["final"] - t_lf)

for lbl, grp in (("过渡期（无保活 hedge-2700..2705）", cold_tls), ("连接保活后（hedge-3357..3364+）", warm_tls)):
    if not grp["tot"]:
        continue
    P(f"- **{lbl}（n={len(grp['tot'])}）**："
      f"`int-push` p50={np.median(grp['int_push'])*1000:.0f}ms，"
      f"`ack-send` p50={np.median(grp['ack_send'])*1000:.0f}ms，"
      f"`lf-ack` p50={np.median(grp['lf_ack'])*1000:.0f}ms，"
      f"`fin-lf` p50={np.median(grp['fin_lf'])*1000:.0f}ms，"
      f"`TOT` p50={fmt_u(ci(np.array(grp['tot'])*1000, np.median), 0)}ms")

txt = "\n".join(out) + "\n"
out_path = OUT_DIR / f"phase3-output-{DAY}.md"
out_path.write_text(txt)
print("[phase3] finished Suite 4", file=sys.stderr, flush=True)
print(txt)
print(f"wrote {out_path}")
