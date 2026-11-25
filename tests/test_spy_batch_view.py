"""BatchView & anchor replay (ticket 02): sorting, fee split, exit conditions, rollback."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.batch_view import (  # noqa: E402
    BatchViewTracker,
    OrderState,
    derive_batch_view,
)
from entropy_arb.maker.core import Core  # noqa: E402
from entropy_arb.maker.corporate import CorporateWatch  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.strategy_spy import decide as decide_spy  # noqa: E402
from entropy_arb.maker.venue import Fill, MarketMeta  # noqa: E402
from entropy_arb.maker.window import BoostSession, BoostWindow  # noqa: E402

OPEN_WIN = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),),
                       verified=True, active=True)


def pfill(seq, ts, fill_id, side, qty, *, px=700.0, fee=0.0, coid="c1", batch_id=None):
    ev = {
        "seq": seq, "ts": ts, "kind": "fill", "market": "SPY-USD", "venue": "arcus",
        "coid": coid, "fill_id": fill_id, "side": side, "px": px, "qty": qty, "fee": fee,
    }
    if batch_id is not None:
        ev["batch_id"] = batch_id
    return ev


def hfill(seq, ts, fill_id, side, qty, *, px=700.0, fee=0.0, coid="h1", batch_id=None):
    ev = {
        "seq": seq, "ts": ts, "kind": "fill", "market": "SPY", "venue": "lighter-rh",
        "coid": coid, "fill_id": fill_id, "side": side, "px": px, "qty": qty, "fee": fee,
    }
    if batch_id is not None:
        ev["batch_id"] = batch_id
    return ev


def test_out_of_order_and_same_timestamp_fills_sort_by_ts_then_fill_id():
    # Out-of-order seq: later ts=200 arrived at seq=1, earlier ts=100 arrived at seq=2
    f_late = pfill(1, 200.0, "o1:2", "buy", 0.4, batch_id="b-late")
    f_early = pfill(2, 100.0, "o1:1", "buy", 0.6, batch_id="b-early")
    v1 = derive_batch_view([f_late, f_early], OrderState(), since_seq=0)
    v2 = derive_batch_view([f_early, f_late], OrderState(), since_seq=0)
    assert v1.side == "buy" and v1.base_qty == 1.0
    assert v1.first_fill_ts == 100.0 and v1.batch_id == "b-early"
    assert (v1.first_fill_ts, v1.batch_id, v1.base_qty) == (v2.first_fill_ts, v2.batch_id, v2.base_qty)

    # Same timestamp ts=50.0: fill_id "a" sorts before "b"
    # "a": buy 1.0 (fee 1.0), "b": sell 1.5 (fee 3.0) -> closes buy 1.0, opens short 0.5 with fee 1.0
    same_ts = [
        pfill(1, 50.0, "b", "sell", 1.5, fee=3.0, coid="cb"),
        pfill(2, 50.0, "a", "buy", 1.0, fee=1.0, coid="ca"),
    ]
    vs = derive_batch_view(same_ts, OrderState(), since_seq=0)
    assert vs.side == "sell" and abs(vs.base_qty - 0.5) < 1e-12
    assert abs(vs.passive_fees - 1.0) < 1e-12 and vs.batch_id == "cb"


def test_cross_batch_fee_split_rh_cost_funding_and_economic_multiplier():
    events = [
        pfill(1, 10.0, "o1:1", "buy", 1.0, fee=0.20, coid="c1", batch_id="b1"),
        {"seq": 2, "ts": 11.0, "kind": "intent", "venue": "lighter-rh", "coid": "h1",
         "action": "place", "batch_id": "b1"},
        hfill(3, 12.0, "rh:1", "sell", 1.0, fee=0.50, coid="h1"),
        {"seq": 4, "ts": 15.0, "kind": "funding", "market": "SPY-USD", "venue": "arcus", "amount": 0.10},
        # Sell 1.5 crosses zero: 1.0 closes b1 (2/3 of fee), 0.5 opens b2 (1/3 of fee = 0.40)
        pfill(5, 20.0, "o2:1", "sell", 1.5, fee=1.20, coid="c2", batch_id="b2"),
        {"seq": 6, "ts": 21.0, "kind": "intent", "venue": "lighter-rh", "coid": "h2",
         "action": "place", "batch_id": "b2"},
        hfill(7, 22.0, "rh:2", "buy", 0.5, fee=0.25, coid="h2"),
        {"seq": 8, "ts": 25.0, "kind": "funding", "market": "SPY-USD", "venue": "arcus", "amount": 0.05},
    ]
    v = derive_batch_view(events, OrderState(), since_seq=0, multiplier=2.0)
    assert v.side == "sell"
    assert abs(v.base_qty - 0.5) < 1e-12
    assert abs(v.signed_base_qty + 0.5) < 1e-12
    assert abs(v.economic_qty + 1.0) < 1e-12
    assert v.first_fill_ts == 20.0 and v.batch_id == "b2"
    assert abs(v.passive_fees - 0.40) < 1e-12
    assert abs(v.hedge_fees - 0.25) < 1e-12
    assert abs(v.fees - 0.65) < 1e-12
    assert abs(v.funding - 0.05) < 1e-12


def test_four_exit_conditions_hold_until_all_satisfied():
    closed = [
        pfill(1, 10.0, "o1:1", "buy", 1.0, batch_id="b1"),
        pfill(2, 20.0, "o2:1", "sell", 1.0, batch_id="b1"),
    ]
    # 1. Open passive qty > 0 -> waiting on buy side
    v_open = derive_batch_view([closed[0]], OrderState(open_chain_sides=frozenset({"buy"})), since_seq=0)
    assert v_open.waiting_exit("buy") and not v_open.waiting_exit("sell")

    # 2. Single leg flat, but cancel_pending (202) -> still waiting
    v_cancel202 = derive_batch_view(
        closed, OrderState(passive_orders={"buy": "cancel_pending"}, open_chain_sides=frozenset({"buy"})),
        since_seq=0)
    assert v_cancel202.waiting_exit("buy")

    # 3b. Closing-side passive order in cancel_pending (202) -> still waiting
    v_closing_202 = derive_batch_view(
        closed, OrderState(passive_orders={"sell": "cancel_pending"}, open_chain_sides=frozenset({"buy"})),
        since_seq=0)
    assert v_closing_202.waiting_exit("buy")

    # 3c. Single leg flat, MODIFY_CANCELED -> still waiting
    v_mod = derive_batch_view(
        closed, OrderState(passive_orders={"buy": "modify_canceled"}, open_chain_sides=frozenset({"buy"})),
        since_seq=0)
    assert v_mod.waiting_exit("buy")

    # 4. Single leg flat, hedge in-flight or passive unknown/unconfirmed -> still waiting
    assert derive_batch_view(
        closed, OrderState(open_chain_sides=frozenset({"buy"}), hedge_inflight=True), since_seq=0,
    ).waiting_exit("buy")
    assert derive_batch_view(
        closed, OrderState(open_chain_sides=frozenset({"buy"}), passive_unconfirmed=True), since_seq=0,
    ).waiting_exit("buy")
    assert derive_batch_view(
        closed, OrderState(open_chain_sides=frozenset({"buy"}), passive_unwind_inflight=True), since_seq=0,
    ).waiting_exit("buy")

    # 5. Passive flat & all terminal, but RH residual >= hedge_min_qty (0.01) -> still waiting
    assert derive_batch_view(
        closed, OrderState(open_chain_sides=frozenset({"buy"}), hedge_position=-0.01, hedge_min_qty=0.01),
        since_seq=0,
    ).waiting_exit("buy")

    # 6. All four conditions satisfied (RH residual 0.005 < 0.01) -> released!
    v_done = derive_batch_view(
        closed, OrderState(passive_orders={"buy": "filled"}, open_chain_sides=frozenset({"buy"}),
                           hedge_position=-0.005, hedge_min_qty=0.01),
        since_seq=0,
    )
    assert not v_done.waiting_exit("buy") and not v_done.waiting_exit("sell")


def test_reconcile_adjust_and_hedge_funding_are_attributed():
    events = [
        pfill(1, 10.0, "o1:1", "buy", 1.0, batch_id="b1"),
        {"seq": 2, "ts": 12.0, "kind": "reconcile_adjust", "market": "SPY-USD", "venue": "arcus",
         "side": "buy", "qty": 0.2},
        {"seq": 3, "ts": 15.0, "kind": "funding", "market": "SPY", "venue": "lighter-rh",
         "amount": -0.08},
    ]
    v = derive_batch_view(events, OrderState(), since_seq=0)
    assert v.side == "buy" and abs(v.base_qty - 1.2) < 1e-12
    assert abs(v.funding + 0.08) < 1e-12


def test_anchor_replay_rollback_and_periodic_mismatch_detection():
    led = Ledger(":memory:")
    now = 100.0
    tracker = BatchViewTracker(
        led, "SPY-USD", "arcus", "lighter-rh", "SPY", clock=lambda: now, verify_every=2,
    )
    # Batch 1 opens and closes cleanly, but RH residual remains -> no false mismatch on verify_every=2
    led.book_fill("arcus", Fill("o1:1", "c1", "SPY-USD", "buy", 700.0, 1.0, 10.0), batch_id="b1")
    led.book_fill("arcus", Fill("o2:1", "c2", "SPY-USD", "sell", 701.0, 1.0, 20.0), batch_id="b1")
    v1, mis1 = tracker.refresh(OrderState(hedge_position=-0.02, hedge_min_qty=0.01))
    assert not mis1 and v1.side is None and v1.waiting_exit_buy and tracker.anchor_seq == 0
    v1b, mis1b = tracker.refresh(OrderState(hedge_position=-0.02, hedge_min_qty=0.01))
    assert not mis1b and v1b.waiting_exit_buy

    # Batch 2 opens at ts=30 -> anchor_seq now advances past Batch 1 (seq=2)
    now = 101.0
    led.book_fill("arcus", Fill("o3:1", "c3", "SPY-USD", "buy", 702.0, 0.5, 30.0), batch_id="b2")
    v2, mis2 = tracker.refresh(OrderState(open_chain_sides=frozenset({"buy"})))
    assert not mis2 and tracker.anchor_seq == 2
    assert v2.side == "buy" and v2.base_qty == 0.5 and v2.first_fill_ts == 30.0

    # Backfill arrives at ts=15 (< anchor_key 20.0) -> triggers full replay & anchor_rollback event
    now = 102.0
    led.book_fill("arcus", Fill("o0:1", "c0", "SPY-USD", "buy", 699.0, 0.3, 15.0), batch_id="b0")
    v3, mis3 = tracker.refresh(OrderState(open_chain_sides=frozenset({"buy"})))
    assert not mis3
    assert v3.side == "buy" and abs(v3.base_qty - 0.8) < 1e-12
    assert len(led.events("anchor_rollback")) == 1

    # Force an anchor mismatch: corrupt tracker.anchor_seq past an open fill and hit verify_every=2
    led2 = Ledger(":memory:")
    led2.book_fill("arcus", Fill("o1:1", "c1", "SPY-USD", "buy", 700.0, 1.0, 10.0), batch_id="b1")
    t2 = BatchViewTracker(led2, "SPY-USD", "arcus", "lighter-rh", "SPY", clock=lambda: 200.0, verify_every=2)
    t2.anchor_seq = 1  # skips seq=1 on incremental replay
    v_inc, m1 = t2.refresh(OrderState())
    assert not m1 and v_inc.base_qty == 0.0  # round 1: no full check yet
    v_full, m2 = t2.refresh(OrderState())
    assert m2 and v_full.base_qty == 1.0 and len(led2.events("batch_view_mismatch")) == 1


CORE_CFG = {
    "maker": {"instance": "spy1", "market": "SPY-USD", "ledger": ":memory:"},
    "quote": {"size_usd": 2000.0, "pos_cap_usd": 2000.0, "t_stale_book_sec": 90.0},
    "lifecycle": {"t_min_rest_sec": 60.0, "min_reprice_bps": 2.0, "n_reject": 3,
                  "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 30.0},
    "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001, "batch_verify_every": 2},
    "risk": {"t_cool_sec": 60.0, "arcus_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0,
             "n_err": 3, "unhedged_alarm_usd": 500.0, "t_hedge_timeout_sec": 10.0,
             "vol_1m_bps": 24.0, "vol_cool_sec": 300.0, "basis_dev_bps": 10.0,
             "basis_window_sec": 3600.0, "basis_cool_sec": 300.0, "margin_l2": 0.6,
             "t_force_sec": 120.0, "daily_loss_limit_usd": 1e6, "campaign_loss_limit_usd": 1e6,
             "max_opening_wear_usd": 10.0, "max_batch_hold_sec": 900.0},
    "loss": {"arcus_maker_fee_bps": 0.0, "arcus_exit_bps": 2.25, "hedge_exit_bps": 0.0},
    "hedge": {"market": "SPY", "slip_bps": 5.0, "push_confirm_sec": 5.0, "unwind_slip_bps": 15.0},
}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")


def _depth_row(mid, spread="0.2"):
    r = {"mid": str(mid), "spread_bps": spread}
    r |= {f"{s}_{b}": "50000" if b == "0_1" else "0" for s in ("bid", "ask") for b in BINS}
    return r


def test_restart_recovers_first_fill_ts_without_persisting_batch_events():
    arcus = SimVenue({"SPY-USD": MarketMeta(0.001, 5.0, 0.01, 0.001)}, name="arcus")
    rh = SimVenue({"SPY": MarketMeta(0.01, 10.0, 0.01, 0.01)}, name="lighter-rh")
    now = 100.0
    arcus.set_depth("SPY-USD", _depth_row(700.0), ts=now)
    rh.set_depth("SPY", _depth_row(700.0, "0.4"), ts=now)
    led = Ledger(":memory:")

    core1 = Core(arcus, rh, led, CORE_CFG, clock=lambda: now, decider=decide_spy,
                 order_chain=True, boost_window=OPEN_WIN, corporate=CorporateWatch.static())
    asyncio.run(core1.start())
    asyncio.run(core1.step())
    assert len(arcus.open_orders("SPY-USD")) == 2

    # Partial fill at ts=110.0 -> batch first_fill_ts = 110.0
    now = arcus.now = rh.now = 110.0
    arcus.on_trade("SPY-USD", ts=now, px=699.99, notional=699.99 * 1.0, aggressor="sell")
    asyncio.run(core1.step())
    assert core1.batch_view is not None
    assert core1.batch_view.first_fill_ts == 110.0
    assert core1.batch_view.waiting_exit_buy
    # Zero batch events persisted
    assert not [e for e in led.events() if e["kind"].startswith("batch_")]

    # Restart on the same ledger: start() recovers exact first_fill_ts & waiting_exit_buy
    now = arcus.now = rh.now = 120.0
    arcus.set_depth("SPY-USD", _depth_row(700.0), ts=now)
    rh.set_depth("SPY", _depth_row(700.0, "0.4"), ts=now)
    core2 = Core(arcus, rh, led, CORE_CFG, clock=lambda: now, decider=decide_spy,
                 order_chain=True, boost_window=OPEN_WIN, corporate=CorporateWatch.static())
    asyncio.run(core2.start())
    assert core2.batch_view is not None
    assert core2.batch_view.first_fill_ts == 110.0
    assert core2.batch_view.side == "buy" and abs(core2.batch_view.base_qty - 1.0) < 1e-9
    assert core2.batch_view.waiting_exit_buy
    asyncio.run(core2.step())
    # Does not open a second buy batch; only reducing/opposite ask may quote
    assert not any(r.side == "buy" for r, _ in arcus.open_orders("SPY-USD"))


def test_core_batch_view_mismatch_trips_l2_and_cancels_quotes():
    arcus = SimVenue({"SPY-USD": MarketMeta(0.001, 5.0, 0.01, 0.001)}, name="arcus")
    rh = SimVenue({"SPY": MarketMeta(0.01, 10.0, 0.01, 0.01)}, name="lighter-rh")
    now = 100.0
    arcus.set_depth("SPY-USD", _depth_row(700.0), ts=now)
    rh.set_depth("SPY", _depth_row(700.0, "0.4"), ts=now)
    led = Ledger(":memory:")
    core = Core(arcus, rh, led, CORE_CFG, clock=lambda: now, decider=decide_spy,
                order_chain=True, boost_window=OPEN_WIN, corporate=CorporateWatch.static())
    asyncio.run(core.start())
    asyncio.run(core.step())
    assert len(arcus.open_orders("SPY-USD")) == 2

    # Inject a fill and advance anchor_seq past it so round 2 (verify_every=2) detects mismatch
    led.book_fill("arcus", Fill("ext:1", "c-ext", "SPY-USD", "buy", 700.0, 0.5, 105.0))
    arcus.inject_position("SPY-USD", 0.5)  # keep reconcile happy on this single check
    assert core.batch_tracker is not None
    core.batch_tracker.anchor_seq = max(e["seq"] for e in led.events())
    now = arcus.now = rh.now = 110.0
    arcus.set_depth("SPY-USD", _depth_row(700.0), ts=now)
    rh.set_depth("SPY", _depth_row(700.0, "0.4"), ts=now)
    asyncio.run(core.step())  # round 3 (start=1, step1=2, step2=3)
    now = arcus.now = rh.now = 111.0
    arcus.set_depth("SPY-USD", _depth_row(700.0), ts=now)
    rh.set_depth("SPY", _depth_row(700.0, "0.4"), ts=now)
    asyncio.run(core.step())  # round 4 (4 % 2 == 0) -> full check catches mismatch
    assert any(e["trigger"] == "batch_mismatch" and e["level"] == "L2"
               for e in led.events("risk_level"))
    assert arcus.open_orders("SPY-USD") == []


