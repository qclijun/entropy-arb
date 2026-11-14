#!/usr/bin/env python3
"""Ondo Perps liquidity-pool research: depth sampler + maker fill simulation.

    # read-only, once a minute, eligible markets -> logs/ondo-depth.csv
    python3 tools/ondo_lp.py sample
    # pull N days of public trades and estimate fills / markout / weekly net
    python3 tools/ondo_lp.py fills --market SNDK-USD.P --days 7 --size 5000
    # dump public trades for the maker-core replay
    python3 tools/ondo_lp.py trades --market SNDK-USD.P --days 7

Public endpoints only (no credentials, no orders). Reward model: the market's
0-5 bps share of the weekly pool split by our share of resting notional in that
band; the exponential distance multiplier k is unpublished and ignored, so the
same reward is assumed for every distance <= 5 bps.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as dt
import json
import statistics as st
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = 'https://api.ondoperps.xyz/v1/perps'
# Liquidity-pool eligible perps for the week of 2026-11-03 (official post 2026-11-04)
MARKETS = ('US500 US100 DRAM SOXL MU TSLA NVDA SPCX INTC META AMD COIN MSTR SNDK CRCL '
           'XAU XAG WTI BTC ETH').split()
EDGES = (1, 2, 3, 4, 5, 10, 25)  # bin upper edges in bps from mid
COLS = ['time_utc', 'market', 'mid', 'spread_bps'] + [
    f'{side}_{lo}_{hi}' for side in ('bid', 'ask') for lo, hi in zip((0,) + EDGES, EDGES)]


def get(path, params=None):
    url = f'{API}{path}?{urllib.parse.urlencode(params or {})}'
    req = urllib.request.Request(url, headers={'User-Agent': 'curl/8'})  # default UA gets 403
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.load(r)
    if not d.get('success'):
        raise RuntimeError(f'{path}: {d}')
    return d


def bin_book(bids, asks):
    """[[px, qty], ...] -> (mid, spread_bps, notional per bin for bids then asks)."""
    bid, ask = float(bids[0][0]), float(asks[0][0])
    mid = (bid + ask) / 2
    out = []
    for levels in (bids, asks):
        bins = [0.0] * len(EDGES)
        for p, q in levels:
            d = abs(float(p) - mid) / mid * 1e4
            i = bisect.bisect_left(EDGES, d)
            if i < len(EDGES):
                bins[i] += float(p) * float(q)
        out += bins
    return mid, (ask - bid) / mid * 1e4, out


def sample(args):
    path = Path(args.out)
    new = not path.exists()
    with path.open('a', newline='') as f:
        w = csv.writer(f)
        if new:
            w.writerow(COLS)
        while True:
            now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
            for m in args.markets:
                try:
                    r = get('/depth', {'market': f'{m}-USD.P', 'depth': 50})['result']
                    mid, spread, bins = bin_book(r['bids'], r['asks'])
                    w.writerow([now, m, f'{mid:.6g}', f'{spread:.2f}'] + [f'{x:.0f}' for x in bins])
                except Exception as exc:  # one bad market must not stop the sampler
                    print(f'{now} {m} error: {exc}', file=sys.stderr, flush=True)
            f.flush()
            if args.once:
                return
            time.sleep(60 - time.time() % 60)


def pull_trades(market, days):
    rows, cursor, stop = [], '', time.time() - days * 86400
    while True:
        d = get('/trades', {'market': market, 'limit': 1000} | ({'cursor': cursor} if cursor else {}))
        for t in d['result']:
            ts = dt.datetime.fromisoformat(t['time'][:26].rstrip('Z') + '+00:00').timestamp()
            rows.append((ts, float(t['price']), float(t['cost']), t['aggressor_side']))
        cursor = d['pageInfo']['nextCursor']
        if not cursor or not d['result'] or rows[-1][0] < stop:
            break
        time.sleep(0.2)
    return sorted(r for r in rows if r[0] >= stop)


def mid_proxy(trades, stale=120):
    """Prevailing mid before each trade: buy aggressors print at the ask, sells at the bid."""
    ask = bid = None
    mids = []
    for t, p, _, side in trades:
        ok = ask and bid and t - ask[0] <= stale and t - bid[0] <= stale and ask[1] >= bid[1]
        mids.append((ask[1] + bid[1]) / 2 if ok else None)
        if side == 'buy':
            ask = (t, p)
        else:
            bid = (t, p)
    return mids


def simulate(trades, dist_bps, horizon=300, stale=120):
    """Our resting quotes at mid -/+ dist; a trade at or through our price would fill us.

    Returns per-trade fills (t, eligible notional, markout bps at `horizon`). Markout
    is maker PnL vs the proxy mid `horizon` seconds later and includes the edge.
    """
    mids = mid_proxy(trades, stale)
    ts = [t for t, *_ in trades]
    fills = []
    for i, (t, p, cost, side) in enumerate(trades):
        mid = mids[i]
        if mid is None:
            continue
        sign = 1 if side == 'sell' else -1  # we buy when the aggressor sells
        q = mid * (1 - sign * dist_bps / 1e4)
        if sign * (p - q) > 0:  # trade did not reach our price
            continue
        j = bisect.bisect_left(ts, t + horizon)
        while j < len(trades) and mids[j] is None:
            j += 1
        if j < len(trades):
            fills.append((t, cost, sign * (mids[j] - q) / q * 1e4))
    return fills


def weekend(t):
    # shortcut: UTC Sat/Sun as "weekend"; upgrade to Ondo's session calendar if it matters
    return dt.datetime.fromtimestamp(t, dt.UTC).weekday() >= 5


def band_depth(depth_csv, market, start=None, end=None):
    """Median both-side 0-5 bps notional, weekday / weekend, from the sampler CSV.

    Optional [start, end) epoch bounds restrict the rows to one reward week.
    """
    out = {False: [], True: []}
    if Path(depth_csv).exists():
        with open(depth_csv) as f:
            for r in csv.DictReader(f):
                if r['market'] == market:
                    t = dt.datetime.fromisoformat(r['time_utc']).timestamp()
                    if (start is not None and t < start) or (end is not None and t >= end):
                        continue
                    out[weekend(t)].append(sum(float(r[f'{s}_{lo}_{hi}']) for s in ('bid', 'ask')
                                               for lo, hi in zip((0,) + EDGES[:4], EDGES[:5])))
    return {k: (st.median(v), len(v)) if v else (None, 0) for k, v in out.items()}


def fills(args):
    trades = pull_trades(args.market, args.days)
    if not trades:
        sys.exit('no trades')
    span_days = {k: len({dt.datetime.fromtimestamp(t, dt.UTC).date() for t, *_ in trades if weekend(t) == k})
                 for k in (False, True)}
    sym = args.market.removesuffix('-USD.P')
    depth = band_depth(args.depth_csv, sym)
    band_pool = args.pool / args.n_markets * args.band_share
    print(f'{args.market}: {len(trades)} trades over {args.days}d; weekday days {span_days[False]}, '
          f'weekend days {span_days[True]}; quote ${args.size:,.0f}/side, queue share {args.queue_share}')
    for k, name in ((False, 'weekday'), (True, 'weekend')):
        dep, n = depth[k]
        print(f'  {name} 0-5bps competing depth: ' + (f'${dep:,.0f} (median of {n} samples)' if dep else 'no samples yet'))
    print(f"{'dist':>4} {'regime':8} {'elig$/day':>11} {'fill$/day':>10} {'mk300':>6} "
          f"{'net promo':>9} {'net base':>8} {'reward$/wk':>10} {'cost$/wk promo':>14} {'cost$/wk base':>13}")
    for dist in args.dist:
        for k, name in ((False, 'weekday'), (True, 'weekend')):
            fs = [f for f in simulate(trades, dist, args.horizon, args.stale) if weekend(f[0]) == k]
            days = span_days[k] or 1
            elig = sum(c for _, c, _ in fs)
            ours = sum(min(args.size, c * args.queue_share) for _, c, _ in fs)
            mk = sum(min(args.size, c * args.queue_share) * m for _, c, m in fs) / ours if ours else 0.0
            per_wk = ours / days * (5 if not k else 2)  # fills in this regime's share of a week
            nets = [mk - fee + args.vol_rebate - args.hedge_bps for fee in (args.maker_promo, args.maker_base)]
            dep = depth[k][0]
            share = 2 * args.size / (dep + 2 * args.size) if dep else float('nan')
            reward = band_pool * (5 / 7 if not k else 2 / 7) * share
            print(f'{dist:4.1f} {name:8} {elig / days:11,.0f} {ours / days:10,.0f} {mk:6.2f} '
                  f'{nets[0]:9.2f} {nets[1]:8.2f} {reward:10,.0f} {per_wk * nets[0] / 1e4:14,.0f} '
                  f'{per_wk * nets[1] / 1e4:13,.0f}')
    print('net = markout - maker fee + volume-pool rebate - hedge cost (bps per $ filled); '
          'weekly totals = reward + cost columns')


def dump_trades(args):
    with open(args.out, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['ts', 'price', 'notional', 'aggressor'])
        w.writerows(pull_trades(args.market, args.days))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('sample', help='record binned depth once a minute')
    s.add_argument('--out', default=str(ROOT / 'logs/ondo-depth.csv'))
    s.add_argument('--markets', nargs='+', default=MARKETS)
    s.add_argument('--once', action='store_true')
    s.set_defaults(func=sample)
    f = sub.add_parser('fills', help='simulate maker fills from public trades')
    f.add_argument('--market', default='SNDK-USD.P')
    f.add_argument('--days', type=float, default=7)
    f.add_argument('--dist', type=float, nargs='+', default=[1, 2, 3, 4, 5], help='quote distance from mid, bps')
    f.add_argument('--size', type=float, default=5000, help='resting notional per side, USD')
    f.add_argument('--queue-share', type=float, default=0.05,
                   help='fraction of each reaching trade we would fill (queue/size share)')
    f.add_argument('--horizon', type=int, default=300, help='markout horizon, seconds')
    f.add_argument('--stale', type=float, default=120,
                   help='max age (s) of last buy/sell print used as ask/bid; stale mids overstate pick-offs')
    f.add_argument('--maker-promo', type=float, default=1.0, help='bps, until 2026-11-13 14:00 UTC')
    f.add_argument('--maker-base', type=float, default=2.0, help='bps, base tier after the promo')
    f.add_argument('--vol-rebate', type=float, default=0.4, help='volume pool, bps per $ (estimate)')
    f.add_argument('--hedge-bps', type=float, default=0.0, help='hedge cost per $ filled, e.g. 1.5 on Lighter')
    f.add_argument('--pool', type=float, default=112_500)
    f.add_argument('--n-markets', type=int, default=len(MARKETS))
    f.add_argument('--band-share', type=float, default=0.85, help='share of a market pool for 0-5 bps')
    f.add_argument('--depth-csv', default=str(ROOT / 'logs/ondo-depth.csv'))
    f.set_defaults(func=fills)
    t = sub.add_parser('trades', help='dump public trades to CSV (input for the maker replay)')
    t.add_argument('--market', default='SNDK-USD.P')
    t.add_argument('--days', type=float, default=7)
    t.add_argument('--out', default=str(ROOT / 'logs/ondo-trades-SNDK.csv'))
    t.set_defaults(func=dump_trades)
    args = p.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
