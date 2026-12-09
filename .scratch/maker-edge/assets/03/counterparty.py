"""03 arcus 对手方：按日×时段的 maker 侧 markout、taker 画像、与 lighter 账户的同步成交关联。
用法: python -I counterparty.py logs/ticks-ant/2026-12-07 logs/ticks-ant/2026-12-08 ...
shortcut: 中价用 arcus bbo 推送（带引擎时间与序号，但按 02 冻结口径只算粗筛）；结论级须换 05 的 L2。"""
import bisect, collections, csv, gzip, json, statistics, sys
from array import array

TARGET = "0x5c82bbe37803c12930525ad45d992bc1f3e7fa0a"
H = (0, 1000, 5000, 30000)
ET = -5 * 3600 * 1000  # 12 月为 EST

def session(ms):
    s = ((ms + ET) // 1000) % 86400
    if 9.5 * 3600 <= s < 16 * 3600:
        return "regular"
    if 4 * 3600 <= s < 20 * 3600:
        return "ext"  # arcus RTH 04:00–20:00 中非正式盘部分
    return "off"

def et_day(ms):
    import datetime
    return datetime.datetime.fromtimestamp((ms + ET) / 1000, datetime.UTC).strftime("%m-%d")

def lines(path):
    """逐行读 gz；正在写入的当日文件尾部不完整，读到截断处即停。"""
    try:
        with gzip.open(path, "rt") as f:
            yield from f
    except EOFError:
        print(f"note: {path} 尾部截断（文件仍在写入），已读到截断处", file=sys.stderr)

ts, mid = array("q"), array("d")
atr, ltr, seen_a, seen_l = [], [], set(), set()
for d in sys.argv[1:]:
    with open(f"{d}/arcus.ANT.csv") as f:
        for r in csv.DictReader(f):
            b, a = float(r["bid"]), float(r["ask"])
            if b > 0 and a > b:
                m = (a + b) / 2
                if not mid or m != mid[-1]:
                    ts.append(int(r["srv_ms"])); mid.append(m)
    for line in lines(f"{d}/arcus.raw.tsv.gz"):
            if '"channel":"trades"' not in line:
                continue
            m = json.loads(line.split("\t", 2)[2])
            if m.get("type") != "channel_data":
                continue
            for t in m["contents"]:
                if t["tradeId"] not in seen_a:
                    seen_a.add(t["tradeId"])
                    atr.append((t["timestamp"] // 1000, 1 if t["side"] == "BUY" else -1, float(t["price"]),
                                float(t["size"]), t["makerAddress"], t["takerAddress"]))
    for line in lines(f"{d}/lighter.raw.tsv.gz"):
            if '"trade:' not in line:
                continue
            m = json.loads(line.split("\t", 2)[2])
            for t in m.get("trades", []):
                if t["trade_id"] in seen_l:
                    continue
                seen_l.add(t["trade_id"])
                mk_ask = t["is_maker_ask"]
                tk, mk = (t["bid_account_id"], t["ask_account_id"]) if mk_ask else (t["ask_account_id"], t["bid_account_id"])
                ltr.append((t["timestamp"], 1 if mk_ask else -1, float(t["usd_amount"]), tk, mk))  # 1 = taker 买
# 保证时间有序（多日拼接后按 srv 时间排序）
order = sorted(range(len(ts)), key=ts.__getitem__)
ts, mid = array("q", (ts[i] for i in order)), array("d", (mid[i] for i in order))
atr.sort(); ltr.sort()

def mid_at(t):
    i = bisect.bisect_right(ts, t) - 1
    return mid[i] if i >= 0 else None

# A. 按 ET 日 × 时段：0x5c82 与其余 taker 的 maker 侧 markout（bp，名义额加权）
A = collections.defaultdict(lambda: [0, 0.0] + [0.0] * len(H))
for ms, sg, px, sz, mk, tk in atr:
    usd = px * sz
    who = "5c82" if tk == TARGET else "other"
    for key in ((et_day(ms), session(ms), who), (et_day(ms), "all", who)):
        a = A[key]; a[0] += 1; a[1] += usd
        for i, h in enumerate(H):
            m = mid_at(ms + h)
            if m is not None:
                a[2 + i] += -sg * (m - px) / px * 1e4 * usd
print("A. maker 侧 markout bp（正 = maker 赚），按 ET 日 × 时段")
print("day   session  taker   n       usd          @0     @1s    @5s    @30s")
for k in sorted(A):
    a = A[k]
    print(f"{k[0]} {k[1]:8s} {k[2]:6s} {a[0]:6d} {a[1]:14,.0f} " + " ".join(f"{a[2+i]/a[1]:6.2f}" for i in range(len(H))))

# B. taker 画像
tot = sum(px * sz for _, _, px, sz, _, _ in atr)
P = collections.defaultdict(lambda: {"n": 0, "usd": 0.0, "buy": 0.0, "sizes": [], "hours": set(), "as_maker": 0.0})
for ms, sg, px, sz, mk, tk in atr:
    usd = px * sz
    p = P[tk]; p["n"] += 1; p["usd"] += usd; p["buy"] += usd if sg > 0 else 0; p["sizes"].append(usd)
    p["hours"].add(((ms + ET) // 3600000) % 24)
    P[mk]["as_maker"] += usd
print(f"\nB. taker 画像（总名义额 ${tot:,.0f}）")
print("addr        share    n     median$  buy%   as_maker$     active_ET_hours")
for addr, p in sorted(P.items(), key=lambda x: -x[1]["usd"])[:8]:
    if p["n"]:
        print(f"{addr[:10]} {p['usd']/tot:6.1%} {p['n']:6d} {statistics.median(p['sizes']):9,.0f} {p['buy']/p['usd']:5.1%} {p['as_maker']:12,.0f}  {len(p['hours'])}")

# C. 与 lighter 账户的同步：0x5c82 每个 taker 订单（同时间同方向合并）±W 内 lighter 账户成交计数，
#    对照组 = 时间平移 +60s。relation: opp = lighter 方向与 arcus 相反（对冲形态）
orders = []
for ms, sg, px, sz, mk, tk in atr:
    if tk == TARGET:
        if orders and orders[-1][0] == ms and orders[-1][1] == sg:
            orders[-1][2] += px * sz
        else:
            orders.append([ms, sg, px * sz])
lts = [x[0] for x in ltr]
def scan(shift, W=1000):
    cnt = collections.Counter(); opp = collections.Counter(); lag = collections.defaultdict(list)
    for ms, sg, usd in orders:
        t = ms + shift
        for j in range(bisect.bisect_left(lts, t - W), bisect.bisect_right(lts, t + W)):
            lt, lsg, lusd, ltk, lmk = ltr[j]
            for acct, dirn in ((ltk, lsg), (lmk, -lsg)):
                cnt[acct] += 1
                opp[acct] += dirn != sg
                if shift == 0:
                    lag[acct].append(lt - ms)
    return cnt, opp, lag
c0, o0, lag0 = scan(0); c1, _, _ = scan(60000)
print(f"\nC. 0x5c82 taker 订单 {len(orders)} 个；lighter 成交 {len(ltr)} 笔。±1s 内同步账户（excess = 实际 − 平移 60s 对照）")
print("lighter_acct  hits   base   excess  opp%   lag_ms(lighter−arcus) p25/p50/p75")
for acct, n in sorted(c0.items(), key=lambda x: -(x[1] - c1.get(x[0], 0)))[:8]:
    q = statistics.quantiles(lag0[acct], n=4) if len(lag0[acct]) > 3 else [0, 0, 0]
    print(f"{acct:<12} {n:6d} {c1.get(acct,0):6d} {n-c1.get(acct,0):7d} {o0[acct]/n:5.1%}  {q[0]:.0f}/{q[1]:.0f}/{q[2]:.0f}")
