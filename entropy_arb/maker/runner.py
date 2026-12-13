"""Live entry (spec 3, 4): one asyncio process, one strategy instance, one account.

Wires the real adapters (Ondo passive, Lighter Core hedge) behind the per-venue
rate limiter and drives `Core.step()` on WS pushes plus a one-second tick. A
process covers exactly one weekend: start it before Friday 20:00 ET (it quotes
only inside the window) and it exits after the Monday cash close, so a weekday
never runs on weekend state.

Before the open it reads the public rewards schedule and refuses the weekend
when the market is ineligible or the budget is below `min_weekly_budget`:
startup still runs (cancel stale orders, backfill fills, strict reconcile), then
the window stays shut and the process exits.

    python -m entropy_arb.maker.runner --config live/config-maker.yaml [--ack-risk]
        [--skip-eligibility]   # a human checks the eligible-market list each week instead

Use a live config (`live/` is gitignored) whose `maker.ledger` is its own file:
`maker.example.yaml` points at the replay ledger, which the runner refuses.

`--ack-risk` clears a latched L2 / L3 / HALT after a human has looked at it;
without it the core refuses to start and the exit code is 2.

systemd user unit (a Friday timer starts it; it exits after the Monday close):

    [Unit]
    Description=Ondo LP maker SNDK (one weekend per run)
    After=network-online.target

    [Service]
    Type=simple
    WorkingDirectory=<repo>
    EnvironmentFile=<repo>/.env
    ExecStart=<repo>/.venv/bin/python -m entropy_arb.maker.runner --config live/config-maker.yaml
    Restart=on-failure
    RestartSec=10
    KillSignal=SIGTERM
    TimeoutStopSec=30

    [Install]
    WantedBy=default.target

Exit codes: 0 ran (or the weekend was refused before quoting), 2 startup refused
(ledger vs venue, or an unacknowledged L2/L3/HALT), 3 preflight failed (no usable
margin on a leg, or no effective ahead_depth_min_usd).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence

import aiohttp

from dotenv import load_dotenv

from entropy_arb.maker.alert import telegram_from_env
from entropy_arb.maker.config import load_maker_config
from entropy_arb.maker.core import Core, StartupError, record_run
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.ratelimit import RateLimitedVenue
from entropy_arb.maker.strategy import effective_ahead_depth
from entropy_arb.maker.venue import Venue
from entropy_arb.maker.venue_ondo import OndoVenue
from entropy_arb.maker.venue_lighter import LighterHedgeVenue
from entropy_arb.maker.window import Weekend, eligibility, weekend_for

log = logging.getLogger("maker.runner")
TICK_SEC = 1.0
MIN_STEP_SEC = 0.2          # steps run on every push; this caps per-step REST calls at 5/s
PASSIVE_PULL_SEC = 1.0      # Ondo REST fill pull when no push is waiting (live 2026-12-05 429s)
PRE_OPEN_WAIT_SEC = 30.0    # idle until just before the window; no per-second polling
LIMIT_RETRIES = 5           # a persistent 429 becomes a step error the loop can recover from
STEP_ERRORS_BEFORE_CANCEL = 3
STEP_ERRORS_BEFORE_ALERT = 2  # a single venue blip should not page the operator
Alert = Optional[Callable[[str], Awaitable[None]]]


def _log_rate_limit(event: str, **data: Any) -> None:
    log.warning("rate limiter: %s %s", event, data)


def build_core(cfg: Dict[str, Any], ondo: Venue, lighter: Venue, ledger: Ledger, *,
               weekend: Optional[Weekend], clock: Callable[[], float] = time.time,
               alert: Alert = None) -> Core:
    """Wrap each adapter in its own rate budget, then hand the core the wrappers."""
    limit = cfg["rate_limit"]
    passive = RateLimitedVenue(ondo, limit["ondo_per_sec"], limit["pause_sec"], _log_rate_limit,
                               max_retries=LIMIT_RETRIES)
    hedge = RateLimitedVenue(lighter, limit["lighter_per_sec"], limit["pause_sec"],
                             _log_rate_limit, max_retries=LIMIT_RETRIES,
                             burst=limit.get("lighter_burst"))
    return Core(passive, hedge, ledger, cfg, clock=clock, alert=alert, weekend=weekend,
                passive_pull_sec=PASSIVE_PULL_SEC)


async def run_weekend(core: Core, *, stop: asyncio.Event, wake: asyncio.Event,
                      clock: Callable[[], float] = time.time, tick_sec: float = TICK_SEC,
                      max_steps: Optional[int] = None,
                      on_step_error: Optional[Callable[[int, Exception], Awaitable[None]]] = None,
                      min_step_sec: float = 0.0,
                      urgent: Optional[asyncio.Event] = None
                      ) -> int:
    """Step on every push and once per tick; return after the weekend's cash close.

    A process started early idles until just before the window instead of
    polling the venues for days. One failing step (a venue blip) is reported and
    retried on the next tick: dying would drop the Sunday close and the Monday
    unwind, and `on_step_error` lets the caller alert and pull quotes if the
    failure persists.
    """
    steps = 0
    weekend = core.weekend
    while not stop.is_set() and weekend is not None \
            and clock() < weekend.open_ts - PRE_OPEN_WAIT_SEC:
        try:
            await asyncio.wait_for(wake.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            pass
        wake.clear()
    errors = 0
    while not stop.is_set():
        started = time.monotonic()
        wake.clear()  # a push during this step must make the next wait return at once
        if urgent is not None:
            urgent.clear()
        steps += 1
        try:
            await core.step()
            errors = 0
        except Exception as exc:  # noqa: BLE001 - the weekend must outlive a venue blip
            errors += 1
            log.exception("step failed (%d in a row)", errors)
            if on_step_error is not None:
                await on_step_error(errors, exc)
        if max_steps is not None and steps >= max_steps:
            return steps
        if weekend is not None and clock() >= weekend.cash_close_ts + tick_sec:
            return steps  # the weekend is over; the next process covers the next Friday
        if stop.is_set():
            return steps
        rest = min_step_sec - (time.monotonic() - started)
        if rest > 0:
            if urgent is not None:
                try:
                    await asyncio.wait_for(urgent.wait(), timeout=rest)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(rest)
        if stop.is_set():
            return steps
        if urgent is not None and urgent.is_set():
            continue
        try:
            await asyncio.wait_for(wake.wait(), timeout=tick_sec)
        except asyncio.TimeoutError:
            pass
    return steps


async def fetch_schedule(rest: Any) -> Optional[Dict[str, Any]]:
    """Public rewards schedule; None means eligibility cannot be confirmed (stay shut)."""
    try:
        return await rest.schedule()
    except Exception as exc:  # noqa: BLE001 - no schedule must not open the window
        log.warning("rewards schedule unavailable: %s", exc)
        return None


async def preflight(venues: Sequence[Venue]) -> Optional[str]:
    """Refuse to start quoting when either leg cannot carry margin (spec 6.3)."""
    for venue in venues:
        try:
            ratio = await venue.margin_ratio()
        except Exception as exc:  # noqa: BLE001 - an unreadable margin is a refusal, not a crash
            return f"{venue.name}: margin unavailable ({exc})"
        if not ratio < 1.0:
            return f"{venue.name}: no usable margin (used/balance {ratio:g})"
    return None


async def _alert_or_log(send: Alert, text: str) -> None:
    if send is None:
        return
    try:
        await send(text)
    except Exception as exc:  # noqa: BLE001 - an alert outage never stops the process
        log.warning("alert failed: %s", exc)


async def run_process(cfg: Dict[str, Any], cfg_hash: str, ondo: Venue, lighter: Venue, *,
                      stop: Optional[asyncio.Event] = None,
                      wake: Optional[asyncio.Event] = None,
                      urgent: Optional[asyncio.Event] = None,
                      weekend: Optional[Weekend] = None,
                      schedule: Optional[Mapping[str, Any]] = None, ack_risk: bool = False,
                      check_eligibility: bool = True,
                      alert: Alert = None, clock: Callable[[], float] = time.time,
                      tick_sec: float = TICK_SEC, max_steps: Optional[int] = None,
                      ledger: Optional[Ledger] = None) -> int:
    """One weekend on the given venues; injected venues make this testable offline."""
    now = clock()
    instance, market = cfg["maker"]["instance"], cfg["maker"]["market"]
    weekend = weekend or weekend_for(now, cfg["window"])
    reason: Optional[str] = None
    budget = 0.0
    if not check_eligibility:
        log.info("eligibility check skipped: market list confirmed by hand for this week")
    elif schedule is None:
        reason = "rewards schedule unavailable"
    else:
        reason, budget = eligibility(schedule, market.removesuffix("-USD.P"), weekend,
                                     cfg["window"])
    price_open = now < weekend.open_ts
    if reason and not price_open:
        # spec 4 only gates the open; refusing here would strand a live weekend and drop
        # the Sunday close / Monday unwind after a restart
        log.warning("mid-weekend restart: eligibility not re-checked (%s); continuing", reason)
        await _alert_or_log(alert, f"[window] {instance} {market}: mid-weekend restart, "
                                   f"eligibility says {reason}; continuing to the close")
        reason = None
    owned = ledger is None
    if owned:
        Path(cfg["maker"]["ledger"]).parent.mkdir(parents=True, exist_ok=True)
    ledger = ledger or Ledger(cfg["maker"]["ledger"])
    record_run(ledger, now, cfg, cfg_hash)
    core = build_core(cfg, ondo, lighter, ledger, weekend=weekend, clock=clock, alert=alert)
    stop = stop or asyncio.Event()
    wake = wake or asyncio.Event()  # the signal handler sets both, so waits return at once
    urgent = urgent or asyncio.Event()
    core.set_urgent_callback(urgent.set)

    def _on_fill(_fill: Any) -> None:
        wake.set()
        urgent.set()

    def _on_book_notify() -> None:
        wake.set()
        core.fast_cancel()
        if core.needs_urgent_step():
            urgent.set()

    ondo.subscribe_fills(_on_fill)  # a fill must reach the hedge at once
    lighter.subscribe_fills(_on_fill)
    tasks = list(ondo.start_tasks(stop, _on_book_notify)) + list(lighter.start_tasks(stop, _on_book_notify))

    async def on_step_error(count: int, exc: Exception) -> None:
        if count == STEP_ERRORS_BEFORE_ALERT or count % 10 == 0:
            await _alert_or_log(alert, f"[step] {instance} {market}: {count} consecutive step "
                                       f"failure(s): {exc}")
        if count == STEP_ERRORS_BEFORE_CANCEL:
            await _cancel_all(ondo, market, ledger, clock, reason="step_errors")

    try:
        try:
            await core.start(ack_risk=ack_risk)
        except StartupError as exc:
            log.error("startup refused: %s", exc)
            await _alert_or_log(alert, f"[startup] {instance} {market}: {exc}")
            return 2
        if reason:
            log.warning("weekend %s stays shut: %s", weekend.trading_day, reason)
            await core.refuse_window(reason)
            return 0
        problem = await preflight((core.venue, core.hedge_venue))
        if problem:
            log.error("preflight failed: %s", problem)
            await _alert_or_log(alert, f"[preflight] {instance} {market}: {problem}")
            return 3
        cfg_ahead = float(cfg["quote"]["ahead_depth_min_usd"])
        venue_ahead = ondo.meta(market).impact_quote_size
        effective_ahead = effective_ahead_depth(cfg["quote"], ondo.meta(market))
        if effective_ahead <= 0:
            msg = f"{ondo.name}: ahead_depth_min_usd is 0 and venue reported no impactPriceQuoteSize"
            log.error("preflight failed: %s", msg)
            await _alert_or_log(alert, f"[preflight] {instance} {market}: {msg}")
            return 3
        log.info("%s %s: weekend %s -> %s, market budget $%.0f, ahead_depth_min=$%.0f "
                 "(config=$%.0f, venue=$%.0f), quoting within the window",
                 instance, market, weekend.open_ts, weekend.cash_close_ts, budget,
                 effective_ahead, cfg_ahead, venue_ahead)
        steps = await run_weekend(core, stop=stop, wake=wake, clock=clock, tick_sec=tick_sec,
                                  max_steps=max_steps, on_step_error=on_step_error,
                                  min_step_sec=MIN_STEP_SEC, urgent=urgent)
        log.info("stopped after %d step(s)", steps)
        return 0
    finally:
        stop.set()
        await core.close_tasks()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _cancel_all(ondo, market, ledger, clock, reason="shutdown")
        if owned:
            ledger.close()


async def _cancel_all(venue: Venue, market: str, ledger: Ledger,
                      clock: Callable[[], float], reason: str) -> None:
    """A stopped or degraded process must not leave quotes that nothing is hedging."""
    requested_ts = clock()
    try:
        await venue.cancel_all(market)
    except Exception as exc:  # noqa: BLE001 - shutdown is best effort; the dead man backs it up
        log.warning("%s cancel_all failed (the dead-man switch still covers it): %s", reason, exc)
        return
    ledger.book_cancel_all(market=market, venue=venue.name,
                           requested_ts=requested_ts, ack_ts=clock(), reason=reason)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="maker.example.yaml")
    parser.add_argument("--ack-risk", action="store_true",
                        help="clear a latched L2 / L3 / HALT (a human has looked at it)")
    parser.add_argument("--skip-eligibility", action="store_true",
                        help="do not gate the open on the rewards schedule (checked by hand)")
    parser.add_argument("--max-steps", type=int, help="stop after N steps (smoke test)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    load_dotenv()  # same as main.py: systemd passes EnvironmentFile, a shell run reads .env
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg, cfg_hash = load_maker_config(args.config)
    if Path(cfg["maker"]["ledger"]).name == "maker-replay.db":
        raise SystemExit(f"maker.ledger points at the replay ledger ({cfg['maker']['ledger']}); "
                         f"copy maker.example.yaml to live/config-maker.yaml and give the live "
                         f"run its own maker.ledger")

    async def go() -> int:
        async with aiohttp.ClientSession() as session:
            try:
                ondo = OndoVenue.from_env(cfg["maker"]["market"], session, sandbox=False)
                await ondo.load()
            except RuntimeError as exc:
                log.error("passive venue unusable: %s", exc)
                return 3
            try:
                lighter = LighterHedgeVenue.from_env(
                    session, cfg["hedge"]["market"],
                    proxy=cfg["hedge"].get("proxy") or None,
                )
                await lighter.load()
                lighter.init_signer()
            except RuntimeError as exc:
                # no hedge leg means no strategy: fail loudly, never quote naked
                log.error("hedge venue unusable: %s", exc)
                return 3
            try:
                log.info("venues: ondo %s, lighter %s", ondo.rest.creds.base_url, lighter.name)
                schedule = await fetch_schedule(ondo.rest)
                stop, wake, urgent = asyncio.Event(), asyncio.Event(), asyncio.Event()

                def _stopped() -> None:
                    stop.set()
                    wake.set()  # release a pre-open or tick wait immediately
                    urgent.set()

                for sig in (signal.SIGINT, signal.SIGTERM):
                    with contextlib.suppress(NotImplementedError, RuntimeError):
                        asyncio.get_running_loop().add_signal_handler(sig, _stopped)
                return await run_process(cfg, cfg_hash, ondo, lighter, stop=stop, wake=wake,
                                         urgent=urgent, schedule=schedule, ack_risk=args.ack_risk,
                                         check_eligibility=not args.skip_eligibility,
                                         alert=telegram_from_env(session),
                                         max_steps=args.max_steps)
            finally:
                await lighter.base.close()  # the SDK signer keeps its own HTTP client

    return asyncio.run(go())


if __name__ == "__main__":
    raise SystemExit(main())
