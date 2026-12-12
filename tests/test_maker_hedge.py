"""Hedge executor: turns the hedge target into bounded IOCs on the hedge venue."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.hedge import Hedger  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import MarketMeta, RateLimited  # noqa: E402

HMETA = MarketMeta(qty_step=0.0001, min_notional=10.0, price_tick=0.01, min_qty=0.0035)


def setup(bid=999.9, ask=1000.1, notional=1e6):
    sim = SimVenue({"SNDK": HMETA}, name="lighter")
    sim.set_top("SNDK", bid=bid, ask=ask, notional=notional, ts=0.0)
    led = Ledger(":memory:")
    return sim, led, Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
                            unknown_window_sec=10.0)


def run(coro):
    return asyncio.run(coro)


def held(led):
    return round(led.inventory("SNDK", "lighter"), 6)


def sends(led):
    return [(e["side"], e["px"], e["qty"]) for e in led.events("intent") if e["venue"] == "lighter"]


def test_differences_below_venue_minimum_accumulate():
    sim, led, h = setup()
    run(h.step(0.003))    # < 0.0035 SNDK
    run(h.step(0.009))    # 0.009 * 1000 < $10
    assert sends(led) == []
    run(h.step(0.011))
    assert sends(led) == [("buy", 1000.5, 0.011)]   # limit = mid 1000 + 5 bps
    assert held(led) == 0.011
    run(h.step(0.011))
    run(h.step(0.005))    # back down by 0.006 SNDK = $6: still inside the dead zone
    assert len(sends(led)) == 1


def test_the_intent_records_the_mid_the_ioc_was_priced_on():
    sim, led, h = setup()
    run(h.step(0.011))
    intent = next(e for e in led.events("intent") if e["venue"] == "lighter")
    assert intent["mid"] == 1000.0 and intent["px"] == 1000.5  # mid + 5 bps


def test_sell_side_limit_and_base_quantity():
    sim, led, h = setup()
    run(h.step(-0.0371))
    assert sends(led) == [("sell", 999.5, 0.0371)] and held(led) == -0.0371


def test_short_ioc_is_not_chased_until_the_book_updates():
    sim, led, h = setup(notional=500.0)              # 0.4999 SNDK at the ask
    run(h.step(1.0))
    assert held(led) == 0.4999
    run(h.step(1.0))                                 # same book: no resend
    assert len(sends(led)) == 1
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=60.0)
    run(h.step(1.0))
    assert sends(led)[-1] == ("buy", 1000.5, 0.5001) and held(led) == 1.0


def test_unfilled_ioc_waits_for_next_book():
    sim, led, h = setup(bid=990.0, ask=1010.0)       # limit 1000.5 cannot reach 1010
    run(h.step(0.5))
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.0
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=60.0)
    run(h.step(0.5))
    assert len(sends(led)) == 2 and held(led) == 0.5


def test_unknown_result_is_queried_not_resent():
    sim, led, h = setup()
    sim.inject_unknown(executed=True)
    run(h.step(0.5))
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.5
    assert led.inflight("SNDK", "lighter") == 0.0


def test_order_lost_in_flight_blocks_resend_then_is_released_after_the_window():
    sim, led, h = setup()
    sim.inject_unknown(executed=False)
    run(h.step(0.5))
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=9.0)
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.0
    assert led.inflight("SNDK", "lighter") == 0.5
    sim.now = 10.5
    run(h.step(0.5))                                 # never found: lost, resend by the diff
    assert len(sends(led)) == 2 and held(led) == 0.5
    assert led.inflight("SNDK", "lighter") == 0.0


def test_rate_limited_ioc_waits_for_the_next_book():
    from entropy_arb.maker.ratelimit import RateLimitedVenue
    sim, led, _ = setup()
    v = RateLimitedVenue(sim, per_sec=100.0, pause_sec=0.01, log=lambda kind, **d: None)
    h = Hedger(v, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0, unknown_window_sec=10.0)
    real = sim.place

    async def refuse_once(req):
        sim.place = real
        raise RateLimited("lighter")

    sim.place = refuse_once
    run(h.step(0.5))
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.0
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=60.0)
    run(h.step(0.5))
    assert held(led) == 0.5


def test_terminal_order_waits_for_its_lagging_fill_instead_of_resending():
    sim, led, h = setup()
    sim.taker_rest_delay = 3.0                       # live Lighter: order ends before /trades lists it
    run(h.step(0.5))
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=1.0)
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.0 and h.has_unknown
    sim.now = 3.0
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.5 and not h.has_unknown


def test_a_fill_listed_after_the_window_is_still_waited_for_never_resent():
    sim, led, h = setup()                            # unknown_window_sec = 10
    sim.taker_rest_delay = 25.0
    run(h.step(0.5))
    for t in (11.0, 12.0):                           # past the window, fill still unlisted
        sim.now = t
        sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=t)
        run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.0 and h.has_unknown
    assert len(led.events("fill_late")) == 1 and not led.events("order_final")
    assert led.inflight("SNDK", "lighter") == 0.5    # still counted as exposure in flight
    sim.now = 25.0
    run(h.step(0.5))
    assert len(sends(led)) == 1 and held(led) == 0.5 and not h.has_unknown
    (final,) = led.events("order_final")
    assert final["filled"] == 0.5


def touch_setup(bid, ask):
    sim, led, _ = setup(bid=bid, ask=ask)
    return sim, led, Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=2.0,
                            unknown_window_sec=10.0, max_slip_bps=25.0)


def test_touch_anchored_limit_crosses_a_spread_wider_than_the_slip():
    sim, led, h = touch_setup(bid=999.0, ask=1001.0)   # 20 bps wide: mid + 5 bps would miss
    run(h.step(0.011))
    assert sends(led) == [("buy", 1001.2, 0.011)] and held(led) == 0.011   # ask + 2 bps
    run(h.step(-0.011))
    assert sends(led)[-1] == ("sell", 998.81, 0.022) and held(led) == -0.011  # bid - 2 bps, toward mid


def test_touch_anchored_limit_is_capped_at_mid_plus_max_slip():
    sim, led, h = touch_setup(bid=990.0, ask=1010.0)   # ask is 100 bps above mid 1000
    run(h.step(0.011))
    assert sends(led) == [("buy", 1002.5, 0.011)] and held(led) == 0.0  # mid + 25 bps, no fill


def refuse(sim, times, exc):
    real, left = sim.place, [times]

    async def place(req):
        if left[0] > 0:
            left[0] -= 1
            raise exc
        return await real(req)

    sim.place = place


def test_a_venue_refusal_is_retried_on_the_next_book_not_after_the_unknown_window():
    from entropy_arb.maker.venue import VenueRejected
    sim, led, h = setup()
    refuse(sim, 1, VenueRejected("tx rejected code=21120 msg=invalid nonce"))
    run(h.step(0.5))
    assert held(led) == 0.0 and not h.has_unknown and h.errors == 1
    sim.now = 1.0
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=1.0)
    run(h.step(0.5))                                 # 1 s later, not unknown_window (10 s)
    assert len(sends(led)) == 2 and held(led) == 0.5 and h.errors == 0


def test_repeated_refusals_back_off_and_count_toward_n_err():
    from entropy_arb.maker.venue import VenueRejected
    sim, led, h = setup()
    refuse(sim, 99, VenueRejected("insufficient margin"))
    for t in (0.0, 0.5, 1.0, 2.0, 3.0):              # backoff 1 s then 2 s: sends at 0, 1, 3
        sim.now = t
        sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=t)
        run(h.step(0.5))
    assert len(sends(led)) == 3 and h.errors == 3 and held(led) == 0.0


def test_a_transport_error_still_waits_as_unknown():
    from entropy_arb.maker.venue import VenueError
    sim, led, h = setup()
    refuse(sim, 1, VenueError("lighter place: TimeoutError"))
    run(h.step(0.5))
    sim.now = 1.0
    sim.set_top("SNDK", bid=999.9, ask=1000.1, notional=1e6, ts=1.0)
    run(h.step(0.5))
    assert len(sends(led)) == 1 and h.has_unknown    # may have reached the venue: no resend yet


def test_idle_pull_is_throttled_and_a_hedge_never_waits_for_one():
    # live 2026-12-05: a REST pull before every step drained the 1 req/s Lighter budget,
    # so each hedge IOC queued ~1 s behind it
    sim, led, _ = setup()
    h = Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
               unknown_window_sec=10.0, idle_sync_sec=10.0)
    calls = []
    real = sim.fetch_fills

    async def counting(market, cursor):
        calls.append((sim.now, len(sends(led))))
        return await real(market, cursor)

    sim.fetch_fills = counting
    run(h.step(0.0))
    run(h.step(0.0))
    assert calls == [(0.0, 0)]                        # idle: one pull per window
    sim.now = 1.0
    run(h.step(0.5))
    assert calls == [(0.0, 0), (1.0, 1)]             # sent first, pulled only to settle it
    assert held(led) == 0.5
    sim.now = 10.0
    run(h.step(0.5))
    assert len(calls) == 3                            # window elapsed: outside trades still seen


def test_pushed_fills_settle_an_ioc_without_waiting_for_rest():
    # live Lighter lists a taker trade on REST ~1.3 s late; its WS push carries the same trade
    sim, led, _ = setup()
    sim.taker_rest_delay = 5.0
    h = Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
               unknown_window_sec=10.0, idle_sync_sec=10.0, book_pushes=True)
    pulls = []
    real = sim.fetch_fills

    async def counting(market, cursor):
        pulls.append(sim.now)
        return await real(market, cursor)

    sim.fetch_fills = counting
    run(h.step(0.0))                                   # idle pull at t=0
    sim.now = 1.0
    run(h.step(0.5))
    run(h.step(0.8))                                   # settled: the next diff goes out at once
    assert held(led) == 0.8 and len(sends(led)) == 2 and pulls == [0.0]
    sim.now = 6.0
    run(h.step(0.8))                                   # the REST copies arrive: no double count
    sim.now = 12.0
    run(h.step(0.8))
    assert held(led) == 0.8 and len(pulls) == 2


def test_a_missing_push_falls_back_to_rest_after_the_grace():
    sim, led, _ = setup()
    sim.taker_rest_delay = 0.5
    h = Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
               unknown_window_sec=10.0, idle_sync_sec=10.0, book_pushes=True)
    sim._subs.clear()                                  # the push never comes
    sim.now = 1.0
    run(h.step(0.5))
    sim.now = 1.6
    run(h.step(0.5))
    assert held(led) == 0.0                            # inside the grace: wait for the push
    sim.now = 2.0
    run(h.step(0.5))
    assert held(led) == 0.5 and len(sends(led)) == 1   # REST booked it; never resent


def test_a_failing_idle_pull_backs_off_and_never_blocks_a_hedge_when_pushes_book_fills():
    # live 2026-12-13: Lighter /trades answered 405 for ~1 min; the idle backstop pull raised,
    # retried every step (draining the budget) and failed core.step until quotes were pulled
    from entropy_arb.maker.venue import VenueError
    sim, led, _ = setup()
    h = Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
               unknown_window_sec=10.0, idle_sync_sec=10.0, book_pushes=True)
    calls = []
    real = sim.fetch_fills
    broken = [True]

    async def flaky(market, cursor):
        calls.append(sim.now)
        if broken[0]:
            raise VenueError("lighter REST /api/v1/trades: 405, message='Not Allowed'")
        return await real(market, cursor)

    sim.fetch_fills = flaky
    run(h.step(0.0))                                   # fails, swallowed
    run(h.step(0.0))
    assert calls == [0.0]                              # not retried every step
    assert [e for e in led.events("venue_error") if e.get("call") == "idle_sync"]
    sim.now = 1.0
    run(h.step(0.5))                                   # the hedge still goes out and settles by push
    run(h.step(0.5))
    assert held(led) == 0.5 and len(sends(led)) == 1 and not h.has_unknown
    sim.now = 10.5
    run(h.step(0.5))
    assert calls == [0.0, 10.5]                        # first backoff = idle_sync_sec
    sim.now = 25.0
    run(h.step(0.5))
    assert calls == [0.0, 10.5]                        # second failure doubles it (20 s)
    broken[0] = False
    sim.now = 30.5
    run(h.step(0.5))
    sim.now = 41.0
    run(h.step(0.5))
    assert calls == [0.0, 10.5, 30.5, 41.0]            # success resets to idle_sync_sec


def test_a_failing_idle_pull_still_raises_without_pushes():
    from entropy_arb.maker.venue import VenueError
    sim, led, _ = setup()
    h = Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
               unknown_window_sec=10.0, idle_sync_sec=10.0)

    async def broken(market, cursor):
        raise VenueError("boom")

    sim.fetch_fills = broken
    try:
        run(h.step(0.0))
    except VenueError:
        pass
    else:
        raise AssertionError("REST is the only fill source here: the error must surface")


def test_band_holds_inside_threshold_hedges_full_diff_on_breach_and_force_bypasses():
    sim, led, _ = setup()
    h = Hedger(sim, led, "SNDK", "t1", clock=lambda: sim.now, slip_bps=5.0,
               unknown_window_sec=10.0, band_usd=40.0)
    run(h.step(0.02))                                  # $20 < $40 band -> hold
    assert sends(led) == [] and held(led) == 0.0
    run(h.step(0.039))                                 # $39 < $40 band -> still hold
    assert sends(led) == []
    run(h.step(0.041))                                 # $41 >= $40 band -> hedge full diff to 0
    assert sends(led) == [("buy", 1000.5, 0.041)] and held(led) == 0.041

    run(h.step(0.061))                                 # diff $20 < $40 band -> hold
    assert len(sends(led)) == 1
    run(h.step(0.061, force=True))                     # force bypasses band
    assert len(sends(led)) == 2 and held(led) == 0.061


def test_has_unknown_is_true_while_place_is_in_flight():
    sim, led, h = setup()
    real = sim.place
    seen = []

    async def slow_place(req):
        seen.append(h.has_unknown)
        await asyncio.sleep(0)
        return await real(req)

    sim.place = slow_place
    assert not h.has_unknown
    run(h.step(0.5))
    assert seen == [True] and not h.has_unknown and held(led) == 0.5
