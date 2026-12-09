"""14 问题 2：冻结前向策略 ×scale 时，各场所同时占用的名义额与初始保证金峰值。
用法: python -I capital_fit.py <run_dir> [scale]
同一标的在 io 上的多个配对按净仓合并（同一个 io 账户）；对冲腿按场所分开。
shortcut: 价格取各标的最近一次成交价，不按分钟盯市；保证金按交易所允许的最大杠杆（下限）与 5x（实际可用）两档。"""
import csv, glob, os, sys

run, scale = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 4.0
MAXLEV = {  # 2026-12-09 HL meta / lighter orderBookDetails（01-sources/）
    ("io", "SNDK"): 15, ("io", "NBIS"): 15, ("io", "EWY"): 25, ("io", "DRAM"): 25, ("io", "PRL"): 3, ("io", "XIAOMI"): 10,
    ("tradexyz", "SNDK"): 10, ("tradexyz", "EWY"): 20, ("tradexyz", "DRAM"): 20, ("tradexyz", "NBIS"): 10,
    ("lighter", "DRAM"): 20, ("lighter", "EWY"): 20, ("lighter", "XIAOMI"): 10, ("lighter", "NBIS"): 10,
    ("lighter", "SNDK"): 15, ("lighter", "PRL"): 3, ("lighter-rh", "SNDK"): 10,
}
events = []
for f in glob.glob(f"{run}/*-slip2-fills.csv"):
    pair = os.path.basename(f).replace("-slip2-fills.csv", "")
    sym, hedge = pair.split("-", 1)
    for r in csv.DictReader(open(f)):
        px = (float(r["buy_px"]) + float(r["sell_px"])) / 2
        events.append((int(r["minute_ts"]), pair, sym, hedge, float(r["entropy_position"]), float(r["hedge_position"]), px))
events.sort()
pos, last_px = {}, {}  # pair -> (entropy qty, hedge qty)
peak = {"gross": 0.0, "im_max": 0.0, "im5": 0.0}
per_venue_peak = {}
for t, pair, sym, hedge, ep, hp, px in events:
    pos[pair] = (sym, hedge, ep, hp); last_px[sym] = px
    venue = {}
    io_net = {}
    for s, h, e, hq in pos.values():
        io_net[s] = io_net.get(s, 0.0) + e
        venue[(h, s)] = venue.get((h, s), 0.0) + hq
    for s, q in io_net.items():
        venue[("io", s)] = q
    gross = im_max = 0.0
    by_v = {}
    for (v, s), q in venue.items():
        n = abs(q) * last_px[s] * scale
        gross += n; im_max += n / MAXLEV[(v, s)]
        by_v[v] = by_v.get(v, 0.0) + n
    peak["gross"] = max(peak["gross"], gross); peak["im_max"] = max(peak["im_max"], im_max)
    peak["im5"] = max(peak["im5"], gross / 5)
    for v, n in by_v.items():
        per_venue_peak[v] = max(per_venue_peak.get(v, 0.0), n)
print(f"scale x{scale:g}  fills {len(events)}")
print(f"峰值总名义额（各场所之和）${peak['gross']:,.0f}")
print(f"峰值初始保证金：按最大杠杆 ${peak['im_max']:,.0f}；按 5x ${peak['im5']:,.0f}")
print("各场所峰值名义额（不同时刻）:", {v: round(n) for v, n in sorted(per_venue_peak.items())})
print(f"各场所峰值 ÷5 之和（资金分散在 4 个场所时需要的保证金）${sum(per_venue_peak.values())/5:,.0f}")
