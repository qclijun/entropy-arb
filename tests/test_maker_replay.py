"""End to end: replay Ondo depth + trades and the Lighter book through the core."""
import asyncio
import csv
import gzip
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.replay import load_hedge_book, replay  # noqa: E402
from entropy_arb.maker.venue import Fill  # noqa: E402

CFG = {
    "maker": {"instance": "t1", "market": "SNDK-USD.P", "ledger": ":memory:"},
    "quote": {"size_usd": 100.0, "pos_cap_usd": 1000.0, "d_target_bps": 3.0, "d_cap_bps": 4.5,
              "d_min_bps": 2.0, "d_max_bps": 4.0, "ahead_depth_min_usd": 1000.0,
              "t_stale_book_sec": 90.0},
    "lifecycle": {"t_min_rest_sec": 5.0, "min_reprice_bps": 0.5, "n_reject": 3, "t_backoff_sec": 60.0,
                  "qty_tol": 0.0, "unknown_window_sec": 10.0},
    "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001},
    "risk": {"t_cool_sec": 60.0, "ondo_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0, "n_err": 3,
             "unhedged_alarm_usd": 1000.0, "t_hedge_timeout_sec": 10.0, "vol_1m_bps": 50.0,
             "vol_cool_sec": 300.0, "basis_dev_bps": 40.0, "basis_window_sec": 3600.0,
             "basis_cool_sec": 300.0, "margin_l2": 0.6, "t_force_sec": 300.0,
             "weekly_loss_usd": 1e9, "total_loss_usd": 1e9},
    "loss": {"ondo_exit_bps": 0.0, "hedge_exit_bps": 0.0},
    "window": {"start_offset_sec": 300.0},
    "sim": {"qty_step": 0.001, "min_notional_usd": 10.0, "price_tick": 0.01},
    "hedge": {"market": "SNDK", "slip_bps": 5.0, "push_confirm_sec": 10.0,
              "unwind_slip_bps": 10.0},
    "sim_hedge": {"qty_step": 0.0001, "min_qty": 0.0035, "min_notional_usd": 10.0,
                  "price_tick": 0.01, "top_notional_usd": 1e6},
    "replay": {"depth_csv": "", "trades_csv": "", "hedge_book_csv": ""},
}
DEAD_ZONE = 10.0 / 1000  # $10 at ~1000 dominates the 0.0035 SNDK minimum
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


HEDGE_BOOK = [(0.0, 999.9, 1000.1), (60.0, 1000.9, 1001.1), (120.0, 999.9, 1000.1)]


def run(cfg=CFG, trades=TRADES, **faults):
    led = Ledger(":memory:")
    trace = asyncio.run(replay(cfg, "cfghash", DEPTH, trades, led, HEDGE_BOOK, **faults))
    return led, trace


def hedge_fills(led):
    return [e for e in led.events("fill") if e["venue"] == "lighter"]


def test_ledger_inventory_tracks_venue_position_at_every_step():
    led, trace = run()
    assert len(trace) == len(DEPTH) + len(TRADES) + len(HEDGE_BOOK)
    for s in trace:
        assert abs(s.ondo_booked - s.ondo_venue) < 1e-9, s
        assert abs(s.hedge_booked - s.hedge_venue) < 1e-9, s
    assert trace[-1].ondo_booked > 0.04 + 0.029  # all three fills landed


def test_every_ondo_fill_is_hedged_into_the_dead_zone():
    led, trace = run()
    for s in trace:
        assert abs(s.ondo_booked + s.hedge_booked) < DEAD_ZONE, s
    assert [round(e["qty"], 4) for e in hedge_fills(led)] == [0.04, 0.029, 0.1]
    assert all(e["side"] == "sell" for e in hedge_fills(led))


def test_push_hedges_before_lagging_rest_without_double_hedging():
    # REST shows the fill only after 100 s, far past push_confirm_sec: the order
    # query still confirms it, so the hedge is kept, not unwound and redone
    led, trace = run(trade_faults={0: {"rest_delay": 100.0}})
    first = next(s for s in trace if s.ts == 10.0)
    assert first.ondo_booked == 0.0 and round(first.hedge_booked, 4) == -0.04  # hedged on the push
    intents = [e for e in led.events("intent") if e["venue"] == "lighter"]
    assert intents[0]["unconfirmed_fills"] and len(hedge_fills(led)) == 3
    assert led.events("push_dropped") == []
    assert abs(trace[-1].ondo_booked + trace[-1].hedge_booked) < DEAD_ZONE


def test_missed_push_is_still_hedged_from_rest():
    led, trace = run(trade_faults={0: {"push": False}})
    assert round(next(s for s in trace if s.ts == 10.0).hedge_booked, 4) == -0.04


def test_phantom_push_is_dropped_and_rest_wins():
    ghost = Fill("ghost", "t1-SNDK-USD.P-buy-1", "SNDK-USD.P", "buy", 999.7, 0.5, 30.0)
    led, trace = run(phantoms=[(30.0, ghost)])
    at = {s.ts: s for s in trace}
    assert round(at[30.0].hedge_booked, 4) == -0.54   # hedged the ghost on the push
    assert round(at[60.0].hedge_booked, 4) == -0.04   # ghost expired after 10 s: unwound
    assert [e["push_fill_id"] for e in led.events("push_dropped")] == ["ghost"]
    assert abs(trace[-1].ondo_booked + trace[-1].hedge_booked) < DEAD_ZONE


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


def test_reprice_cancels_before_placing_so_one_order_per_side():
    led, trace = run()
    side, live = {}, {"buy": set(), "sell": set()}
    for ev in led.events():
        if ev["venue"] != "ondo":
            continue
        if ev["kind"] == "intent" and ev["action"] == "place":
            side[ev["coid"]] = ev["side"]
        elif ev["kind"] == "place_result" and ev["result"] == "accepted":
            s = side[ev["coid"]]
            assert not live[s], f"second {s} while {live[s]} still open"
            live[s].add(ev["coid"])
        elif ev["kind"] == "order_final":
            live[side[ev["coid"]]].discard(ev["coid"])
    assert all(s.open_bids <= 1 and s.open_asks <= 1 for s in trace)


def test_resting_orders_never_lose_their_position_and_both_sides_quote():
    _, trace = run()
    assert all(s.bad_quotes == 0 for s in trace)
    assert any(s.open_bids and s.open_asks for s in trace)


def test_position_cap_leaves_only_the_reducing_side_then_recovers():
    cfg = {**CFG, "quote": {**CFG["quote"], "pos_cap_usd": 150.0}}
    trades = [(10.0, 999.0, 1e6, "sell"),     # bid 0.100 filled -> $100 long, bid shrinks to 0.050
              (20.0, 999.0, 1e6, "sell"),     # 0.050 filled -> at the $150 cap: no bid
              (30.0, 1001.0, 1e6, "buy")]     # ask 0.099 filled -> 0.051 long: bid is back
    _, trace = run(cfg=cfg, trades=trades)
    at = {s.ts: s for s in trace}
    assert (at[10.0].open_bids, at[10.0].open_asks) == (1, 1)
    assert (at[20.0].open_bids, at[20.0].open_asks) == (0, 1)
    assert round(at[20.0].ondo_booked, 3) == 0.15
    assert (at[30.0].open_bids, at[30.0].open_asks) == (1, 1)


def test_run_metadata_is_recorded():
    led, _ = run()
    (meta,) = led.events("run")
    assert meta["config_hash"] == "cfghash" and meta["commit"] and meta["instance"] == "t1"


def test_window_close_in_the_replay_leaves_nothing_resting():
    import datetime
    from entropy_arb.maker.window import Weekend
    wk = Weekend(open_ts=5.0, close_ts=100.0, check_ts=131.0, sunday_ts=0.0,
                 trading_open_ts=1000.0, unwind_deadline_ts=1100.0,
                 cash_close_ts=1200.0, trading_day=datetime.date(2026, 11, 9))
    led = Ledger(":memory:")
    trace = asyncio.run(replay(CFG, "cfghash", DEPTH, TRADES, led, HEDGE_BOOK, weekend=wk))
    assert all(s.open_bids + s.open_asks == 0 for s in trace if s.ts < 5.0 or s.ts >= 100.0)
    assert any(s.open_bids and s.open_asks for s in trace if 5.0 <= s.ts < 100.0)
    assert led.events("window_close")[0]["ts"] == 120.0   # first step at or after the close
    assert led.events("window_closed_ok")[0]["ts"] == 130.0  # REST-confirmed on the next step


def test_fault_hook_runs_once_at_its_timestamp():
    seen = []

    def down(ondo, lighter, core, ts):
        seen.append(ts)
        ondo.down_since = ts

    led, trace = run(faults={10.0: down})
    assert seen == [10.0]
    assert any(e["trigger"] == "push_down" and e["active"]
               for e in led.events("risk_level"))


def test_load_hedge_book_supports_legacy_sampler_and_xbooks(tmp_path):
    legacy = tmp_path / "minutes-lighter-SNDK.csv"
    with legacy.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["minute_ts", "time_utc", "entropy_bid", "entropy_ask", "hedge_bid", "hedge_ask"])
        w.writerow([1000, "2026-11-18T00:00:00Z", 10, 11, 100.1, 100.3])
        w.writerow([1060, "2026-11-18T00:01:00Z", 10, 11, 101.0, 101.2])
    assert load_hedge_book(str(legacy), 1060.0, 1120.0) == [(1060.0, 100.1, 100.3)]

    sampler = tmp_path / "lighter-book-SNDK.csv"
    with sampler.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "time_utc", "symbol", "bid", "ask"])
        w.writerow([1000, "2026-11-18T00:00:00+00:00", "SNDK", 99.8, 100.0])
        w.writerow([1010, "2026-11-18T00:00:10+00:00", "SNDK", 100.5, 100.2])  # crossed -> skip
        w.writerow([1060, "2026-11-18T00:01:00+00:00", "SNDK", 99.9, 100.1])
    assert load_hedge_book(str(sampler), 1000.0, 1060.0) == [(1000.0, 99.8, 100.0)]

    # xbooks directory: 2026-11-18 gzipped, 2026-11-19 plain text
    # 2026-11-18T23:59:50Z = 1795046390; 2026-11-19T00:00:10Z = 1795046410
    xroot = tmp_path / "xbooks"
    (xroot / "2026-11-18").mkdir(parents=True)
    (xroot / "2026-11-19").mkdir(parents=True)
    with gzip.open(xroot / "2026-11-18" / "lighter.SNDK.csv.gz", "wt") as f:
        f.write("ts,age_ms,bids,asks\n")
        f.write("1795046380,-1,,\n")  # down -> skip
        f.write("1795046390,45,833.8:1.5|833.7:5,834.0:2.0|834.1:5\n")
    with (xroot / "2026-11-19" / "lighter.SNDK.csv").open("w") as f:
        f.write("ts,age_ms,bids,asks\n")
        f.write("1795046400,20,834.5:1.0,\n")    # empty asks -> skip
        f.write("1795046405,6000,834.0:1.0,834.2:2.0\n")  # stale age_ms > 5000 -> skip
        f.write("1795046410,30,834.1:1.0,834.3:2.0\n")
        f.write("1795046420,30,834.2:1.0,834.4:2.0\n")

    with pytest.raises(ValueError, match="market_id"):
        load_hedge_book(str(xroot), 1795046380.0, 1795046420.0)

    got = load_hedge_book(str(xroot), 1795046380.0, 1795046420.0, market_id="lighter.SNDK")
    assert got == [(1795046390.0, 833.8, 834.0), (1795046410.0, 834.1, 834.3)]


def test_a_hedged_fill_does_not_arm_the_unhedged_timer_for_the_next_one():
    # the risk check runs before the hedge in a step; the 1 s tick (as live) must clear it
    cfg = {**CFG, "risk": {**CFG["risk"], "unhedged_alarm_usd": 30.0}}
    trades = [(10.0, 999.70, 40.0, "sell"), (25.0, 999.70, 40.0, "sell")]  # $40 each, 15 s apart
    led, _ = run(cfg, trades)
    assert len(hedge_fills(led)) == 2
    assert not [e for e in led.events("risk_level") if e["active"] and e["trigger"] == "unhedged"]
