"""Public, read-only depth + candle sampler for SPY on Arcus and Lighter RH.

Ticket: .scratch/spy-maker-hedge/issues/11-task-spy-depth-sampling.md

Subcommands:

    sample    append one binned-depth row per venue per minute (keepalive: systemd user unit)
    analyze   recompute the ticket's suggested values from the sampled CSVs and
              public 1m candles
    depth-wear  per-session opening-wear distribution from the sampled depth CSV
    coverage  per-session sampled minutes and gaps
    wear      sample both books now and estimate opening wear

Only public endpoints, no keys, no orders:

    Arcus       https://api.arcus.xyz/v1/{l2OrderBook/SPY-USD,candles}
    Lighter RH  https://api.rh.lighter.xyz/api/v1/{orderBookOrders,candles}

Depth bins are bps distance from the sampled mid, same edges as
tools/ondo_lp.py, so the CSVs stay comparable across venues.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import statistics
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
ARCUS = 'https://api.arcus.xyz/v1'
RH = 'https://api.rh.lighter.xyz/api/v1'
ARCUS_MARKET = 'SPY-USD'
RH_MARKET_ID = 26
EDGES = (1, 2, 3, 4, 5, 10, 25)
PAGE_MIN = 500  # both venues cap a candle page below 1500 rows
DEFAULT_OUT = ROOT / 'logs/spy-depth.csv'
COLS = ['time_utc', 'venue', 'mid', 'spread_bps'] + [
    f'{side}_{lo}_{hi}' for side in ('bid', 'ask')
    for lo, hi in zip((0,) + EDGES, EDGES)]


def get(base: str, path: str, params: dict | None = None):
    url = f'{base}{path}'
    if params:
        url += '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'User-Agent': 'curl/8'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def bin_book(levels):
    """levels: {'bids': [(price, size)], 'asks': [...]} best-first.

    Returns (mid, spread_bps, bins) or None when a side is missing.
    """
    bids = [(float(p), float(q)) for p, q in levels['bids']]
    asks = [(float(p), float(q)) for p, q in levels['asks']]
    if not bids or not asks:
        return None
    bid, ask = bids[0][0], asks[0][0]
    if bid <= 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2
    out = []
    for side, rows in (('bid', bids), ('ask', asks)):
        bins = [0.0] * (len(EDGES) + 1)
        for price, size in rows:
            bps = abs(price - mid) / mid * 1e4
            for i, edge in enumerate(EDGES):
                if bps <= edge:
                    bins[i] += price * size
                    break
            else:
                bins[-1] += price * size
        out += bins
    return mid, (ask - bid) / mid * 1e4, out


def arcus_book():
    d = get(ARCUS, f'/l2OrderBook/{ARCUS_MARKET}', {'nLevels': 100})
    return bin_book(d)


def rh_book():
    d = get(RH, '/orderBookOrders', {'market_id': RH_MARKET_ID, 'limit': 100})
    asks = sorted(((o['price'], o['remaining_base_amount']) for o in d.get('asks') or []),
                  key=lambda x: float(x[0]))
    bids = sorted(((o['price'], o['remaining_base_amount']) for o in d.get('bids') or []),
                  key=lambda x: -float(x[0]))
    return bin_book({'bids': bids, 'asks': asks})


def sample(args):
    out = Path(args.out)
    new = not out.exists()
    with out.open('a', newline='') as f:
        w = csv.writer(f)
        if new:
            w.writerow(COLS)
        while True:
            now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            for venue, fetch in (('arcus', arcus_book), ('rh', rh_book)):
                try:
                    row = fetch()
                    if row is None:
                        print(f'{now} {venue} empty book', file=sys.stderr, flush=True)
                        continue
                    mid, spread, bins = row
                    w.writerow([now, venue, f'{mid:.6g}', f'{spread:.2f}']
                               + [f'{x:.0f}' for x in bins])
                except Exception as exc:  # one bad venue must not stop the sampler
                    print(f'{now} {venue} error: {exc}', file=sys.stderr, flush=True)
            f.flush()
            if args.once:
                return
            time.sleep(args.interval - time.time() % args.interval)


# --------------------------------------------------------------------- analysis

def candles_arcus(days: float):
    now = int(time.time() * 1e6)
    start = now - int(days * 86400 * 1e6)
    out, cur = {}, start
    while cur < now:
        page_to = min(cur + PAGE_MIN * 60 * 1_000_000, now)
        d = get(ARCUS, '/candles', {'market': ARCUS_MARKET, 'timeframe': '1m',
                                    'from': cur, 'to': page_to})
        rows = d.get('candles') or []
        if not rows:
            break
        for c in rows:
            out[int(c['openTime']) // 60_000_000] = float(c['close'])
        cur = page_to
        time.sleep(0.2)
    return out


def candles_rh(days: float):
    now = int(time.time() * 1000)
    start = now - int(days * 86400 * 1000)
    out, end = {}, now
    while end > start:
        d = get(RH, '/candles', {'market_id': RH_MARKET_ID, 'resolution': '1m',
                                 'start_timestamp': start, 'end_timestamp': end,
                                 'count_back': PAGE_MIN})
        rows = d.get('c') or []
        if not rows:
            break
        for c in rows:
            out[int(c['t']) // 60_000] = float(c['c'])
        nxt = int(rows[0]['t']) - 60_000
        if nxt >= end:
            break
        end = nxt
        time.sleep(0.2)
    return out


def pct(xs, q):
    if not xs:
        return float('nan')
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def vwap(levels, qty):
    """VWAP for `qty` base units walking best-first; None when depth is short."""
    left, cost = qty, 0.0
    for price, size in levels:
        take = min(left, size)
        cost += take * price
        left -= take
        if left <= 1e-12:
            return cost / qty
    return None


def live_wear(rounds=30, q_usd=2000, fee_bps=(0.0, 0.0, 2.25, 0.0)):
    """Sample both books now and estimate wear per 05's conservative four-fill formula.

    fees are (arcus_maker, rh_taker, arcus_exit_taker, rh_exit_taker) in bps of
    notional; defaults are Arcus Base SPY maker 0 / RH Standard taker 0 with the
    conservative Arcus taker exit at 2.25 bps (research/spy-economics.md, 2026-11-07).
    """
    wear: dict[str, list[float]] = {'buy': [], 'sell': []}
    for _ in range(rounds):
        a = get(ARCUS, f'/l2OrderBook/{ARCUS_MARKET}', {'nLevels': 100})
        r = get(RH, '/orderBookOrders', {'market_id': RH_MARKET_ID, 'limit': 100})
        a_bids = [(float(p), float(q)) for p, q in a['bids']]
        a_asks = [(float(p), float(q)) for p, q in a['asks']]
        r_bids = sorted(((float(o['price']), float(o['remaining_base_amount']))
                         for o in r.get('bids') or []), key=lambda x: -x[0])
        r_asks = sorted(((float(o['price']), float(o['remaining_base_amount']))
                         for o in r.get('asks') or []), key=lambda x: x[0])
        if not (a_bids and a_asks and r_bids and r_asks):
            time.sleep(20)
            continue
        mid = (a_bids[0][0] + a_asks[0][0]) / 2
        qty = q_usd / mid
        for side in ('buy', 'sell'):
            # buy: Arcus maker at bid, RH hedge sells at RH bid, exit taker both.
            if side == 'buy':
                a_entry = vwap(a_bids, qty)
                rh_hedge = vwap(r_bids, qty)
                a_exit = vwap(a_bids, qty)
                rh_exit = vwap(r_asks, qty)
                d = 1
            else:
                a_entry = vwap(a_asks, qty)
                rh_hedge = vwap(r_asks, qty)
                a_exit = vwap(a_asks, qty)
                rh_exit = vwap(r_bids, qty)
                d = -1
            if None in (a_entry, rh_hedge, a_exit, rh_exit):
                continue
            pnl = d * qty * (a_exit - a_entry) - d * qty * (rh_exit - rh_hedge)
            fees = q_usd * sum(fee_bps) / 1e4
            wear[side].append(max(0.0, -(pnl - fees)))
        time.sleep(20)
    return wear


def analyze(args):
    days = args.days
    a = candles_arcus(days)
    r = candles_rh(days)
    keys = sorted(set(a) & set(r))
    basis, ret_a, ret_r, cross = [], [], [], []
    for i, k in enumerate(keys):
        basis.append((a[k] / r[k] - 1) * 1e4)
        if i:
            ret_a.append((a[k] / a[keys[i - 1]] - 1) * 1e4)
            ret_r.append((r[k] / r[keys[i - 1]] - 1) * 1e4)
            cross.append(basis[-1] - basis[-2])
    med = statistics.median(basis) if basis else 0.0
    dev = [abs(b - med) for b in basis]
    steps = [abs(x) for x in ret_a]

    print(f'minutes aligned: {len(keys)}  ({len(keys)/1440:.1f} days)')
    print(f'basis bps: median {med:+.2f}  |dev| p50 {pct(dev,.5):.2f} p90 {pct(dev,.9):.2f} '
          f'p99 {pct(dev,.99):.2f} p99.5 {pct(dev,.995):.2f} max {max(dev) if dev else 0:.2f}')
    print(f'|1m move| Arcus bps: p50 {pct(steps,.5):.2f} p90 {pct(steps,.9):.2f} '
          f'p99 {pct(steps,.99):.2f} p99.5 {pct(steps,.995):.2f} max {max(steps) if steps else 0:.2f}')
    print(f'|1m move| RH bps:    p50 {pct([abs(x) for x in ret_r],.5):.2f} '
          f'p99 {pct([abs(x) for x in ret_r],.99):.2f}')
    print(f'basis 1m change bps: p99 {pct([abs(x) for x in cross],.99):.2f}')

    # basis excursion half-life proxies: minutes between the two crossings of the median
    crossing, last = [], None
    for i, b in enumerate(basis):
        side = 1 if b >= med else -1
        if last is not None and side != last:
            crossing.append(i)
        last = side
    spans = [crossing[i + 1] - crossing[i] for i in range(len(crossing) - 1)]
    print(f'basis excursion min: n={len(spans)} p50 {pct(spans,.5):.0f} '
          f'p75 {pct(spans,.75):.0f} p90 {pct(spans,.9):.0f}')

    # session split: RTH is 09:30-16:00 ET = 14:30-21:00 UTC in November
    buckets: dict[str, tuple[list[float], list[float]]] = {'rth': ([], []), 'offhours': ([], []), 'weekend': ([], [])}
    for i, k in enumerate(keys):
        t = time.gmtime(k * 60)
        wd, hhmm = t.tm_wday, t.tm_hour * 100 + t.tm_min
        if wd >= 5:
            name = 'weekend'
        elif 1430 <= hhmm < 2100:
            name = 'rth'
        else:
            name = 'offhours'
        buckets[name][0].append(abs(basis[i] - med))
        if i:
            buckets[name][1].append(abs((a[k] / a[keys[i - 1]] - 1) * 1e4))
    for name, (devs, moves) in buckets.items():
        print(f'{name:9s} n={len(devs):5d} |dev| p99 {pct(devs,.99):.2f}  '
              f'|1m move| p99.5 {pct(moves,.995):.2f}')

    # requote: minutes between Arcus mid moves of at least `step` bps from the anchor
    for step in (1.0, 2.0):
        anchor_t, waits = keys[0], []
        for k in keys[1:]:
            if abs((a[k] / a[anchor_t] - 1) * 1e4) >= step:
                waits.append(k - anchor_t)
                anchor_t = k
        print(f'requote step {step:.0f} bps: n={len(waits)} p50 {pct(waits,.5):.0f} min '
              f'p75 {pct(waits,.75):.0f} p90 {pct(waits,.9):.0f}')
    return


def session_of(t):
    """RTH = 09:30-16:00 ET = 14:30-21:00 UTC in November; weekend = UTC Sat/Sun."""
    tm = time.gmtime(t)
    if tm.tm_wday >= 5:
        return 'weekend'
    if 1430 <= tm.tm_hour * 100 + tm.tm_min < 2100:
        return 'rth'
    return 'offhours'


def walk_bps(row, side, q_usd, at='mid'):
    """Average bps from mid to fill `q_usd` on one side of a binned row; None if 25 bps is short.

    Each bin is priced at its midpoint (`at='mid'`, estimate) or upper edge (`'hi'`, bound).
    """
    left, cost = q_usd, 0.0
    for lo, hi in zip((0,) + EDGES, EDGES):
        take = min(left, float(row[f'{side}_{lo}_{hi}']))
        cost += take * ((lo + hi) / 2 if at == 'mid' else hi)
        left -= take
        if left <= 1e-9:
            return cost / q_usd
    return None


def book_wear(arcus, rh, side, q_usd, at='mid', exit_fee_bps=2.25):
    """05's four-fill wear in USD from one minute's binned books (same legs as live_wear).

    buy: Arcus maker buys at its best bid and later sells taker into the bid; RH hedge sells
    into the bid and later buys back from the ask. Basis cancels because each venue's
    entry and exit are on that venue.
    """
    near, far = ('bid', 'ask') if side == 'buy' else ('ask', 'bid')
    legs = (walk_bps(arcus, near, q_usd, at), walk_bps(rh, near, q_usd, at),
            walk_bps(rh, far, q_usd, at))
    if None in legs:
        return None
    a_exit, r_hedge, r_exit = legs
    bps = max(0.0, a_exit - float(arcus['spread_bps']) / 2) + r_hedge + r_exit + exit_fee_bps
    return q_usd * bps / 1e4


def depth_wear(args):
    by_min: dict[str, dict[str, dict[str, str]]] = {}
    for r in csv.DictReader(open(args.out)):
        by_min.setdefault(r['time_utc'], {})[r['venue']] = r
    out: dict[str, list[Optional[float]]] = {}
    for t, v in by_min.items():
        if v.keys() < {'arcus', 'rh'}:
            continue
        sec = session_of(int(time.mktime(time.strptime(t, '%Y-%m-%dT%H:%M:%SZ')) - time.timezone))
        for side in ('buy', 'sell'):
            out.setdefault(sec, []).append(book_wear(v['arcus'], v['rh'], side, args.q_usd, args.at))
    for sec in ('rth', 'offhours', 'weekend'):
        xs = [x for x in out.get(sec, []) if x is not None]
        short = len(out.get(sec, [])) - len(xs)
        print(f'{sec:9s} n={len(xs):5d} short={short:3d}  wear ${args.q_usd:.0f} ({args.at}): '
              f'p50 {pct(xs,.5):.2f} p90 {pct(xs,.9):.2f} p99 {pct(xs,.99):.2f} '
              f'max {max(xs) if xs else float("nan"):.2f}')


@dataclass(frozen=True)
class CoverageStats:
    """Two-venue aligned minute coverage and freshness over a depth CSV."""

    total_both: int
    by_session: dict[str, int]
    gaps: list[tuple[int, int, int]]
    first_ts: Optional[int]
    last_ts: Optional[int]
    age_min: Optional[float]
    ok: bool


def check_coverage(
    path: str | Path,
    *,
    gap_min: int = 5,
    max_age_min: int = 10,
    now: Optional[float] = None,
) -> CoverageStats:
    """Compute aligned two-venue minute coverage and gaps from `path`."""
    src = Path(path)
    empty = {"rth": 0, "offhours": 0, "weekend": 0}
    if not src.exists():
        return CoverageStats(0, empty, [], None, None, None, False)
    with src.open() as f:
        rows = list(csv.DictReader(f))
    by_min: dict[int, set[str]] = {}
    parse_iso = dt.datetime.fromisoformat
    for r in rows:
        t = int(parse_iso(r['time_utc']).timestamp())
        by_min.setdefault(t, set()).add(r['venue'])
    mins = sorted(by_min)
    need = {'arcus', 'rh'}
    both = [m for m in mins if by_min[m] >= need]
    if not both:
        return CoverageStats(0, empty, [], None, None, None, False)
    by_session = {name: sum(1 for m in both if session_of(m) == name) for name in empty}
    gaps = [(a, b, (b - a) // 60) for a, b in zip(both, both[1:])
            if (b - a) > gap_min * 60]
    ref_now = time.time() if now is None else now
    age = (ref_now - both[-1]) / 60.0
    return CoverageStats(
        total_both=len(both),
        by_session=by_session,
        gaps=gaps,
        first_ts=both[0],
        last_ts=both[-1],
        age_min=age,
        ok=age <= max_age_min,
    )


def coverage(args) -> int:
    stats = check_coverage(args.out, gap_min=args.gap_min, max_age_min=args.max_age_min)
    if not stats.total_both or stats.first_ts is None or stats.last_ts is None or stats.age_min is None:
        print('no samples')
        return 1
    print(f'minutes with both venues: {stats.total_both}  '
          f'{time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(stats.first_ts))} .. '
          f'{time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(stats.last_ts))}')
    for name in ('rth', 'offhours', 'weekend'):
        print(f'  {name:9s} {stats.by_session[name]:5d} min')
    print(f'gaps > {args.gap_min} min: {len(stats.gaps)}')
    for a, b, m in stats.gaps:
        print(f'  {time.strftime("%m-%d %H:%M", time.gmtime(a))} -> '
              f'{time.strftime("%m-%d %H:%M", time.gmtime(b))}  {m} min '
              f'({session_of(a)})')
    print(f'last sample {stats.age_min:.0f} min ago')
    return 0 if stats.ok else 1


def trades(args):
    """Fetch public Arcus SPY-USD trades for [start, end) and write replay CSV."""
    end_ts = dt.datetime.fromisoformat(args.end).timestamp() if args.end else time.time()
    start_ts = (dt.datetime.fromisoformat(args.start).timestamp()
                if args.start else end_ts - args.hours * 3600)
    start_us, end_us = int(start_ts * 1_000_000), int(end_ts * 1_000_000)
    cur_to = end_us
    seen: dict[str, tuple[int, float, float, str, str]] = {}
    while cur_to >= start_us:
        d = get(ARCUS, '/trades', {'market': ARCUS_MARKET, 'limit': 1000,
                                   'from': start_us, 'to': cur_to})
        rows = d.get('trades') or []
        if not rows:
            break
        oldest_ts = cur_to
        for t in rows:
            tid = str(t['tradeId'])
            ts_us = int(t['timestamp'])
            px, sz = float(t['price']), float(t['size'])
            seen[tid] = (ts_us, px, px * sz, str(t['side']).lower(), tid)
            if ts_us < oldest_ts:
                oldest_ts = ts_us
        if len(rows) < 1000:
            break
        cur_to = oldest_ts if oldest_ts < cur_to else cur_to - 1
        time.sleep(0.2)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(seen.values(), key=lambda r: (r[0], r[4]))
    with out.open('w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['ts', 'price', 'notional', 'aggressor', 'id'])
        for ts_us, px, notional, aggressor, tid in ordered:
            w.writerow([f'{ts_us / 1_000_000:.6f}', f'{px:.6f}', f'{notional:.6f}', aggressor, tid])
    print(f'wrote {len(ordered)} Arcus {ARCUS_MARKET} trades -> {out}')


def main():
    import argparse
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('sample', help='record binned depth once a minute')
    s.add_argument('--out', default=str(DEFAULT_OUT))
    s.add_argument('--once', action='store_true')
    s.add_argument('--interval', type=int, default=60)
    a = sub.add_parser('analyze', help='recompute suggested values from candles')
    a.add_argument('--days', type=float, default=7)
    c = sub.add_parser('coverage', help='per-session sampled minutes and gaps')
    c.add_argument('--out', default=str(DEFAULT_OUT))
    c.add_argument('--gap-min', type=int, default=5)
    c.add_argument('--max-age-min', type=int, default=10)
    d = sub.add_parser('depth-wear', help='opening-wear distribution per session from the CSV')
    d.add_argument('--out', default=str(DEFAULT_OUT))
    d.add_argument('--q-usd', type=float, default=2000)
    d.add_argument('--at', choices=('mid', 'hi'), default='mid')
    w = sub.add_parser('wear', help='sample both books now and estimate opening wear')
    w.add_argument('--rounds', type=int, default=5)
    w.add_argument('--gap', type=float, default=20)
    w.add_argument('--q-usd', type=float, default=2000)
    tr = sub.add_parser('trades', help='pull public Arcus SPY-USD trades for replay')
    tr.add_argument('--start', help='ISO time with offset (default: --hours before --end)')
    tr.add_argument('--end', help='ISO time with offset (default: now)')
    tr.add_argument('--hours', type=float, default=2.0)
    tr.add_argument('--out', default=str(ROOT / 'logs/spy-trades.csv'))
    args = p.parse_args()
    if args.cmd == 'wear':
        wear = live_wear(rounds=args.rounds, q_usd=args.q_usd)
        for side, xs in wear.items():
            print(f'live wear ${args.q_usd:.0f} {side}: n={len(xs)} '
                  f'p50 {pct(xs,.5):.2f} p90 {pct(xs,.9):.2f} '
                  f'p99 {pct(xs,.99):.2f} max {max(xs) if xs else float("nan"):.2f}')
        return
    if args.cmd == 'coverage':
        sys.exit(coverage(args))
    {'sample': sample, 'analyze': analyze, 'depth-wear': depth_wear,
     'trades': trades}[args.cmd](args)


if __name__ == '__main__':
    main()
