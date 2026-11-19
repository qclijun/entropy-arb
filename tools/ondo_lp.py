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
import fcntl
import json
import os
import statistics as st
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
API = 'https://api.ondoperps.xyz/v1/perps'
LIGHTER_API = 'https://mainnet.zklighter.elliot.ai/api/v1'
# Liquidity-pool eligible perps for the week of 2026-11-03 (official post 2026-11-04)
MARKETS = ('US500 US100 DRAM SOXL MU TSLA NVDA SPCX INTC META AMD COIN MSTR SNDK CRCL '
           'XAU XAG WTI BTC ETH').split()
EDGES = (1, 2, 3, 4, 5, 10, 25)  # bin upper edges in bps from mid
COLS = ['time_utc', 'market', 'mid', 'spread_bps'] + [
    f'{side}_{lo}_{hi}' for side in ('bid', 'ask') for lo, hi in zip((0,) + EDGES, EDGES)]
TRADE_COLS = ['ts', 'price', 'notional', 'aggressor', 'id']
HEDGE_COLS = ['ts', 'time_utc', 'symbol', 'bid', 'ask']


def get_json(url, params=None):
    if params:
        url = f'{url}?{urllib.parse.urlencode(params)}'
    req = urllib.request.Request(url, headers={'User-Agent': 'curl/8'})  # default UA gets 403
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def get(path, params=None):
    d = get_json(f'{API}{path}', params)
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


class TradeRow(NamedTuple):
    ts: float
    price: float
    notional: float
    aggressor: str
    id: str = ''


def pull_trades_with_id(market, days=None, *, since_ts=None):
    """Fetch public trades with fill ids, stopping once `since_ts` (or `days` ago) is reached."""
    stop = since_ts if since_ts is not None else time.time() - (7 if days is None else days) * 86400
    rows, cursor = [], ''
    while True:
        d = get('/trades', {'market': market, 'limit': 1000} | ({'cursor': cursor} if cursor else {}))
        for t in d['result']:
            ts = dt.datetime.fromisoformat(t['time'][:26].rstrip('Z') + '+00:00').timestamp()
            rows.append(TradeRow(ts, float(t['price']), float(t['cost']),
                                 t['aggressor_side'], str(t.get('id') or '')))
        cursor = d['pageInfo']['nextCursor']
        if not cursor or not d['result'] or rows[-1].ts < stop:
            break
        time.sleep(0.2)
    return sorted(r for r in rows if r.ts >= stop)


def pull_trades(market, days):
    return [(r.ts, r.price, r.notional, r.aggressor)
            for r in pull_trades_with_id(market, days)]


def read_trades_csv(path):
    """Read legacy 4-col or incremental 5-col trade CSV into TradeRow entries."""
    rows = []
    with open(path, newline='') as f:
        for r in csv.DictReader(f):
            rows.append(TradeRow(float(r['ts']), float(r['price']), float(r['notional']),
                                 r['aggressor'], str(r.get('id') or '')))
    return rows


def write_trades_csv(path, rows):
    """Write 5-col trade rows via a unique temp file + atomic replace."""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{dst.name}.', suffix='.tmp', dir=dst.parent)
    try:
        with os.fdopen(fd, 'w', newline='') as f:
            w = csv.writer(f)
            w.writerow(TRADE_COLS)
            w.writerows(rows)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dst)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def merge_trades(existing, incoming):
    """Deduplicate by trade id and upgrade matching legacy 4-col rows without ids."""
    def _fp(row):
        return (round(row.ts, 6), round(row.price, 8), round(row.notional, 8), row.aggressor)

    to_row = lambda r: r if isinstance(r, TradeRow) else TradeRow(*r)
    by_id = {}
    legacy_by_fp = {}
    for raw in existing:
        row = to_row(raw)
        if row.id:
            by_id[row.id] = row
        else:
            legacy_by_fp.setdefault(_fp(row), []).append(row)

    existing_ids = set(by_id)
    incoming_legacy = []
    for raw in incoming:
        row = to_row(raw)
        if row.id:
            if row.id not in existing_ids:
                bucket = legacy_by_fp.get(_fp(row))
                if bucket:
                    bucket.pop(0)  # newly seen fill id upgrades one matching legacy row
            by_id[row.id] = row
        else:
            incoming_legacy.append(row)

    merged = list(by_id.values()) + incoming_legacy
    for bucket in legacy_by_fp.values():
        merged.extend(bucket)
    return sorted(merged, key=lambda r: (r.ts, r.id, r.price, r.notional, r.aggressor))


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


def dump_trades(args, *, fetcher=None):
    pull = fetcher or pull_trades_with_id
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out_path.with_suffix(out_path.suffix + '.lock')
    with lock_path.open('w') as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        existing = (read_trades_csv(out_path)
                    if getattr(args, 'incremental', False) and out_path.exists() else [])
        if existing:
            since_ts = max(r.ts for r in existing) - getattr(args, 'overlap_sec', 300.0)
            incoming = pull(args.market, getattr(args, 'days', None), since_ts=since_ts)
            rows = merge_trades(existing, incoming)
        else:
            rows = merge_trades([], pull(args.market, args.days))
        write_trades_csv(out_path, rows)


def find_lighter_market_id(payload, symbol):
    """Return active perp market_id for `symbol`, or None while inactive/split-paused."""
    for b in payload.get('order_books') or []:
        if b.get('symbol') == symbol and b.get('market_type', 'perp') == 'perp' and b.get('status') == 'active':
            return int(b['market_id'])
    return None


def _side_prices(orders):
    return [
        float(o['price']) for o in orders or []
        if float(o['price']) > 0 and float(o.get('remaining_base_amount', o.get('size', 1))) > 0
    ]


def parse_lighter_top(payload):
    """Extract (best_bid, best_ask) from Lighter orderBookOrders payload, or None if invalid."""
    bids = _side_prices(payload.get('bids'))
    asks = _side_prices(payload.get('asks'))
    if not bids or not asks:
        return None
    bid, ask = max(bids), min(asks)
    if ask < bid:
        return None
    return bid, ask


def hedge_sample(args, *, fetch_markets=None, fetch_book=None):
    """Sample Lighter top-of-book periodically via public REST; skips inactive/empty books."""
    base_url = getattr(args, 'base_url', LIGHTER_API).rstrip('/')
    markets_fn = fetch_markets or (lambda: get_json(f'{base_url}/orderBooks'))
    book_fn = fetch_book or (lambda mid: get_json(f'{base_url}/orderBookOrders', {'market_id': mid, 'limit': 20}))
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    need_header = not path.exists() or path.stat().st_size == 0
    interval = max(1, int(getattr(args, 'interval', 60)))
    with path.open('a', newline='') as f:
        w = csv.writer(f)
        if need_header:
            w.writerow(HEDGE_COLS)
            f.flush()
        while True:
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            try:
                market_id = find_lighter_market_id(markets_fn(), args.symbol)
                if market_id is None:
                    print(f'{now.isoformat()} {args.symbol} inactive or missing', file=sys.stderr, flush=True)
                else:
                    top = parse_lighter_top(book_fn(market_id))
                    if top is None:
                        print(f'{now.isoformat()} {args.symbol} empty or crossed book', file=sys.stderr, flush=True)
                    else:
                        w.writerow([int(now.timestamp()), now.isoformat(), args.symbol,
                                    f'{top[0]:.10g}', f'{top[1]:.10g}'])
                        f.flush()
            except Exception as exc:
                print(f'{now.isoformat()} {args.symbol} error: {exc}', file=sys.stderr, flush=True)
            if args.once:
                return
            time.sleep(interval - time.time() % interval)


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
    t.add_argument('--incremental', action='store_true',
                   help='append from max existing ts minus overlap instead of overwriting')
    t.add_argument('--overlap-sec', type=float, default=300.0)
    t.set_defaults(func=dump_trades)
    h = sub.add_parser('hedge-sample', help='record Lighter top-of-book once a minute')
    h.add_argument('--symbol', default='SNDK')
    h.add_argument('--out', default=str(ROOT / 'logs/lighter-book-SNDK.csv'))
    h.add_argument('--interval', type=int, default=60)
    h.add_argument('--once', action='store_true')
    h.add_argument('--base-url', default=LIGHTER_API)
    h.set_defaults(func=hedge_sample)
    args = p.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
