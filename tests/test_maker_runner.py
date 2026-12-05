"""Live entry (spec 3/4): loop, weekend window, eligibility and shutdown.

The process is driven with `SimVenue`s and an injected clock, so the wiring
(rate-limited venues, one weekend per process, eligibility gate, startup
refusal, shutdown cancel) is tested without a network or an account.
"""
import asyncio
import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker import runner  # noqa: E402
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.ratelimit import RateLimitedVenue  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import Fill, MarketMeta  # noqa: E402
from entropy_arb.maker.window import ET, weekend_for  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
MARKET, HEDGE = "SNDK-USD.P", "SNDK"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def cfg():
    loaded, _ = load_maker_config(os.path.join(ROOT, "maker.example.yaml"))
    del loaded["quote"]["guard_cancel_bps"]  # wiring tests: a few steps never warm the basis
    return loaded


def at(hour, minute=0, day=13):
    """2026-11-13 is a Friday; times are ET like the window config."""
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=ET).timestamp()


def sims(cfg, now):
    ondo = SimVenue({MARKET: MarketMeta(cfg["sim"]["qty_step"], cfg["sim"]["min_notional_usd"],
                                        cfg["sim"]["price_tick"])}, name="ondo")
    ondo.set_top(MARKET, bid=1000.0, ask=1000.2, notional=1e6, ts=now)
    hedge = SimVenue({HEDGE: MarketMeta(cfg["sim_hedge"]["qty_step"],
                                        cfg["sim_hedge"]["min_notional_usd"],
                                        cfg["sim_hedge"]["price_tick"],
                                        cfg["sim_hedge"]["min_qty"])}, name="lighter")
    hedge.set_top(HEDGE, bid=1000.0, ask=1000.2, notional=1e6, ts=now)
    return ondo, hedge


def schedule(open_ts, pool=112_500.0):
    week = {"weekStartUnix": open_ts - 5 * 86400, "weekEndUnix": open_ts + 9 * 86400,
            "makerPoolUSDC": str(pool)}
    return {"result": {"weeks": [week]}}


def capture(sink):
    async def send(text):
        sink.append(text)
    return send


def test_build_core_wraps_both_venues_in_their_rate_budget(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    weekend = weekend_for(now, cfg["window"])
    core = runner.build_core(cfg, ondo, hedge, Ledger(":memory:"), weekend=weekend,
                             clock=lambda: now)
    assert isinstance(core.venue, RateLimitedVenue)
    assert isinstance(core.hedge_venue, RateLimitedVenue)
    assert core.weekend == weekend
    assert core.venue.inner is ondo and core.hedge_venue.inner is hedge


def test_a_weekend_run_quotes_inside_the_window_and_cancels_on_exit(cfg):
    now = at(20, 5)  # Friday 20:05 ET: quoting window open
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    weekend = weekend_for(now, cfg["window"])
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts), clock=lambda: now,
                                  tick_sec=0.01, max_steps=2, ledger=ledger))
    assert code == 0
    places = [e for e in ledger.events("intent")
              if e.get("action") == "place" and e.get("venue") == "ondo"]
    assert len(places) == 2  # both sides, from the strategy
    assert ledger.events("cancel_all")  # startup and shutdown
    assert ondo.open_orders(MARKET) == []  # the stopped process left no quote behind
    assert not ledger.events("window_refused")


def test_an_ineligible_weekend_stays_shut_and_alerts(cfg):
    now = at(20, 4)  # before the window opens: the eligibility gate applies
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    weekend = weekend_for(now, cfg["window"])
    alerts = []
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts, pool=20_000.0),
                                  alert=capture(alerts), clock=lambda: now,
                                  tick_sec=0.01, max_steps=1, ledger=ledger))
    assert code == 0
    assert ledger.events("window_refused")
    assert not [e for e in ledger.events("intent") if e.get("venue") == "ondo"]
    assert any("weekend not opened" in text for text in alerts)



def test_skip_eligibility_opens_a_weekend_the_schedule_would_refuse(cfg):
    in_window = at(20, 5)
    ondo, hedge = sims(cfg, in_window)
    ledger = Ledger(":memory:")
    weekend = weekend_for(in_window, cfg["window"])
    first = iter([weekend.open_ts - 60])  # the gate is read pre-open, then the window is live
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts, pool=20_000.0),
                                  check_eligibility=False, clock=lambda: next(first, in_window),
                                  tick_sec=0.01, max_steps=2, ledger=ledger))
    assert code == 0
    assert not ledger.events("window_refused")
    assert [e for e in ledger.events("intent")
            if e.get("action") == "place" and e.get("venue") == "ondo"]

def test_a_missing_schedule_keeps_the_window_shut(cfg):
    now = at(20, 4)
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    weekend = weekend_for(now, cfg["window"])
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend, schedule=None,
                                  clock=lambda: now, tick_sec=0.01, max_steps=1, ledger=ledger))
    assert code == 0
    reason = ledger.events("window_refused")[0]["reason"]
    assert "schedule unavailable" in reason


def test_a_mid_weekend_restart_is_not_refused_and_keeps_quoting(cfg):
    # spec 4 gates the open only: a restart after it must still reach the close and unwind
    now = at(21, 0)
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    weekend = weekend_for(now, cfg["window"])
    alerts = []
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts, pool=20_000.0),
                                  alert=capture(alerts), clock=lambda: now, tick_sec=0.01,
                                  max_steps=1, ledger=ledger))
    assert code == 0 and not ledger.events("window_refused")
    assert any("mid-weekend restart" in text for text in alerts)
    assert [e for e in ledger.events("intent") if e.get("venue") == "ondo"]


def test_a_leg_without_margin_is_refused_before_quoting(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    hedge.margin = 1.0  # used / balance: cannot carry the hedge
    ledger = Ledger(":memory:")
    alerts = []
    weekend = weekend_for(now, cfg["window"])
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts), alert=capture(alerts),
                                  clock=lambda: now, tick_sec=0.01, max_steps=1, ledger=ledger))
    assert code == 3
    assert not [e for e in ledger.events("intent") if e.get("venue") == "ondo"]
    assert any("[preflight]" in text for text in alerts)


def test_startup_refusal_exits_with_2_and_alerts(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    ledger.book_fill("ondo", Fill("f1", "c1", MARKET, "buy", 999.0, 1.0, now))
    weekend = weekend_for(now, cfg["window"])
    alerts = []
    code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts),
                                  alert=capture(alerts), clock=lambda: now,
                                  tick_sec=0.01, max_steps=1, ledger=ledger))
    assert code == 2
    assert ledger.events("startup_refused")
    assert any("[startup]" in text for text in alerts)


def test_run_weekend_returns_after_one_step_past_the_close(cfg):
    weekend = weekend_for(at(20, 5), cfg["window"])
    now = weekend.cash_close_ts + 5.0
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    core = runner.build_core(cfg, ondo, hedge, ledger, weekend=weekend, clock=lambda: now)
    run(core.start())
    steps = run(runner.run_weekend(core, stop=asyncio.Event(), wake=asyncio.Event(),
                                   clock=lambda: now, tick_sec=0.01))
    assert steps == 1
    assert core.passive_pull_sec == runner.PASSIVE_PULL_SEC > 0
    assert not [e for e in ledger.events("intent") if e.get("venue") == "ondo"]


def test_a_process_started_days_early_waits_without_stepping(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    ledger = Ledger(":memory:")
    weekend = weekend_for(now, cfg["window"])
    much_earlier = weekend.open_ts - 3 * 3600
    core = runner.build_core(cfg, ondo, hedge, ledger, weekend=weekend, clock=lambda: much_earlier)
    stop = asyncio.Event()
    stop.set()  # the pre-open wait honours the stop event at once
    steps = run(runner.run_weekend(core, stop=stop, wake=asyncio.Event(),
                                   clock=lambda: much_earlier, tick_sec=0.01))
    assert steps == 0
    assert not [e for e in ledger.events("intent") if e.get("venue") == "ondo"]


def test_a_failing_step_is_reported_and_the_loop_continues():
    class Flaky:
        weekend = None

        def __init__(self):
            self.calls = 0

        async def step(self):
            self.calls += 1
            raise RuntimeError("venue blip")

    core = Flaky()
    seen = []

    async def on_error(count, exc):
        seen.append((count, str(exc)))

    steps = run(runner.run_weekend(core, stop=asyncio.Event(), wake=asyncio.Event(),
                                   tick_sec=0.01, max_steps=3, on_step_error=on_error))
    assert steps == 3 and core.calls == 3
    assert seen == [(1, "venue blip"), (2, "venue blip"), (3, "venue blip")]


def test_step_alert_waits_for_a_second_failure_and_third_still_cancels(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    weekend = weekend_for(now, cfg["window"])
    alerts = []

    async def fail_step(self):
        raise RuntimeError("venue blip")

    original = runner.Core.step
    ledger = Ledger(":memory:")
    runner.Core.step = fail_step
    try:
        code = run(runner.run_process(cfg, "hash", ondo, hedge, weekend=weekend,
                                      schedule=schedule(weekend.open_ts), alert=capture(alerts),
                                      clock=lambda: now, tick_sec=0.01, max_steps=3, ledger=ledger))
    finally:
        runner.Core.step = original
    assert code == 0
    assert len(alerts) == 1 and "2 consecutive step" in alerts[0]
    assert any(e.get("reason") == "step_errors" for e in ledger.events("cancel_all"))
    assert ondo.open_orders(MARKET) == []


def test_zero_ahead_depth_and_zero_venue_impact_refuses_startup(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    zero_cfg = {**cfg, "quote": {**cfg["quote"], "ahead_depth_min_usd": 0.0}}
    ledger = Ledger(":memory:")
    alerts = []
    weekend = weekend_for(now, zero_cfg["window"])
    code = run(runner.run_process(zero_cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts), alert=capture(alerts),
                                  clock=lambda: now, tick_sec=0.01, max_steps=1, ledger=ledger))
    assert code == 3
    assert not [e for e in ledger.events("intent") if e.get("venue") == "ondo"]
    assert any("[preflight]" in text and "ahead_depth_min_usd" in text for text in alerts)


def test_venue_impact_quote_size_drives_quoting_when_config_is_zero(cfg):
    now = at(20, 5)
    zero_cfg = {**cfg, "quote": {**cfg["quote"], "ahead_depth_min_usd": 0.0}}
    ondo = SimVenue({MARKET: MarketMeta(cfg["sim"]["qty_step"], cfg["sim"]["min_notional_usd"],
                                        cfg["sim"]["price_tick"], impact_quote_size=2000.0)},
                    name="ondo")
    ondo.set_top(MARKET, bid=1000.0, ask=1000.2, notional=1e6, ts=now)
    ondo._books[MARKET].bids = {1000.0: 1.0}  # $1,000 ahead < $2,000 impact_quote_size
    ondo._books[MARKET].asks = {1000.2: 5.0}  # $5,001 ahead >= $2,000 impact_quote_size
    hedge = SimVenue({HEDGE: MarketMeta(cfg["sim_hedge"]["qty_step"],
                                        cfg["sim_hedge"]["min_notional_usd"],
                                        cfg["sim_hedge"]["price_tick"],
                                        cfg["sim_hedge"]["min_qty"])}, name="lighter")
    hedge.set_top(HEDGE, bid=1000.0, ask=1000.2, notional=1e6, ts=now)
    ledger = Ledger(":memory:")
    weekend = weekend_for(now, zero_cfg["window"])
    code = run(runner.run_process(zero_cfg, "hash", ondo, hedge, weekend=weekend,
                                  schedule=schedule(weekend.open_ts), clock=lambda: now,
                                  tick_sec=0.01, max_steps=1, ledger=ledger))
    assert code == 0
    places = [e for e in ledger.events("intent")
              if e.get("action") == "place" and e.get("venue") == "ondo"]
    assert [e["side"] for e in places] == ["sell"]


def test_steps_are_spaced_by_min_step_sec_even_when_pushes_keep_waking(cfg):
    import time as _time

    class Core:
        weekend = None

        def __init__(self):
            self.at = []

        async def step(self):
            self.at.append(_time.monotonic())
            wake.set()                                   # a push lands during every step

    wake, core = asyncio.Event(), Core()
    run(runner.run_weekend(core, stop=asyncio.Event(), wake=wake, tick_sec=1.0,
                           max_steps=4, min_step_sec=0.05))
    gaps = [b - a for a, b in zip(core.at, core.at[1:])]
    assert len(core.at) == 4 and min(gaps) >= 0.045


def test_urgent_interrupts_min_step_sec_immediately():
    import time as _time

    class Core:
        weekend = None

        def __init__(self, urgent):
            self.at = []
            self.urgent = urgent

        async def step(self):
            self.at.append(_time.monotonic())
            self.urgent.set()

    urgent = asyncio.Event()
    t0 = _time.monotonic()
    run(runner.run_weekend(Core(urgent), stop=asyncio.Event(), wake=asyncio.Event(),
                           tick_sec=1.0, max_steps=3, min_step_sec=0.4, urgent=urgent))
    assert _time.monotonic() - t0 < 0.15


def test_run_process_wires_urgent_on_fill_and_guard_and_closes_tasks(cfg):
    now = at(20, 5)
    ondo, hedge = sims(cfg, now)
    captured = []
    real_start = ondo.start_tasks

    def spy_start(stop, notify=None):
        captured.append(notify)
        return real_start(stop, notify)

    ondo.start_tasks = spy_start
    closed = []
    orig_close = runner.Core.close_tasks

    async def spy_close(self):
        closed.append(True)
        await orig_close(self)

    runner.Core.close_tasks = spy_close
    try:
        urgent = asyncio.Event()
        ledger = Ledger(":memory:")
        weekend = weekend_for(now, cfg["window"])
        code = run(runner.run_process(cfg, "hash", ondo, hedge, urgent=urgent, weekend=weekend,
                                      schedule=schedule(weekend.open_ts), clock=lambda: now,
                                      tick_sec=0.01, max_steps=1, ledger=ledger))
        assert code == 0 and closed == [True] and captured
        urgent.clear()
        # Non-urgent book notify when no order needs action -> urgent stays clear
        captured[0]()
        assert not urgent.is_set()
        # Fill push sets urgent immediately
        ondo._subs[0](Fill("f1", "c1", MARKET, "buy", 999.0, 0.1, now))
        assert urgent.is_set()
    finally:
        runner.Core.close_tasks = orig_close
