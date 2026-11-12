"""End to end: replay depth + trades through sim venue, lifecycle and ledger."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.replay import replay  # noqa: E402

CFG = {
    "maker": {"instance": "t1", "market": "SNDK-USD.P", "ledger": ":memory:"},
    "quote": {"d_target_bps": 3.0, "size_usd": 100.0},
    "sim": {"qty_step": 0.001, "min_notional_usd": 10.0, "price_tick": 0.01},
    "replay": {"depth_csv": "", "trades_csv": ""},
}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")


def depth(mid):
    row = {"market": "SNDK", "mid": str(mid), "spread_bps": "2"}
    row |= {f"{s}_{b}": "50000" if b == "1_2" else "0" for s in ("bid", "ask") for b in BINS}
    return row


# minute depth snapshots; mid steps 1000 -> 1001 -> 1000; our bid is 999.70 then 1000.69
DEPTH = [(0.0, depth(1000)), (60.0, depth(1001)), (120.0, depth(1000))]
TRADES = [
    (10.0, 999.70, 40.0, "sell"),    # fills 0.040 of the 999.70 bid
    (20.0, 999.90, 500.0, "sell"),   # above our bid: no fill
    (70.0, 1000.69, 30.0, "sell"),   # fills 0.029 of the repriced 1000.69 bid
    (130.0, 999.00, 1e6, "sell"),    # fills the whole bid re-placed after mid fell back
]


def run():
    led = Ledger(":memory:")
    trace = asyncio.run(replay(CFG, "cfghash", DEPTH, TRADES, led))
    return led, trace


def test_ledger_inventory_tracks_venue_position_at_every_step():
    led, trace = run()
    assert len(trace) == len(DEPTH) + len(TRADES)
    for ts, booked, venue in trace:
        assert abs(booked - venue) < 1e-9, ts
    assert trace[-1][1] > 0.04 + 0.029  # all three fills landed


def test_every_order_is_written_as_intent_before_it_is_sent():
    led, _ = run()
    seen = set()
    for ev in led.events():
        if ev["kind"] == "intent":
            seen.add(ev["coid"])
        elif ev["kind"] in ("place_result", "fill"):
            assert ev["coid"] in seen, ev
    places = [e for e in led.events("intent") if e["action"] == "place"]
    assert len(places) >= 3 and len({e["coid"] for e in places}) == len(places)


def test_reprice_cancels_before_placing_so_one_bid_at_a_time():
    led, _ = run()
    live = set()
    for ev in led.events():
        if ev["kind"] == "place_result" and ev["result"] == "accepted":
            assert not live, f"second bid while {live} still open"
            live.add(ev["coid"])
        elif ev["kind"] == "order_final":
            live.discard(ev["coid"])


def test_run_metadata_is_recorded():
    led, _ = run()
    (meta,) = led.events("run")
    assert meta["config_hash"] == "cfghash" and meta["commit"] and meta["instance"] == "t1"
