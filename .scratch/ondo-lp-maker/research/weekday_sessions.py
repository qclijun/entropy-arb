"""Ticket 09 fact: weekday fills / markout / competing depth split by US-equity session (ET).

Usage: python3 weekday_sessions.py > weekday_sessions-output.md
Reuses tools/ondo_lp.py (pull_trades, simulate); same fill model as `ondo_lp.py fills`.
"""
import csv, datetime as dt, statistics as st, sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tools'))
import ondo_lp  # noqa: E402

ET = ZoneInfo('America/New_York')
SIZE, QS, DIST = 5000, 0.05, 3.0  # ondo_lp defaults; 3 bps = 06 d_target
SESSIONS = (('隔夜 20:00–04:00', 20, 4), ('盘前 04:00–09:30', 4, 9.5), ('盘中 09:30–16:00', 9.5, 16), ('盘后 16:00–20:00', 16, 20))


def session(t):
    """Session name for an Ondo weekday instant, None on the Ondo weekend (Fri 20:00 – Sun 20:00 ET)."""
    e = dt.datetime.fromtimestamp(t, ET)
    wd, h = e.weekday(), e.hour + e.minute / 60
    if (wd == 4 and h >= 20) or wd == 5 or (wd == 6 and h < 20):
        return None
    return next(n for n, a, b in SESSIONS if (a <= h < b if a < b else h >= a or h < b))


assert session(dt.datetime(2026, 11, 9, 1, 0, tzinfo=dt.UTC).timestamp()) == '隔夜 20:00–04:00'  # Sun 20:00 EST
assert session(dt.datetime(2026, 11, 9, 0, 59, tzinfo=dt.UTC).timestamp()) is None
assert session(dt.datetime(2026, 11, 9, 14, 30, tzinfo=dt.UTC).timestamp()) == '盘中 09:30–16:00'

for m in ('SNDK', 'DRAM', 'CRCL'):
    trades = ondo_lp.pull_trades(f'{m}-USD.P', 7)
    hours = {}  # session -> distinct ET hours observed, to normalise per hour
    for t, *_ in trades:
        if (s := session(t)):
            hours.setdefault(s, set()).add(int(t // 3600))
    dep = {}
    with open(ROOT / 'logs/ondo-depth.csv') as f:
        for r in csv.DictReader(f):
            if r['market'] == m and (s := session(dt.datetime.fromisoformat(r['time_utc']).timestamp())):
                dep.setdefault(s, []).append(sum(float(r[f'{sd}_{b}']) for sd in ('bid', 'ask')
                                                 for b in ('0_1', '1_2', '2_3', '3_4', '4_5')))
    print(f'\n## {m}（{DIST:g} bps，每侧 ${SIZE:,}，queue share {QS}，近 7 天成交；深度只有 11-09 起的样本）')
    print('| 时段 | 小时数 | 我方成交 $/h（stale 10 / 30） | markout 300s bps（stale 10 / 30） | 竞争深度中位（样本数） |')
    print('|---|---|---|---|---|')
    res = {}
    for stale in (10, 30):
        for t, c, mk in ondo_lp.simulate(trades, DIST, 300, stale):
            if (s := session(t)):
                ours = min(SIZE, c * QS)
                a = res.setdefault((s, stale), [0.0, 0.0])
                a[0] += ours
                a[1] += ours * mk
    for n, *_ in SESSIONS:
        h = len(hours.get(n, ())) or 1
        cells = [res.get((n, s), [0, 0]) for s in (10, 30)]
        d = dep.get(n, [])
        print(f'| {n} | {h} | ' + ' / '.join(f'{x[0] / h:,.0f}' for x in cells) + ' | '
              + ' / '.join(f'{x[1] / x[0]:.2f}' if x[0] else '-' for x in cells)
              + (f' | {st.median(d):,.0f}（{len(d)}） |' if d else ' | -（0） |'))
