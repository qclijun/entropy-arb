"""End-to-end SPY replay (ticket 01): 20-col depth loader, order chain, dedup & batch."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.replay import export_spy_state, load_spy_depth, replay_spy  # noqa: E402
from entropy_arb.maker.venue import Fill  # noqa: E402

CFG = {
    "maker": {"instance": "spy1", "market": "SPY-USD", "ledger": ":memory:"},
    "capital": {"side_usd": 1000.0, "base_usd": 1000.0},
    "quote": {"size_usd": 2000.0, "pos_cap_usd": 2000.0, "t_stale_book_sec": 90.0},
    "lifecycle": {"t_min_rest_sec": 60.0, "min_reprice_bps": 2.0, "n_reject": 3,
                  "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 30.0},
    "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001, "reconcile_tol_hedge": 0.01,
             "passive_multiplier": 1.0, "hedge_multiplier": 1.0},
    "risk": {"t_cool_sec": 60.0, "arcus_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0,
             "n_err": 3, "unhedged_alarm_usd": 500.0, "t_hedge_timeout_sec": 10.0,
             "vol_1m_bps": 24.0, "vol_cool_sec": 300.0, "basis_dev_bps": 10.0,
             "basis_window_sec": 3600.0, "basis_cool_sec": 300.0, "margin_l2": 0.6,
             "t_force_sec": 120.0, "daily_loss_limit_usd": 20.0, "campaign_loss_limit_usd": 150.0,
             "max_opening_wear_usd": 2.0, "max_batch_hold_sec": 900.0},
    "loss": {"arcus_maker_fee_bps": 0.0, "arcus_exit_bps": 2.25, "hedge_exit_bps": 0.0},
    "sim": {"qty_step": 0.001, "min_qty": 0.001, "min_notional_usd": 5.0, "price_tick": 0.01},
    "hedge": {"market": "SPY", "slip_bps": 5.0, "push_confirm_sec": 5.0, "unwind_slip_bps": 15.0},
    "sim_hedge": {"qty_step": 0.01, "min_qty": 0.01, "min_notional_usd": 10.0, "price_tick": 0.01},
    "replay": {"depth_csv": "", "trades_csv": ""},
}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")


def depth_row(mid, spread="0.2"):
    r = {"mid": str(mid), "spread_bps": spread}
    r |= {f"{s}_{b}": "50000" if b == "0_1" else "0" for s in ("bid", "ask") for b in BINS}
    return r


def test_load_spy_depth_handles_20_column_rows_without_shifting_asks(tmp_path):
    csv_path = tmp_path / "spy-depth.csv"
    header = ("time_utc,venue,mid,spread_bps,"
              "bid_0_1,bid_1_2,bid_2_3,bid_3_4,bid_4_5,bid_5_10,bid_10_25,"
              "ask_0_1,ask_1_2,ask_2_3,ask_3_4,ask_4_5,ask_5_10,ask_10_25\n")
    # 20-column row with overflow >25 bin at index 11 and index 19 (matches tools/spy_depth_sampler.py)
    row_arcus = "2026-11-25T01:00:00Z,arcus,700.0,0.2,1000,0,0,0,0,0,0,9999,2000,0,0,0,0,0,0,8888\n"
    row_rh = "2026-11-25T01:00:00Z,rh,700.5,0.4,3000,0,0,0,0,0,0,7777,4000,0,0,0,0,0,0,6666\n"
    csv_path.write_text(header + row_arcus + row_rh)

    t0 = 1795568400.0 - 10  # before 2026-11-25T01:00:00Z
    t1 = t0 + 120
    arcus_rows = load_spy_depth(str(csv_path), "arcus", t0, t1)
    rh_rows = load_spy_depth(str(csv_path), "rh", t0, t1)
    assert len(arcus_rows) == 1 and len(rh_rows) == 1
    assert arcus_rows[0][1]["bid_0_1"] == "1000"
    assert arcus_rows[0][1]["ask_0_1"] == "2000"
    assert rh_rows[0][1]["bid_0_1"] == "3000"
    assert rh_rows[0][1]["ask_0_1"] == "4000"


def test_spy_replay_tracks_inventory_single_sided_no_topup_and_metadata():
    # t=0: mid 700.0 -> best bid 699.99, qty = floor(2000 / 699.99) = 2.857
    # t=10: partial fill 1.000 at 699.99 (remaining 1.857)
    # t=70: mid drops 7.1 bps to 699.5 -> best bid 699.49 (>2 bps reprice, <24 bps vol limit)
    #       reprice cancels, waits terminal, re-places 2.857 - 1.000 = 1.857 (NOT 2.859)
    # t=100: remaining 1.857 filled -> open batch complete, no new bid while long
    arcus_depth = [(0.0, depth_row(700.0)), (70.0, depth_row(699.5)), (110.0, depth_row(699.5))]
    rh_depth = [(0.0, depth_row(700.0, "0.4")), (70.0, depth_row(699.5, "0.4")),
                (110.0, depth_row(699.5, "0.4"))]
    trades = [
        (10.0, 699.99, 699.99 * 1.0, "sell"),
        (100.0, 699.49, 699.49 * 2.5, "sell"),
    ]
    led = Ledger(":memory:")
    trace = asyncio.run(replay_spy(CFG, "spyhash", arcus_depth, trades, led, rh_depth))

    # Run metadata recorded
    (run_ev,) = led.events("run")
    assert run_ev["config_hash"] == "spyhash" and run_ev["commit"] and run_ev["instance"] == "spy1"

    # Inventory consistency at every step, at most one resting order per side
    for st in trace:
        assert abs(st.arcus_booked - st.arcus_venue) < 1e-9, st
        assert abs(st.hedge_booked - st.hedge_venue) < 1e-9, st
        assert st.open_asks <= 1 and st.open_bids <= 1, st

    # Intent always precedes place_result / fill; fill_id is orderId:tradeId
    seen_coids = set()
    for ev in led.events():
        if ev["kind"] == "intent":
            seen_coids.add(ev["coid"])
        elif ev["kind"] in ("place_result", "fill"):
            assert ev["coid"] in seen_coids
    arcus_fills = [e for e in led.events("fill") if e["venue"] == "arcus"]
    assert all(":" in f["fill_id"] for f in arcus_fills)

    # Buy reprice replacement qty = target_qty (2.857) - filled (1.000) = 1.857
    arcus_buy_places = [e for e in led.events("intent")
                        if e["venue"] == "arcus" and e["action"] == "place" and e["side"] == "buy"]
    assert [p["qty"] for p in arcus_buy_places] == [2.857, 1.857]
    assert arcus_buy_places[0]["batch_id"] == arcus_buy_places[1]["batch_id"]

    # Final batch & inventory export
    state = export_spy_state(led, "SPY-USD", "arcus", "lighter-rh", "SPY")
    batch = state["open_batch"]
    assert batch["side"] == "buy" and abs(batch["net_qty"] - 2.857) < 1e-9
    assert batch["first_fill_ts"] == 10.0
    assert abs(state["passive_inventory"] - 2.857) < 1e-9
    assert abs(state["hedge_inventory"] + 2.86) < 0.01

    # Duplicate fill (same orderId:tradeId) and out-of-order fill replay dedup & sorting
    dup = Fill(arcus_fills[0]["fill_id"], arcus_fills[0]["coid"], "SPY-USD", "buy",
               arcus_fills[0]["px"], arcus_fills[0]["qty"], arcus_fills[0]["ts"])
    assert not led.book_fill("arcus", dup)
    earlier = Fill("manual:0", "manual", "SPY-USD", "buy", 699.0, 0.1, 5.0)
    assert led.book_fill("arcus", earlier)
    assert led.open_batch("SPY-USD", "arcus")["first_fill_ts"] == 5.0


def test_pre_start_rh_depth_does_not_trip_stale_book_l1():
    # RH depth arrives 60 s before Arcus depth: seeding RH before t=100 avoids stale_book L1
    arcus_depth = [(100.0, depth_row(700.0))]
    rh_depth = [(40.0, depth_row(700.0, "0.4")), (100.0, depth_row(700.0, "0.4"))]
    led = Ledger(":memory:")
    trace = asyncio.run(replay_spy(CFG, "spyhash", arcus_depth, [], led, rh_depth))
    assert len(trace) == 2 and all(st.open_bids == 1 for st in trace)
    assert led.events("risk_level") == []
