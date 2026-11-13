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
CFG = {"t_min_rest_sec": 3.0, "min_reprice_bps": 0.5, "n_reject": 2, "t_backoff_sec": 30.0}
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
