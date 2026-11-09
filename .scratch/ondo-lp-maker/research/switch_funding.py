"""Ticket 13: Ondo depth around the Sunday 20:00 ET switch, and Ondo funding history.

Usage: python3 switch_funding.py [--refetch] > switch_funding-output.md
Reads logs/ondo-depth.csv and logs/minutes-lighter-SNDK.csv; caches funding in ondo-funding-history.csv.
"""
import csv, datetime as dt, json, statistics as st, sys, urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
ET = ZoneInfo('America/New_York')
MARKETS = ('SNDK', 'DRAM', 'CRCL')
BANDS = ('0_1', '1_2', '2_3', '3_4', '4_5', '5_10', '10_25')
FUND_CSV = HERE / 'ondo-funding-history.csv'


def ondo_weekend(t):
    """Ondo internal-pricing weekend: Fri 20:00 ET to Sun 20:00 ET."""
    e = t.astimezone(ET)
    wd, h = e.weekday(), e.hour
    return (wd == 4 and h >= 20) or wd == 5 or (wd == 6 and h < 20)


def weekend_label(t):
    """Sunday (ET) date of the weekend t belongs to."""
    e = t.astimezone(ET)
    return (e.date() + dt.timedelta(days=(6 - e.weekday()))).isoformat()


utc = lambda s: dt.datetime.fromisoformat(s.replace('Z', '+00:00'))
assert ondo_weekend(utc('2026-11-09T00:59:00Z')) and not ondo_weekend(utc('2026-11-09T01:00:00Z'))  # Sun 19:59/20:00 EST
assert not ondo_weekend(utc('2026-11-07T00:59:00Z')) and ondo_weekend(utc('2026-11-07T01:00:00Z'))  # Fri 19:59/20:00 EST
assert ondo_weekend(utc('2026-10-25T23:59:00Z')) and not ondo_weekend(utc('2026-10-26T00:00:00Z'))  # EDT: Sun 20:00 = 00:00 UTC
assert weekend_label(utc('2026-11-07T02:00:00Z')) == '2026-11-08'

# --- 1. depth around the switch (2026-11-09 01:00 UTC = Sun 20:00 EST) ---
PERIODS = (  # (name in EST, start, end in UTC), half-open
    ('周末平时 周日 05:51–16:59', '2026-11-08T10:50', '2026-11-08T22:00'),  # ends before the pre-switch thinning
    ('撤离期 17:00–19:29', '2026-11-08T22:00', '2026-11-09T00:30'),
    ('切换前 19:30–19:59', '2026-11-09T00:30', '2026-11-09T01:00'),
    ('切换 20:00–20:09', '2026-11-09T01:00', '2026-11-09T01:10'),
    ('切换后 20:10–20:59', '2026-11-09T01:10', '2026-11-09T02:00'),
)


def period(ts):
    return next((n for n, a, b in PERIODS if a <= ts[:16] < b), None)


def med(xs):
    return f'{st.median(xs):,.0f}' if xs else '-'


rows = {}
with open(ROOT / 'logs/ondo-depth.csv') as f:
    for r in csv.DictReader(f):
        if r['market'] in MARKETS and (p := period(r['time_utc'])):
            rows.setdefault((r['market'], p), []).append(r)

for m in MARKETS:
    print(f'\n## {m} Ondo 两侧合计深度中位（$）与价差中位（bps）')
    print('| 时段 | n | 价差 | ' + ' | '.join(b.replace('_', '–') for b in BANDS) + ' | 0–5 合计 | 0–5 较少一侧 |')
    print('|' + '---|' * (len(BANDS) + 5))
    for name, *_ in PERIODS:
        rs = rows.get((m, name), [])
        both = lambda r, b: float(r[f'bid_{b}']) + float(r[f'ask_{b}'])
        side05 = lambda r, s: sum(float(r[f'{s}_{b}']) for b in BANDS[:5])
        cells = [med([both(r, b) for r in rs]) for b in BANDS]
        print(f'| {name} | {len(rs)} | {st.median(float(r["spread_bps"]) for r in rs):.2f} | ' + ' | '.join(cells)
              + f' | {med([side05(r, "bid") + side05(r, "ask") for r in rs])}'
              + f' | {med([min(side05(r, "bid"), side05(r, "ask")) for r in rs])} |' if rs else f'| {name} | 0 |')

print('\n## 0–5 bps 半小时剖面（两侧合计中位 / 较薄一侧中位 / 价差中位），11-08 18:00 至 11-09 03:30 UTC')
prof = {}
with open(ROOT / 'logs/ondo-depth.csv') as f:
    for r in csv.DictReader(f):
        if r['market'] in MARKETS and '2026-11-08T18' <= r['time_utc'] < '2026-11-09T03:30':
            bid, ask = (sum(float(r[f'{s}_{b}']) for b in BANDS[:5]) for s in ('bid', 'ask'))
            slot = r['time_utc'][:14] + ('00' if r['time_utc'][14] < '3' else '30')
            prof.setdefault((slot, r['market']), []).append((bid + ask, min(bid, ask), float(r['spread_bps'])))
print('| UTC | ' + ' | '.join(MARKETS) + ' |\n|' + '---|' * (len(MARKETS) + 1))
for slot in sorted({k[0] for k in prof}):
    print(f'| {slot[5:]} | ' + ' | '.join(
        '{} / {} / {:.2f}'.format(med([x[0] for x in v]), med([x[1] for x in v]), st.median(x[2] for x in v))
        if (v := prof.get((slot, m))) else '-' for m in MARKETS) + ' |')

print('\n## Lighter Core SNDK 顶档价差（bps，minutes-lighter-SNDK.csv；无深度采样）')
lsp = {}
with open(ROOT / 'logs/minutes-lighter-SNDK.csv') as f:
    for r in csv.DictReader(f):
        if (p := period(r['time_utc'])):
            b, a = float(r['hedge_bid']), float(r['hedge_ask'])
            lsp.setdefault(p, []).append((a - b) / ((a + b) / 2) * 1e4)
for name, *_ in PERIODS:
    xs = lsp.get(name, [])
    print(f'| {name} | n={len(xs)} | 中位 {st.median(xs):.2f} | max {max(xs):.2f} |' if xs else f'| {name} | 0 |')

# --- 2. funding history ---
if '--refetch' in sys.argv or not FUND_CSV.exists():
    out = []
    for m in MARKETS:
        cur = ''
        while True:
            url = f'https://api.ondoperps.xyz/v1/perps/funding_rate_history?market={m}-USD.P' + (f'&cursor={cur}' if cur else '')
            d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'entropy-arb-research'})))
            out += [(x['market'], x['time'], x['fundingRate']) for x in d['result']]
            if not (cur := d['pageInfo'].get('nextCursor')) or not d['result']:
                break
    out = sorted(set(out))
    with open(FUND_CSV, 'w', newline='') as f:
        csv.writer(f).writerows([('market', 'time', 'fundingRate'), *out])

fund = {}
with open(FUND_CSV) as f:
    for r in csv.DictReader(f):
        # stamp at hour H settles the premium of H-1..H (docs: 60 samples per interval); settle stamps lag up to ~1 min
        t = utc(r['time'][:19] + 'Z').replace(minute=0, second=0) - dt.timedelta(hours=1)
        fund.setdefault(r['market'].removesuffix('-USD.P'), {})[t] = float(r['fundingRate']) * 1e4  # bps/h, + = longs pay

print('\n## Ondo 资金费（bps/h，正值多头付）')
for m in MARKETS:
    f = fund.get(m, {})
    ts = sorted(f)
    span = max(ts) - min(ts)
    missing = int(span.total_seconds() // 3600) + 1 - len(ts)
    print(f'\n### {m}: 计息小时 {ts[0]:%m-%d %H:%M} 至 {ts[-1]:%m-%d %H:%M} UTC，{len(ts)} 小时，缺 {missing} 小时')
    for k, name in ((True, '周末'), (False, '工作日')):
        xs = [v for t, v in f.items() if ondo_weekend(t) == k]
        q = st.quantiles(xs, n=20)
        print(f'- {name} n={len(xs)}：中位 {st.median(xs):.3f}，均值 {st.mean(xs):.3f}，p5 {q[0]:.3f}，p95 {q[-1]:.3f}，'
              f'|x|≥1 bps 的小时 {sum(abs(x) >= 1 for x in xs)}')
    sums = {}
    for t, v in f.items():
        if ondo_weekend(t):
            sums.setdefault(weekend_label(t), []).append(v)
    print('- 每个周末合计（按周日日期，n=小时数）：' + '、'.join(
        f'{w[5:]} {sum(v):+.1f}（{len(v)}）' for w, v in sorted(sums.items())))
