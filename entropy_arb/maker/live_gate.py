"""Spec 7.1 gates 2 and 3 (ticket 16): drive the real adapters through the
venue behaviours the simulation cannot prove.

    # dry run on the simulator: proves the harness, no credentials needed
    python -m entropy_arb.maker.live_gate --gate ondo-sandbox --dry-run
    python -m entropy_arb.maker.live_gate --gate lighter-min --dry-run

    # Ondo sandbox (sandbox keys only; refuses a production base or WS URL)
    python -m entropy_arb.maker.live_gate --gate ondo-sandbox

    # Ondo production, the same checks minus the dead-man switch (needs --confirm-live)
    python -m entropy_arb.maker.live_gate --gate ondo-min --confirm-live

    # Lighter mainnet, a real $10 round trip (needs --confirm-live)
    python -m entropy_arb.maker.live_gate --gate lighter-min --confirm-live

`ondo-sandbox` checks, in order: the startup sequence (cancel all -> pull fills
-> strict reconcile, which raises instead of reporting a mismatch), a
deliberately crossing post-only coming back as a result rather than an
exception, the close target (`_unwind` -> reduce-only IOC, spec 6.2), and the
dead-man switch (a resting quote must be cancelled after the heartbeats stop).
`lighter-min` checks one ~$10 IOC open, the fill booked in the ledger through
the core's own pull path, the opposite IOC closing it, and the residual staying
inside the venue's quantity step.

Each check prints PASS / FAIL / SKIP plus the detail, and the ledger is the
audit log. The two venue-only behaviours (post-only rejection, dead-man switch)
are SKIP on the simulator; everything else runs identically in a dry run.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import aiohttp

from dotenv import load_dotenv

from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.core import Core, StartupError
from entropy_arb.maker.hedge import Hedger
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, REJECTED_POST_ONLY,
                                     MarketMeta, OrderRequest, Venue, VenueError)
from entropy_arb.maker.venue_ondo import (SANDBOX_BASE, OndoCredentials, OndoRest, OndoVenue)

GATE_ONDO = "ondo-sandbox"
GATE_ONDO_LIVE = "ondo-min"  # production: real $10 IOC round trip, no dead-man test
GATE_LIGHTER = "lighter-min"
PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
GATE_NOTIONAL_USD = 10.0  # the spec's $10 IOC; sized with the venue minimums as a floor


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # PASS / FAIL / SKIP
    detail: str


@dataclass(frozen=True)
class GateReport:
    gate: str
    dry_run: bool
    ledger: str
    checks: Tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(check.status != FAIL for check in self.checks)


def _gate_qty(meta: MarketMeta, ref_px: float, notional: float = GATE_NOTIONAL_USD) -> float:
    """Smallest order that clears the venue minimums at the worst price we will trade."""
    need = max(notional, meta.min_notional, meta.min_qty * ref_px)
    return round(math.ceil(need / ref_px / meta.qty_step - 1e-9) * meta.qty_step, 12)


async def _place(venue: Venue, req: OrderRequest) -> Tuple[Optional[str], str]:
    """Place once; a venue rejection is a result the check reports, never a traceback."""
    try:
        return await venue.place(req), ""
    except VenueError as exc:
        return None, str(exc)


async def _wait_book(venue: Venue, market: str, timeout: float,
                     sleep: Callable[[float], Awaitable[None]]) -> Check:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if venue.book(market).mid() is not None and venue.disconnected_at() is None:
            return Check("book", PASS, "fresh book on both streams")
        await sleep(0.5)
    return Check("book", FAIL, f"no fresh mid within {timeout:g}s")


async def _wait(probe: Callable[[], Awaitable[Any]], done: Callable[[Any], bool], timeout: float,
                sleep: Callable[[float], Awaitable[None]],
                interval: float = 0.5) -> Tuple[Any, bool]:
    deadline = time.time() + timeout
    value = await probe()
    while not done(value) and time.time() < deadline:
        await sleep(interval)
        value = await probe()
    return value, done(value)


async def ondo_sandbox(venue: Venue, hedge: Venue, ledger: Ledger, cfg: Dict[str, Any],
                       *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                       book_timeout: float = 60.0,
                       dead_man_wait: float = 25.0, dead_man: bool = True) -> List[Check]:
    """Spec 7.1 gate 2. Venues must be loaded (`load()`); `ledger` should be fresh."""
    market = cfg["maker"]["market"]
    tag = f"gate{int(time.time())}"
    checks: List[Check] = []
    stop = asyncio.Event()
    tasks = list(venue.start_tasks(stop))
    live = bool(tasks)
    try:
        if live:
            checks.append(await _wait_book(venue, market, book_timeout, sleep))
            if checks[-1].status == FAIL:
                return checks
        core = Core(venue, hedge, ledger, cfg, clock=time.time)
        try:
            await core.start()  # cancel all -> pull fills -> strict reconcile (raises on gap)
        except StartupError as exc:
            return checks + [Check("startup", FAIL, str(exc))]
        checks.append(Check("startup", PASS,
                            "cancel all -> pull fills -> strict reconcile; ledger = venue"))
        checks.append(await _post_only_check(venue, market, cfg, live, tag))
        checks.append(await _close_target_check(core, venue, ledger, market, cfg, sleep))
        if not dead_man:
            checks.append(Check("dead-man switch", SKIP, "production: left to the sandbox gate"))
        elif live:
            checks.append(await _dead_man_check(venue, market, cfg, stop, tasks, sleep,
                                                dead_man_wait, tag))
        else:
            checks.append(Check("dead-man switch", SKIP, "the simulator has no heartbeat"))
        return checks
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _post_only_check(venue: Venue, market: str, cfg: Dict[str, Any], live: bool,
                           tag: str) -> Check:
    if not live:
        return Check("post-only reject", SKIP, "the simulator has no post-only rule")
    book, meta = venue.book(market), venue.meta(market)
    mid, ask = book.mid(), book.best_ask()
    if mid is None or ask is None:
        return Check("post-only reject", FAIL, "no two-sided book to place against")
    # 10 bp through the ask: live, a quote at the cached ask rested once the ask ticked up
    px = meta.round_px(ask * 1.001, up=True)
    coid = f"{cfg['maker']['instance']}-{tag}-postonly"
    result, error = await _place(venue, OrderRequest(coid, market, "buy", px,
                                                     _gate_qty(meta, mid), post_only=True))
    if error:
        return Check("post-only reject", FAIL, f"place raised: {error}")
    if result == REJECTED_POST_ONLY:
        return Check("post-only reject", PASS, f"crossing quote at {px:g} refused as a result")
    if result == ACCEPTED:
        await venue.cancel(coid)
        return Check("post-only reject", FAIL,
                     f"crossing quote at {px:g} was accepted (cancelled)")
    return Check("post-only reject", FAIL, f"unexpected place result {result}")


async def _close_target_check(core: Core, venue: Venue, ledger: Ledger, market: str,
                              cfg: Dict[str, Any],
                              sleep: Callable[[float], Awaitable[None]]) -> Check:
    """Take a small position with an IOC, then reach a close target of 0 via `_unwind`."""
    book, meta = venue.book(market), venue.meta(market)
    mid = book.mid()
    if mid is None:
        return Check("close-target IOC", FAIL, "no mid to trade")
    slip = cfg["hedge"]["unwind_slip_bps"]
    qty = _gate_qty(meta, mid * (1 - slip / 1e4))  # the close prints lower: stay above $10
    px = meta.round_px((book.best_ask() or mid) * (1 + slip / 1e4), up=True)
    coid = f"{cfg['maker']['instance']}-gate{int(time.time())}-open"
    result, error = await _place(venue, OrderRequest(coid, market, "buy", px, qty, post_only=False))
    if error:
        return Check("close-target IOC", FAIL, f"opening IOC raised: {error}")
    if result != ACCEPTED:
        return Check("close-target IOC", FAIL, f"opening IOC was not accepted: {result}")
    pos, filled = await _wait(lambda: venue.position(market),
                              lambda p: p >= qty - meta.qty_step / 2, 30.0, sleep)
    if not filled:
        return Check("close-target IOC", FAIL, f"opening IOC filled {pos:g} of {qty:g}")
    flat, done = await _wait(lambda: _unwind_once(core, venue, market),
                             lambda p: abs(p) <= meta.qty_step / 2, 60.0, sleep, interval=2.0)
    if not done:
        return Check("close-target IOC", FAIL, f"position still {flat:g} after the close target")
    booked = ledger.inventory(market, venue.name)
    if abs(booked - flat) > cfg["core"]["reconcile_tol"]:
        return Check("close-target IOC", FAIL,
                     f"ledger {booked:g} vs venue {flat:g} after the reduce-only IOC")
    targets = [e for e in ledger.events("close_target") if e.get("target") == 0.0]
    if not targets:
        return Check("close-target IOC", FAIL, "flat, but no close_target event was logged")
    return Check("close-target IOC", PASS,
                 f"reduce-only IOC flattened {qty:g}; close target logged; ledger = venue")


async def _unwind_once(core: Core, venue: Venue, market: str) -> float:
    """One live-loop pass: confirm fills over REST, then work the close target (spec 6.2)."""
    await core._pull_fills()  # an unconfirmed push blocks the unwind, as it should
    await core._unwind()
    return await venue.position(market)


async def _dead_man_check(venue: Venue, market: str, cfg: Dict[str, Any], stop: asyncio.Event,
                          tasks: Sequence[asyncio.Task],
                          sleep: Callable[[float], Awaitable[None]], wait: float,
                          tag: str) -> Check:
    book, meta = venue.book(market), venue.meta(market)
    mid, bid = book.mid(), book.best_bid()
    if mid is None or bid is None:
        return Check("dead-man switch", FAIL, "no two-sided book to place against")
    px = meta.round_px(bid - meta.price_tick, up=False)
    if px <= 0:
        return Check("dead-man switch", FAIL, "no room behind the best bid")
    coid = f"{cfg['maker']['instance']}-{tag}-deadman"
    qty = _gate_qty(meta, mid)
    result, error = await _place(venue, OrderRequest(coid, market, "buy", px, qty, post_only=True))
    if error:
        return Check("dead-man switch", FAIL, f"place raised: {error}")
    if result != ACCEPTED:
        return Check("dead-man switch", FAIL, f"resting quote was not accepted: {result}")
    await sleep(6.0)  # at least one heartbeat after the subscription armed the timer
    stop.set()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await sleep(wait)  # spec: 5 s heartbeat / 15 s timeout, plus margin
    status = await venue.query_order(coid)
    state = status.state if status else None
    if state == OPEN:
        await venue.cancel(coid)
        return Check("dead-man switch", FAIL,
                     f"{coid} still open {wait:g}s after the heartbeats stopped (cancelled)")
    if state == FILLED:
        await _flatten(venue, market, cfg, qty)
        return Check("dead-man switch", FAIL,
                     f"{coid} filled instead of being cancelled: the timer is not proven")
    return Check("dead-man switch", PASS,
                 f"{coid} left the book without us: {state or 'not found'}")


async def _flatten(venue: Venue, market: str, cfg: Dict[str, Any], qty: float) -> None:
    """Best effort: never leave a gate position behind (the dead-man quote can trade)."""
    mid = venue.book(market).mid()
    if mid is None or qty <= 0:
        return
    meta = venue.meta(market)
    px = meta.round_px(mid * (1 - cfg["hedge"]["unwind_slip_bps"] / 1e4), up=False)
    await _place(venue, OrderRequest(f"{cfg['maker']['instance']}-gate{int(time.time())}-flatten",
                                     market, "sell", px, qty, post_only=False, reduce_only=True))


async def lighter_round_trip(venue: Venue, ledger: Ledger, cfg: Dict[str, Any], *,
                             size_usd: float = GATE_NOTIONAL_USD,
                             sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                             book_timeout: float = 60.0,
                             settle_timeout: float = 40.0) -> List[Check]:
    """Spec 7.1 gate 3: one ~$10 IOC round trip on the live hedge venue."""
    market, instance = cfg["hedge"]["market"], cfg["maker"]["instance"]
    tol = cfg["core"]["reconcile_tol"]
    tag = f"gate{int(time.time())}"
    stop = asyncio.Event()
    tasks = list(venue.start_tasks(stop))
    checks: List[Check] = []
    try:
        if tasks:
            checks.append(await _wait_book(venue, market, book_timeout, sleep))
            if checks[-1].status == FAIL:
                return checks
        meta, mid = venue.meta(market), venue.book(market).mid()
        if mid is None:
            return checks + [Check("book", FAIL, "no hedge-venue mid")]
        slip, unwind = cfg["hedge"]["slip_bps"], cfg["hedge"]["unwind_slip_bps"]
        open_px = meta.round_px(mid * (1 + slip / 1e4), up=True)
        close_px = meta.round_px(mid * (1 - unwind / 1e4), up=False)
        qty = _gate_qty(meta, min(open_px, close_px), size_usd)  # both legs clear $10
        hedger = Hedger(venue, ledger, market, instance, clock=time.time, slip_bps=slip,
                        unknown_window_sec=cfg["lifecycle"]["unknown_window_sec"])
        await hedger.sync_fills()  # seed the cursor before trading, as the live core does
        await sleep(1.5)

        open_coid = f"{instance}-{tag}-buy"
        result, error = await _place(venue, OrderRequest(open_coid, market, "buy", open_px, qty,
                                                         post_only=False))
        checks.append(Check("open IOC", PASS if result == ACCEPTED else FAIL,
                            f"{qty:g} @ {open_px:g}: {error or result}"))
        if result != ACCEPTED:
            return checks
        await _settle(venue, hedger, open_coid, settle_timeout, sleep)
        bought = ledger.inventory(market, venue.name)
        checks.append(Check("fill booked", PASS if abs(bought) >= qty - meta.qty_step / 2 else FAIL,
                            f"ledger position after the open: {bought:g}"))
        if abs(bought) < meta.qty_step / 2:  # nothing booked: flatten what the venue holds
            await _flatten(venue, market, cfg, abs(await venue.position(market)))
            return checks

        close_coid = f"{instance}-{tag}-sell"
        result, error = await _place(venue, OrderRequest(close_coid, market, "sell", close_px,
                                                         abs(bought), post_only=False,
                                                         reduce_only=True))
        checks.append(Check("close IOC", PASS if result == ACCEPTED else FAIL,
                            f"{abs(bought):g} @ {close_px:g}: {error or result}"))
        if result != ACCEPTED:
            return checks
        await _settle(venue, hedger, close_coid, settle_timeout, sleep)
        residual = ledger.inventory(market, venue.name)
        held = await venue.position(market)
        checks.append(Check("residual in tolerance", PASS if abs(residual) <= meta.qty_step / 2
                            else FAIL, f"ledger residual {residual:g}, step {meta.qty_step:g}"))
        checks.append(Check("ledger matches venue", PASS if abs(residual - held) <= tol else FAIL,
                            f"ledger {residual:g} vs venue {held:g}"))
        return checks
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _settle(venue: Venue, hedger: Hedger, coid: str, timeout: float,
                  sleep: Callable[[float], Awaitable[None]]) -> None:
    """Wait for an IOC to be terminal and its fill booked through the core's pull path."""
    st, _ = await _wait(lambda: venue.query_order(coid),
                        lambda st: st is not None and st.state != OPEN, timeout, sleep)

    async def booked() -> float:  # live Lighter lists trades a few seconds after the order ends
        await hedger.sync_fills()
        return hedger.ledger.filled(venue.name, coid)

    half = venue.meta(hedger.market).qty_step / 2
    await _wait(booked, lambda q: st is None or q >= st.filled_qty - half, timeout, sleep)


def render(report: GateReport) -> str:
    lines = [f"live gate {report.gate}{' (dry run)' if report.dry_run else ''}"]
    for check in report.checks:
        lines.append(f"  {check.status:<4} {check.name:<20} {check.detail}")
    failed = sum(1 for check in report.checks if check.status == FAIL)
    skipped = sum(1 for check in report.checks if check.status == SKIP)
    lines.append(f"  {len(report.checks)} checks: {failed} failed, {skipped} skipped "
                 f"-> {'PASS' if report.ok else 'FAIL'}")
    lines.append(f"ledger: {report.ledger}")
    return "\n".join(lines)


# ------------------------------------------------------------------------- CLI

def _sim_venue(market: str, meta: Dict[str, Any], name: str, price: float) -> SimVenue:
    sim = SimVenue({market: MarketMeta(meta["qty_step"], meta["min_notional_usd"],
                                       meta["price_tick"], meta.get("min_qty", 0.0))}, name=name)
    sim.set_top(market, bid=price * (1 - 1e-4), ask=price * (1 + 1e-4),
                notional=1e6, ts=time.time())
    return sim


async def _dry_run(gate: str, cfg: Dict[str, Any], ledger: Ledger,
                   price: float) -> List[Check]:
    market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    if gate in (GATE_ONDO, GATE_ONDO_LIVE):
        ondo = _sim_venue(market, cfg["sim"], "ondo", price)
        hedge = _sim_venue(hedge_market, cfg["sim_hedge"], "lighter", price)
        return await ondo_sandbox(ondo, hedge, ledger, cfg, dead_man=gate == GATE_ONDO)
    return await lighter_round_trip(_sim_venue(hedge_market, cfg["sim_hedge"], "lighter", price),
                                    ledger, cfg)


def require_sandbox(creds: OndoCredentials) -> None:
    """The sandbox gate must never place an order, or log in, against production."""
    for name in ("base_url", "ws_url"):
        if "sandbox" not in getattr(creds, name):
            raise SystemExit(f"refusing to run the sandbox gate against {getattr(creds, name)}; "
                             f"use sandbox keys (base {SANDBOX_BASE})")


async def _live(gate: str, cfg: Dict[str, Any], ledger: Ledger) -> List[Check]:
    if gate in (GATE_ONDO, GATE_ONDO_LIVE):
        sandbox = gate == GATE_ONDO
        try:
            creds = OndoCredentials.from_env(sandbox=sandbox)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        if sandbox:
            require_sandbox(creds)
        async with aiohttp.ClientSession() as session:
            ondo = OndoVenue(OndoRest(creds, session=session), cfg["maker"]["market"])
            await ondo.load()
            hedge = _sim_venue(cfg["hedge"]["market"], cfg["sim_hedge"], "lighter", 1000.0)
            return await ondo_sandbox(ondo, hedge, ledger, cfg, dead_man=sandbox)

    # the adapter import stays here so a dry run never loads the Lighter config
    from entropy_arb.maker.venue_lighter import LighterHedgeVenue

    async with aiohttp.ClientSession() as session:
        try:
            venue = LighterHedgeVenue.from_env(session, cfg["hedge"]["market"])
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        try:
            await venue.load()
            venue.init_signer()
            return await lighter_round_trip(venue, ledger, cfg)
        finally:
            await venue.close()


def _default_ledger(gate: str) -> str:
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    path = Path("logs") / f"live-gate-{gate}-{stamp}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gate", choices=(GATE_ONDO, GATE_ONDO_LIVE, GATE_LIGHTER), required=True)
    parser.add_argument("--config", default="maker.example.yaml")
    parser.add_argument("--dry-run", action="store_true",
                        help="run the checks on the simulator; no credentials, no orders")
    parser.add_argument("--confirm-live", action="store_true",
                        help="required for lighter-min / ondo-min: they place a real $10 round trip")
    parser.add_argument("--ledger", help="gate ledger path (default: logs/live-gate-*.db)")
    parser.add_argument("--price", type=float, default=1000.0,
                        help="mid for the dry-run simulator")
    parser.add_argument("--json", dest="json_out", metavar="FILE")
    args = parser.parse_args(argv)
    load_dotenv()  # credentials for the live gates; a dry run needs none

    if args.dry_run and args.price <= 0:
        raise SystemExit("--price must be positive")
    if args.gate in (GATE_LIGHTER, GATE_ONDO_LIVE) and not args.dry_run and not args.confirm_live:
        raise SystemExit("--confirm-live is required: this gate places a real $10 round trip")
    cfg, _ = load_maker_config(args.config)
    ledger_path = args.ledger or _default_ledger(args.gate)
    ledger = Ledger(ledger_path)
    if ledger.events():  # a gate run must start from a clean position and cursor
        ledger.close()
        raise SystemExit(f"ledger {ledger_path} already has events; pass a fresh --ledger")
    try:
        checks = (asyncio.run(_dry_run(args.gate, cfg, ledger, args.price)) if args.dry_run
                  else asyncio.run(_live(args.gate, cfg, ledger)))
    finally:
        ledger.close()
    report = GateReport(args.gate, args.dry_run, ledger_path, tuple(checks))
    print(render(report))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({
            "gate": report.gate, "dry_run": report.dry_run, "ledger": report.ledger,
            "ok": report.ok, "checks": [check.__dict__ for check in report.checks]}, indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
