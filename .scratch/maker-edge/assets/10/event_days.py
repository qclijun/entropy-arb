"""10 H3 粗筛：SNDK 等前向回放（参数 2026-10-22 冻结）的逐笔 fill_edge 按 ET 日汇总，
算「所有正收益日都算事件日」时事件策略的上界，与 $12/天比。
用法: python -I event_days.py logs/forward/20261022-0050/runs/20261209-0900 [scale]"""
import collections, csv, datetime, glob, os, sys
run, scale = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 4.0  # $500/腿 → $2,000/腿 线性放大（乐观）
ET = datetime.timezone(datetime.timedelta(hours=-5))
day = collections.defaultdict(float); pairs = collections.defaultdict(lambda: collections.defaultdict(float))
first = last = None
for f in sorted(glob.glob(f"{run}/*-slip2-fills.csv")):
    pair = os.path.basename(f).replace("-slip2-fills.csv", "")
    for r in csv.DictReader(open(f)):
        t = int(r["minute_ts"]); d = datetime.datetime.fromtimestamp(t, ET).date()
        e = float(r["fill_edge_usd"]); day[d] += e; pairs[pair][d] += e
        first = min(first or t, t); last = max(last or t, t)
start = datetime.date(2026, 10, 22); end = datetime.datetime.fromtimestamp(last, ET).date()
ndays = (end - start).days + 1
tot = sum(day.values()); pos = sum(v for v in day.values() if v > 0)
print(f"run {run}  ET {start}..{end}  {ndays} 日历日  pairs {len(pairs)}  scale x{scale:g}")
print(f"全部 fill_edge 合计 ${tot:.2f} → ${tot/ndays:.3f}/天（x{scale:g} = ${tot/ndays*scale:.2f}/天）")
print(f"上界（所有正收益日都当事件日、负日不交易）${pos:.2f} → ${pos/ndays:.3f}/天（x{scale:g} = ${pos/ndays*scale:.2f}/天）")
print("\n日 PnL 前 10（ET 日，$，x1）：")
for d, v in sorted(day.items(), key=lambda x: -x[1])[:10]:
    top = max(pairs, key=lambda p: pairs[p].get(d, 0))
    print(f"  {d} {d.strftime('%a')}  {v:8.2f}   最大贡献 {top} {pairs[top].get(d,0):.2f}")
print("\n各配对合计（$，x1）：", {p: round(sum(v.values()), 2) for p, v in sorted(pairs.items())})
assert abs(sum(sum(v.values()) for v in pairs.values()) - tot) < 1e-6

# —— 按覆盖日重算：只计「任一配对该 ET 日 ≥ 720 分钟有数据」的日子 ——
cov = collections.Counter()
for f in glob.glob(f"{run}/*-test.csv"):
    seen = collections.Counter()
    for r in csv.DictReader(open(f)):
        seen[datetime.datetime.fromtimestamp(int(r["minute_ts"]), ET).date()] += 1
    for d, n in seen.items():
        cov[d] = max(cov[d], n)
covered = sorted(d for d, n in cov.items() if n >= 720)
# 冻结定义里能从日历核实的事件日：休市 ≥ 1 天后的首个美股交易日（周一、感恩节后 11-27）
US_CLOSED = {datetime.date(2026, 11, 26)}
def first_after_closure(d):
    if d.weekday() >= 5 or d in US_CLOSED:
        return False
    p = d - datetime.timedelta(days=1)
    return p.weekday() >= 5 or p in US_CLOSED
ev = [d for d in covered if first_after_closure(d)]
non = [d for d in covered if d not in ev]
med = lambda xs: sorted(xs)[len(xs) // 2] if xs else float("nan")
print(f"\n覆盖日 {len(covered)}（≥720 分钟）：{covered[0]}..{covered[-1]}")
print(f"覆盖日均 fill_edge ${sum(day[d] for d in covered)/len(covered):.2f}/天（x{scale:g} = ${sum(day[d] for d in covered)/len(covered)*scale:.2f}）")
print(f"日历事件日（休市后首个交易日）{len(ev)} 天: " + " ".join(f"{d}:{day[d]:.2f}" for d in ev))
print(f"  事件日中位 ${med([day[d] for d in ev]):.2f}，非事件日均值 ${sum(day[d] for d in non)/len(non):.2f}")
per_month = 52 / 12 + 9 / 12  # 每月约 4.33 个周一 + 每年约 9 个美股休市日后的首日
p3 = per_month * med([day[d] for d in ev]) * scale / 30
print(f"P3（仅日历事件）= {per_month:.2f} 次/月 × 中位 ${med([day[d] for d in ev]):.2f} × {scale:g} ÷ 30 = ${p3:.2f}/天  vs $12")
