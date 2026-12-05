"""Hedge-cost phase 1 measurements (read-only).

    uv run --no-project --with numpy python .scratch/ondo-lp-maker-build/assets/phase1/phase1.py [DAY]

Inputs: live/logs/maker-live.db (ledger), logs/xbooks-1s/<DAY>/*.SNDK.csv (1 s books),
logs/ticks/<DAY>/{lighter,ondo}.SNDK.csv (ms top of book). Every mean / percentile carries
a bootstrap 95% CI (2000 resamples; percentile method; seed 7).
"""
from __future__ import annotations

import bisect
import json
import sqlite3
import sys
from collections import defaultdict, deque
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
DAY = sys.argv[1] if len(sys.argv) > 1 else "2026-12-05"
RNG = np.random.default_rng(7)
B = 2000


def ci(x, stat=np.mean, cluster=None):
    """(estimate, lo, hi); `cluster` = group labels resampled as units."""
    x = np.asarray(x, float)
    if len(x) == 0:
        return (float("nan"),) * 3
    if cluster is None:
        idx = RNG.integers(0, len(x), (B, len(x)))
        boots = np.array([stat(x[i]) for i in idx])
    else:
        groups = defaultdict(list)
        for i, g in enumerate(cluster):
            groups[g].append(i)
        gl = list(groups.values())
        boots = []
        for _ in range(B):
            pick = RNG.integers(0, len(gl), len(gl))
            boots.append(stat(x[np.concatenate([gl[k] for k in pick])]))
        boots = np.array(boots)
    return float(stat(x)), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def wmean_ci(x, w):
    """Notional-weighted mean with a bootstrap CI over fills."""
    x, w = np.asarray(x, float), np.asarray(w, float)
    idx = RNG.integers(0, len(x), (B, len(x)))
    boots = (x[idx] * w[idx]).sum(1) / w[idx].sum(1)
    return float((x * w).sum() / w.sum()), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def fmt(t, d=2):
    return f"{t[0]:+.{d}f} [{t[1]:+.{d}f}, {t[2]:+.{d}f}]"


# ---------------------------------------------------------------- data
db = sqlite3.connect(f"file:{ROOT}/live/logs/maker-live.db?mode=ro", uri=True)
EV = [(s, t, k, v, c, f, json.loads(d) if d else {})
      for s, t, k, v, c, f, d in db.execute(
          "select seq,ts,kind,venue,coid,fill_id,data from events order by seq")]


def load_1s(venue):
    out = {}
    for line in (ROOT / f"logs/xbooks-1s/{DAY}/{venue}.SNDK.csv").read_text().splitlines()[1:]:
        ts, _age, b, a = line.split(",")
        if not (b and a):
            continue
        bp, bq = map(float, b.split("|")[0].split(":"))
        ap, aq = map(float, a.split("|")[0].split(":"))
        out[int(ts)] = (bp, bq, ap, aq)
    return out


BOOKS = {v: load_1s(v) for v in ("lighter", "hl-xyz", "arcus")}
T_LO = min(BOOKS["lighter"]) + 5


def mid_at(venue, t, micro=False):
    row = BOOKS[venue].get(int(np.floor(t)))
    if row is None:
        return None
    bp, bq, ap, aq = row
    return (bp * aq + ap * bq) / (bq + aq) if micro else (bp + ap) / 2


ondo_fills = [dict(seq=s, ts=t, coid=c, fid=f, **d) for s, t, k, v, c, f, d in EV
              if k == "fill" and v == "ondo"]
pushes = {d.get("push_fill_id"): dict(ts=t, coid=c, **d) for s, t, k, v, c, f, d in EV if k == "fill_push"}
for o in ondo_fills:
    o["push"] = pushes.get(o["fid"])
    o["s"] = 1 if o["side"] == "buy" else -1

hedges = []  # one per Lighter hedge IOC
by_coid = {}
for s, t, k, v, c, f, d in EV:
    if v != "lighter" or not c or "-hedge-" not in c:
        continue
    if k == "intent" and d.get("action") == "place":
        h = dict(coid=c, intent=t, mid=d["mid"], side=d["side"], fills=[], result=None, final=None)
        hedges.append(h)
        by_coid[c] = h
    elif c in by_coid:
        h = by_coid[c]
        if k == "place_result":
            h["result"] = t
        elif k == "fill":
            h["fills"].append(dict(ts=t, px=d["px"], qty=d["qty"]))
        elif k == "order_final":
            h["final"] = t

out = []
P = out.append

# ---------------------------------------------------------------- 1. latency chain
P("## 1. 延迟链（秒）")
pending = sorted([o for o in ondo_fills if o["push"]], key=lambda o: o["push"]["ts"])
seg = defaultdict(list)
for o in pending:
    seg["a Ondo 撮合 → 收到推送"].append(o["push"]["ts"] - o["ts"])
pi = 0
for h in hedges:
    trig = []
    while pi < len(pending) and pending[pi]["push"]["ts"] <= h["intent"]:
        trig.append(pending[pi])
        pi += 1
    if not trig or not h["fills"]:
        continue
    first, last = trig[0], trig[-1]
    t_l = min(f["ts"] for f in h["fills"])
    seg["b 触发推送 → 对冲意图"].append(h["intent"] - last["push"]["ts"])
    if h["intent"] - first["push"]["ts"] > 5:
        seg["（不足最小名义额、攒到下一笔的等待）"].append(h["intent"] - first["push"]["ts"])
    seg["c 对冲意图 → Lighter 成交"].append(t_l - h["intent"])
    if h["result"]:
        seg["d Lighter 成交 → WS 确认"].append(h["result"] - t_l)
    if h["final"] and h["result"]:
        seg["e WS 确认 → REST 入账收尾"].append(h["final"] - h["result"])
    seg["Σ 触发成交撮合 → Lighter 成交"].append(t_l - last["ts"])
P("| 段 | n | p50 [95% CI] | p90 | p99 | max |")
P("| --- | --- | --- | --- | --- | --- |")
for name, xs in seg.items():
    x = np.array(xs)
    p50 = ci(x, np.median)
    P(f"| {name} | {len(x)} | {p50[0]:.3f} [{p50[1]:.3f}, {p50[2]:.3f}] | {np.percentile(x, 90):.3f} | "
      f"{np.percentile(x, 99):.3f} | {x.max():.3f} |")

# ---------------------------------------------------------------- basis per venue
basis = {}
for v in BOOKS:
    bs = []
    for o in ondo_fills:
        p = o["push"]
        if p and p.get("ondo_mid") and o["ts"] >= T_LO:
            m = p["hedge_mid"] if v == "lighter" and p.get("hedge_mid") else mid_at(v, p["ts"])
            if m:
                bs.append(p["ondo_mid"] / m - 1)
    basis[v] = float(np.median(bs)) if bs else 0.0
P("")
P("Ondo 相对各场所的价差（成交时刻中位数，bps）：" + "，".join(f"{v} {basis[v] * 1e4:+.2f}" for v in basis))

# ---------------------------------------------------------------- 2. markouts
P("")
P("## 2. Markout（bps，正 = 对我们有利；公允价 = 场所价 ×（1 + 价差中位数））")
H = (-5, -2, -1, 0, 1, 2, 3, 5, 10, 30)
F2 = [o for o in ondo_fills if o["ts"] >= T_LO]
P(f"样本：1 s 数据覆盖内的 Ondo 成交 {len(F2)} 笔。")
P("| 公允价 | " + " | ".join(f"{h:+d}s" for h in H) + " |")
P("| --- |" + " --- |" * len(H))
for label, v, micro in (("Lighter mid", "lighter", False), ("Lighter 微观价", "lighter", True),
                        ("hl-xyz mid", "hl-xyz", False), ("arcus mid", "arcus", False)):
    cells = []
    for h in H:
        xs = []
        for o in F2:
            m = mid_at(v, o["ts"] + h, micro)
            if m:
                xs.append(o["s"] * (m * (1 + basis[v]) - o["px"]) / o["px"] * 1e4)
        e = ci(xs)
        cells.append(f"{e[0]:+.2f} [{e[1]:+.1f}, {e[2]:+.1f}]")
    P(f"| {label} | " + " | ".join(cells) + " |")

# ---------------------------------------------------------------- 3. implementation shortfall
P("")
P("## 3. 逐笔成本分解（bps of Ondo 成交名义额，按数量加权到每笔）")
# match by trade time (the ledger books Lighter fills ~1.3 s late) and by direction: a Lighter
# sell hedges unhedged Ondo buys; Ondo fills that offset each other before a hedge are "netted"
alloc = defaultdict(list)  # ondo seq -> [(qty, pxL, M_send)]
netted = defaultdict(float)
lots: deque = deque()      # [signed qty, ondo seq], all one sign
fills_t = sorted(((t, s, v, c, d) for s, t, k, v, c, f, d in EV if k == "fill"), key=lambda r: (r[0], r[1]))
for t, s, v, c, d in fills_t:
    sg = 1 if d["side"] == "buy" else -1
    rem = d["qty"]
    if v == "ondo":
        while rem > 1e-12 and lots and np.sign(lots[0][0]) == -sg:
            take = min(rem, abs(lots[0][0]))
            netted[lots[0][1]] += take
            netted[s] += take
            rem -= take
            lots[0][0] += sg * take
            if abs(lots[0][0]) < 1e-12:
                lots.popleft()
        if rem > 1e-12:
            lots.append([sg * rem, s])
    elif v == "lighter" and c in by_coid:
        while rem > 1e-12 and lots and np.sign(lots[0][0]) == -sg:
            take = min(rem, abs(lots[0][0]))
            alloc[lots[0][1]].append((take, d["px"], by_coid[c]["mid"]))
            rem -= take
            lots[0][0] += sg * take
            if abs(lots[0][0]) < 1e-12:
                lots.popleft()
rows = []
for o in ondo_fills:
    p, a = o["push"], alloc.get(o["seq"])
    if not (p and p.get("hedge_mid") and a) or abs(sum(x[0] for x in a) - o["qty"]) > 1e-9:
        continue
    s, px, m0, b = o["s"], o["px"], p["hedge_mid"], basis["lighter"]
    w = [x[0] / o["qty"] for x in a]
    m_send = sum(wi * x[2] for wi, x in zip(w, a))
    px_l = sum(wi * x[1] for wi, x in zip(w, a))
    r = dict(edge=s * (m0 * (1 + b) - px), basis=-s * m0 * b, latency=s * (m_send - m0),
             execution=s * (px_l - m_send), fee=-o["fee"] / o["qty"])
    r = {k: v / px * 1e4 for k, v in r.items()}
    r["total"] = sum(r.values())
    r["w"] = px * o["qty"]
    r["check"] = (s * (px_l - px) - o["fee"] / o["qty"]) / px * 1e4
    rows.append(r)
P(f"样本：fill_push 带 Lighter mid 且对冲完整匹配的 Ondo 成交 {len(rows)} 笔；"
  f"对冲前与反向成交相互抵消（不经 Lighter）的 Ondo 成交 {sum(1 for v in netted.values() if v > 0)} 笔，未计入。")
P("| 分项 | 含义 | 名义额加权均值 [95% CI] | 中位数 |")
P("| --- | --- | --- | --- |")
names = {"edge": "成交时相对公允价的边际（负 = 逆向选择 / 挂单已过时）",
         "basis": "Ondo–Lighter 结构性价差（平仓时大体回吐）",
         "latency": "成交 → 发出对冲之间 Lighter mid 的漂移",
         "execution": "对冲成交价相对发单时 mid（半价差 + 滑点）",
         "fee": "Ondo 手续费（Lighter 0）", "total": "合计"}
for k, label in names.items():
    P(f"| {k} | {label} | {fmt(wmean_ci([r[k] for r in rows], [r['w'] for r in rows]))} | "
      f"{np.median([r[k] for r in rows]):+.2f} |")
P(f"核对：分项合计与逐笔 FIFO 对冲损益最大差 {max(abs(r['total'] - r['check']) for r in rows):.2e} bps。")

# ---------------------------------------------------------------- 5. conditional fill probability
P("")
P("## 5. 条件成交概率（每个挂单秒；之前 2 秒 Lighter 朝不利方向动过 ≥ X bps vs 没有）")
place, live, quotes = {}, {}, []
for s, t, k, v, c, f, d in EV:
    if v != "ondo" or not c:
        continue
    if k == "intent" and d.get("action") == "place":
        place[c] = (d["side"], d["px"])
    elif k == "place_result" and d.get("result") == "accepted" and c in place:
        live[c] = t
    elif k == "order_final" and c in live:
        quotes.append((c, live.pop(c), t) + place[c])
fill_sec = {(o["coid"], int(np.ceil(o["ts"]))) for o in ondo_fills}
for X in (1.0, 2.0):
    ys, moved, cl = [], [], []
    for c, t0, t1, side, px in quotes:
        if t0 < T_LO:
            continue
        sgn = 1 if side == "buy" else -1
        for t in range(int(np.floor(t0)) + 1, int(np.ceil(t1)) + 1):
            m_now, m_prev = mid_at("lighter", t - 1), mid_at("lighter", t - 3)
            if not (m_now and m_prev):
                continue
            adverse = -sgn * (m_now - m_prev) / m_prev * 1e4  # buy quote: Lighter fell
            moved.append(adverse >= X)
            ys.append((c, t) in fill_sec)
            cl.append(c)
    ys, moved = np.array(ys, float), np.array(moved)
    data = np.stack([ys, moved.astype(float)], 1)

    def ratio(dd):
        a, b2 = dd[dd[:, 1] == 1, 0], dd[dd[:, 1] == 0, 0]
        return (a.mean() / b2.mean()) if len(a) and b2.mean() > 0 else np.nan

    idx_groups = defaultdict(list)
    for i, g in enumerate(cl):
        idx_groups[g].append(i)
    gl = list(idx_groups.values())
    boots = []
    for _ in range(B):
        pick = np.concatenate([gl[k] for k in RNG.integers(0, len(gl), len(gl))])
        boots.append(ratio(data[pick]))
    boots = np.array([b for b in boots if np.isfinite(b)])
    P(f"- X = {X:g} bps：挂单秒 {len(ys)}（动过 {int(moved.sum())}），成交 {int(ys.sum())}；"
      f"P(成交|动过) = {ys[moved].mean() * 100:.2f}%，P(成交|没动) = {ys[~moved].mean() * 100:.2f}%，"
      f"比值 {ratio(data):.2f} [{np.percentile(boots, 2.5):.2f}, {np.percentile(boots, 97.5):.2f}]（按挂单聚类）")

# ---------------------------------------------------------------- 4. lead-lag on ms ticks
P("")
P("## 4. Ondo 与 Lighter 领先滞后（毫秒数据）")


def load_ticks(venue, col):
    ts, mid = [], []
    for line in (ROOT / f"logs/ticks/{DAY}/{venue}.SNDK.csv").read_text().splitlines()[1:]:
        r = line.split(",")
        if r[col] and r[2] and r[4]:
            ts.append(int(r[col]) / 1000)
            mid.append(np.log((float(r[2]) + float(r[4])) / 2))
    ts, mid = np.array(ts), np.array(mid)
    o = np.argsort(ts, kind="stable")
    ts, mid = ts[o], mid[o]
    keep = np.r_[True, np.diff(mid) != 0]  # mid changes only
    return ts[keep], mid[keep]


def hy(t1, x1, t2, x2):
    """Hayashi-Yoshida covariance of returns on asynchronous grids."""
    r1, s1, e1 = np.diff(x1), t1[:-1], t1[1:]
    r2, s2, e2 = np.diff(x2), t2[:-1], t2[1:]
    cum = np.r_[0, np.cumsum(r2)]
    lo = np.searchsorted(e2, s1, side="right")   # first j with e2 > s1
    hi = np.searchsorted(s2, e1, side="left")    # first j with s2 >= e1
    return float(np.sum(r1 * (cum[hi] - cum[lo]) * (hi > lo)))


for col, label in ((1, "交易所时间戳"), (0, "本机收到时间")):
    to, xo = load_ticks("ondo", col)
    tl, xl = load_ticks("lighter", col)
    lo_t, hi_t = max(to[0], tl[0]), min(to[-1], tl[-1])
    mo, ml = (to >= lo_t) & (to <= hi_t), (tl >= lo_t - 5) & (tl <= hi_t + 5)
    to, xo, tl, xl = to[mo], xo[mo], tl[ml], xl[ml]
    lags = np.round(np.arange(-3.0, 3.0001, 0.05), 3)
    norm = np.sqrt(np.sum(np.diff(xo) ** 2) * np.sum(np.diff(xl) ** 2))
    curve = np.array([hy(to, xo, tl + lag, xl) for lag in lags]) / norm
    k = int(np.argmax(curve))
    # block bootstrap of the peak lag: 5-minute blocks of Ondo intervals
    blocks = np.floor((to[:-1] - lo_t) / 300).astype(int)
    per_block = np.zeros((blocks.max() + 1, len(lags)))
    for bi in range(blocks.max() + 1):
        sel = np.r_[blocks == bi, False]
        sel_idx = np.where(sel)[0]
        if len(sel_idx) == 0:
            continue
        a, z = sel_idx[0], sel_idx[-1] + 2
        per_block[bi] = [hy(to[a:z], xo[a:z], tl + lag, xl) for lag in lags]
    peaks = [lags[np.argmax(per_block[RNG.integers(0, len(per_block), len(per_block))].sum(0))]
             for _ in range(B)]
    P(f"- {label}：窗口 {(hi_t - lo_t) / 60:.0f} 分钟，Ondo mid 变动 {len(to) - 1} 次、Lighter {len(tl) - 1} 次；"
      f"HY 相关峰值 {curve[k]:.2f} 在滞后 {lags[k]:+.2f} s（正 = Lighter 领先），"
      f"峰值滞后 95% CI [{np.percentile(peaks, 2.5):+.2f}, {np.percentile(peaks, 97.5):+.2f}] s；"
      f"同期（0 s）相关 {curve[len(lags) // 2]:.2f}")
    top = np.argsort(curve)[::-1][:5]
    P("  前 5 个滞后：" + "，".join(f"{lags[i]:+.2f}s→{curve[i]:.2f}" for i in sorted(top)))

# information share: VECM on a 100 ms grid (recv clock), 10 lags
to, xo = load_ticks("ondo", 0)
tl, xl = load_ticks("lighter", 0)
lo_t, hi_t = max(to[0], tl[0]), min(to[-1], tl[-1])
grid = np.arange(lo_t, hi_t, 0.1)
po = xo[np.searchsorted(to, grid, side="right") - 1]
pl = xl[np.searchsorted(tl, grid, side="right") - 1]


def info_share(po, pl, k=10):
    d = np.diff(np.stack([po, pl], 1), axis=0)
    ec = (po - pl)[:-1]
    Y = d[k:]
    X = [np.ones(len(Y)), ec[k:]]
    for j in range(1, k + 1):
        X += [d[k - j:-j, 0], d[k - j:-j, 1]]
    X = np.stack(X, 1)
    coef, *_ = np.linalg.lstsq(X, Y, rcond=None)
    resid = Y - X @ coef
    alpha = coef[1]                                  # (alpha_ondo, alpha_lighter)
    omega = np.cov(resid.T)
    g = np.array([alpha[1], -alpha[0]]) / (alpha[1] - alpha[0])  # component share
    out = []
    for order in ((0, 1), (1, 0)):
        om = omega[np.ix_(order, order)]
        F = np.linalg.cholesky(om)
        gg = g[list(order)]
        v = gg @ F
        share = v ** 2 / (gg @ om @ gg)
        out.append(dict(zip([("ondo", "lighter")[i] for i in order], share)))
    lo_i = min(o["lighter"] for o in out)
    hi_i = max(o["lighter"] for o in out)
    return g, lo_i, hi_i


g, lo_i, hi_i = info_share(po, pl)
nb = int((hi_t - lo_t) // 300)
bs = []
for _ in range(300):
    pick = RNG.integers(0, nb, nb)
    idx = np.concatenate([np.arange(b * 3000, min((b + 1) * 3000, len(po))) for b in pick])
    try:
        _, a1, a2 = info_share(po[idx], pl[idx])
        bs.append((a1 + a2) / 2)
    except np.linalg.LinAlgError:
        pass
P(f"- 信息份额（VECM，100 ms 网格，10 阶滞后，本机时钟）：Lighter 份额 {lo_i:.2f}–{hi_i:.2f}（两种排序上下界），"
  f"中点 95% CI [{np.percentile(bs, 2.5):.2f}, {np.percentile(bs, 97.5):.2f}]（5 分钟块自助，300 次）；"
  f"组分份额 Lighter {g[1]:.2f}")

print("\n".join(out))
