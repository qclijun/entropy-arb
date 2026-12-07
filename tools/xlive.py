#!/usr/bin/env python3
"""Paper / live executor for one regression pair (回归配对).

    .venv/bin/python tools/xlive.py --paper --config live/config-xlive-ant.yaml
    .venv/bin/python tools/xlive.py --confirm-live --config live/config-xlive-ant-live.yaml   # mode: live

Live sends real orders in B order (entropy_arb/cross/execute.py): the `first` venue's IOC
alone, then the other venue for what actually filled; an unhedged leg is flattened and
the process halts. It resumes the ledger's position and starts only when both venues
hold exactly that and have half the notional free margin on each venue; a background check books venue fills and
halts on a mismatch. Needs the venues' credentials in .env.

Books come from the same public feeds as the 1s collector (entropy_arb/cross/venues.py:
venue-clock ages, no credentials), sampled on the whole-second grid, and go through
`entropy_arb.cross.live.Pair` — the 1s replay's loop — so a paper day is comparable
with `xbacktest --data logs/xbooks-1s` over the same day. The center is warmed from
the collector's last `window` seconds; with too little of it the rule stays flat.
Events (start, open, round, minute tick summaries, stale books, the 09:00 daily summary,
stop) go to an SQLite ledger; Telegram (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in .env)
gets halts, single-leg flattens, degraded opens, slow closes, blocks, stale books,
refused starts, start / stop and the summary, sent from the ledger off the trading loop.

    .venv/bin/python tools/xlive.py --status --config live/config-xlive-ant.yaml
    .venv/bin/python tools/xlive.py --confirm-live --flatten --config <the config with mode: live>

SIGTERM (systemctl stop) stops opening, keeps any position and exits; the next start
resumes it.

Config (YAML):
    symbol: ANT                  # canonical symbol (record/aliases.yaml)
    venues: [arcus, lighter]     # A and B are ordered by market id, as in the replay
    entry_bps: 15
    notional: 500                # USD per leg
    window: 7200
    exit_bps: 0
    stop_bps: 30
    max_hold: 86400
    mode: paper                  # or live (with --confirm-live)
    first: arcus                 # live: the venue whose IOC goes first (the lagging one)
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import fcntl
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entropy_arb.cross import execute, live, ops, sim, store, venues  # noqa: E402
from entropy_arb.cross.backtest import load_fee_discounts, resolve_fees  # noqa: E402
from entropy_arb.cross.symbols import Market, groups, load_aliases  # noqa: E402
from entropy_arb.maker.alert import telegram_from_env  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.venue import RateLimited, VenueError  # noqa: E402
from entropy_arb.maker.venue_arcus import ArcusVenue  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402

log = logging.getLogger("xlive")


def params(cfg: dict) -> sim.Params:
    return dataclasses.replace(sim.Params(), interval=1, notional=float(cfg["notional"]),
                               window=int(cfg["window"]), exit_bps=float(cfg["exit_bps"]),
                               stop_bps=float(cfg["stop_bps"]), max_hold=int(cfg["max_hold"]))


async def resolve(session: aiohttp.ClientSession, cfg: dict) -> tuple[Market, Market, float]:
    """The pair's two listings, A first by market id as the replay orders them, and its round-trip fee."""
    found = await venues.discover(session, only=set(cfg["venues"]))
    listings = groups(found, load_aliases(), {cfg["symbol"]}).get(cfg["symbol"], [])
    if sorted(m.venue for m in listings) != sorted(cfg["venues"]):
        raise SystemExit(f"{cfg['symbol']}: need one listing on each of {cfg['venues']}, found "
                         f"{[m.id for m in listings]}")
    a, b = listings
    fees = resolve_fees(listings, load_fee_discounts())
    return a, b, 2 * (fees[a.id] + fees[b.id])


def warm(pair: live.Pair, root: Path, a: Market, b: Market, since: int, until: int) -> tuple[int, int]:
    """Feed the collector's ticks in (since, until) into the center, filtered as the replay
    filters them; (ticks used, newest tick fed, else `since`). Only rows in range are decoded."""
    p = pair.p
    days = sorted({store.day_of(since + 1), store.day_of(until - 1)})
    q: dict[str, dict[int, Optional[sim.Quote]]] = {}
    for m in (a, b):
        q[m.id] = {t: live.quote_of((age, store.decode(bids), store.decode(asks)), p)
                   for day in days for t, age, bids, asks in store.read(root, day, m.id)
                   if since < t < until}
    ts = [t for t in sorted(q[a.id].keys() & q[b.id].keys()) if q[a.id][t] and q[b.id][t]]
    for t in ts:
        pair.warm(t, q[a.id][t], q[b.id][t])
    return len(ts), (ts[-1] if ts else since)


async def adapter(session: aiohttp.ClientSession, m: Market) -> execute.Leg:
    """The order-capable venue for one listing (needs its credentials)."""
    if m.venue == "arcus":
        arcus = ArcusVenue.from_env(m.native, session, testnet=False)
        await arcus.load()
        return execute.Leg(arcus, m.native)
    if m.venue == "lighter":
        lighter = LighterHedgeVenue.from_env(session, m.base)
        await lighter.load()
        lighter.init_signer()
        return execute.Leg(lighter, m.base)
    raise SystemExit(f"no order adapter for {m.venue}")


async def resume(trader: execute.Trader) -> None:
    """Restore the ledger's position; start only if both venues hold exactly that, with margin."""
    trader.restore()
    if bad := await trader.reconcile():
        raise SystemExit(f"venues disagree with the ledger, not starting: {bad}")
    if (free := await trader.ex.free_margin()) < trader.min_margin:
        raise SystemExit(f"free margin ${free:.0f} < ${trader.min_margin:.0f}, not starting")


async def check_fills(fc: execute.FillCheck, trader: execute.Trader, stop: asyncio.Event,
                      every: float = 10.0) -> None:
    """Book venue fills every `every` seconds; halt the trader on a mismatch or a broken check."""
    while not stop.is_set():
        try:
            if bad := await fc.poll():
                trader.halt_reason = f"fill check: {bad}"
                return
        except (VenueError, RateLimited) as e:   # try again next round
            log.warning("fill check: %s", e)
        except Exception as e:                   # no reconciliation is no trading
            trader.halt_reason = f"fill check failed: {e!r}"
            return
        try:
            await asyncio.wait_for(stop.wait(), every)
        except asyncio.TimeoutError:
            pass


def check_mode(cfg: dict, args: argparse.Namespace) -> None:
    """Paper needs mode: paper with --paper; real orders need mode: live with --confirm-live."""
    mode = cfg.get("mode")
    if not ((mode == "paper" and args.paper and not args.confirm_live)
            or (mode == "live" and args.confirm_live and not args.paper)):
        sys.exit("run paper as mode: paper with --paper, live as mode: live with --confirm-live")


async def run(args: argparse.Namespace, cfg: dict) -> None:
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    p = params(cfg)
    ledger = Ledger(str(args.ledger))
    async with aiohttp.ClientSession(trust_env=True) as session:
        alerts = ops.Alerts(ledger, telegram_from_env(session), since=(ledger.events() or [{"seq": 0}])[-1]["seq"])
        a, b, fee_rt = await resolve(session, cfg)
        feed_of = venues.feeds_for([a, b])
        feeds = [asyncio.create_task(f.run()) for f in set(feed_of.values())]   # type: ignore[attr-defined]
        pair = live.Pair(float(cfg["entry_bps"]), fee_rt, p)
        paper = cfg["mode"] == "paper"
        trader = None
        if not paper:
            first, second = (a, b) if a.venue == cfg["first"] else (b, a)
            leg1, leg2 = await adapter(session, first), await adapter(session, second)
            trader = execute.Trader(pair, execute.Executor(leg1, leg2, ledger, f"xl{int(time.time())}"),  # coids unique across ledgers
                                    first_is_a=first is a, ledger=ledger, market=cfg["symbol"],
                                    notional=p.notional)
            try:
                await resume(trader)
            except SystemExit as e:
                ledger.append("refused", ts=time.time(), market=cfg["symbol"], reason=str(e))
                await alerts.drain()
                raise
            if args.flatten:
                trader.close_all("flatten")
                if not trader.closing:
                    log.info("flatten: nothing held")
                    stop.set()                          # runs straight to the stop event
            fills = execute.FillCheck((leg1, leg2), ledger)
            await fills.poll()                      # sets the cursors before the first order
            feeds += [task for leg in (leg1, leg2) for task in leg.venue.start_tasks(stop)]
            feeds.append(asyncio.create_task(check_fills(fills, trader, stop)))
        now = int(time.time())
        feeds.append(asyncio.create_task(alerts.run(stop)))
        stale = {m.id: ops.Stale(now) for m in (a, b)}
        summarized = ops.summary_day(now)
        n, newest = await asyncio.to_thread(warm, pair, args.warmup_data, a, b, now - p.window - 1, now + 1)
        ledger.append("start", ts=time.time(), market=cfg["symbol"], mode=cfg["mode"], a=a.id, b=b.id,
                      entry_bps=pair.rule.entry_bps, fee_rt_bps=fee_rt, params=dataclasses.asdict(p),
                      warm_ticks=n, warm_newest=newest)
        log.info("%s %s: A=%s B=%s fee_rt=%.2fbp, warmed %d ticks, newest %s",
                 cfg["mode"], cfg["symbol"], a.id, b.id, fee_rt, n, newest)
        minute: dict[str, Any] = {"ticks": 0, "valid": 0, "age_a": 0, "age_b": 0}
        warm_logged = False
        last_t = newest
        try:
            while not stop.is_set():
                t = int(time.time()) + 1                   # the collector's whole-second grid
                try:
                    await asyncio.wait_for(stop.wait(), t - time.time())
                    break
                except asyncio.TimeoutError:
                    pass
                if t <= last_t:                             # wall clock stepped back
                    continue
                if not warm_logged:                         # the collector's ticks since the warmup read
                    k, newest = await asyncio.to_thread(warm, pair, args.warmup_data, a, b, newest, t)
                    n += k
                last_t = t
                ga = feed_of[a.id].snapshot(a, time.time())   # type: ignore[attr-defined]
                gb = feed_of[b.id].snapshot(b, time.time())   # type: ignore[attr-defined]
                qa, qb = live.quote_of(ga, p), live.quote_of(gb, p)
                if trader:
                    try:
                        await trader.tick(t, qa, qb)      # logs its own opens, rounds, alerts, halt
                    except execute.Halt as e:
                        log.error("halt: %s", e)
                        break
                    if args.flatten and not trader.closing:
                        log.info("flatten: done")
                        break
                elif ev := pair.step(t, qa, qb):
                    kind = ev.pop("kind")
                    ledger.append(kind, ts=time.time(), market=cfg["symbol"], paper=True,
                                  state=pair.rule.state(), **ev)
                    log.info("%s %s", kind, ev)
                if pair.seen and not warm_logged:
                    ledger.append("warm", ts=time.time(), market=cfg["symbol"], paper=paper, t=pair.seen[-1][0],
                                  center=pair.seen[-1][4], warm_ticks=n)   # compare: replay's center at t
                    warm_logged = True
                for m, q in ((a, qa), (b, qb)):
                    if sec := stale[m.id].seen(t, q is not None):
                        ledger.append("stale", ts=time.time(), market=cfg["symbol"], paper=paper, leg=m.id, sec=sec)
                if ops.summary_day(t) > summarized:         # first tick after 09:00 Asia/Shanghai
                    summarized = ops.summary_day(t)
                    ledger.append("summary", ts=time.time(), market=cfg["symbol"], mode=cfg["mode"],
                                  **ops.summary(ledger, t - 86400, t, paper))
                minute["ticks"] += 1
                minute["valid"] += bool(qa and qb)
                minute["age_a"] = max(minute["age_a"], ga[0] if ga else -1)
                minute["age_b"] = max(minute["age_b"], gb[0] if gb else -1)
                if t % 60 == 0:
                    last = pair.seen[-1] if pair.seen else None
                    ledger.append("tick", ts=time.time(), market=cfg["symbol"], paper=paper, t=t,
                                  side=pair.rule.side, mid=last and last[1], center=last and last[4],
                                  **minute)
                    minute = {"ticks": 0, "valid": 0, "age_a": 0, "age_b": 0}
        finally:
            ledger.append("stop", ts=time.time(), market=cfg["symbol"], paper=paper, state=pair.rule.state(),
                          q1=trader and trader.q1, q2=trader and trader.q2)
            try:
                await asyncio.wait_for(alerts.drain(), 15)
            except asyncio.TimeoutError:
                log.warning("stop alert not sent in time")
            ledger.close()
            for task in feeds:
                task.cancel()
            await asyncio.gather(*feeds, return_exceptions=True)


def default_ledger(cfg: dict) -> Path:
    """Paper and live never share a ledger (or its lock): the paper service runs alongside."""
    tag = "-live" if cfg.get("mode") == "live" else ""
    return ROOT / "logs" / "xlive" / f"{cfg['symbol']}{tag}.sqlite"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--paper", action="store_true", help="fill on the next tick's books; no orders")
    ap.add_argument("--confirm-live", action="store_true", help="required with mode: live — sends real orders")
    ap.add_argument("--warmup-data", type=Path, default=ROOT / "logs" / "xbooks-1s")
    ap.add_argument("--ledger", type=Path, help="default logs/xlive/<symbol>.sqlite, live <symbol>-live.sqlite")
    ap.add_argument("--status", action="store_true", help="print state, position and today's result; no trading")
    ap.add_argument("--flatten", action="store_true", help="live: close the position in B order, then exit")
    args = ap.parse_args()
    cfg = yaml.safe_load(args.config.read_text())
    args.ledger = args.ledger or default_ledger(cfg)
    if args.status:
        if not args.ledger.exists():
            sys.exit(f"no ledger {args.ledger}")
        print(ops.status_text(Ledger(str(args.ledger)), time.time()))
        return
    check_mode(cfg, args)
    if args.flatten and cfg["mode"] != "live":
        sys.exit("--flatten closes a live position; paper holds none across processes")
    load_dotenv()
    args.ledger.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    with args.ledger.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another xlive already writes {args.ledger}")
        asyncio.run(run(args, cfg))


if __name__ == "__main__":
    main()
