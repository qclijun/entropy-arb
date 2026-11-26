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
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import aiohttp

from dotenv import load_dotenv

from entropy_arb.maker.config import load_maker_config, load_spy_config
from entropy_arb.maker.core import Core, StartupError
from entropy_arb.maker.hedge import Hedger
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.sim import SimVenue
from entropy_arb.maker.strategy import Desired, Quote
from entropy_arb.maker.strategy_spy import decide as decide_spy
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, REJECTED_POST_ONLY,
                                     MarketMeta, OrderRequest, OrderStatus, Venue, VenueError)
from entropy_arb.maker.venue_arcus import ArcusCredentials, ArcusRest, ArcusVenue
from entropy_arb.maker.venue_ondo import (SANDBOX_BASE, OndoCredentials, OndoRest, OndoVenue)

GATE_ONDO = "ondo-sandbox"
GATE_ONDO_LIVE = "ondo-min"  # production: real $10 IOC round trip, no dead-man test
GATE_LIGHTER = "lighter-min"
GATE_ARCUS_SANDBOX = "arcus-sandbox"
GATE_ARCUS_LIVE = "arcus-min"
GATE_RH_LIVE = "rh-min"
PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
GATE_NOTIONAL_USD = 10.0  # the spec's $10 IOC; sized with the venue minimums as a floor
RH_GATE_NOTIONAL_USD = 10.5  # clears $10 min_quote_amount across hourly funding wait with <$6 margin
_FUNDING_SETTLE_POLL_SEC = 90.0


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
    if mid is None or abs(qty) <= 0:
        return
    meta = venue.meta(market)
    side = "sell" if qty > 0 else "buy"
    slip = cfg["hedge"]["unwind_slip_bps"] / 1e4
    px = meta.round_px(mid * (1 - slip if side == "sell" else 1 + slip), up=(side == "buy"))
    tag_ms = int(time.time() * 1000) % 10_000_000
    await _place(venue, OrderRequest(f"{cfg['maker']['instance']}-g{tag_ms}-flat",
                                     market, side, px, abs(qty), post_only=False, reduce_only=True))


async def _cancel_tasks(stop: asyncio.Event, tasks: Sequence[asyncio.Task[Any]]) -> None:
    stop.set()
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _flatten_residual(venue: Venue, market: str, cfg: Dict[str, Any]) -> None:
    try:
        rem = await venue.position(market)
        if abs(rem) >= venue.meta(market).qty_step / 2:
            await _flatten(venue, market, cfg, rem)
    except Exception:
        pass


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


def _venue_chain_id(venue: Any) -> Optional[int]:
    base = getattr(venue, "base", None)
    profile = getattr(base, "profile", None)
    raw = getattr(profile, "chain_id", None)
    return int(raw) if raw is not None else None


def _usdg_asset(acct: Mapping[str, Any]) -> Tuple[Optional[int], Optional[float], bool]:
    assets = acct.get("assets") or []
    usdg_id: Optional[int] = None
    usdg_bal: Optional[float] = None
    has_usdc_margin = False
    for asset in assets:
        sym = str(asset.get("symbol") or "").upper()
        if sym == "USDG":
            usdg_id = int(asset.get("asset_id") or -1)
            bal = asset.get("margin_balance")
            usdg_bal = float(bal) if bal not in (None, "") else None
        elif sym == "USDC" and str(asset.get("margin_mode") or "").lower() != "disabled":
            has_usdc_margin = True
    return usdg_id, usdg_bal, has_usdc_margin


async def _rh_acct_snap(venue: Any) -> Dict[str, Any]:
    acct = await venue.base._account() or {}
    usdg_id, usdg_bal, has_usdc = _usdg_asset(acct)
    return {
        "collateral": float(acct.get("collateral") or 0.0),
        "total_asset_value": float(acct.get("total_asset_value") or 0.0),
        "usdg_margin_balance": usdg_bal,
        "usdg_asset_id": usdg_id,
        "has_usdc_margin": has_usdc,
        "assets": acct.get("assets") or [],
    }


def _default_rh_funding_probe(venue: Any, target_hour: int,
                              sleep: Callable[[float], Awaitable[None]]) -> Callable[[str, float, float], Awaitable[Dict[str, Any]]]:
    """Read-only REST probe closing RH U5 (USDG accounting) and U7 (hourly funding vs /funding-rates)."""

    async def _probe(phase: str, qty: float, ref_px: float) -> Dict[str, Any]:
        del qty, ref_px
        market_id = int(venue.base.market_id)
        acct_idx = int(venue._account_index)
        if phase == "pre":
            snap = await _rh_acct_snap(venue)
            pf = await venue._get_auth("/api/v1/positionFunding", {
                "account_index": acct_idx, "market_ids": str(market_id), "limit": 5,
            })
            rows = [r for r in (pf.get("position_fundings") or []) if int(r.get("market_id", -1)) == market_id]
            return {
                **snap,
                "latest_funding_ts": max((int(r.get("timestamp") or 0) for r in rows), default=0),
                "chain_id": int(venue.base.profile.chain_id),
            }
        if phase == "funding":
            matched: Optional[Dict[str, Any]] = None
            deadline = time.time() + _FUNDING_SETTLE_POLL_SEC
            while time.time() < deadline:
                pf = await venue._get_auth("/api/v1/positionFunding", {
                    "account_index": acct_idx, "market_ids": str(market_id), "limit": 10,
                })
                for row in pf.get("position_fundings") or []:
                    if int(row.get("market_id", -1)) == market_id and int(row.get("timestamp") or 0) >= target_hour:
                        matched = dict(row)
                        break
                if matched is not None:
                    break
                await sleep(3.0)
            snap = await _rh_acct_snap(venue)
            fr = await venue.base._get("/api/v1/funding-rates")
            lighter_rate = next(
                (x.get("rate") for x in (fr.get("funding_rates") or [])
                 if int(x.get("market_id", -1)) == market_id and x.get("exchange") == "lighter"),
                None,
            )
            fhist = await venue.base._get("/api/v1/fundings", params={
                "market_id": market_id, "resolution": "1h",
                "start_timestamp": target_hour - 7200, "end_timestamp": target_hour + 300,
                "count_back": 5,
            })
            fh_rows = fhist.get("fundings") or []
            f1h = next((r for r in fh_rows if int(r.get("timestamp") or 0) == target_hour), fh_rows[-1] if fh_rows else None)
            return {
                **snap,
                "position_funding": matched,
                "funding_rates_lighter_rate": float(lighter_rate) if lighter_rate is not None else None,
                "fundings_1h": f1h,
            }
        await sleep(1.5)
        return await _rh_acct_snap(venue)

    return _probe


def _evaluate_rh_funding(
    funding_data: Mapping[str, Any],
    pre_data: Mapping[str, Any],
    next_hour_ts: int,
    venue: Venue,
    ledger: Ledger,
    market: str,
) -> Check:
    pf = funding_data.get("position_funding")
    usdg_id, _, has_usdc = _usdg_asset(funding_data)
    if usdg_id is None:
        usdg_id = funding_data.get("usdg_asset_id") or pre_data.get("usdg_asset_id")
    if has_usdc or usdg_id != 3:
        return Check("funding & u5/u7", FAIL, f"unexpected RH collateral asset_id={usdg_id} has_usdc={has_usdc}")
    if not isinstance(pf, Mapping):
        return Check("funding & u5/u7", FAIL, f"no positionFunding settled for hour {next_hour_ts}")

    pf_ts = int(pf.get("timestamp") or 0)
    if pf_ts < next_hour_ts or pf_ts % 3600 != 0:
        return Check("funding & u5/u7", FAIL, f"positionFunding timestamp {pf_ts} not aligned to UTC hour >= {next_hour_ts}")
    prev_ts = int(pre_data.get("latest_funding_ts") or 0)
    if prev_ts > 0 and (pf_ts - prev_ts) % 3600 != 0:
        return Check("funding & u5/u7", FAIL, f"positionFunding interval {pf_ts - prev_ts}s is not an hourly multiple")

    raw_rate = pf.get("rate") if pf.get("rate") is not None else pf.get("funding_rate")
    pf_rate = float(raw_rate or 0.0)
    pf_change = float(pf.get("change") or 0.0)
    pre_col = pre_data.get("collateral")
    fund_col = funding_data.get("collateral")
    col_delta = (float(fund_col) - float(pre_col)) if (pre_col is not None and fund_col is not None) else 0.0
    if pre_col is not None and fund_col is not None and abs(col_delta - pf_change) > 1e-4:
        return Check("funding & u5/u7", FAIL,
                     f"USDG collateral delta {col_delta:+.6f} diverges from positionFunding.change {pf_change:+.6f}")
    # Ledger.book_funding stores positive = paid; collateral decreases when funding is paid.
    paid_usd = -pf_change if pf_change != 0.0 else -col_delta
    ledger.book_funding(venue.name, f"rh-{pf_ts}-{pf.get('funding_id', market)}",
                        ts=float(pf_ts), market=market, amount=paid_usd, rate=pf_rate)

    ep_rate = funding_data.get("funding_rates_lighter_rate")
    ratio = (float(ep_rate) / pf_rate) if (ep_rate is not None and pf_rate > 0) else None
    f1h = funding_data.get("fundings_1h") or {}
    return Check(
        "funding & u5/u7",
        PASS,
        (
            f"hour={pf_ts} (UTC :00), asset=USDG(id={usdg_id}), change={pf_change:+.6f} USDG, "
            f"col_delta={col_delta:+.6f}, pf_rate={pf_rate:g}, "
            f"/funding-rates={ep_rate} ({f'{ratio:.2f}x' if ratio is not None else 'n/a'}), "
            f"1h_hist={f1h.get('rate')}/{f1h.get('direction')}"
        ),
    )


async def rh_round_trip(
    venue: Venue,
    ledger: Ledger,
    cfg: Dict[str, Any],
    *,
    size_usd: float = RH_GATE_NOTIONAL_USD,
    cross_funding: bool = True,
    max_funding_wait_sec: float = 3900.0,
    funding_probe: Optional[Callable[[str, float, float], Awaitable[Dict[str, Any]]]] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.time,
    book_timeout: float = 60.0,
    settle_timeout: float = 40.0,
) -> List[Check]:
    """Spec 8.1 gate 3: ~$10 RH SPY IOC open -> cross hourly funding (U5/U7) -> fresh reduce-only close."""
    market, instance = cfg["hedge"]["market"], cfg["maker"]["instance"]
    tol = float(cfg["core"].get("reconcile_tol_hedge", cfg["core"]["reconcile_tol"]))
    strict_lt = "reconcile_tol_hedge" in cfg["core"]
    tag = f"g{int(clock()) % 1_000_000}"
    stop = asyncio.Event()
    tasks = list(venue.start_tasks(stop))
    live = bool(tasks)
    checks: List[Check] = []
    next_hour_ts = (int(clock()) // 3600 + 1) * 3600
    probe = funding_probe
    if probe is None and live and hasattr(venue, "base") and hasattr(venue, "_get_auth"):
        probe = _default_rh_funding_probe(venue, next_hour_ts, sleep)

    try:
        if live:
            checks.append(await _wait_book(venue, market, book_timeout, sleep))
            if checks[-1].status == FAIL:
                return checks
        meta, mid = venue.meta(market), venue.book(market).mid()
        if mid is None:
            return checks + [Check("book", FAIL, "no hedge-venue mid")]
        slip, unwind = cfg["hedge"]["slip_bps"], cfg["hedge"]["unwind_slip_bps"]
        open_px = meta.round_px(mid * (1 + slip / 1e4), up=True)
        est_close_px = meta.round_px(mid * (1 - unwind / 1e4), up=False)
        qty = _gate_qty(meta, min(open_px, est_close_px), size_usd)
        hedger = Hedger(
            venue, ledger, market, instance, clock=clock, slip_bps=slip,
            unknown_window_sec=float(cfg["hedge"].get("unknown_settle_sec", cfg["lifecycle"]["unknown_window_sec"])),
            reconcile_on_lost=True, dynamic_reduce_only=True,
        )
        await hedger.sync_fills()
        await sleep(1.5)

        pre_data: Dict[str, Any] = await probe("pre", qty, open_px) if probe is not None else {}
        chain_id = pre_data.get("chain_id") or _venue_chain_id(venue)

        open_coid = f"{instance}-{tag}-buy"
        result, error = await _place(venue, OrderRequest(open_coid, market, "buy", open_px, qty, post_only=False))
        chain_ok = (chain_id == 466324) if (live and chain_id is not None) else True
        checks.append(Check(
            "open IOC & chain_id",
            PASS if (result == ACCEPTED and chain_ok) else FAIL,
            f"{qty:g} @ {open_px:g} (chain_id={chain_id or 'sim'}): {error or result}",
        ))
        if result != ACCEPTED or not chain_ok:
            return checks

        await _settle(venue, hedger, open_coid, settle_timeout, sleep)
        bought = ledger.inventory(market, venue.name)
        fill_ok = abs(bought) >= qty - meta.qty_step / 2
        checks.append(Check(
            "fill booked",
            PASS if fill_ok else FAIL,
            f"ledger position after open: {bought:g} of {qty:g} (pre_collateral={pre_data.get('collateral')})",
        ))
        if not fill_ok:
            await _flatten_residual(venue, market, cfg)
            return checks

        funding_data: Dict[str, Any] = {}
        if not cross_funding or probe is None:
            checks.append(Check("funding & u5/u7", SKIP, "no funding probe / cross_funding disabled"))
        else:
            wait_sec = next_hour_ts - clock()
            if wait_sec > max_funding_wait_sec:
                await _flatten_residual(venue, market, cfg)
                checks.append(Check(
                    "funding & u5/u7", FAIL,
                    f"next UTC hour is {wait_sec:.0f}s away > max_funding_wait={max_funding_wait_sec:g}s (flattened)",
                ))
                return checks
            while clock() < next_hour_ts + 5.0:
                await sleep(min(5.0, max(0.5, next_hour_ts + 5.0 - clock())))
            funding_data = await probe("funding", bought, open_px)
            checks.append(_evaluate_rh_funding(funding_data, pre_data, next_hour_ts, venue, ledger, market))

        # CRITICAL: re-read fresh hedge mid after waiting across the hour boundary.
        fresh_mid = venue.book(market).mid() or open_px
        close_px = meta.round_px(fresh_mid * (1 - unwind / 1e4), up=False)
        close_coid = f"{instance}-{tag}-sell"
        result, error = await _place(venue, OrderRequest(
            close_coid, market, "sell", close_px, abs(bought), post_only=False, reduce_only=True,
        ))
        checks.append(Check(
            "close IOC",
            PASS if result == ACCEPTED else FAIL,
            f"{abs(bought):g} @ {close_px:g} (fresh mid={fresh_mid:g}): {error or result}",
        ))
        if result != ACCEPTED:
            await _flatten_residual(venue, market, cfg)
            return checks

        await _settle(venue, hedger, close_coid, settle_timeout, sleep)
        post_data: Dict[str, Any] = await probe("post", bought, close_px) if probe is not None else {}
        residual = ledger.inventory(market, venue.name)
        held = await venue.position(market)
        checks.append(Check(
            "residual in tolerance",
            PASS if abs(residual) <= meta.qty_step / 2 else FAIL,
            f"ledger residual {residual:g}, step {meta.qty_step:g}",
        ))
        match_ok = abs(residual - held) < tol if strict_lt else abs(residual - held) <= tol
        post_note = (f", post_col={post_data['collateral']:.6f} USDG"
                     if "collateral" in post_data else "")
        checks.append(Check(
            "ledger matches venue",
            PASS if match_ok else FAIL,
            f"ledger {residual:g} vs venue {held:g} (tol{'<' if strict_lt else '<='}{tol:g}{post_note})",
        ))
        return checks
    finally:
        if live:
            await _flatten_residual(venue, market, cfg)
        await _cancel_tasks(stop, tasks)


def _arcus_spy_core(venue: Venue, hedge: Venue, ledger: Ledger, cfg: Dict[str, Any],
                    clock: Callable[[], float]) -> Core:
    """Build SPY Core for the gate with local `t_min_rest_sec=0` (demand, not debounce test)."""
    gate_cfg = {
        **cfg,
        "lifecycle": {**cfg["lifecycle"], "t_min_rest_sec": 0.0},
    }
    return Core(
        venue, hedge, ledger, gate_cfg, clock=clock,
        decider=decide_spy, order_chain=True,
        loss_period="taipei_daily", campaign_id=gate_cfg["maker"]["instance"],
        reduce_only_mode=True,
    )


def _default_arcus_u1_fee_probe(
    venue: Any,
    sleep: Callable[[float], Awaitable[None]],
) -> Callable[[str, float], Awaitable[Dict[str, Any]]]:
    """Read-only REST probe on Arcus for U1 (1 unit = 1 share SPY) and 5% fee discount check."""

    async def _probe(open_coid: str, qty: float) -> Dict[str, Any]:
        del qty
        await sleep(1.5)
        pos_data = await venue.rest.get_positions()
        entries = pos_data.get("positions") or {}
        pos_list = list(entries.values()) if isinstance(entries, Mapping) else list(entries)
        pos: Mapping[str, Any] = next(
            (p for p in pos_list
             if str(p.get("marketDisplayName") or "").upper() == venue.market.upper()
             or (venue.market_id is not None and p.get("marketId") == venue.market_id)),
            {},
        )
        fills_data = await venue.rest.get_fills(venue.market, limit=15)
        oid = venue._coid_to_oid.get(open_coid)
        matched = [
            f for f in (fills_data.get("fills") or [])
            if str(f.get("clientId") or "") == open_coid
            or (oid and str(f.get("orderId") or "") == oid)
        ]
        taker_fee = sum(float(f.get("fee") or 0.0) for f in matched)
        taker_notional = sum(float(f.get("size") or 0.0) * float(f.get("price") or 0.0) for f in matched)

        fee_level: Optional[int] = None
        fee_disc_ppm: Optional[int] = None
        try:
            st_code, stats = await venue.rest._request(
                "GET",
                f"/v1/account/stats?address={venue.rest.creds.address}&include=feeTier",
                allow_404=True,
            )
            if st_code == 200 and isinstance(stats, Mapping):
                tier = stats.get("tradingFeeTier") or {}
                fee_level = tier.get("level")
                fee_disc_ppm = tier.get("feeDiscountPpm")
        except Exception:
            pass

        return {
            "size": abs(float(pos.get("size") or 0.0)),
            "averageEntryPrice": float(pos.get("averageEntryPrice") or pos.get("avgEntryPrice") or 0.0),
            "markPx": float(pos.get("markPx") or pos.get("markPrice") or venue.info.get("markPrice") or 0.0),
            "positionValueNotional": abs(float(pos.get("positionValueNotional") or 0.0)),
            "unrealizedPnl": float(pos.get("unrealizedPnl") or 0.0),
            "taker_fee": taker_fee,
            "taker_notional": taker_notional,
            "fee_tier_level": fee_level,
            "fee_discount_ppm": fee_disc_ppm,
        }

    return _probe


def _spy_arcus_grid(meta: MarketMeta) -> Tuple[float, MarketMeta]:
    step = max(meta.qty_step, 0.001)
    return step, MarketMeta(step, max(5.5, meta.min_notional * 1.1), meta.price_tick, meta.min_qty)


def _evaluate_u1_and_fee(data: Mapping[str, Any]) -> Check:
    size = float(data.get("size") or 0.0)
    entry = float(data.get("averageEntryPrice") or data.get("avgEntryPrice") or 0.0)
    mark = float(data.get("markPx") or data.get("markPrice") or 0.0)
    notional = float(data.get("positionValueNotional") or 0.0)
    upnl = float(data.get("unrealizedPnl") or 0.0)
    if size <= 0 or mark <= 0 or entry <= 0:
        return Check("u1 & fee schedule", FAIL, f"incomplete position telemetry: {dict(data)}")
    exp_notional = size * mark
    exp_upnl = size * (mark - entry)
    if abs(notional - exp_notional) > 1e-3 or abs(upnl - exp_upnl) > 1e-4:
        return Check(
            "u1 & fee schedule", FAIL,
            f"U1 mismatch: size={size:g} mark={mark:g} notional={notional:.4f} (exp {exp_notional:.4f}) "
            f"uPnL={upnl:.5f} (exp {exp_upnl:.5f})",
        )
    taker_notional = float(data.get("taker_notional") or 0.0)
    taker_fee = float(data.get("taker_fee") or 0.0)
    if taker_notional <= 0:
        return Check("u1 & fee schedule", FAIL, "missing taker fill fee telemetry for fee schedule verification")
    fee_bps = taker_fee / taker_notional * 1e4
    if abs(fee_bps - 2.13) <= 0.02 or abs(fee_bps - 2.1375) <= 0.02:
        disc_note = "5% discount APPLIED (213 ppm / 2.1300 bps vs 2.25 bps L0)"
    elif abs(fee_bps - 2.25) <= 0.02:
        disc_note = "5% discount NOT applied (full 2.25 bps SPY custom schedule)"
    else:
        return Check("u1 & fee schedule", FAIL, f"unexpected SPY taker fee {fee_bps:.4f} bps")
    return Check(
        "u1 & fee schedule", PASS,
        f"U1 confirmed 1 unit=1 SPY (size={size:g}, entry={entry:g}, mark={mark:g}, "
        f"notional={notional:.4f}==size*mark, uPnL={upnl:+.6f}==size*(mark-entry)); "
        f"fee={fee_bps:.4f} bps ({disc_note}, tier={data.get('fee_tier_level')}, discountPpm={data.get('fee_discount_ppm')})",
    )


async def _arcus_reprice_and_batch_exit(
    core: Core,
    venue: Venue,
    ledger: Ledger,
    market: str,
    cfg: Dict[str, Any],
    live: bool,
    tag: str,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
) -> Tuple[Check, Optional[str], float]:
    """Exercise cancel -> wait terminal -> re-place on remaining qty, then 4-cond batch exit."""
    book, meta = venue.book(market), venue.meta(market)
    bid, ask, mid = book.best_bid(), book.best_ask(), book.mid()
    if bid is None or mid is None:
        return Check("reprice & batch exit", FAIL, "no two-sided book for Arcus batch cycle"), None, 0.0

    step, grid = _spy_arcus_grid(meta)
    slip = float(cfg["hedge"]["unwind_slip_bps"])
    leg_qty = _gate_qty(grid, mid * (1 - slip / 1e4), 5.5)
    target_qty = round(2.0 * leg_qty, 10)
    px1 = meta.round_px(bid * 0.9975, up=False)
    px2 = meta.round_px(bid * 0.9965, up=False)
    if px2 <= 0 or px2 >= px1:
        px2 = meta.round_px(px1 - max(meta.price_tick * 5, px1 * 3e-4), up=False)

    await core.lifecycle.apply(Desired(bid=Quote(px1, target_qty, open_qty=target_qty)))
    coid1 = core.lifecycle.live["buy"].coid if "buy" in core.lifecycle.live else None
    if coid1 is None:
        return Check("reprice & batch exit", FAIL, f"initial chain quote at {px1:g} not live"), None, 0.0

    open_coid: Optional[str] = coid1
    if not live and isinstance(venue, SimVenue):
        # Prove cancel -> non-terminal poll -> re-place STRICTLY on remaining qty (target_qty - leg_qty).
        venue.on_trade(market, ts=clock(), px=px1, notional=leg_qty * px1, aggressor="sell")
        await core._pull_fills()
        venue.inject_cancel_pending(2)  # 1st query_order inside this apply() stays OPEN; 2nd finishes cancel
        await core.lifecycle.apply(Desired(bid=Quote(px2, target_qty, open_qty=target_qty)))
        if core.lifecycle.order_states().get("buy") != "cancel_pending":
            return Check("reprice & batch exit", FAIL, "expected CANCEL_PENDING before terminal cancel"), None, 0.0
        await core.lifecycle.apply(Desired(bid=Quote(px2, target_qty, open_qty=target_qty)))
        re_order = core.lifecycle.live.get("buy")
        if re_order is None or re_order.coid == coid1 or abs(re_order.qty - (target_qty - leg_qty)) > step / 2:
            return Check("reprice & batch exit", FAIL, f"re-place did not use remaining qty: {re_order}"), None, 0.0
        # Cancel residual re-placed quote via Desired() before batch exit
        await _wait(
            lambda: _cancel_passive(core),
            lambda states: not states,
            10.0,
            sleep,
        )
    else:
        async def _step_reprice() -> Optional[str]:
            await core.lifecycle.apply(Desired(bid=Quote(px2, target_qty, open_qty=target_qty)))
            cur = core.lifecycle.live.get("buy")
            return cur.coid if (cur is not None and cur.coid != coid1 and cur.state == "live") else None

        coid2, ok_rep = await _wait(_step_reprice, lambda cid: cid is not None, 15.0, sleep)
        await _wait(lambda: _cancel_passive(core), lambda states: not states, 15.0, sleep)
        if not ok_rep:
            return Check("reprice & batch exit", FAIL, f"failed to re-place {coid1} -> px2={px2:g}"), None, 0.0

        # Execute real min-size IOC fill on Arcus so U1, fee discount, and 4-cond batch exit run live
        open_coid = f"{cfg['maker']['instance']}-{tag}-open"
        open_px = meta.round_px((ask or mid) * (1 + slip / 1e4), up=True)
        res, err = await _place(venue, OrderRequest(open_coid, market, "buy", open_px, leg_qty, post_only=False))
        if err or res != ACCEPTED:
            return Check("reprice & batch exit", FAIL, f"opening IOC {leg_qty:g}@{open_px:g} failed: {err or res}"), None, 0.0
        pos, filled = await _wait(lambda: venue.position(market), lambda p: p >= leg_qty - meta.qty_step / 2, 20.0, sleep)
        if not filled:
            return Check("reprice & batch exit", FAIL, f"opening IOC filled {pos:g} of {leg_qty:g}"), None, 0.0

        async def _pull_pos() -> float:
            await core._pull_fills()
            return ledger.inventory(market, venue.name)

        _, booked_ok = await _wait(_pull_pos, lambda b: abs(b - pos) <= cfg["core"]["reconcile_tol"], 20.0, sleep)
        if not booked_ok:
            return Check("reprice & batch exit", FAIL, f"fills pull lagged behind venue pos {pos:g}"), open_coid, leg_qty

    assert core.batch_tracker is not None
    open_view, _ = core.batch_tracker.refresh(core._order_state())
    if open_view.side != "buy" or abs(open_view.base_qty - leg_qty) > step / 2 or not open_view.waiting_exit_buy:
        return Check("reprice & batch exit", FAIL, f"unexpected open batch view: {open_view}"), open_coid, leg_qty
    return Check("reprice & batch exit", PASS, f"coid re-placed ({px1:g}->{px2:g}) & batch open ({leg_qty:g})"), open_coid, leg_qty


async def _cancel_passive(core: Core) -> Dict[str, str]:
    await core.lifecycle.apply(Desired())
    return core.lifecycle.order_states()


async def _finish_batch_exit(
    core: Core,
    venue: Venue,
    ledger: Ledger,
    market: str,
    cfg: Dict[str, Any],
    leg_qty: float,
    sleep: Callable[[float], Awaitable[None]],
) -> Check:
    flat, done = await _wait(
        lambda: _unwind_once(core, venue, market),
        lambda p: abs(p) <= venue.meta(market).qty_step / 2,
        60.0, sleep, interval=2.0,
    )
    if not done:
        return Check("batch exit completion", FAIL, f"position still {flat:g} after unwind IOC")
    await core._pull_fills()
    booked = ledger.inventory(market, venue.name)
    if abs(booked - flat) > cfg["core"]["reconcile_tol"]:
        return Check("batch exit completion", FAIL, f"ledger {booked:g} vs venue {flat:g}")
    targets = [e for e in ledger.events("close_target") if e.get("target") == 0.0]
    if not targets:
        return Check("batch exit completion", FAIL, "flat, but no close_target=0 event logged")
    assert core.batch_tracker is not None
    exit_view, _ = core.batch_tracker.refresh(core._order_state())
    core.lifecycle.release_exited_chains(
        exit_view.side is None and not exit_view.waiting_exit_buy and not exit_view.waiting_exit_sell
    )
    if exit_view.side is not None or exit_view.waiting_exit_buy or exit_view.waiting_exit_sell:
        return Check("batch exit completion", FAIL, f"4-cond exit incomplete: {exit_view}")
    return Check("batch exit completion", PASS, f"flattened {leg_qty:g}; 4-cond batch exit complete; ledger = venue")


async def _arcus_dead_man_check(
    venue: Any,
    market: str,
    cfg: Dict[str, Any],
    stop: asyncio.Event,
    tasks: Sequence[asyncio.Task[Any]],
    sleep: Callable[[float], Awaitable[None]],
    wait: float,
    tag: str,
) -> Check:
    book, meta = venue.book(market), venue.meta(market)
    mid, bid = book.mid(), book.best_bid()
    if mid is None or bid is None:
        return Check("dead-man switch", FAIL, "no two-sided book for Arcus dead-man quote")
    px = meta.round_px(bid * 0.995, up=False)
    if px <= 0:
        return Check("dead-man switch", FAIL, "no room behind best bid")
    _, grid = _spy_arcus_grid(meta)
    qty = _gate_qty(grid, mid, 5.5)
    coid = f"{cfg['maker']['instance']}-{tag}-dm"
    result, error = await _place(venue, OrderRequest(coid, market, "buy", px, qty, post_only=True))
    if error or result != ACCEPTED:
        return Check("dead-man switch", FAIL, f"resting quote failed: {error or result}")
    if hasattr(venue, "refresh_dead_man"):
        await venue.refresh_dead_man(disarm=False)
    else:
        await sleep(6.0)
    # CRITICAL: cancel only dead-man heartbeat task(s) WITHOUT setting `stop`, so _deadman_loop
    # exits via CancelledError without calling disarm=True while WS book updates stay alive.
    dm_tasks = [t for t in tasks if "deadman" in t.get_name()] or list(tasks)
    for task in dm_tasks:
        task.cancel()
    await asyncio.gather(*dm_tasks, return_exceptions=True)
    await sleep(wait)
    status = await venue.query_order(coid)
    state = status.state if status else None
    try:
        if state == OPEN:
            await venue.cancel(coid)
            return Check("dead-man switch", FAIL, f"{coid} still OPEN {wait:g}s after heartbeats stopped")
        if state == FILLED:
            await _flatten(venue, market, cfg, qty)
            return Check("dead-man switch", FAIL, f"{coid} filled instead of being cancelled by timer")
        return Check("dead-man switch", PASS, f"{coid} expired via scheduleCancel ({state or 'not found'})")
    finally:
        if hasattr(venue, "refresh_dead_man"):
            try:
                await venue.refresh_dead_man(disarm=True)
            except Exception:
                pass


async def arcus_gate(
    venue: Venue,
    hedge: Venue,
    ledger: Ledger,
    cfg: Dict[str, Any],
    *,
    u1_fee_probe: Optional[Callable[[str, float], Awaitable[Dict[str, Any]]]] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.time,
    book_timeout: float = 60.0,
    dead_man_wait: float = 22.0,
    dead_man: bool = True,
) -> List[Check]:
    """Spec 8.1 gate 3: Arcus startup -> post-only -> reprice/exit -> U1/5% fee -> dead-man."""
    market = cfg["maker"]["market"]
    tag = f"g{int(clock()) % 1_000_000}"
    checks: List[Check] = []
    stop = asyncio.Event()
    tasks = list(venue.start_tasks(stop))
    live = bool(tasks)
    core: Optional[Core] = None
    try:
        if live:
            checks.append(await _wait_book(venue, market, book_timeout, sleep))
            if checks[-1].status == FAIL:
                return checks
            mid = venue.book(market).mid()
            if mid is not None and isinstance(hedge, SimVenue):
                hedge.set_top(cfg["hedge"]["market"], bid=mid - 0.05, ask=mid + 0.05,
                              notional=1e6, ts=clock())
        core = _arcus_spy_core(venue, hedge, ledger, cfg, clock)
        try:
            await core.start()
        except StartupError as exc:
            return checks + [Check("startup", FAIL, str(exc))]
        checks.append(Check("startup", PASS, "cancel all -> pull fills -> strict reconcile; ledger = venue"))
        checks.append(await _post_only_check(venue, market, cfg, live, tag))

        rep_check, open_coid, leg_qty = await _arcus_reprice_and_batch_exit(
            core, venue, ledger, market, cfg, live, tag, sleep, clock,
        )
        checks.append(rep_check)
        if rep_check.status == FAIL or open_coid is None:
            checks.append(Check("u1 & fee schedule", SKIP, "skipped after reprice failure"))
            checks.append(Check("batch exit completion", SKIP, "skipped after reprice failure"))
            checks.append(Check("dead-man switch", SKIP, "skipped after reprice failure"))
            return checks

        probe = u1_fee_probe
        if probe is None and live and hasattr(venue, "rest") and hasattr(venue.rest, "get_positions"):
            probe = _default_arcus_u1_fee_probe(venue, sleep)
        if probe is not None:
            u1_data = await probe(open_coid, leg_qty)
            checks.append(_evaluate_u1_and_fee(u1_data))
        else:
            checks.append(Check("u1 & fee schedule", SKIP, "no live Arcus REST telemetry on simulator"))

        exit_check = await _finish_batch_exit(core, venue, ledger, market, cfg, leg_qty, sleep)
        checks.append(exit_check)

        if not dead_man:
            checks.append(Check("dead-man switch", SKIP, "pass --include-dead-man or run arcus-sandbox"))
        elif live:
            checks.append(await _arcus_dead_man_check(venue, market, cfg, stop, tasks, sleep, dead_man_wait, tag))
        else:
            checks.append(Check("dead-man switch", SKIP, "the simulator has no heartbeat"))
        return checks
    finally:
        if live:
            try:
                await venue.cancel_all(market)
            except Exception:
                pass
            await _flatten_residual(venue, market, cfg)
        await _cancel_tasks(stop, tasks)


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


_SPY_GATES = (GATE_ARCUS_SANDBOX, GATE_ARCUS_LIVE, GATE_RH_LIVE)
_DEFAULT_SPY_CONFIG = str(Path(__file__).resolve().parents[2] / "live" / "config-spy.yaml")


async def _dry_run(gate: str, cfg: Dict[str, Any], ledger: Ledger,
                   price: float) -> List[Check]:
    market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    if gate in (GATE_ONDO, GATE_ONDO_LIVE):
        ondo = _sim_venue(market, cfg["sim"], "ondo", price)
        hedge = _sim_venue(hedge_market, cfg["sim_hedge"], "lighter", price)
        return await ondo_sandbox(ondo, hedge, ledger, cfg, dead_man=gate == GATE_ONDO)
    if gate in (GATE_ARCUS_SANDBOX, GATE_ARCUS_LIVE):
        arcus = _sim_venue(market, cfg["sim"], "arcus:sim:0", price)
        hedge = _sim_venue(hedge_market, cfg["sim_hedge"], "lighter-rh", price)
        return await arcus_gate(arcus, hedge, ledger, cfg,
                                dead_man=gate == GATE_ARCUS_SANDBOX,
                                clock=lambda: arcus.now)
    if gate == GATE_RH_LIVE:
        rh = _sim_venue(hedge_market, cfg["sim_hedge"], "lighter-rh", price)
        return await rh_round_trip(rh, ledger, cfg, cross_funding=False)
    return await lighter_round_trip(_sim_venue(hedge_market, cfg["sim_hedge"], "lighter", price),
                                    ledger, cfg)


def _require_env_url(creds: Any, token: str, msg_prefix: str) -> None:
    for name in ("base_url", "ws_url"):
        if token not in getattr(creds, name).lower():
            raise SystemExit(f"{msg_prefix} {getattr(creds, name)}")


def require_sandbox(creds: OndoCredentials) -> None:
    """The sandbox gate must never place an order, or log in, against production."""
    _require_env_url(creds, "sandbox",
                     f"refusing to run the sandbox gate (use sandbox keys, base {SANDBOX_BASE}) against")


def require_arcus_testnet(creds: ArcusCredentials) -> None:
    """The Arcus sandbox gate must never place an order, or connect, against mainnet."""
    _require_env_url(creds, "testnet", "refusing to run Arcus sandbox gate against non-testnet")


async def _live(
    gate: str,
    cfg: Dict[str, Any],
    ledger: Ledger,
    *,
    include_dead_man: bool = False,
    max_funding_wait_sec: float = 3900.0,
) -> List[Check]:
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

    if gate in (GATE_ARCUS_SANDBOX, GATE_ARCUS_LIVE):
        sandbox = gate == GATE_ARCUS_SANDBOX
        try:
            acreds = ArcusCredentials.from_env(testnet=sandbox)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        if sandbox:
            require_arcus_testnet(acreds)
        async with aiohttp.ClientSession() as session:
            arcus = ArcusVenue(ArcusRest(acreds, session=session), cfg["maker"]["market"])
            await arcus.load()
            mid_guess = float(arcus.info.get("markPrice") or 720.0)
            hedge = _sim_venue(cfg["hedge"]["market"], cfg["sim_hedge"], "lighter-rh", mid_guess)
            return await arcus_gate(arcus, hedge, ledger, cfg,
                                    dead_man=(sandbox or include_dead_man))

    # the adapter import stays here so a dry run never loads the Lighter config
    from entropy_arb.maker.venue_lighter import LighterHedgeVenue

    async with aiohttp.ClientSession() as session:
        try:
            venue = (LighterHedgeVenue.from_rh_env(session, cfg["hedge"]["market"])
                     if gate == GATE_RH_LIVE
                     else LighterHedgeVenue.from_env(session, cfg["hedge"]["market"]))
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        try:
            await venue.load()
            venue.init_signer()
            if gate == GATE_RH_LIVE:
                return await rh_round_trip(venue, ledger, cfg, max_funding_wait_sec=max_funding_wait_sec)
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
    parser.add_argument("--gate", choices=(
        GATE_ONDO, GATE_ONDO_LIVE, GATE_LIGHTER,
        GATE_ARCUS_SANDBOX, GATE_ARCUS_LIVE, GATE_RH_LIVE,
    ), required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--dry-run", action="store_true",
                        help="run the checks on the simulator; no credentials, no orders")
    parser.add_argument("--confirm-live", action="store_true",
                        help="required for real-money gates: lighter-min / ondo-min / arcus-min / rh-min")
    parser.add_argument("--include-dead-man", action="store_true",
                        help="run safe-offset dead-man test on arcus-min too")
    parser.add_argument("--max-funding-wait", type=float, default=3900.0,
                        help="max seconds rh-min waits for the next UTC :00 funding settlement")
    parser.add_argument("--ledger", help="gate ledger path (default: logs/live-gate-*.db)")
    parser.add_argument("--price", type=float, default=1000.0,
                        help="mid for the dry-run simulator")
    parser.add_argument("--json", dest="json_out", metavar="FILE")
    args = parser.parse_args(argv)
    load_dotenv()  # credentials for the live gates; a dry run needs none

    if args.dry_run and args.price <= 0:
        raise SystemExit("--price must be positive")
    if args.gate in (GATE_LIGHTER, GATE_ONDO_LIVE, GATE_ARCUS_LIVE, GATE_RH_LIVE) \
            and not args.dry_run and not args.confirm_live:
        raise SystemExit("--confirm-live is required: this gate places a real min-size round trip")
    is_spy = args.gate in _SPY_GATES
    cfg_path = args.config or (_DEFAULT_SPY_CONFIG if is_spy else "maker.example.yaml")
    cfg, _ = load_spy_config(cfg_path) if is_spy else load_maker_config(cfg_path)
    ledger_path = args.ledger or _default_ledger(args.gate)
    ledger = Ledger(ledger_path)
    if ledger.events():  # a gate run must start from a clean position and cursor
        ledger.close()
        raise SystemExit(f"ledger {ledger_path} already has events; pass a fresh --ledger")
    try:
        checks = (asyncio.run(_dry_run(args.gate, cfg, ledger, args.price))
                  if args.dry_run
                  else asyncio.run(_live(args.gate, cfg, ledger,
                                         include_dead_man=args.include_dead_man,
                                         max_funding_wait_sec=args.max_funding_wait)))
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
