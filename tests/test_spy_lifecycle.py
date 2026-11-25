"""SPY order-chain lifecycle (ticket 01): cancel -> terminal -> re-place target - filled."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.lifecycle import CANCEL_PENDING, Lifecycle  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.strategy import Desired, Quote  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

META = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
CFG = {"t_min_rest_sec": 3.0, "min_reprice_bps": 2.0, "n_reject": 2, "t_backoff_sec": 30.0,
       "qty_tol": 0.0, "unknown_window_sec": 10.0}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")


def set_book(sim, mid, ts):
    row = {"market": "SPY-USD", "mid": str(mid), "spread_bps": "2"}
    row |= {f"{s}_{b}": "50000" if b == "1_2" else "0" for s in ("bid", "ask") for b in BINS}
    sim.set_depth("SPY-USD", row, ts=ts)


def setup():
    sim = SimVenue({"SPY-USD": META}, name="arcus")
    set_book(sim, 700.0, ts=0.0)
    led = Ledger(":memory:")
    lc = Lifecycle(sim, led, "SPY-USD", "spy1", clock=lambda: sim.now, cfg=CFG, order_chain=True)
    return sim, led, lc


def pull_and_apply(sim, lc, ts, desired):
    sim.now = ts
    fills, _ = asyncio.run(sim.fetch_fills("SPY-USD", None))
    for f in fills:
        if lc.ledger.book_fill(sim.name, f, **lc.peek_fill_batch(f)):
            lc.on_fill(f)
    asyncio.run(lc.apply(desired))


def test_partial_fill_then_price_drop_replaces_exact_remaining_never_tops_up():
    sim, led, lc = setup()
    # Initial target qty = 2.000 at 699.93
    pull_and_apply(sim, lc, 0.0, Desired(bid=Quote(699.93, 2.000)))
    # Partial fill of 0.500 -> remaining 1.500
    sim.on_trade("SPY-USD", ts=1.0, px=699.93, notional=699.93 * 0.5, aggressor="sell")
    pull_and_apply(sim, lc, 1.0, Desired(bid=Quote(699.93, 2.000)))
    assert lc.resting() == Desired(bid=Quote(699.93, 1.500))
    assert lc.chain_remainings()["buy"] == 1.500

    # Price drops significantly; even if strategy passes larger qty (e.g. 2.500),
    # lifecycle order chain caps re-place at target_qty (2.000) - filled (0.500) = 1.500
    set_book(sim, 500.0, ts=5.0)
    pull_and_apply(sim, lc, 5.0, Desired(bid=Quote(499.95, 2.500)))
    assert lc.resting() == Desired(bid=Quote(499.95, 1.500))
    places = [e for e in led.events("intent") if e["action"] == "place"]
    assert len(places) == 2
    assert places[0]["qty"] == 2.000 and places[1]["qty"] == 1.500
    assert places[0]["batch_id"] == places[1]["batch_id"]
    assert places[1]["first_fill_ts"] == 1.0
    # Every place/fill follows an intent
    seen = set()
    for ev in led.events():
        if ev["kind"] == "intent":
            seen.add(ev["coid"])
        elif ev["kind"] in ("place_result", "fill"):
            assert ev["coid"] in seen


def test_async_cancel_202_waits_for_terminal_and_accounts_for_race_fills():
    sim, led, lc = setup()
    sim.inject_cancel_pending(2)  # cancel returns True, order stays OPEN for 2 query_order polls
    pull_and_apply(sim, lc, 0.0, Desired(bid=Quote(699.93, 2.000)))
    # Price moves -> cancel sent, poll #1 returns OPEN -> stays CANCEL_PENDING, no replacement yet
    set_book(sim, 690.0, ts=5.0)
    pull_and_apply(sim, lc, 5.0, Desired(bid=Quote(689.93, 2.000)))
    assert lc.live["buy"].state == CANCEL_PENDING
    assert len([e for e in led.events("intent") if e["action"] == "place"]) == 1

    # Fill lands during CANCEL_PENDING before terminal cancel confirmation
    sim.on_trade("SPY-USD", ts=6.0, px=699.93, notional=699.93 * 0.75, aggressor="sell")
    # Poll #2 returns CANCELED with filled_qty=0.75; replacement uses 2.000 - 0.750 = 1.250
    pull_and_apply(sim, lc, 6.0, Desired(bid=Quote(689.93, 2.000)))
    assert lc.resting() == Desired(bid=Quote(689.93, 1.250))
    places = [e for e in led.events("intent") if e["action"] == "place"]
    assert [p["qty"] for p in places] == [2.000, 1.250]


def test_full_fill_during_cancel_pending_places_nothing_more():
    sim, led, lc = setup()
    sim.inject_cancel_pending(2)
    pull_and_apply(sim, lc, 0.0, Desired(bid=Quote(699.93, 1.000)))
    set_book(sim, 690.0, ts=5.0)
    pull_and_apply(sim, lc, 5.0, Desired(bid=Quote(689.93, 1.000)))
    # Full fill while CANCEL_PENDING
    sim.on_trade("SPY-USD", ts=6.0, px=699.93, notional=699.93 * 2.0, aggressor="sell")
    pull_and_apply(sim, lc, 6.0, Desired(bid=Quote(689.93, 1.000)))
    assert lc.resting() == Desired()
    assert lc.chain_remainings()["buy"] == 0.0
    assert len([e for e in led.events("intent") if e["action"] == "place"]) == 1


def test_post_only_reject_during_chain_reprice_retries_remaining_qty():
    sim, led, lc = setup()
    pull_and_apply(sim, lc, 0.0, Desired(bid=Quote(699.93, 2.000)))
    sim.on_trade("SPY-USD", ts=1.0, px=699.93, notional=699.93 * 0.5, aggressor="sell")
    pull_and_apply(sim, lc, 1.0, Desired(bid=Quote(699.93, 2.000)))
    # Next reprice crosses ask -> REJECTED_POST_ONLY; chain must remain open at 1.500
    set_book(sim, 690.0, ts=5.0)
    sim.inject_post_only_reject(1, side="buy")
    pull_and_apply(sim, lc, 5.0, Desired(bid=Quote(689.93, 1.500)))
    assert lc.resting() == Desired()
    assert lc.chain_remainings()["buy"] == 1.500
    # Next book update retries the remaining 1.500
    set_book(sim, 689.0, ts=6.0)
    pull_and_apply(sim, lc, 6.0, Desired(bid=Quote(688.93, 1.500)))
    assert lc.resting() == Desired(bid=Quote(688.93, 1.500))


def test_full_fill_blocks_new_chain_until_batch_exited():
    sim, led, lc = setup()
    pull_and_apply(sim, lc, 0.0, Desired(bid=Quote(699.93, 1.000)))
    sim.on_trade("SPY-USD", ts=1.0, px=699.93, notional=699.93 * 1.0, aggressor="sell")
    pull_and_apply(sim, lc, 1.0, Desired(bid=Quote(699.93, 1.000)))
    assert lc.chain_remainings()["buy"] == 0.0
    # Refuses to open a second batch while batch exit criteria are not met
    lc.release_exited_chains(False)
    pull_and_apply(sim, lc, 2.0, Desired(bid=Quote(699.93, 1.000)))
    assert lc.resting() == Desired()
    # Once batch exit is confirmed, a new batch may open
    lc.release_exited_chains(True)
    pull_and_apply(sim, lc, 3.0, Desired(bid=Quote(699.93, 1.000)))
    assert lc.resting() == Desired(bid=Quote(699.93, 1.000))
    places = [e for e in led.events("intent") if e["action"] == "place"]
    assert len(places) == 2 and places[0]["batch_id"] != places[1]["batch_id"]
