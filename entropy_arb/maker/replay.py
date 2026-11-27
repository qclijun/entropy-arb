"""Replay sampled Ondo depth + public trades and the recorded Lighter book through
the maker core on two simulated venues.

    python3 tools/ondo_lp.py trades --market SNDK-USD.P --days 7 --out logs/ondo-trades-SNDK.csv
    python3 -m entropy_arb.maker.replay --config maker.example.yaml \
        --start 2026-11-08T11:00:00+00:00 --end 2026-11-08T12:00:00+00:00

The weekend window is the one containing --start (config `window`), with
eligibility from the recorded schedule (`replay.schedule_json`).

Exits non-zero if either ledger inventory ever differs from its venue position,
a side ever has two resting orders, a resting order is ever at the touch,
beyond d_cap, or has less than ahead_depth_min of others' notional in front,
any weekend quote is still resting after the window close, or a Monday
reduce-only order ever sits on the side that would add to the position.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import sys
from pathlib import Path
from typing import (Any, Awaitable, Callable, Dict, Iterable, List, Mapping,
                    NamedTuple, Optional, Tuple)

from entropy_arb.cross import store as cross_store
from entropy_arb.maker.corporate import CorporateWatch
from entropy_arb.maker.config import load_maker_config, load_spy_config, spy_boost_window
from entropy_arb.maker.core import Core, record_run
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.risk import L0, NAMES
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.strategy_spy import decide as decide_spy
from entropy_arb.maker.venue import Fill, MarketMeta
from entropy_arb.maker.window import ET, BoostSession, BoostWindow, Weekend, eligibility, weekend_for

DepthRow = Tuple[float, Dict[str, str]]
Trade = Tuple[float, float, float, str]  # ts, px, notional, aggressor side
HedgeTop = Tuple[float, float, float]    # ts, bid, ask
Fault = Callable[["SimVenue", "SimVenue", "Core", float], None]


class Step(NamedTuple):
    ts: float
    ondo_booked: float
    ondo_venue: float
    hedge_booked: float
    hedge_venue: float
    open_bids: int
    open_asks: int
    bad_quotes: int      # resting weekend quotes breaking the section-5 position rules
    unwind_orders: int   # resting reduce-only (Monday unwind) orders
    bad_unwind: int      # of those, on the side that adds to the position
    mid: Optional[float]  # others' Ondo mid at this step (our orders excluded)
    quote_bps: Tuple[float, ...]  # our resting weekend quotes' distance from mid


class SpyStep(NamedTuple):
    ts: float
    arcus_booked: float
    arcus_venue: float
    hedge_booked: float
    hedge_venue: float
    open_bids: int
    open_asks: int
    batch_id: Optional[str]
    first_fill_ts: Optional[float]
    mid: Optional[float]


def _bad_quotes(sim: SimVenue, market: str, q: Dict[str, Any]) -> int:
    """Independent check of our resting orders against others' book."""
    book = sim.others_book(market)
    mid = book.mid()
    bad = 0
    for r, _ in sim.open_orders(market):
        if r.reduce_only:  # Monday unwind: joins the touch by design (spec 6.2)
            continue
        if mid is None:  # one-sided: an order on the empty side is the touch
            bad += not (book.bids if r.side == "buy" else book.asks)
            continue
        buy = r.side == "buy"
        same = book.bids if buy else book.asks
        at_touch = r.px >= max(same) if buy else r.px <= min(same)
        ahead = sum(p * n for p, n in same.items() if (p > r.px if buy else p < r.px))
        dist = abs(r.px - mid) / mid * 1e4
        bad += at_touch or ahead < q["ahead_depth_min_usd"] - 1e-9 or dist > q["d_cap_bps"] + 1e-9
    return bad


# same-instant order: books before trades, phantom pushes last
DEPTH, HEDGE_BOOK, TRADE, PHANTOM = range(4)


async def replay(cfg: Dict[str, Any], cfg_hash: str, depth: List[DepthRow], trades: List[Trade],
                 ledger: Ledger, hedge_book: List[HedgeTop],
                 trade_faults: Optional[Dict[int, Dict[str, Any]]] = None,
                 phantoms: Iterable[Tuple[float, Fill]] = (), weekend: Optional[Weekend] = None,
                 refused: Optional[str] = None,
                 faults: Optional[Mapping[float, Fault]] = None,
                 alert: Optional[Callable[[str], Awaitable[None]]] = None) -> List[Step]:
    """`trade_faults` maps a trade's index to SimVenue.on_trade fault kwargs
    (push=False, rest_delay=s); `phantoms` are pushed fills that never happened;
    `refused` is why the weekend stays closed (eligibility), if it does.
    `faults` runs a hook once at the named timestamp, before that instant's events."""
    market, s = cfg["maker"]["market"], cfg["sim"]
    hmarket, h = cfg["hedge"]["market"], cfg["sim_hedge"]
    ondo = SimVenue({market: MarketMeta(s["qty_step"], s["min_notional_usd"], s["price_tick"])},
                    name="ondo")
    lighter = SimVenue({hmarket: MarketMeta(h["qty_step"], h["min_notional_usd"], h["price_tick"],
                                            h["min_qty"])}, name="lighter")
    phantoms = list(phantoms)
    events = sorted([(ts, DEPTH, i) for i, (ts, _) in enumerate(depth)]
                    + [(t[0], HEDGE_BOOK, i) for i, t in enumerate(hedge_book)]
                    + [(t[0], TRADE, i) for i, t in enumerate(trades)]
                    + [(ts, PHANTOM, i) for i, (ts, _) in enumerate(phantoms)])
    if not events:
        return []
    now = events[0][0]
    core = Core(ondo, lighter, ledger, cfg, clock=lambda: now, weekend=weekend, alert=alert)
    record_run(ledger, now, cfg, cfg_hash)
    await core.start()
    if refused:
        await core.refuse_window(refused)
    trace: List[Step] = []
    fired = set()
    for n, (ts, kind, i) in enumerate(events):
        now = ondo.now = lighter.now = ts
        if faults and ts in faults and ts not in fired:
            fired.add(ts)
            faults[ts](ondo, lighter, core, ts)
        if kind == DEPTH:
            ondo.set_depth(market, depth[i][1], ts)
        elif kind == HEDGE_BOOK:
            _, bid, ask = hedge_book[i]
            lighter.set_top(hmarket, bid=bid, ask=ask, notional=h["top_notional_usd"], ts=ts)
        elif kind == TRADE:
            _, px, notional, aggressor = trades[i]
            ondo.on_trade(market, ts=ts, px=px, notional=notional, aggressor=aggressor,
                          **(trade_faults or {}).get(i, {}))
        else:
            ondo.push_phantom(phantoms[i][1])
        await core.step()
        orders = [r for r, _ in ondo.open_orders(market)]
        sides = [r.side for r in orders]
        booked = ledger.inventory(market, ondo.name)
        unwind = [r for r in orders if r.reduce_only]
        mid = ondo.others_book(market).mid()
        quote_bps = tuple(abs(r.px / mid - 1) * 1e4 for r, _ in ondo.open_orders(market)
                          if not r.reduce_only) if mid else ()
        trace.append(Step(ts, booked, await ondo.position(market),
                          ledger.inventory(hmarket, lighter.name), await lighter.position(hmarket),
                          sides.count("buy"), sides.count("sell"),
                          _bad_quotes(ondo, market, cfg["quote"]), len(unwind),
                          sum(booked != 0 and (r.side == "buy") == (booked > 0) for r in unwind),
                          mid, quote_bps))
        # the live runner also steps on a 1 s tick: without it a timer armed before this step's
        # hedge (risk `unhedged`) is only re-read at the next market event, possibly much later
        nxt = events[n + 1][0] if n + 1 < len(events) else None
        if len(trace) > 1 and trace[-1][1:5] != trace[-2][1:5] and (nxt is None or nxt > ts + 1.0):
            now = ondo.now = lighter.now = ts + 1.0
            await core.step()
    missed = set(faults or ()) - fired
    if missed:
        raise RuntimeError(f"fault hooks never ran: {sorted(missed)}")
    return trace


_ALL_DAYS_UTC = BoostWindow(
    sessions=(BoostSession("UTC", "00:00", "24:00", weekdays=frozenset(range(7))),),
    verified=True, active=True,
)


async def replay_spy(cfg: Dict[str, Any], cfg_hash: str, arcus_depth: List[DepthRow],
                     trades: List[Trade], ledger: Ledger, rh_depth: List[DepthRow],
                     trade_faults: Optional[Dict[int, Dict[str, Any]]] = None,
                     faults: Optional[Mapping[float, Fault]] = None,
                     alert: Optional[Callable[[str], Awaitable[None]]] = None,
                     boost_window: Optional[BoostWindow] = None) -> List[SpyStep]:
    """Replay sampled SPY depth + public Arcus trades through Core with SPY order-chain rules."""
    market, s = cfg["maker"]["market"], cfg["sim"]
    hmarket, h = cfg["hedge"]["market"], cfg["sim_hedge"]
    arcus = SimVenue({market: MarketMeta(s["qty_step"], s["min_notional_usd"],
                                         s["price_tick"], s["min_qty"])}, name="arcus")
    rh = SimVenue({hmarket: MarketMeta(h["qty_step"], h["min_notional_usd"],
                                       h["price_tick"], h["min_qty"])}, name="lighter-rh")
    events = sorted([(ts, DEPTH, i) for i, (ts, _) in enumerate(arcus_depth)]
                    + [(ts, HEDGE_BOOK, i) for i, (ts, _) in enumerate(rh_depth)]
                    + [(t[0], TRADE, i) for i, t in enumerate(trades)])
    if not events:
        return []
    start_ts = arcus_depth[0][0] if arcus_depth else events[0][0]
    pre_rh = [(ts, row) for ts, row in rh_depth if ts < start_ts]
    if pre_rh:
        last_rh_ts, last_rh_row = pre_rh[-1]
        rh.set_depth(hmarket, last_rh_row, last_rh_ts)
    events = [ev for ev in events if ev[0] >= start_ts]
    now = events[0][0]
    core = Core(arcus, rh, ledger, cfg, clock=lambda: now, alert=alert,
                decider=decide_spy, order_chain=True,
                boost_window=boost_window or _ALL_DAYS_UTC,
                corporate=CorporateWatch.static(cfg["maker"]["market"]))
    record_run(ledger, now, cfg, cfg_hash)
    await core.start()
    trace: List[SpyStep] = []
    fired = set()
    for ts, kind, i in events:
        now = arcus.now = rh.now = ts
        if faults and ts in faults and ts not in fired:
            fired.add(ts)
            faults[ts](arcus, rh, core, ts)
        if kind == DEPTH:
            arcus.set_depth(market, arcus_depth[i][1], ts)
        elif kind == HEDGE_BOOK:
            rh.set_depth(hmarket, rh_depth[i][1], ts)
        else:
            _, px, notional, aggressor = trades[i]
            arcus.on_trade(market, ts=ts, px=px, notional=notional, aggressor=aggressor,
                           **(trade_faults or {}).get(i, {}))
        await core.step()
        orders = [r for r, _ in arcus.open_orders(market)]
        sides = [r.side for r in orders]
        batch = ledger.open_batch(market, arcus.name)
        trace.append(SpyStep(
            ts, ledger.inventory(market, arcus.name), await arcus.position(market),
            ledger.inventory(hmarket, rh.name), await rh.position(hmarket),
            sides.count("buy"), sides.count("sell"),
            batch["batch_id"], batch["first_fill_ts"], arcus.others_book(market).mid(),
        ))
    missed = set(faults or ()) - fired
    if missed:
        raise RuntimeError(f"fault hooks never ran: {sorted(missed)}")
    return trace


def _et(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, ET).strftime("%a %m-%d %H:%M ET")


def window_summary(ledger: Ledger, weekend: Weekend, budget: float, refused: Optional[str]) -> str:
    def first(kind: str) -> Optional[Dict[str, Any]]:
        events = ledger.events(kind)
        return events[0] if events else None
    closed, confirmed, check = first("window_close"), first("window_closed_ok"), first("window_check")
    status = f"REFUSED: {refused}" if refused else f"maker budget {budget:g}"
    check_result = "-" if check is None else "ok" if check["ok"] else "L3"
    return (f"window {_et(weekend.open_ts)} -> close {_et(weekend.close_ts)} ({status}); "
            f"closed {_et(closed['ts']) if closed else '-'}, "
            f"confirmed {_et(confirmed['ts']) if confirmed else '-'}, 19:45 check {check_result}, "
            f"next trading day {weekend.trading_day}")


def core_level(ledger: Ledger) -> str:
    events = ledger.events("risk_level")
    return events[-1]["gate_level"] if events else NAMES[L0]


def _ts(iso: str) -> float:
    return dt.datetime.fromisoformat(iso).timestamp()


def load_depth(path: str, symbol: str, start: float, end: float) -> List[DepthRow]:
    with open(path) as f:
        return [(t, r) for r in csv.DictReader(f)
                if r["market"] == symbol and start <= (t := _ts(r["time_utc"])) < end]


def load_spy_depth(path: str, venue: str, start: float, end: float) -> List[DepthRow]:
    """Load Arcus/RH rows from spy-depth.csv, handling 20-col overflow (>25 bps) rows."""
    out: List[DepthRow] = []
    with open(path) as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            return out
        for raw in reader:
            if len(header) == 18 and len(raw) == 20:
                # spy_depth_sampler.py appends a >25 bps overflow column after each 7-bin side
                # (idx 11 = bid_gt_25, idx 19 = ask_gt_25) while its CSV header has 18 cols.
                vals = raw[:11] + raw[12:19]
            elif len(raw) == len(header):
                vals = raw
            else:
                continue
            row = dict(zip(header, vals))
            if row["venue"] != venue:
                continue
            t = _ts(row["time_utc"])
            if start <= t < end:
                out.append((t, row))
    return out


def load_trades(path: str, start: float, end: float) -> List[Trade]:
    with open(path) as f:
        return [(t, float(r["price"]), float(r["notional"]), r["aggressor"])
                for r in csv.DictReader(f) if start <= (t := float(r["ts"])) < end]


def _append_top(out: List[HedgeTop], t: float, bid: float, ask: float) -> None:
    if bid > 0 and ask >= bid:
        out.append((t, bid, ask))


def load_hedge_book(path: str, start: float, end: float,
                    *, market_id: Optional[str] = None,
                    max_age_ms: int = 5000) -> List[HedgeTop]:
    """Load hedge top-of-book from legacy minutes CSV, hedge-sample CSV, or an xbooks dir."""
    src = Path(path)
    if src.is_dir():
        if not market_id:
            raise ValueError("market_id is required when loading hedge book from an xbooks directory")
        min_day = dt.datetime.fromtimestamp(start, dt.timezone.utc).strftime("%Y-%m-%d") if start > 0 else None
        max_day = (dt.datetime.fromtimestamp(max(0.0, end - 1e-6), dt.timezone.utc).strftime("%Y-%m-%d")
                   if end < float("inf") else None)
        out: List[HedgeTop] = []
        for sub in sorted(src.iterdir()):
            if not sub.is_dir() or len(sub.name) != 10 or sub.name[4] != "-" or sub.name[7] != "-":
                continue
            if (min_day and sub.name < min_day) or (max_day and sub.name > max_day):
                continue
            for ts, age_ms, bids_s, asks_s in cross_store.read(src, sub.name, market_id):
                if not (0 <= age_ms <= max_age_ms) or not bids_s or not asks_s:
                    continue
                t = float(ts)
                if not (start <= t < end):
                    continue
                _append_top(out, t,
                            float(bids_s.split("|", 1)[0].split(":", 1)[0]),
                            float(asks_s.split("|", 1)[0].split(":", 1)[0]))
        return out

    with src.open() as f:
        reader = csv.DictReader(f)
        fields = set(reader.fieldnames or ())
        if "minute_ts" in fields:
            # Recorder minute rows; a minute's closing touch is usable only once it ends.
            return [(t, float(r["hedge_bid"]), float(r["hedge_ask"])) for r in reader
                    if start <= (t := float(r["minute_ts"]) + 60) < end]
        out = []
        for r in reader:
            t = float(r["ts"]) if r.get("ts") else _ts(r["time_utc"])
            if not (start <= t < end):
                continue
            bid_s = r.get("bid") if "bid" in r else r.get("hedge_bid")
            ask_s = r.get("ask") if "ask" in r else r.get("hedge_ask")
            if bid_s and ask_s:
                _append_top(out, t, float(bid_s), float(ask_s))
        return out


def export_spy_state(ledger: Ledger, market: str, passive_venue: str, hedge_venue: str,
                     hedge_market: str) -> Dict[str, Any]:
    """Export derived open batch and per-venue ledger inventories as JSON-serializable dict."""
    return {
        "market": market,
        "passive_venue": passive_venue,
        "passive_inventory": ledger.inventory(market, passive_venue),
        "hedge_venue": hedge_venue,
        "hedge_market": hedge_market,
        "hedge_inventory": ledger.inventory(hedge_market, hedge_venue),
        "open_batch": ledger.open_batch(market, passive_venue),
    }


def _run_spy(a: argparse.Namespace) -> None:
    cfg, cfg_hash = load_spy_config(a.config)
    start, end = _ts(a.start), _ts(a.end)
    r = cfg["replay"]
    arcus_depth = load_spy_depth(r["depth_csv"], "arcus", start, end)
    rh_depth = load_spy_depth(r["depth_csv"], "rh", start - 120, end)
    trades = load_trades(r["trades_csv"], start, end)
    ledger = Ledger(cfg["maker"]["ledger"])
    window = spy_boost_window(cfg)
    if not window.verified:
        # simulation only: live opening stays closed until boost_window is verified
        print("boost_window unverified: replay assumes it always open", file=sys.stderr)
    trace = asyncio.run(replay_spy(cfg, cfg_hash, arcus_depth, trades, ledger, rh_depth,
                                   boost_window=window if window.verified else None))
    if not trace:
        sys.exit("no spy replay input in the window")
    mismatch = max(max(abs(st.arcus_booked - st.arcus_venue), abs(st.hedge_booked - st.hedge_venue))
                   for st in trace)
    doubles = sum(st.open_bids > 1 or st.open_asks > 1 for st in trace)
    two_sided = sum(st.open_bids and st.open_asks for st in trace)
    places = [e for e in ledger.events("intent") if e["action"] == "place"]
    quotes = [e for e in places if e["venue"] == "arcus" and not e.get("ioc")]
    hedges = [e for e in places if e["venue"] == "lighter-rh"]
    fills = ledger.events("fill")
    state = export_spy_state(ledger, cfg["maker"]["market"], "arcus",
                             "lighter-rh", cfg["hedge"]["market"])
    if a.export_json:
        Path(a.export_json).write_text(json.dumps(state, indent=2))
    batch = state["open_batch"]
    print(f"{len(arcus_depth)} arcus depth, {len(rh_depth)} rh depth, {len(trades)} trades -> "
          f"{len(quotes)} quotes, {len(hedges)} hedge IOCs, {len(fills)} fills; "
          f"final arcus {trace[-1].arcus_booked:.3f} rh {trace[-1].hedge_booked:.2f}; "
          f"max ledger/venue mismatch {mismatch:.2e}")
    print(f"two-sided steps {two_sided}/{len(trace)}, double_sides={doubles}, "
          f"open_batch={batch['batch_id']} net_qty={batch['net_qty']} "
          f"first_fill_ts={batch['first_fill_ts']}")
    sys.exit(1 if mismatch > 1e-9 or doubles else 0)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True)
    p.add_argument("--start", required=True, help="ISO time with offset")
    p.add_argument("--end", required=True)
    p.add_argument("--mode", choices=("ondo", "spy"), default="ondo")
    p.add_argument("--export-json", help="Write SPY batch/inventory summary JSON here")
    a = p.parse_args()
    if a.mode == "spy":
        _run_spy(a)
        return
    cfg, cfg_hash = load_maker_config(a.config)
    start, end = _ts(a.start), _ts(a.end)
    r = cfg["replay"]
    symbol = cfg["maker"]["market"].removesuffix("-USD.P")
    depth = load_depth(r["depth_csv"], symbol, start, end)
    trades = load_trades(r["trades_csv"], start, end)
    hedge_book = load_hedge_book(r["hedge_book_csv"], start - 120, end,
                                 market_id=f"lighter.{cfg['hedge']['market']}")  # book ready at start
    ledger = Ledger(cfg["maker"]["ledger"])
    weekend = weekend_for(start, cfg["window"])
    with open(r["schedule_json"]) as f:
        refused, budget = eligibility(json.load(f), symbol, weekend, cfg["window"])
    trace = asyncio.run(replay(cfg, cfg_hash, depth, trades, ledger, hedge_book,
                               weekend=weekend, refused=refused))
    if not trace:
        sys.exit("no replay input in the window")
    h = cfg["sim_hedge"]
    mid = {ts: (bid + ask) / 2 for ts, bid, ask in hedge_book}
    last_mid, outside, worst_net = None, 0, 0.0
    for st in trace:
        last_mid = mid.get(st.ts, last_mid)
        net = abs(st.ondo_booked + st.hedge_booked)
        worst_net = max(worst_net, net)
        if last_mid and net >= max(h["min_qty"], h["min_notional_usd"] / last_mid):
            outside += 1
    mismatch = max(max(abs(st.ondo_booked - st.ondo_venue), abs(st.hedge_booked - st.hedge_venue))
                   for st in trace)
    doubles = sum(st.open_bids > 1 or st.open_asks > 1 for st in trace)
    bad = sum(st.bad_quotes for st in trace)
    two_sided = sum(st.open_bids and st.open_asks for st in trace)
    places = [e for e in ledger.events("intent") if e["action"] == "place"]
    hedges = [e for e in places if e["venue"] == "lighter"]
    quotes = [e for e in places if e["venue"] != "lighter" and not e.get("ioc")]
    print(f"{len(depth)} depth rows, {len(trades)} trades, {len(hedge_book)} hedge books -> "
          f"{len(quotes)} quotes, {len(hedges)} hedge IOCs; final ondo "
          f"{trace[-1].ondo_booked:.3f} lighter {trace[-1].hedge_booked:.4f}; "
          f"max |net| {worst_net:.4f}, steps outside dead zone {outside}/{len(trace)}; "
          f"max ledger/venue mismatch {mismatch:.2e}")
    print(f"two-sided steps {two_sided}/{len(trace)}, steps with two orders on a side {doubles}, "
          f"resting orders breaking position rules {bad}, "
          f"post-only rejects {sum(e['result'] == 'rejected_post_only' for e in ledger.events('place_result'))}, "
          f"side backoffs {len(ledger.events('side_backoff'))}, "
          f"reconcile adjusts {len(ledger.events('reconcile_adjust'))}")
    risk = [e for e in ledger.events("risk_level") if e["active"]]
    by = {t: sum(e["trigger"] == t for e in risk) for t in sorted({e["trigger"] for e in risk})}
    print(f"risk entries {by or 'none'}, final level {core_level(ledger)}")
    after_close = sum(st.open_bids + st.open_asks > st.unwind_orders for st in trace
                      if st.ts >= weekend.close_ts)
    print(window_summary(ledger, weekend, budget, refused)
          + f", steps with weekend quotes after the close {after_close}")
    unwind_steps = sum(st.unwind_orders > 0 for st in trace)
    bad_unwind = sum(st.bad_unwind for st in trace)
    unwind_iocs = [e for e in places if e.get("reduce_only") and e.get("ioc")]
    carry = ledger.events("carry_over")
    print(f"monday unwind: steps with a reduce-only quote {unwind_steps} (on the adding side "
          f"{bad_unwind}), reduce-only IOCs {len(unwind_iocs)}, "
          f"carried {carry[0]['position'] if carry else 0}")
    sys.exit(1 if mismatch > 1e-9 or doubles or bad or after_close or bad_unwind else 0)


if __name__ == "__main__":
    main()
