"""Per-venue request budget: priorities under pressure, 429 backoff, isolation."""
import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ratelimit import RateLimitedVenue  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (RATE_LIMITED, MarketMeta, OrderRequest,  # noqa: E402
                                     RateLimited)

META = MarketMeta(qty_step=0.001, min_notional=10.0, price_tick=0.01)


def NOLOG(kind, **data):
    pass


def make_sim(name="ondo"):
    sim = SimVenue({"SNDK": META}, name=name)
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=0.0)
    return sim


def spy(sim):
    """Record the order in which calls reach the venue."""
    calls = []
    for name in ("place", "cancel", "query_order"):
        real = getattr(sim, name)

        async def wrapped(*a, _real=real, _name=name):
            arg = a[0]
            calls.append(f"{_name}:{arg.coid if hasattr(arg, 'coid') else arg}")
            return await _real(*a)
        setattr(sim, name, wrapped)
    return calls


def quote(coid):
    return OrderRequest(coid, "SNDK", "buy", 999.5, 0.01)


def hedge(coid):
    return OrderRequest(coid, "SNDK", "buy", 1000.5, 0.01, post_only=False)


def test_when_the_budget_is_spent_cancels_then_hedges_go_before_quotes():
    sim = make_sim()
    calls = spy(sim)

    async def main():
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.1, log=NOLOG)
        await asyncio.gather(*(v.query_order("warm") for _ in range(20)))  # spend the burst
        calls.clear()
        tasks = [asyncio.create_task(v.place(quote(f"q{i}"))) for i in range(3)]
        await asyncio.sleep(0)
        tasks += [asyncio.create_task(v.query_order("s1")),
                  asyncio.create_task(v.place(hedge("h1"))),
                  asyncio.create_task(v.cancel("c1"))]
        await asyncio.gather(*tasks)

    asyncio.run(main())
    assert calls == ["cancel:c1", "place:h1", "query_order:s1", "place:q0", "place:q1", "place:q2"]


def test_rate_limited_query_pauses_the_venue_logs_and_retries():
    sim = make_sim()
    events = []

    async def main():
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.2,
                             log=lambda kind, **d: events.append((kind, d)))
        sim.inject_rate_limit(1)
        t0 = time.monotonic()
        result = await v.position("SNDK")
        return result, time.monotonic() - t0

    result, elapsed = asyncio.run(main())
    assert result == 0.0 and elapsed >= 0.2
    assert events == [("rate_limited", {"venue": "ondo", "call": "position", "pause_sec": 0.2})]


def test_rate_limited_order_is_not_resent_with_a_stale_price():
    sim = make_sim()
    calls = spy(sim)

    async def main():
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.05, log=NOLOG)
        sim.inject_rate_limit(1)
        return await v.place(quote("q1"))

    assert asyncio.run(main()) == RATE_LIMITED and calls == ["place:q1"]


def test_rate_limited_place_return_value_also_pauses_venue_and_logs():
    sim = make_sim()
    events = []

    async def return_rl(_req):
        return RATE_LIMITED

    sim.place = return_rl

    async def main():
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.1,
                             log=lambda kind, **d: events.append((kind, d)))
        res = await v.place(hedge("h1"))
        t0 = time.monotonic()
        pos = await v.position("SNDK")
        return res, pos, time.monotonic() - t0

    res, pos, elapsed = asyncio.run(main())
    assert res == RATE_LIMITED and pos == 0.0 and elapsed >= 0.09
    assert events == [("rate_limited", {"venue": "ondo", "call": "place", "pause_sec": 0.1})]


def test_budget_below_one_per_second_still_dispatches():
    sim = make_sim()

    async def main():
        v = RateLimitedVenue(sim, per_sec=0.5, pause_sec=0.1, log=NOLOG)
        return await v.position("SNDK")

    assert asyncio.run(main()) == 0.0


def test_burst_lets_a_queue_out_at_once_then_holds_the_average_rate():
    sim = make_sim()

    async def main():
        v = RateLimitedVenue(sim, per_sec=5.0, pause_sec=0.1, log=NOLOG, burst=3)
        t0 = time.monotonic()
        await asyncio.gather(*(v.query_order("x") for _ in range(3)))
        burst = time.monotonic() - t0
        t0 = time.monotonic()
        await v.query_order("y")
        return burst, time.monotonic() - t0

    burst, next_one = asyncio.run(main())
    assert burst < 0.02 and next_one >= 0.15   # bucket empty: the 4th waits ~1/5 s


def test_burst_below_one_is_refused():
    with pytest.raises(ValueError):
        RateLimitedVenue(make_sim(), per_sec=1.0, pause_sec=0.1, log=NOLOG, burst=0.5)


def test_each_venue_has_its_own_budget():
    ondo, lighter = make_sim("ondo"), make_sim("lighter")

    async def main():
        a = RateLimitedVenue(ondo, per_sec=5.0, pause_sec=0.1, log=NOLOG)
        b = RateLimitedVenue(lighter, per_sec=5.0, pause_sec=0.1, log=NOLOG)
        await asyncio.gather(*(a.query_order("x") for _ in range(5)))
        t0 = time.monotonic()
        await b.query_order("y")
        fast = time.monotonic() - t0
        t0 = time.monotonic()
        await a.query_order("z")
        return fast, time.monotonic() - t0

    fast, slow = asyncio.run(main())
    assert fast < 0.02 and slow >= 0.15   # a waits ~1/5 s for its next token


def test_sync_parts_of_the_contract_pass_through():
    sim = make_sim()
    v = RateLimitedVenue(sim, per_sec=1.0, pause_sec=0.1, log=NOLOG)
    assert v.name == "ondo" and v.meta("SNDK") is META and v.book("SNDK").best_bid() == 999.9


def test_bounded_retries_let_the_live_loop_see_a_persistent_429():
    sim = make_sim()

    async def main():
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.01, log=NOLOG, max_retries=2)
        sim.inject_rate_limit(99)
        with pytest.raises(RateLimited):
            await v.position("SNDK")

    asyncio.run(main())


def test_start_tasks_returns_empty_on_sim_and_delegates_through_rate_limiter():
    sim = make_sim()
    stop = asyncio.Event()
    assert sim.start_tasks(stop) == []

    class WithTasks(SimVenue):
        def __init__(self):
            super().__init__({"SNDK": META}, name="live")
            self.seen = None

        def start_tasks(self, s, notify=None):
            self.seen = (s, notify)
            return [asyncio.create_task(s.wait())]

    async def main():
        inner = WithTasks()
        wrapped = RateLimitedVenue(inner, per_sec=1.0, pause_sec=0.1, log=NOLOG)
        cb = lambda: None
        tasks = wrapped.start_tasks(stop, cb)
        assert inner.seen == (stop, cb)
        assert len(tasks) == 1
        stop.set()
        await asyncio.gather(*tasks)

    asyncio.run(main())
