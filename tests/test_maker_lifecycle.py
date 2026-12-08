"""Lifecycle: debounce, immediate cancels, post-only reject handling and backoff."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.lifecycle import Lifecycle  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.strategy import Desired, Quote  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

META = MarketMeta(qty_step=0.001, min_notional=10.0, price_tick=0.01)
CFG = {"t_min_rest_sec": 3.0, "min_reprice_bps": 0.5, "n_reject": 2, "t_backoff_sec": 30.0,
       "qty_tol": 0.0, "unknown_window_sec": 10.0}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")


def depth(ts, sim):
    row = {"market": "SNDK", "mid": "1000", "spread_bps": "2"}
    row |= {f"{s}_{b}": "50000" if b == "1_2" else "0" for s in ("bid", "ask") for b in BINS}
    sim.set_depth("SNDK", row, ts=ts)   # touch 999.90 / 1000.10


def setup():
    sim = SimVenue({"SNDK": META}, name="ondo")
    depth(0.0, sim)
    led = Ledger(":memory:")
    return sim, led, Lifecycle(sim, led, "SNDK", "t1", clock=lambda: sim.now, cfg=CFG)


def at(sim, lc, ts, desired):
    sim.now = ts
    asyncio.run(lc.apply(desired))


def bid(px, qty=1.0):
    return Desired(bid=Quote(px, qty))


def placed(led):
    return [e["px"] for e in led.events("intent") if e["action"] == "place"]


def cancels(led):
    return len([e for e in led.events("intent") if e["action"] == "cancel"])


def test_reprice_waits_for_min_rest_and_min_price_change():
    sim, led, lc = setup()
    at(sim, lc, 0.0, bid(999.70))
    at(sim, lc, 1.0, bid(999.60))     # rested 1 s < 3 s
    assert placed(led) == [999.70]
    at(sim, lc, 4.0, bid(999.69))     # 0.1 bp move < 0.5 bp
    assert placed(led) == [999.70]
    at(sim, lc, 4.0, bid(999.60))
    assert placed(led) == [999.70, 999.60] and cancels(led) == 1
    assert lc.resting() == bid(999.60)


def test_dropped_side_and_oversized_remaining_cancel_at_once():
    sim, led, lc = setup()
    at(sim, lc, 0.0, bid(999.70))
    at(sim, lc, 0.5, bid(999.70, qty=0.4))     # position cap shrank the side
    assert cancels(led) == 1 and placed(led) == [999.70, 999.70]
    assert lc.resting() == bid(999.70, 0.4)
    at(sim, lc, 0.6, Desired())
    assert cancels(led) == 2 and lc.resting() == Desired()


def test_partial_fill_is_not_topped_up():
    sim, led, lc = setup()
    at(sim, lc, 0.0, bid(999.70))
    sim.on_trade("SNDK", ts=1.0, px=999.70, notional=400.0, aggressor="sell")
    fills, _ = asyncio.run(sim.fetch_fills("SNDK", None))
    for f in fills:
        lc.on_fill(f)
    at(sim, lc, 2.0, bid(999.70, qty=1.0))
    assert cancels(led) == 0 and lc.resting() == bid(999.70, 0.6)


def test_post_only_reject_waits_for_next_book_then_backs_off():
    sim, led, lc = setup()
    at(sim, lc, 1.0, bid(1000.10))          # crosses the ask: rejected
    at(sim, lc, 2.0, bid(1000.10))          # same book: not retried
    assert len(placed(led)) == 1
    depth(3.0, sim)
    at(sim, lc, 3.0, bid(1000.10))          # new book: retried, 2nd reject in a row -> backoff
    assert len(placed(led)) == 2 and len(led.events("side_backoff")) == 1
    depth(10.0, sim)
    at(sim, lc, 10.0, bid(999.70))          # in backoff until 33 s
    assert len(placed(led)) == 2
    depth(33.0, sim)
    at(sim, lc, 33.0, bid(999.70))
    assert placed(led)[-1] == 999.70 and lc.resting() == bid(999.70)


def test_accepted_order_resets_the_reject_count():
    sim, led, lc = setup()
    at(sim, lc, 1.0, bid(1000.10))          # reject 1
    depth(2.0, sim)
    at(sim, lc, 2.0, bid(999.70))           # accepted
    at(sim, lc, 2.5, Desired())
    depth(3.0, sim)
    at(sim, lc, 3.0, bid(1000.10))          # reject 1 again, not 2
    assert led.events("side_backoff") == []


def finals(led):
    return [e["state"] for e in led.events("order_final")]


def test_timed_out_place_that_went_through_is_adopted_not_resent():
    sim, led, lc = setup()
    sim.inject_unknown(executed=True)
    at(sim, lc, 0.0, bid(999.70))
    at(sim, lc, 1.0, bid(999.70))
    assert placed(led) == [999.70] and lc.resting() == bid(999.70)
    assert [e["result"] for e in led.events("place_result")] == ["unknown"]


def test_timed_out_place_that_never_arrived_blocks_the_side_until_the_window_ends():
    sim, led, lc = setup()
    sim.inject_unknown(executed=False)
    at(sim, lc, 0.0, bid(999.70))
    at(sim, lc, 9.0, bid(999.70))           # still inside the 10 s window: no resend
    assert placed(led) == [999.70] and lc.resting() == bid(999.70)
    at(sim, lc, 10.5, bid(999.70))          # never found: released and placed afresh
    assert finals(led) == ["lost"] and len(placed(led)) == 2 and cancels(led) == 1
    assert len({e["coid"] for e in led.events("intent")}) == 2


def test_worst_case_counts_unknown_and_open_remaining():
    sim, led, lc = setup()
    sim.inject_unknown(executed=False)
    at(sim, lc, 0.0, Desired(bid=Quote(999.70, 1.0), ask=Quote(1000.30, 0.4)))
    assert [round(x, 9) for x in lc.worst_case(0.5)] == [1.5, 0.1]  # bid fills / ask fills


def test_remaining_within_qty_tolerance_is_not_cancelled():
    sim, led, lc = setup()
    lc.cfg = {**CFG, "qty_tol": 0.05}
    at(sim, lc, 0.0, bid(999.70, 1.0))
    at(sim, lc, 0.5, bid(999.70, 0.96))
    assert cancels(led) == 0
    at(sim, lc, 0.6, bid(999.70, 0.9))
    assert cancels(led) == 1


def test_rate_limited_quote_waits_for_the_next_book_without_counting_as_a_reject():
    from entropy_arb.maker.ratelimit import RateLimitedVenue
    sim, led, _ = setup()
    v = RateLimitedVenue(sim, per_sec=100.0, pause_sec=0.01, log=lambda kind, **d: None)
    lc = Lifecycle(v, led, "SNDK", "t1", clock=lambda: sim.now, cfg={**CFG, "n_reject": 1})
    sim.inject_rate_limit(1)
    at(sim, lc, 1.0, bid(999.70))
    at(sim, lc, 2.0, bid(999.70))           # same book: not resent
    assert finals(led) == ["rate_limited"] and len(placed(led)) == 1
    assert led.events("side_backoff") == []
    depth(3.0, sim)
    at(sim, lc, 3.0, bid(999.70))
    assert lc.resting() == bid(999.70)


def test_each_cancel_logs_its_reason():
    sim, led, lc = setup()
    at(sim, lc, 0.0, bid(999.70))
    at(sim, lc, 4.0, bid(999.60))                          # rested and moved: reprice
    at(sim, lc, 4.5, bid(999.60, qty=0.4))                 # cap shrank the side: oversize
    at(sim, lc, 5.0, Desired(why={"buy": "guard"}))        # strategy dropped it: its reason
    reasons = [e["reason"] for e in led.events("intent") if e["action"] == "cancel"]
    assert reasons == ["reprice", "oversize", "guard"]


def test_reduce_only_requote_waits_for_the_previous_fill_to_be_booked():
    sim, led, lc = setup()
    sim.inject_position("SNDK", 1.0)
    ask = lambda px: Desired(ask=Quote(px, 1.0, reduce_only=True))  # noqa: E731
    at(sim, lc, 0.0, ask(1000.10))
    (coid,) = [e["coid"] for e in led.events("intent") if e["action"] == "place"]
    sim.on_trade("SNDK", ts=1.0, px=1000.10, notional=5000.0, aggressor="buy")  # filled, not booked
    at(sim, lc, 5.0, ask(1000.30))      # reprice finds it filled: no second sell of the same lot
    assert placed(led) == [1000.10] and lc.resting() == Desired()
    led.append("fill", ts=5.5, market="SNDK", venue="ondo", coid=coid, fill_id="f1",
               side="sell", px=1000.10, qty=1.0, fee=0.0)
    at(sim, lc, 6.0, ask(1000.30))      # booked: the strategy's next size is trusted again
    assert placed(led) == [1000.10, 1000.30]


def test_unbooked_wait_is_bounded():
    sim, led, lc = setup()
    sim.inject_position("SNDK", 1.0)
    ask = lambda px: Desired(ask=Quote(px, 1.0, reduce_only=True))  # noqa: E731
    at(sim, lc, 0.0, ask(1000.10))
    sim.on_trade("SNDK", ts=1.0, px=1000.10, notional=5000.0, aggressor="buy")
    at(sim, lc, 5.0, ask(1000.30))
    at(sim, lc, 14.0, ask(1000.30))
    assert placed(led) == [1000.10]
    at(sim, lc, 15.0, ask(1000.30))     # unknown_window_sec (10 s) after the final
    assert placed(led) == [1000.10, 1000.30]


def test_venue_refusal_is_rejected_not_unknown_and_backs_off():
    from entropy_arb.maker.venue import VenueRejected

    sim, led, lc = setup()

    async def refuse(req):
        raise VenueRejected("reduce_only_invalid_tif")
    sim.place = refuse
    at(sim, lc, 1.0, bid(999.70))
    assert [e["result"] for e in led.events("place_result")] == ["rejected"]
    assert lc.resting() == Desired() and not lc.has_unknown and lc.errors == 1
    depth(2.0, sim)
    at(sim, lc, 2.0, bid(999.70))           # 2nd refusal in a row -> side backoff
    assert len(led.events("side_backoff")) == 1 and lc.errors == 2
    assert [e["state"] for e in led.events("order_final")] == ["rejected", "rejected"]
