"""粗筛（非结论证据）：一天 arcus ANT 成交额、价差、对手方集中度、taker 视角 markout。
用法: python -I screen_arcus_day.py logs/ticks-ant/2026-12-08
shortcut: 用 bbo 推送（top 变化）作中价、取 srv_ms；结论级要换带序号 L2 增量。"""
import bisect, collections, csv, gzip, json, statistics, sys

d = sys.argv[1]
ts, mid, sp = [], [], []
with open(f"{d}/arcus.ANT.csv") as f:
    for r in csv.DictReader(f):
        b, a = float(r["bid"]), float(r["ask"])
        if b > 0 and a > b:
            ts.append(int(r["srv_ms"])); m = (a + b) / 2; mid.append(m); sp.append((a - b) / m * 1e4)

def mid_at(t):
    i = bisect.bisect_right(ts, t) - 1
    return mid[i] if i >= 0 else None

seen, tr = set(), []
with gzip.open(f"{d}/arcus.raw.tsv.gz", "rt") as f:
    for line in f:
        if '"channel":"trades"' not in line:
            continue
        m = json.loads(line.split("\t", 2)[2])
        if m.get("type") != "channel_data":
            continue
        for t in m["contents"]:
            if t["tradeId"] in seen:
                continue
            seen.add(t["tradeId"])
            tr.append((t["timestamp"] // 1000, 1 if t["side"] == "BUY" else -1, float(t["price"]),
                       float(t["size"]), t["makerAddress"], t["takerAddress"]))

H = (0, 1000, 5000, 30000)
q = statistics.quantiles(sp, n=10)
print(f"arcus ANT spread bp p10/p50/p90: {q[0]:.3f}/{statistics.median(sp):.3f}/{q[-1]:.3f}  bbo rows {len(ts)}")
tot = sum(p * s for _, _, p, s, _, _ in tr)
print(f"trades {len(tr)}  notional ${tot:,.0f}  makers {len({x[4] for x in tr})}  takers {len({x[5] for x in tr})}")

agg = {k: collections.defaultdict(lambda: [0, 0.0] + [0.0] * len(H)) for k in ("maker", "taker")}
allw = [0.0] * len(H)
for ms, sg, px, sz, mk, tk in tr:
    usd = px * sz
    mos = []
    for h in H:
        m = mid_at(ms + h)
        mos.append(0.0 if m is None else sg * (m - px) / px * 1e4)  # taker 视角 bp
    for k, addr in (("maker", mk), ("taker", tk)):
        a = agg[k][addr]; a[0] += 1; a[1] += usd
        for i, mo in enumerate(mos):
            a[2 + i] += mo * usd
    for i, mo in enumerate(mos):
        allw[i] += mo * usd

print("\nnotional 加权 taker markout bp (t+0 即 -半价差):", {h: round(v / tot, 3) for h, v in zip(H, allw)})
for k in ("maker", "taker"):
    print(f"\ntop {k} by notional  | n  usd  share  taker-markout bp @0/1s/5s/30s")
    for addr, a in sorted(agg[k].items(), key=lambda x: -x[1][1])[:8]:
        print(f"{addr[:10]} {a[0]:6d} {a[1]:12,.0f} {a[1]/tot:6.1%} " + " ".join(f"{a[2+i]/a[1]:7.2f}" for i in range(len(H))))
