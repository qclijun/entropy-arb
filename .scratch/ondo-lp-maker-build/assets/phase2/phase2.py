"""Hedge-cost phase 2 quantitative evaluation (read-only).

    uv run --no-project --with numpy python3 .scratch/ondo-lp-maker-build/assets/phase2/phase2.py [DAY]

Reads live/logs/maker-live.db (read-only), logs/xbooks-1s/<DAY>/lighter.SNDK.csv,
logs/minutes-lighter-SNDK.csv, and logs/ticks/<DAY>/{clock,rtt,lighter.SNDK,ondo.SNDK}.csv
plus active gzipped raw frames ({lighter,ondo}.raw.tsv.gz via streaming zlib so live
incomplete gzip streams never fail). Writes phase2-output-<DAY>.md in the same folder.
"""
from __future__ import annotations

import calendar
import csv
import datetime as dtmod
import json
import math
import sqlite3
import sys
import time as tmod
import zlib
from collections import defaultdict, deque
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
OUT_DIR = Path(__file__).resolve().parent
DAY = sys.argv[1] if len(sys.argv) > 1 else "2026-12-05"
RNG = np.random.default_rng(7)
B = 2000
B_BLK = 500


def ci(x, stat=np.mean, n=B):
    x = np.asarray(x, float)
    if len(x) == 0:
        return (float("nan"),) * 3
    idx = RNG.integers(0, len(x), (n, len(x)))
    boots = np.array([stat(x[i]) for i in idx])
    return float(stat(x)), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def wmean_ci(x, w, n=B):
    x, w = np.asarray(x, float), np.asarray(w, float)
    if len(x) == 0 or w.sum() <= 0:
        return (float("nan"),) * 3
    idx = RNG.integers(0, len(x), (n, len(x)))
    boots = (x[idx] * w[idx]).sum(1) / w[idx].sum(1)
    return float((x * w).sum() / w.sum()), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def fmt(t, d=2):
    return f"{t[0]:+.{d}f} [{t[1]:+.{d}f}, {t[2]:+.{d}f}]"


def fmt_u(t, d=2):
    return f"{t[0]:.{d}f} [{t[1]:.{d}f}, {t[2]:.{d}f}]"


def read_live_gz(path: Path):
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    buf = ""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            try:
                buf += dec.decompress(chunk).decode("utf-8", errors="replace")
            except zlib.error:
                break
            lines = buf.split("\n")
            buf = lines.pop()
            for ln in lines:
                yield ln


def iso_s(s):
    if not isinstance(s, str) or not s.endswith("Z"):
        return None
    head, _, frac = s[:-1].partition(".")
    t = tmod.strptime(head, "%Y-%m-%dT%H:%M:%S")
    return calendar.timegm(t) + int((frac + "000000")[:6]) / 1e6


out = []
P = out.append
P(f"# 对冲成本 阶段 2 量化评估输出（{DAY}，只读）")
P("")

# ---------------------------------------------------------------- 0. Data Sources & Clock
P("## 0. 数据来源与时钟审计")
clock_rows = list(csv.DictReader((ROOT / f"logs/ticks/{DAY}/clock.csv").open()))
last_offs = [float(r["last_offset_s"]) * 1000 for r in clock_rows if r.get("last_offset_s")]
sys_offs = [float(r["system_time_s"]) * 1000 for r in clock_rows if r.get("system_time_s")]
rms_offs = [float(r["rms_offset_s"]) * 1000 for r in clock_rows if r.get("rms_offset_s")]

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
                m1s.append((a + b) / 2)
t1s, b1s, a1s, m1s = map(np.array, (t1s, b1s, a1s, m1s))


def book1s_at(t):
    i = int(np.searchsorted(t1s, t, side="right")) - 1
    if i < 0 or t - t1s[i] > 5.0:
        return None
    return float(b1s[i]), float(a1s[i]), float(m1s[i])


def load_ms_csv(venue, col="srv_ms"):
    ts, bid, ask, bsz, asz = [], [], [], [], []
    with (ROOT / f"logs/ticks/{DAY}/{venue}.SNDK.csv").open() as f:
        for r in csv.DictReader(f):
            if r[col] and r["bid"] and r["ask"]:
                b, a = float(r["bid"]), float(r["ask"])
                if a > b > 0:
                    ts.append(int(r[col]) / 1000.0)
                    bid.append(b)
                    ask.append(a)
                    bsz.append(float(r["bid_sz"] or 0.0))
                    asz.append(float(r["ask_sz"] or 0.0))
    ts, bid, ask, bsz, asz = map(np.array, (ts, bid, ask, bsz, asz))
    o = np.argsort(ts, kind="stable")
    ts, bid, ask, bsz, asz = ts[o], bid[o], ask[o], bsz[o], asz[o]
    mid = (bid + ask) / 2.0
    micro = (bid * asz + ask * bsz) / np.maximum(bsz + asz, 1e-12)
    return ts, bid, ask, mid, micro


lt_srv, lb_srv, la_srv, lm_srv, lmic_srv = load_ms_csv("lighter", "srv_ms")
ot_srv, ob_srv, oa_srv, om_srv, omic_srv = load_ms_csv("ondo", "srv_ms")
lt_rec, _, _, lm_rec, _ = load_ms_csv("lighter", "recv_ms")
ot_rec, _, _, om_rec, _ = load_ms_csv("ondo", "recv_ms")


def val_at(ts_arr, v_arr, t):
    i = int(np.searchsorted(ts_arr, t, side="right")) - 1
    return float(v_arr[max(0, i)])


db = sqlite3.connect(f"file:{ROOT}/live/logs/maker-live.db?mode=ro", uri=True)
EV = [
    (s, t, k, v, c, f, json.loads(d) if d else {})
    for s, t, k, v, c, f, d in db.execute(
        "select seq,ts,kind,venue,coid,fill_id,data from events order by seq"
    )
]
ondo_fills = [dict(seq=s, ts=t, coid=c, fid=f, **d) for s, t, k, v, c, f, d in EV if k == "fill" and v == "ondo"]
pushes = {d.get("push_fill_id"): dict(ts=t, coid=c, **d) for s, t, k, v, c, f, d in EV if k == "fill_push"}
for o in ondo_fills:
    o["push"] = pushes.get(o["fid"])
    o["s"] = 1.0 if o["side"] == "buy" else -1.0

P(f"- `live/logs/maker-live.db`：Ondo 成交 {len(ondo_fills)} 笔，"
  f"跨度 {(ondo_fills[-1]['ts'] - ondo_fills[0]['ts']) / 3600:.2f} h，"
  f"名义额 ${sum(o['px'] * o['qty'] for o in ondo_fills):.2f}；"
  f"含 `fill_push` 且带 `hedge_mid` {sum(1 for o in ondo_fills if o['push'] and o['push'].get('hedge_mid'))} 笔。")
P(f"- `logs/xbooks-1s/{DAY}/lighter.SNDK.csv`：{len(t1s)} 条 1 s 盘口，跨度 {(t1s[-1] - t1s[0]) / 3600:.2f} h。")
P(f"- `logs/ticks/{DAY}/lighter.SNDK.csv`：{len(lt_srv)} 条最优档变化（srv_ms 跨度 {(lt_srv[-1] - lt_srv[0]) / 60:.1f} min）。")
P(f"- `logs/ticks/{DAY}/ondo.SNDK.csv`：{len(ot_srv)} 条最优档变化（srv_ms 跨度 {(ot_srv[-1] - ot_srv[0]) / 60:.1f} min）。")
P(f"- `logs/ticks/{DAY}/clock.csv`：{len(clock_rows)} 条 chrony 记录；"
  f"`system_time_s` 均值 {np.mean(sys_offs):+.4f} ms，最近一次 NTP `last_offset` {np.mean(last_offs):+.2f} ms（rms {np.mean(rms_offs):.2f} ms）。")

# ---------------------------------------------------------------- 1. Lever 1: Latency & Proxy & Lead-Lag
P("")
P("## 1. 手段一：延迟（命中成本项：latency -2.02 bps、execution -1.15 bps）")
P("")
P("### 1.1 实盘延迟链对比：提速前 vs 已上线提速后（idle_sync_sec=10, book_ws_fills=true, warm_signer）")

hedges = []
by_coid = {}
for s, t, k, v, c, f, d in EV:
    if v != "lighter" or not c or "-hedge-" not in c:
        continue
    if k == "intent" and d.get("action") == "place":
        h = dict(seq=s, coid=c, intent=t, mid=d["mid"], side=d["side"], fills=[], result=None, pr_data={}, final=None)
        hedges.append(h)
        by_coid[c] = h
    elif c in by_coid:
        h = by_coid[c]
        if k == "place_result":
            h["result"] = t
            h["pr_data"] = d
        elif k == "fill":
            h["fills"].append(dict(ts=t, px=d["px"], qty=d["qty"]))
        elif k == "order_final":
            h["final"] = t

pending = sorted([o for o in ondo_fills if o["push"]], key=lambda o: o["push"]["ts"])
pre_seg, post_seg = defaultdict(list), defaultdict(list)
pi = 0
for h in hedges:
    trig = []
    while pi < len(pending) and pending[pi]["push"]["ts"] <= h["intent"]:
        trig.append(pending[pi])
        pi += 1
    if not trig or not h["fills"]:
        continue
    last = trig[-1]
    t_l = min(f["ts"] for f in h["fills"])
    is_post = "t_send" in h["pr_data"]
    tgt = post_seg if is_post else pre_seg
    tgt["a Ondo 撮合 → 收到推送"].append(last["push"]["ts"] - last["ts"])
    tgt["b 推送 → 对冲意图"].append(h["intent"] - last["push"]["ts"])
    if is_post:
        t_send = h["pr_data"]["t_send"]
        tgt["b2 对冲意图 → 开始签名(t_send)"].append(t_send - h["intent"])
        if "t_tx_ack" in h["pr_data"]:
            t_ack = h["pr_data"]["t_tx_ack"]
            tgt["c1 签名+sendTx RTT"].append(t_ack - t_send)
            tgt["c2 sendTx回执 → Lighter成交"].append(t_l - t_ack)
    tgt["c 对冲意图 → Lighter成交"].append(t_l - h["intent"])
    if h["result"]:
        tgt["d Lighter成交 → WS确认"].append(h["result"] - t_l)
    if h["final"] and h["result"]:
        tgt["e WS确认 → 入账收尾"].append(h["final"] - h["result"])
    tgt["Σ Ondo撮合 → Lighter成交"].append(t_l - last["ts"])

P("| 段 | 提速前 n | 提速前 p50 [95% CI] | 提速后 n | 提速后 p50 [95% CI] | 提速后 p90 |")
P("| --- | --- | --- | --- | --- | --- |")
order_keys = [
    "a Ondo 撮合 → 收到推送",
    "b 推送 → 对冲意图",
    "b2 对冲意图 → 开始签名(t_send)",
    "c1 签名+sendTx RTT",
    "c2 sendTx回执 → Lighter成交",
    "c 对冲意图 → Lighter成交",
    "d Lighter成交 → WS确认",
    "e WS确认 → 入账收尾",
    "Σ Ondo撮合 → Lighter成交",
]
for k in order_keys:
    pre = np.array(pre_seg[k])
    post = np.array(post_seg[k])
    pre_s = fmt_u(ci(pre, np.median), 3) if len(pre) else "—"
    post_s = fmt_u(ci(post, np.median), 3) if len(post) else "—"
    p90_s = f"{np.percentile(post, 90):.3f}" if len(post) else "—"
    P(f"| {k} | {len(pre)} | {pre_s} | {len(post)} | {post_s} | {p90_s} |")

# Implementation shortfall pre vs post
alloc = defaultdict(list)
lots: deque = deque()
fills_t = sorted(((t, s, v, c, d) for s, t, k, v, c, f, d in EV if k == "fill"), key=lambda r: (r[0], r[1]))
for t, s, v, c, d in fills_t:
    sg = 1 if d["side"] == "buy" else -1
    rem = d["qty"]
    if v == "ondo":
        while rem > 1e-12 and lots and np.sign(lots[0][0]) == -sg:
            take = min(rem, abs(lots[0][0]))
            rem -= take
            lots[0][0] += sg * take
            if abs(lots[0][0]) < 1e-12:
                lots.popleft()
        if rem > 1e-12:
            lots.append([sg * rem, s])
    elif v == "lighter" and c in by_coid:
        while rem > 1e-12 and lots and np.sign(lots[0][0]) == -sg:
            take = min(rem, abs(lots[0][0]))
            alloc[lots[0][1]].append((take, d["px"], by_coid[c]["mid"], "t_send" in by_coid[c]["pr_data"]))
            rem -= take
            lots[0][0] += sg * take
            if abs(lots[0][0]) < 1e-12:
                lots.popleft()

bs_all = [o["push"]["ondo_mid"] / o["push"]["hedge_mid"] - 1 for o in ondo_fills
          if o["push"] and o["push"].get("ondo_mid") and o["push"].get("hedge_mid")]
basis_med = float(np.median(bs_all))
for label, flag in (("提速前", False), ("提速后", True)):
    sub = []
    for o in ondo_fills:
        p, a = o["push"], alloc.get(o["seq"])
        if not (p and p.get("hedge_mid") and a) or abs(sum(x[0] for x in a) - o["qty"]) > 1e-9:
            continue
        if a[0][3] != flag:
            continue
        s, px, m0 = o["s"], o["px"], p["hedge_mid"]
        w = [x[0] / o["qty"] for x in a]
        m_send = sum(wi * x[2] for wi, x in zip(w, a))
        px_l = sum(wi * x[1] for wi, x in zip(w, a))
        row = dict(
            edge=s * (m0 * (1 + basis_med) - px) / px * 1e4,
            basis=-s * m0 * basis_med / px * 1e4,
            latency=s * (m_send - m0) / px * 1e4,
            execution=s * (px_l - m_send) / px * 1e4,
            fee=-o["fee"] / o["qty"] / px * 1e4,
            w=px * o["qty"],
        )
        row["total"] = row["edge"] + row["basis"] + row["latency"] + row["execution"] + row["fee"]
        sub.append(row)
    P(f"- **{label} 执行差额（n={len(sub)}）**："
      f"edge={fmt(wmean_ci([r['edge'] for r in sub], [r['w'] for r in sub]))}，"
      f"latency={fmt(wmean_ci([r['latency'] for r in sub], [r['w'] for r in sub]))}，"
      f"execution={fmt(wmean_ci([r['execution'] for r in sub], [r['w'] for r in sub]))}，"
      f"fee={fmt(wmean_ci([r['fee'] for r in sub], [r['w'] for r in sub]))}，"
      f"total={fmt(wmean_ci([r['total'] for r in sub], [r['w'] for r in sub]))} bps")

P("")
P("### 1.2 代理 vs 直连 RTT 实测（`rtt.csv`）")
by_vp = defaultdict(lambda: ([], []))
with (ROOT / f"logs/ticks/{DAY}/rtt.csv").open() as f:
    for r in csv.DictReader(f):
        if r["err"]:
            continue
        by_vp[(r["venue"], r["path"])][0].append(float(r["fresh_ms"]))
        by_vp[(r["venue"], r["path"])][1].append(float(r["reused_ms"]))
P("| 场所 | 路径 | n | fresh p50 [CI] ms | fresh p90 | reused p50 [CI] ms | reused p90 | reused p99 |")
P("| --- | --- | --- | --- | --- | --- | --- | --- |")
for v, p in sorted(by_vp):
    fr, re = np.array(by_vp[(v, p)][0]), np.array(by_vp[(v, p)][1])
    P(f"| {v} | {p} | {len(re)} | {fmt_u(ci(fr, np.median), 1)} | {np.percentile(fr, 90):.1f} | "
      f"{fmt_u(ci(re, np.median), 1)} | {np.percentile(re, 90):.1f} | {np.percentile(re, 99):.1f} |")
for v in ("lighter", "ondo"):
    # match by row index (written pairwise in tickrec)
    n_pair = min(len(by_vp[(v, "direct7898")][1]), len(by_vp[(v, "tun")][1]))
    d_re = np.array(by_vp[(v, "direct7898")][1][:n_pair]) - np.array(by_vp[(v, "tun")][1][:n_pair])
    d_fr = np.array(by_vp[(v, "direct7898")][0][:n_pair]) - np.array(by_vp[(v, "tun")][0][:n_pair])
    P(f"- `{v}` paired (direct7898 − tun, n={n_pair})：reused p50={fmt(ci(d_re, np.median), 1)} ms（mean {fmt(ci(d_re), 1)}），"
      f"fresh p50={fmt(ci(d_fr, np.median), 1)} ms")

P("")
P("### 1.3 亚秒级漂移曲线（毫秒盘口）与全窗口领先滞后")
ms_fills = [o for o in ondo_fills if lt_srv[0] + 2 <= o["ts"] <= lt_srv[-1] - 32]
P(f"- 毫秒盘口覆盖的实盘成交：{len(ms_fills)} 笔；公开 `tradesPerps` 全部成交：见下。")

ondo_pub_trades = []
for line in read_live_gz(ROOT / f"logs/ticks/{DAY}/ondo.raw.tsv.gz"):
    parts = line.split("\t", 2)
    if len(parts) < 3:
        continue
    try:
        msg = json.loads(parts[2])
    except Exception:
        continue
    if msg.get("type") == "update" and msg.get("channel") == "tradesPerps":
        for tr in msg.get("data") or []:
            ts = iso_s(tr.get("time"))
            if ts and tr.get("aggressor_side") in ("buy", "sell"):
                maker_s = -1.0 if tr["aggressor_side"] == "buy" else 1.0
                ondo_pub_trades.append((ts, maker_s, float(tr["price"]), float(tr["size"])))

hs_sub = (-1.0, -0.5, -0.2, 0.0, 0.1, 0.2, 0.3, 0.5, 0.7, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0)
P("| 时刻 | 实盘成交 Lighter mid 漂移 (n=" + str(len(ms_fills)) + ") | 公开全市场成交被动方视角 (n=" + str(len(ondo_pub_trades)) + ") |")
P("| --- | --- | --- |")
for h in hs_sub:
    d_live = [
        o["s"] * (val_at(lt_srv, lm_srv, o["ts"] + h) - val_at(lt_srv, lm_srv, o["ts"])) / val_at(lt_srv, lm_srv, o["ts"]) * 1e4
        for o in ms_fills
    ]
    d_pub = [
        ms * (val_at(lt_srv, lm_srv, ts + h) - val_at(lt_srv, lm_srv, ts)) / val_at(lt_srv, lm_srv, ts) * 1e4
        for ts, ms, _, _ in ondo_pub_trades
        if lt_srv[0] + 2 <= ts <= lt_srv[-1] - 12
    ]
    P(f"| t{h:+5.1f}s | {fmt(ci(d_live))} bps | {fmt(ci(d_pub))} bps |")


def prep_changes(ts, mid):
    lm = np.log(mid)
    keep = np.r_[True, np.diff(lm) != 0]
    return ts[keep], lm[keep]


def hy(t1, x1, t2, x2):
    r1, s1, e1 = np.diff(x1), t1[:-1], t1[1:]
    r2, s2, e2 = np.diff(x2), t2[:-1], t2[1:]
    cum = np.r_[0.0, np.cumsum(r2)]
    lo = np.searchsorted(e2, s1, side="right")
    hi = np.searchsorted(s2, e1, side="left")
    return float(np.sum(r1 * (cum[hi] - cum[lo]) * (hi > lo)))


def info_share(po, pl, k=10):
    d = np.diff(np.stack([po, pl], 1), axis=0)
    ec = (po - pl)[:-1]
    Y = d[k:]
    X = [np.ones(len(Y)), ec[k:]]
    for j in range(1, k + 1):
        X += [d[k - j : -j, 0], d[k - j : -j, 1]]
    X = np.stack(X, 1)
    coef, *_ = np.linalg.lstsq(X, Y, rcond=None)
    resid = Y - X @ coef
    alpha = coef[1]
    omega = np.cov(resid.T)
    g = np.array([alpha[1], -alpha[0]]) / (alpha[1] - alpha[0])
    vals = []
    for order in ((0, 1), (1, 0)):
        om = omega[np.ix_(order, order)]
        F = np.linalg.cholesky(om)
        gg = g[list(order)]
        v = gg @ F
        share = v ** 2 / (gg @ om @ gg)
        vals.append(dict(zip([("ondo", "lighter")[i] for i in order], share)))
    return g, min(v["lighter"] for v in vals), max(v["lighter"] for v in vals)


for to_raw, mo_raw, tl_raw, ml_raw, label in (
    (ot_srv, om_srv, lt_srv, lm_srv, "交易所时间戳"),
    (ot_rec, om_rec, lt_rec, lm_rec, "本机收到时间"),
):
    to, xo = prep_changes(to_raw, mo_raw)
    tl, xl = prep_changes(tl_raw, ml_raw)
    lo_t, hi_t = max(to[0], tl[0]), min(to[-1], tl[-1])
    mo, ml = (to >= lo_t) & (to <= hi_t), (tl >= lo_t - 5) & (tl <= hi_t + 5)
    to, xo, tl, xl = to[mo], xo[mo], tl[ml], xl[ml]
    lags = np.round(np.arange(-1.0, 1.0001, 0.05), 3)
    norm = math.sqrt(float(np.sum(np.diff(xo) ** 2) * np.sum(np.diff(xl) ** 2)))
    curve = np.array([hy(to, xo, tl + lg, xl) for lg in lags]) / norm
    k_pk = int(np.argmax(curve))
    blocks = np.floor((to[:-1] - lo_t) / 300).astype(int)
    per_blk = np.zeros((blocks.max() + 1, len(lags)))
    for bi in range(blocks.max() + 1):
        idx = np.where(blocks == bi)[0]
        if len(idx) == 0:
            continue
        a, z = idx[0], idx[-1] + 2
        per_blk[bi] = [hy(to[a:z], xo[a:z], tl + lg, xl) for lg in lags]
    peaks = [lags[int(np.argmax(per_blk[RNG.integers(0, len(per_blk), len(per_blk))].sum(0)))] for _ in range(B)]
    P(f"- HY ({label}, 窗口 {(hi_t - lo_t) / 60:.1f} min, Ondo {len(to)-1} 变 / Lighter {len(tl)-1} 变)："
      f"峰值滞后 {lags[k_pk]:+.2f}s (corr={curve[k_pk]:.3f}), 95% CI [{np.percentile(peaks, 2.5):+.2f}, {np.percentile(peaks, 97.5):+.2f}]s, "
      f"同期(0s)={curve[len(lags)//2]:.3f}")
    if label == "本机收到时间":
        grid = np.arange(lo_t, hi_t, 0.1)
        po = xo[np.searchsorted(to, grid, side="right") - 1]
        pl = xl[np.searchsorted(tl, grid, side="right") - 1]
        g_is, lo_i, hi_i = info_share(po, pl)
        nb = int((hi_t - lo_t) // 300)
        bs_is = []
        for _ in range(300):
            pick = RNG.integers(0, nb, nb)
            idx = np.concatenate([np.arange(b * 3000, min((b + 1) * 3000, len(po))) for b in pick])
            try:
                _, a1, a2 = info_share(po[idx], pl[idx])
                bs_is.append((a1 + a2) / 2)
            except np.linalg.LinAlgError:
                pass
        P(f"- VECM 信息份额（100 ms, 10 阶, {len(grid)} 点）：Lighter {lo_i:.3f}–{hi_i:.3f}，"
          f"中点 95% CI [{np.percentile(bs_is, 2.5):.3f}, {np.percentile(bs_is, 97.5):.3f}]；组分份额 {g_is[1]:.3f}")

# ---------------------------------------------------------------- 2. Lever 2: Hedge Methods
P("")
P("## 2. 手段二：对冲方式（每笔 IOC vs Lighter 挂单对冲 vs Whalley–Wilmott 区间）")
P("")
P("### 2.1 实测波动率、价差与成交抵达特征")
for h in (1, 10, 60, 300):
    dt = t1s[h:] - t1s[:-h]
    ok = (dt >= h * 0.8) & (dt <= h * 1.2)
    rets = np.log(m1s[h:][ok] / m1s[:-h][ok]) * 1e4
    sig_s = float(np.std(rets)) / math.sqrt(h)
    sig_ann = sig_s / 1e4 * math.sqrt(365.25 * 86400)
    P(f"- 1s Lighter 波动率({h}s)：n={len(rets)}, σ={sig_s:.3f} bps/√s ({sig_s*math.sqrt(60):.2f} bps/√min, 年化 {sig_ann*100:.1f}%)")
hs1s = (a1s - b1s) / (2.0 * m1s) * 1e4
P(f"- 1s Lighter 半价差：均值 {np.mean(hs1s):.2f} bps，p50 {np.median(hs1s):.2f} bps，p90 {np.percentile(hs1s, 90):.2f} bps")

mt, mm = [], []
with (ROOT / "logs/minutes-lighter-SNDK.csv").open() as f:
    for r in csv.DictReader(f):
        if r["hedge_bid"] and r["hedge_ask"]:
            b, a = float(r["hedge_bid"]), float(r["hedge_ask"])
            if a > b > 0:
                mt.append(float(r["minute_ts"]))
                mm.append((a + b) / 2.0)
mt, mm = np.array(mt), np.array(mm)
dm = np.diff(mt)
okm = (dm >= 50) & (dm <= 70)
rets_m = np.log(mm[1:][okm] / mm[:-1][okm]) * 1e4
clean_m = np.abs(rets_m) < 1000
wds = np.array([dtmod.datetime.fromtimestamp(x, dtmod.timezone.utc).weekday() for x in mt[1:][okm]])
wk_m = clean_m & ((wds == 5) | (wds == 6))
P(f"- 历史分钟级（`minutes-lighter-SNDK.csv`）：全时段干净样本 n={int(clean_m.sum())}, "
  f"σ={np.std(rets_m[clean_m])/math.sqrt(60):.3f} bps/√s；周末(Sat/Sun UTC) n={int(wk_m.sum())}, "
  f"σ={np.std(rets_m[wk_m])/math.sqrt(60):.3f} bps/√s ({np.std(rets_m[wk_m]):.2f} bps/√min)")

signs = np.array([o["s"] for o in ondo_fills])
dt_fills = np.diff([o["ts"] for o in ondo_fills])
lam = len(ondo_fills) / (ondo_fills[-1]["ts"] - ondo_fills[0]["ts"])
P(f"- 实盘成交频率 λ={lam*3600:.2f} 笔/h（{lam:.5f}/s），间隔 p50={np.median(dt_fills):.1f}s，均值 {np.mean(dt_fills):.1f}s；"
  f"相邻同向概率 {np.mean(signs[1:] == signs[:-1]):.3f}（dt<=30s 时 n={int((dt_fills<=30).sum())}, 同向 {np.mean(signs[1:][dt_fills<=30]==signs[:-1][dt_fills<=30]):.3f}）")

P("")
P("### 2.2 成交后长周期 Lighter 中间价漂移（检验是否存在均值回归，1s 盘口）")
cov600 = [o for o in ondo_fills if t1s[0] + 5 <= o["ts"] <= t1s[-1] - 600]
P(f"样本：n={len(cov600)}（覆盖至成交后 +600s）。")
P("| 窗口 | 漂移均值 [95% CI] bps | 样本标准差 bps |")
P("| --- | --- | --- |")
for h in (1, 2, 5, 10, 30, 60, 120, 300, 600):
    ds = [o["s"] * (book1s_at(o["ts"] + h)[2] - book1s_at(o["ts"])[2]) / book1s_at(o["ts"])[2] * 1e4 for o in cov600]
    P(f"| +{h:3d}s | {fmt(ci(ds))} | {np.std(ds):.1f} |")

P("")
P("### 2.3 Lighter 挂单对冲（post-only + τ 超时撤单回退 IOC）vs 直接吃单 IOC")
cov60 = [o for o in ondo_fills if t1s[0] + 5 <= o["ts"] <= t1s[-1] - 60]
ioc_1s = []
for o in cov60:
    b0 = book1s_at(o["ts"])
    b1 = book1s_at(o["ts"] + 1.0)
    ep = b1[0] if o["s"] > 0 else b1[1]
    ioc_1s.append(o["s"] * (ep - b0[2]) / b0[2] * 1e4)
P(f"**A. 实盘成交回测（1s 盘口, n={len(cov60)}）**，即时 IOC (+1s) 均值 {fmt(ci(ioc_1s))} bps：")
P("| 超时 τ | 被动成交率 | 全部均值 [95% CI] bps | 相对 IOC 差值 [95% CI] bps | 被动成交均损益 | 超时回退均损益 |")
P("| --- | --- | --- | --- | --- | --- |")
for tau in (1, 2, 3, 5, 10, 30):
    sc, fc, mc = [], [], []
    nf = 0
    for o in cov60:
        b0 = book1s_at(o["ts"])
        s = o["s"]
        P_lim = b0[1] if s > 0 else b0[0]
        i0 = int(np.searchsorted(t1s, o["ts"] + 1.0, side="left"))
        i1 = int(np.searchsorted(t1s, o["ts"] + tau, side="right"))
        if s > 0:
            hit = bool(np.any((b1s[i0:i1] >= P_lim) | (a1s[i0:i1] > P_lim)))
        else:
            hit = bool(np.any((a1s[i0:i1] <= P_lim) | (b1s[i0:i1] < P_lim)))
        bt = book1s_at(o["ts"] + tau)
        fb = bt[0] if s > 0 else bt[1]
        ep = P_lim if hit else fb
        c = s * (ep - b0[2]) / b0[2] * 1e4
        sc.append(c)
        if hit:
            nf += 1
            fc.append(c)
        else:
            mc.append(c)
    diff = np.array(sc) - np.array(ioc_1s)
    P(f"| {tau:2d}s | {nf}/{len(cov60)} ({nf/len(cov60)*100:.1f}%) | {fmt(ci(sc))} | {fmt(ci(diff))} | "
      f"{np.mean(fc) if fc else 0:+.2f} | {np.mean(mc) if mc else 0:+.2f} |")

ltrades = []
for line in read_live_gz(ROOT / f"logs/ticks/{DAY}/lighter.raw.tsv.gz"):
    parts = line.split("\t", 2)
    if len(parts) < 3:
        continue
    try:
        msg = json.loads(parts[2])
    except Exception:
        continue
    if msg.get("type") == "update/trade":
        for tr in msg.get("trades") or []:
            ts = float(tr.get("timestamp", 0))
            if ts > 1e12:
                ts /= 1000.0
            ltrades.append((ts, float(tr["price"]), float(tr["size"]), bool(tr.get("is_maker_ask"))))
ltrades.sort()
lt_tr_ts = np.array([x[0] for x in ltrades])
lt_tr_px = np.array([x[1] for x in ltrades])
lt_tr_ma = np.array([x[3] for x in ltrades])

pub_cov = [(ts, s, px, sz) for ts, s, px, sz in ondo_pub_trades if lt_srv[0] + 2 <= ts <= lt_srv[-1] - 12]
ioc_ms = []
for ts, s, px, sz in pub_cov:
    m0 = val_at(lt_srv, lm_srv, ts)
    ep = val_at(lt_srv, lb_srv, ts + 0.5) if s > 0 else val_at(lt_srv, la_srv, ts + 0.5)
    ioc_ms.append(s * (ep - m0) / m0 * 1e4)
P("")
P(f"**B. 毫秒逐笔成交回测（Ondo 公开成交 n={len(pub_cov)}, Lighter 原始逐笔 n={len(ltrades)}）**，"
  f"快速 IOC (+0.50s) 均值 {fmt(ci(ioc_ms))} bps（Standard 挂单 200ms+网络 100ms=0.30s 到场；超时撤单+回退 IOC=+0.50s）：")
P("| 超时 τ | 严格穿过成交率 | 严格 vs IOC [95% CI] | 零排队乐观成交率 | 乐观 vs IOC [95% CI] |")
P("| --- | --- | --- | --- | --- |")
for tau in (0.5, 1.0, 2.0, 3.0, 5.0, 10.0):
    cs, cq = [], []
    nfs, nfq = 0, 0
    for ts, s, px, sz in pub_cov:
        m0 = val_at(lt_srv, lm_srv, ts)
        P_lim = val_at(lt_srv, la_srv, ts + 0.1) if s > 0 else val_at(lt_srv, lb_srv, ts + 0.1)
        i0 = int(np.searchsorted(lt_tr_ts, ts + 0.30, side="left"))
        i1 = int(np.searchsorted(lt_tr_ts, ts + 0.30 + tau, side="right"))
        if s > 0:
            hs = bool(np.any(lt_tr_px[i0:i1] > P_lim + 1e-9))
            hq = hs or bool(np.any((lt_tr_px[i0:i1] >= P_lim - 1e-9) & lt_tr_ma[i0:i1]))
        else:
            hs = bool(np.any(lt_tr_px[i0:i1] < P_lim - 1e-9))
            hq = hs or bool(np.any((lt_tr_px[i0:i1] <= P_lim + 1e-9) & (~lt_tr_ma[i0:i1])))
        t_fb = ts + 0.30 + tau + 0.50
        fb = val_at(lt_srv, lb_srv, t_fb) if s > 0 else val_at(lt_srv, la_srv, t_fb)
        if hs:
            nfs += 1
        if hq:
            nfq += 1
        cs.append(s * ((P_lim if hs else fb) - m0) / m0 * 1e4)
        cq.append(s * ((P_lim if hq else fb) - m0) / m0 * 1e4)
    P(f"| {tau:4.1f}s | {nfs}/{len(pub_cov)} ({nfs/len(pub_cov)*100:.1f}%) | {fmt(ci(np.array(cs) - np.array(ioc_ms)))} | "
      f"{nfq}/{len(pub_cov)} ({nfq/len(pub_cov)*100:.1f}%) | {fmt(ci(np.array(cq) - np.array(ioc_ms)))} |")

P("")
P("### 2.4 Whalley–Wilmott 区间对冲：解析最优区间宽度与逆向选择修正")
eps = 1.0e-4
sigma_s = float(np.std(np.log(m1s[60:] / m1s[:-60])[(t1s[60:] - t1s[:-60] >= 48) & (t1s[60:] - t1s[:-60] <= 72)])) / math.sqrt(60)
P(f"- 实测参数：Lighter 半价差 ε={eps*1e4:.2f} bps，周末波动率 σ={sigma_s*1e4:.3f} bps/√s，成交率 λ={lam*3600:.2f}/h。")
P("| 规模档位 | 单笔 Q / 侧资金 | CRRA γ_rel=1 B* | CRRA=2 B* | CRRA=5 B* | CRRA=10 B* |")
P("| --- | --- | --- | --- | --- | --- |")
for label, Q_usd, cap_usd in (
    ("最小单验证", 20.0, 200.0),
    ("机制验证 ($2k)", 2000.0, 4000.0),
    ("目标规模 ($5k)", 5000.0, 8000.0),
):
    sig_I2 = lam * (Q_usd ** 2)
    bs = [
        f"${(3 * eps * sig_I2 / (2 * (r_rel / cap_usd) * (sigma_s ** 2))) ** (1 / 3):,.0f}"
        for r_rel in (1.0, 2.0, 5.0, 10.0)
    ]
    P(f"| {label} | ${Q_usd:,.0f} / ${cap_usd:,.0f} | {' | '.join(bs)} |")

P("")
P("**实盘 60 笔反事实分解（按 `to_zero` 与 `to_edge` 两种清仓规则，1s 盘口）：**")
P("| 模式 | 区间 B | 对冲次数 | 对冲成交占比 | 价差成本 bps | 持仓漂移 bps | 随机游走 1σ 噪声 bps | 合计对冲 IS bps |")
P("| --- | --- | --- | --- | --- | --- | --- | --- |")
for mode in ("to_zero", "to_edge"):
    for B_usd in (0, 20, 40, 60, 100):
        inv = 0.0
        tot_not = 0.0
        sc_usd = 0.0
        dr_usd = 0.0
        prev_t = cov60[0]["ts"]
        prev_m = book1s_at(prev_t)[2]
        inv_var = 0.0
        nh = 0
        h_not = 0.0
        for o in cov60:
            b = book1s_at(o["ts"])
            dr_usd += inv * (b[2] - prev_m)
            inv_var += (inv * prev_m) ** 2 * max(0.0, o["ts"] - prev_t)
            prev_t, prev_m = o["ts"], b[2]
            inv += o["s"] * o["qty"]
            tot_not += o["qty"] * b[2]
            if B_usd == 0 or abs(inv) * b[2] >= B_usd - 1e-6:
                bh = book1s_at(o["ts"] + 1.0) or b
                dr_usd += inv * (bh[2] - b[2])
                inv_var += (inv * b[2]) ** 2 * 1.0
                if mode == "to_zero" or B_usd == 0:
                    hq = inv
                else:
                    ex = abs(inv) - (B_usd / bh[2])
                    hq = math.copysign(min(abs(inv), max(ex, 10.0 / bh[2])), inv) if ex > 0 else inv
                ep = bh[0] if hq > 0 else bh[1]
                sc_usd -= abs(hq) * abs(ep - bh[2])
                h_not += abs(hq) * bh[2]
                inv -= hq
                nh += 1
                prev_t, prev_m = o["ts"] + 1.0, bh[2]
        bend = book1s_at(cov60[-1]["ts"] + 30.0)
        dr_usd += inv * (bend[2] - prev_m)
        if abs(inv) > 0:
            ep = bend[0] if inv > 0 else bend[1]
            sc_usd -= abs(inv) * abs(ep - bend[2])
        sd_bps = sigma_s * math.sqrt(inv_var) / tot_not * 1e4
        sp_bps = sc_usd / tot_not * 1e4
        dr_bps = dr_usd / tot_not * 1e4
        P(f"| {mode} | ${B_usd:3d} | {nh:2d} | {h_not/tot_not*100:5.1f}% | {sp_bps:+5.2f} | {dr_bps:+6.2f} | ±{sd_bps:5.2f} | {sp_bps+dr_bps:+6.2f} |")

# ---------------------------------------------------------------- 3. Lever 3: Quoting & Guards
P("")
P("## 3. 手段三：报价（奖励约束内以公允价为中心挂单；护栏阈值）")
P("")
edges_fp = []
for o in ondo_fills:
    p = o["push"]
    if p and p.get("fair"):
        edges_fp.append(o["s"] * (p["fair"] - o["px"]) / p["fair"] * 1e4)
ef = np.array(edges_fp)
P(f"- 实盘成交时刻相对公允价边际 `edge_vs_fair`（n={len(ef)}）：均值 {fmt(ci(ef))} bps，"
  f"p10={np.percentile(ef,10):+.2f}，p50={np.median(ef):+.2f}，p90={np.percentile(ef,90):+.2f}；"
  f"其中 `< 0 bps` 占比 {np.mean(ef < 0)*100:.1f}%，`< 1.0 bps` 占比 {np.mean(ef < 1.0)*100:.1f}%。")

books = []
for line in read_live_gz(ROOT / f"logs/ticks/{DAY}/ondo.raw.tsv.gz"):
    parts = line.split("\t", 2)
    if len(parts) < 3:
        continue
    try:
        msg = json.loads(parts[2])
    except Exception:
        continue
    if msg.get("type") == "update" and msg.get("channel") == "depthBooksPerps":
        for bk in msg.get("data") or []:
            ts = iso_s(bk.get("time"))
            if not ts:
                continue
            bids = sorted([(float(p), float(q)) for p, q in bk.get("bids") or [] if float(q) > 0], reverse=True)
            asks = sorted([(float(p), float(q)) for p, q in bk.get("asks") or [] if float(q) > 0])
            if bids and asks and bids[0][0] < asks[0][0]:
                books.append((ts, bids, asks))

t_start = books[0][0] + 60.0
b_ts, b_med = [], []
bh: deque = deque()
fair_diffs = []
for i, (ts, bids, asks) in enumerate(books):
    omid = (bids[0][0] + asks[0][0]) / 2.0
    lmid = val_at(lt_srv, lm_srv, ts)
    if not bh or ts - bh[-1][0] >= 1.0:
        bh.append((ts, (omid - lmid) / lmid * 1e4))
        while bh and ts - bh[0][0] > 3600:
            bh.popleft()
        if len(bh) >= 60:
            med = float(np.median([x[1] for x in bh]))
            b_ts.append(ts)
            b_med.append(med)
            fair_diffs.append((lmid * (1 + med / 1e4) - omid) / omid * 1e4)
b_ts, b_med = np.array(b_ts), np.array(b_med)
fd = np.array(fair_diffs)
P(f"- Ondo 完整深度快照 {len(books)} 帧（{(books[-1][0]-books[0][0])/60:.1f} min）；"
  f"`fair - ondo_mid` 分布（bps）：p5={np.percentile(fd,5):+.2f}，p10={np.percentile(fd,10):+.2f}，"
  f"p50={np.median(fd):+.2f}，p90={np.percentile(fd,90):+.2f}，p95={np.percentile(fd,95):+.2f}（std={np.std(fd):.2f}）。")


def basis_at(t):
    i = int(np.searchsorted(b_ts, t, side="right")) - 1
    return float(b_med[i]) if i >= 0 else None


l_mask = (lt_srv >= t_start) & (lt_srv <= books[-1][0])
lt_sub, lm_sub, lmic_sub = lt_srv[l_mask], lm_srv[l_mask], lmic_srv[l_mask]
chg = np.r_[True, np.diff(lm_sub) != 0]
lt_ev, lm_ev, lmic_ev = lt_sub[chg], lm_sub[chg], lmic_sub[chg]

evs = []
for i, (ts, _, _) in enumerate(books):
    if ts >= t_start:
        evs.append((ts, 0, i))
for i, ts in enumerate(lt_ev):
    evs.append((float(ts), 1, i))
for i, (ts, _, _, _) in enumerate(ondo_pub_trades):
    if ts >= t_start:
        evs.append((ts, 2, i))
evs.sort()

KS = (0.0, 0.5, 1.0, 2.0)
N_BLK = int(math.floor((books[-1][0] - t_start) / 300.0)) + 1


def sim_quote(name, *, center="ondo", d_target=3.0, d_min=2.0, d_max=4.5, d_cap=4.5,
              guard_cancel=1.0, guard_place=2.0, use_micro=False,
              guard_latency=0.164, place_latency=0.14, t_min_rest=5.0, min_reprice=0.5):
    cur_bids = cur_asks = omid = None
    cur_lmid = val_at(lt_srv, lm_srv, t_start)
    cur_lmic = val_at(lt_srv, lmic_srv, t_start)
    resting = {"buy": None, "sell": None}
    prev_t = t_start
    blk_tot = np.zeros(N_BLK)
    blk_q = np.zeros(N_BLK)
    blk_rew = {k: np.zeros(N_BLK) for k in KS}
    blk_d0 = np.zeros(N_BLK)
    blk_d1 = np.zeros(N_BLK)
    places = 0
    fills = []

    def valid(buy, px, lvls, mid):
        touch = lvls[0][0]
        if not (px < touch if buy else px > touch):
            return False
        sign = -1 if buy else 1
        if sign * (px - mid) / mid * 1e4 > d_cap + 1e-9:
            return False
        return sum(p * q for p, q in lvls if (p > px if buy else p < px)) >= 1000.0 - 1e-9

    def fv_px(buy, lvls, mid, fair):
        sign = -1 if buy else 1
        touch = lvls[0][0]
        raw = fair * (1 + sign * d_target / 1e4)
        px_t = math.floor(raw * 100 + 1e-9) / 100 if buy else math.ceil(raw * 100 - 1e-9) / 100
        cands = []
        for step in range(1, 20):
            p = round(touch + sign * 0.01 * step, 2)
            d = sign * (p - mid) / mid * 1e4
            if d > d_cap + 1e-9:
                break
            if valid(buy, p, lvls, mid) and sign * (p - fair) / fair * 1e4 >= guard_place - 1e-9:
                cands.append((abs(p - px_t), d, p))
        if not cands:
            return None
        cands.sort()
        return cands[0][2]

    for ts, kind, idx in evs:
        dt = ts - prev_t
        if dt > 0 and omid is not None:
            bi = min(N_BLK - 1, max(0, int((prev_t - t_start) / 300.0)))
            blk_tot[bi] += 2 * dt
            bas = basis_at(prev_t)
            lref = cur_lmic if use_micro else cur_lmid
            fair_p = lref * (1 + bas / 1e4) if bas is not None else None
            for side in ("buy", "sell"):
                o = resting[side]
                if o is None:
                    continue
                if o["cancel_at"] is not None and o["cancel_at"] <= prev_t:
                    resting[side] = None
                    continue
                act = min(dt, o["cancel_at"] - prev_t) if o["cancel_at"] is not None else dt
                if act > 0:
                    blk_q[bi] += act
                    sign = -1 if side == "buy" else 1
                    d_o = max(0.0, sign * (o["px"] - omid) / omid * 1e4)
                    if d_o <= 5.0 + 1e-9:
                        for k in KS:
                            blk_rew[k][bi] += act * math.exp(-k * d_o)
                    if fair_p is not None:
                        sf = sign * (o["px"] - fair_p) / fair_p * 1e4
                        if sf <= 0.0:
                            blk_d0[bi] += act
                        if sf < 1.0:
                            blk_d1[bi] += act
                if o["cancel_at"] is not None and o["cancel_at"] <= ts:
                    resting[side] = None
        prev_t = ts
        if kind == 2:
            _, ms, tpx, _ = ondo_pub_trades[idx]
            side = "buy" if ms > 0 else "sell"
            o = resting[side]
            if o is not None and (o["cancel_at"] is None or o["cancel_at"] > ts):
                if (tpx <= o["px"] + 1e-9) if side == "buy" else (tpx >= o["px"] - 1e-9):
                    l0 = val_at(lt_srv, lm_srv, ts)
                    l1 = val_at(lt_srv, lm_srv, ts + 1.0)
                    bas = basis_at(ts) or 0.0
                    fair_now = l0 * (1 + bas / 1e4)
                    s = 1.0 if side == "buy" else -1.0
                    fills.append((s * (fair_now - o["px"]) / fair_now * 1e4, s * (l1 - o["px"]) / o["px"] * 1e4))
                    resting[side] = None
            continue
        if kind == 0:
            _, cur_bids, cur_asks = books[idx]
            omid = (cur_bids[0][0] + cur_asks[0][0]) / 2.0
        else:
            cur_lmid = lm_ev[idx]
            cur_lmic = lmic_ev[idx]
        if cur_bids is None or cur_asks is None:
            continue
        bas = basis_at(ts)
        if bas is None:
            continue
        lref = cur_lmic if use_micro else cur_lmid
        fair = lref * (1 + bas / 1e4)
        for buy, side, lvls in ((True, "buy", cur_bids), (False, "sell", cur_asks)):
            o = resting[side]
            if o is not None and o["cancel_at"] is not None:
                continue
            sign = -1 if buy else 1
            touch = lvls[0][0]
            if o is not None:
                sf = sign * (o["px"] - fair) / fair * 1e4
                if sf < guard_cancel - 1e-9 or not (o["px"] < touch if buy else o["px"] > touch):
                    o["cancel_at"] = ts + guard_latency
                    continue
                if not valid(buy, o["px"], lvls, omid):
                    if ts - o["placed_at"] >= t_min_rest:
                        o["cancel_at"] = ts + place_latency
                    continue
                d_o = sign * (o["px"] - omid) / omid * 1e4
                if center == "ondo":
                    if d_min - 1e-9 <= d_o <= d_max + 1e-9:
                        continue
                    raw = omid * (1 + sign * d_target / 1e4)
                    by_d = math.floor(raw * 100 + 1e-9) / 100 if buy else math.ceil(raw * 100 - 1e-9) / 100
                    by_t = round(touch + sign * 0.01, 2)
                    cand = min(by_d, by_t) if buy else max(by_d, by_t)
                    if not (valid(buy, cand, lvls, omid) and sign * (cand - fair) / fair * 1e4 >= guard_place - 1e-9):
                        continue
                else:
                    if d_min - 1e-9 <= sf <= d_max + 1e-9:
                        continue
                    cand = fv_px(buy, lvls, omid, fair)
                    if cand is None:
                        continue
                if ts - o["placed_at"] >= t_min_rest and abs(cand - o["px"]) / o["px"] * 1e4 >= min_reprice - 1e-9:
                    o["cancel_at"] = ts + place_latency
            else:
                if center == "ondo":
                    raw = omid * (1 + sign * d_target / 1e4)
                    by_d = math.floor(raw * 100 + 1e-9) / 100 if buy else math.ceil(raw * 100 - 1e-9) / 100
                    by_t = round(touch + sign * 0.01, 2)
                    cand = min(by_d, by_t) if buy else max(by_d, by_t)
                    if not (valid(buy, cand, lvls, omid) and sign * (cand - fair) / fair * 1e4 >= guard_place - 1e-9):
                        cand = None
                else:
                    cand = fv_px(buy, lvls, omid, fair)
                if cand is not None:
                    resting[side] = {"px": cand, "placed_at": ts + place_latency, "cancel_at": None}
                    places += 1

    valid_blk = blk_tot > 60.0
    hrs = float(blk_tot.sum()) / 7200.0
    return dict(
        name=name,
        tot=blk_tot[valid_blk],
        q=blk_q[valid_blk],
        rew={k: blk_rew[k][valid_blk] for k in KS},
        d0=blk_d0[valid_blk],
        d1=blk_d1[valid_blk],
        pl_hr=places / hrs,
        fills=fills,
    )


cfgs = [
    ("Base (Ondo d=3, gc=1/2, 293ms)", dict(center="ondo", d_target=3.0, guard_cancel=1.0, guard_place=2.0, guard_latency=0.293)),
    ("Base + FastGuard (164ms)", dict(center="ondo", d_target=3.0, guard_cancel=1.0, guard_place=2.0, guard_latency=0.164)),
    ("Base + gc=1.5/2.5 (164ms)", dict(center="ondo", d_target=3.0, guard_cancel=1.5, guard_place=2.5, guard_latency=0.164)),
    ("Base + gc=2.0/3.0 (164ms)", dict(center="ondo", d_target=3.0, guard_cancel=2.0, guard_place=3.0, guard_latency=0.164)),
    ("FV-mid d=2.5 [2,4.5] gc=1/2", dict(center="fv", d_target=2.5, d_min=2.0, d_max=4.5, guard_cancel=1.0, guard_place=2.0, guard_latency=0.164)),
    ("FV-mid d=3.0 [2,4.5] gc=1/2", dict(center="fv", d_target=3.0, d_min=2.0, d_max=4.5, guard_cancel=1.0, guard_place=2.0, guard_latency=0.164)),
    ("FV-mid d=3.0 [2,4.5] gc=1.5/2.5", dict(center="fv", d_target=3.0, d_min=2.0, d_max=4.5, guard_cancel=1.5, guard_place=2.5, guard_latency=0.164)),
    ("FV-mid d=3.5 [2,4.5] gc=1.5/2.5", dict(center="fv", d_target=3.5, d_min=2.0, d_max=4.5, guard_cancel=1.5, guard_place=2.5, guard_latency=0.164)),
    ("FV-mic d=3.0 [2,4.5] gc=1/2", dict(center="fv", d_target=3.0, d_min=2.0, d_max=4.5, guard_cancel=1.0, guard_place=2.0, use_micro=True, guard_latency=0.164)),
    ("FV-mic d=3.0 [2,4.5] gc=1.5/2.5", dict(center="fv", d_target=3.0, d_min=2.0, d_max=4.5, guard_cancel=1.5, guard_place=2.5, use_micro=True, guard_latency=0.164)),
]
sims = [sim_quote(n, **kw) for n, kw in cfgs]
base = sims[0]
nb_v = len(base["tot"])
blk_idx = RNG.integers(0, nb_v, (B_BLK, nb_v))

P(f"5 分钟块自助法（块数 {nb_v}，{B_BLK} 次重采样），`R(k)` 相对基线 `Base` 的百分比 [95% CI]：")
P("| 策略 | 挂单占比 Q% | R(k=0) [CI] | R(k=0.5) | R(k=1.0) [CI] | R(k=2.0) | 暴露<=0bp | 暴露<1bp | 重挂/h | 模拟成交(edge) |")
P("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
for r in sims:
    q_pct = r["q"].sum() / r["tot"].sum() * 100
    d0_pct = r["d0"].sum() / r["tot"].sum() * 100
    d1_pct = r["d1"].sum() / r["tot"].sum() * 100
    r_strs = {}
    for k in KS:
        pt = r["rew"][k].sum() / base["rew"][k].sum() * 100
        boots = r["rew"][k][blk_idx].sum(1) / base["rew"][k][blk_idx].sum(1) * 100
        lo, hi = np.percentile(boots, 2.5), np.percentile(boots, 97.5)
        r_strs[k] = f"{pt:5.1f}% [{lo:5.1f},{hi:5.1f}]" if k in (0.0, 1.0) else f"{pt:5.1f}%"
    f_str = f"{len(r['fills'])} ({np.mean([x[0] for x in r['fills']]):+.2f})" if r["fills"] else "0"
    P(f"| {r['name']} | {q_pct:5.1f}% | {r_strs[0.0]} | {r_strs[0.5]} | {r_strs[1.0]} | {r_strs[2.0]} | "
      f"{d0_pct:5.2f}% | {d1_pct:5.2f}% | {r['pl_hr']:5.0f} | {f_str} |")

txt = "\n".join(out) + "\n"
out_path = OUT_DIR / f"phase2-output-{DAY}.md"
out_path.write_text(txt)
print(txt)
print(f"wrote {out_path}")
