"""Tests for the latency-modeled Stage 0 tick replay (`entropy_arb.maker.tick_replay`)."""
import asyncio
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.core import Core  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.tick_replay import (  # noqa: E402
    LatencyLighterVenue,
    LatencyModel,
    LatencyOndoVenue,
    _check_bad_seen_quotes,
    run_tick_replay,
)
from entropy_arb.maker.venue import ACCEPTED, CANCELED, FILLED, MarketMeta, OrderRequest  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _cfg(**overrides):
    cfg, cfg_hash = load_maker_config(os.path.join(ROOT, "maker.example.yaml"))
    cfg = copy.deepcopy(cfg)
    cfg["maker"]["ledger"] = ":memory:"
    cfg["capital"]["side_usd"] = 200.0
    cfg["capital"]["base_usd"] = 200.0
    cfg["quote"]["size_usd"] = 20.0
    cfg["quote"]["pos_cap_usd"] = 60.0
    cfg["quote"]["t_stale_book_sec"] = 5.0
    cfg["risk"]["unhedged_alarm_usd"] = 15.0
    cfg["risk"]["weekly_loss_usd"] = 100.0
    cfg["risk"]["total_loss_usd"] = 300.0
    for sec, vals in overrides.items():
        cfg[sec].update(vals)
    return cfg, cfg_hash


def test_guard_race_fills_during_cancel_transit_only():
    now = [0.0]
    evq = []
    lat = LatencyModel(ondo_req_ms=67.0, ondo_ws_ms=15.0, ondo_maker_fee_bps=1.4)
    ondo = LatencyOndoVenue(
        "SNDK-USD.P",
        MarketMeta(0.001, 10.0, 0.01),
        clock=lambda: now[0],
        lat=lat,
        schedule=lambda ts, kind, p: evq.append((ts, kind, p)),
    )
    bids, asks = {999.9: 10.0}, {1000.1: 10.0}
    ondo.apply_exch_book(bids, asks, 0.0)
    ondo.apply_seen_book(bids, asks, 0.0)

    # Order 1: placed at 0.0, activated at 0.067, cancel requested at 1.000 -> active until 1.067
    assert asyncio.run(ondo.place(OrderRequest("c1", "SNDK-USD.P", "buy", 999.7, 0.02))) == ACCEPTED
    ondo.activate_order("c1")
    assert asyncio.run(ondo.cancel("c1")) is True
    fills = ondo.on_exch_trade(1.030, 999.7, 100.0, "sell")  # inside [1.000, 1.067)
    assert len(fills) == 1 and fills[0].fee == pytest.approx(999.7 * 0.02 * 1.4 / 1e4)

    # Order 2: cancel finishes at 2.067 before trade at 2.080 -> must NOT fill
    now[0] = 1.5
    assert asyncio.run(ondo.place(OrderRequest("c2", "SNDK-USD.P", "buy", 999.7, 0.02))) == ACCEPTED
    ondo.activate_order("c2")
    now[0] = 2.0
    assert asyncio.run(ondo.cancel("c2")) is True
    ondo.finish_cancel("c2")  # simulated arrival at 2.067
    assert ondo.on_exch_trade(2.080, 999.7, 100.0, "sell") == []


def test_lighter_ioc_fills_at_ack_plus_taker_delay_and_can_miss():
    now = [10.0]
    evq = []
    lat = LatencyModel(lighter_send_ack_ms=140.0, lighter_taker_ms=300.0, lighter_ws_ms=59.0)
    ticks = (
        [0.0, 10.0, 10.44],
        [999.9, 999.9, 1000.2],
        [10.0, 10.0, 10.0],
        [1000.1, 1000.1, 1000.4],
        [10.0, 10.0, 10.0],
    )
    lighter = LatencyLighterVenue(
        "SNDK",
        MarketMeta(0.0001, 10.0, 0.01, 0.0035),
        clock=lambda: now[0],
        lat=lat,
        ticks=ticks,
        schedule=lambda ts, kind, p: evq.append((ts, kind, p)),
    )
    lighter.apply_seen_book(999.9, 10.0, 1000.1, 10.0, 10.0)

    # IOC with limit 1000.5 sent at 10.000 -> lands at 10.440, fills at ask=1000.4 (NOT 1000.1!)
    assert asyncio.run(lighter.place(OrderRequest("h1", "SNDK", "buy", 1000.5, 0.02, post_only=False))) == ACCEPTED
    assert lighter.send_stamps["h1"] == {"t_send": 10.0, "t_tx_ack": pytest.approx(10.14)}
    assert asyncio.run(lighter.query_order("h1")).state == "open"  # before 10.440 + 0.059
    now[0] = 10.500
    st = asyncio.run(lighter.query_order("h1"))
    assert st.state == FILLED and st.avg_px == pytest.approx(1000.4) and st.filled_qty == 0.02

    # Tight limit 1000.2 misses ask=1000.4 at t_fill -> CANCELED with 0 filled
    now[0] = 10.0
    assert asyncio.run(lighter.place(OrderRequest("h2", "SNDK", "buy", 1000.2, 0.02, post_only=False))) == ACCEPTED
    now[0] = 10.500
    st2 = asyncio.run(lighter.query_order("h2"))
    assert st2.state == CANCELED and st2.filled_qty == 0.0


def test_latency_model_for_cfg_reflects_proxy_and_urgent():
    cfg_tun, _ = _cfg(hedge={"proxy": ""})
    cfg_dir, _ = _cfg(hedge={"proxy": "http://127.0.0.1:7898"})
    m_tun = LatencyModel.for_cfg(cfg_tun, urgent_wake=False)
    m_dir = LatencyModel.for_cfg(cfg_dir, urgent_wake=True)
    assert (m_tun.lighter_ws_ms, m_tun.lighter_send_ack_ms, m_tun.urgent_wake) == (59.0, 140.0, False)
    assert (m_dir.lighter_ws_ms, m_dir.lighter_send_ack_ms, m_dir.urgent_wake) == (30.0, 83.0, True)


def test_direct_push_hedge_bypasses_core_busy_and_pull_fills():
    # Warm basis for 62s, then at t=65.0 Ondo mid shifts to trigger a REST cancel/replace
    # blocking Core for 266ms; at t=65.02 a trade hits the resting bid before cancel arrives!
    ondo_books = [(float(t), {999.9: 10.0, 999.8: 10.0}, {1000.1: 10.0, 1000.2: 10.0}) for t in range(65)]
    ondo_books.append((65.0, {1000.6: 10.0, 1000.5: 10.0}, {1000.8: 10.0, 1000.9: 10.0}))
    ondo_books.append((70.0, {1000.6: 10.0, 1000.5: 10.0}, {1000.8: 10.0, 1000.9: 10.0}))
    lt = [float(t) for t in range(75)]
    lb = [999.9] * 75
    la = [1000.1] * 75
    ticks = (lt, lb, [10.0] * 75, la, [10.0] * 75)
    trades = [(65.02, 999.7, 50.0, "sell")]  # fills our 999.7 bid during cancel transit!

    cfg_base, h_base = _cfg(hedge={"direct_push_hedge": False, "proxy": ""})
    cfg_dir, h_dir = _cfg(hedge={"direct_push_hedge": True, "proxy": "http://127.0.0.1:7898"})

    rep_base = asyncio.run(run_tick_replay(
        "base", cfg_base, h_base, ondo_books, trades, ticks,
        LatencyModel.for_cfg(cfg_base, urgent_wake=False),
    ))
    rep_dir = asyncio.run(run_tick_replay(
        "dir", cfg_dir, h_dir, ondo_books, trades, ticks,
        LatencyModel.for_cfg(cfg_dir, urgent_wake=True),
    ))
    assert rep_base.fills == 1 and rep_dir.fills == 1
    assert rep_dir.lat_int_push[0] == pytest.approx(0.007, abs=1e-6)
    assert rep_base.lat_int_push[0] > 0.130  # waited behind Core busy + Ondo _pull_fills REST
    assert rep_dir.lat_tot[0] < rep_base.lat_tot[0] - 0.150


def test_fast_cancel_beats_the_step_path_to_a_guard_breach():
    # Lighter drops through our 999.7 bid at t=66.0 (seen 66.059); a sell hits 999.7 at 66.15.
    # Push path: cancel leaves at 66.059, arrives 66.126 -> no fill. Step path: the cancel leaves
    # only once the core is free of the 66.0 tick step (busy 133 ms) -> arrives 66.200 -> filled.
    ondo_books = [(float(t), {999.9: 10.0, 999.8: 10.0}, {1000.1: 10.0, 1000.2: 10.0}) for t in range(75)]
    lt = [float(t) for t in range(75)]
    lb = [999.9 if t < 66 else 999.5 for t in range(75)]
    la = [1000.1 if t < 66 else 999.7 for t in range(75)]
    ticks = (lt, lb, [10.0] * 75, la, [10.0] * 75)
    trades = [(66.15, 999.7, 50.0, "sell")]
    cfg, h = _cfg(quote={"guard_cancel_bps": 1.0, "guard_place_bps": 2.0},
                  hedge={"direct_push_hedge": True, "proxy": ""})
    reps = {fast: asyncio.run(run_tick_replay(
        f"fast={fast}", cfg, h, ondo_books, trades, ticks,
        LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=fast))) for fast in (False, True)}
    assert reps[False].fills == 1 and reps[True].fills == 0
    assert reps[True].reconcile_err <= 0.01


def test_end_to_end_replay_reconciles_accounting_and_catches_bad_quotes():
    ondo_books = []
    lt, lb, la = [], [], []
    for t in range(90):
        shift = 0.2 if t >= 70 else 0.0
        ondo_books.append((float(t), {round(999.9 + shift, 2): 10.0}, {round(1000.1 + shift, 2): 10.0}))
        lt.append(float(t))
        lb.append(round(999.9 + shift, 2))
        la.append(round(1000.1 + shift, 2))
    ticks = (lt, lb, [10.0] * 90, la, [10.0] * 90)
    trades = [(66.0, 999.7, 40.0, "sell"), (75.0, 1000.5, 40.0, "buy")]

    for name, overrides in (
        ("base", {"quote": {"fair_center": False}, "hedge": {"direct_push_hedge": False, "proxy": ""}}),
        ("group_b", {"quote": {"fair_center": True}, "hedge": {"direct_push_hedge": True, "proxy": "http://127.0.0.1:7898"}}),
    ):
        cfg, h = _cfg(**overrides)
        rep = asyncio.run(run_tick_replay(
            name, cfg, h, ondo_books, trades, ticks,
            LatencyModel.for_cfg(cfg, urgent_wake=(name == "group_b")),
        ))
        assert rep.bad_quotes == 0
        assert rep.fills >= 1
        assert abs(rep.booked_ondo - rep.venue_ondo) < 1e-9
        assert abs(rep.booked_lighter - rep.venue_lighter) < 1e-9
        assert rep.reconcile_err <= 1e-6
        assert rep.is_fills and all(f["fee"] < 0 for f in rep.is_fills)

    # Verify _check_bad_seen_quotes explicitly flags a quote sitting at touch on seen_book
    cfg, _ = _cfg()
    now = 10.0
    ondo = LatencyOndoVenue("SNDK-USD.P", MarketMeta(0.001, 10.0, 0.01), clock=lambda: now,
                            lat=LatencyModel(), schedule=lambda *_: None)
    ondo.apply_seen_book({999.9: 10.0}, {1000.1: 10.0}, now)
    lighter = LatencyLighterVenue("SNDK", MarketMeta(0.0001, 10.0, 0.01, 0.0035), clock=lambda: now,
                                  lat=LatencyModel(), ticks=ticks, schedule=lambda *_: None)
    core = Core(ondo, lighter, Ledger(":memory:"), cfg, clock=lambda: now)
    from entropy_arb.maker.lifecycle import LIVE, _Order
    core.lifecycle.live["buy"] = _Order("bad1", "buy", 999.9, 0.02, LIVE, placed_at=9.0)
    assert _check_bad_seen_quotes(core, ondo, cfg["quote"], now) == 1


def test_initial_position_seeding_reconciles_and_enforces_cap():
    ondo_books = []
    lt, lb, la = [], [], []
    for t in range(80):
        o_shift = 1.0 if t >= 70 else 0.0
        l_shift = 2.0 if t >= 70 else 0.0
        ondo_books.append((
            float(t),
            {round(999.9 + o_shift, 2): 10.0, round(999.8 + o_shift, 2): 10.0},
            {round(1000.1 + o_shift, 2): 10.0, round(1000.2 + o_shift, 2): 10.0},
        ))
        lt.append(float(t))
        lb.append(round(999.9 + l_shift, 2))
        la.append(round(1000.1 + l_shift, 2))
    ticks = (lt, lb, [10.0] * 80, la, [10.0] * 80)
    cfg, h = _cfg(quote={"size_usd": 20.0, "pos_cap_usd": 60.0})
    ledger = Ledger(":memory:")
    rep = asyncio.run(run_tick_replay(
        "seed", cfg, h, ondo_books, [], ticks,
        LatencyModel.for_cfg(cfg),
        ledger=ledger,
        init_ondo_pos=-0.06,
        init_lighter_pos=0.06,
    ))
    assert rep.reconcile_err <= 1e-6
    assert rep.booked_ondo == pytest.approx(-0.06)
    assert rep.venue_ondo == pytest.approx(-0.06)
    assert rep.booked_lighter == pytest.approx(0.06)
    assert rep.venue_lighter == pytest.approx(0.06)
    assert rep.net_pnl == pytest.approx(0.06, abs=1e-6)
    sell_places = [
        e for e in ledger.events("intent")
        if e.get("venue") == "ondo" and e.get("action") == "place" and e.get("side") == "sell"
    ]
    assert sell_places == []


def test_step_clock_and_injected_lag_delay_step_but_not_fast_cancel():
    ondo_books = [(float(t), {999.9: 10.0, 999.8: 10.0}, {1000.1: 10.0, 1000.2: 10.0}) for t in range(150)]
    lt = [float(t) for t in range(150)]
    lb = [999.9 if t < 136 else 999.5 for t in range(150)]
    la = [1000.1 if t < 136 else 999.7 for t in range(150)]
    ticks = (lt, lb, [10.0] * 150, la, [10.0] * 150)
    trades = [(136.58, 999.7, 50.0, "sell")]
    cfg, h = _cfg(quote={"guard_cancel_bps": 1.0, "guard_place_bps": 2.0},
                  hedge={"direct_push_hedge": True, "proxy": ""})
    ledgers = {}
    reps = {}
    for fast in (False, True):
        led = Ledger(":memory:")
        lat = LatencyModel(
            **{
                **LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=fast).__dict__,
                "step_clock": True,
                "ondo_rtt_quantiles_ms": (140.0,),
                "step_lag_quantiles_ms": (200.0,),
            }
        )
        reps[fast] = asyncio.run(run_tick_replay(
            f"lag-fast={fast}", cfg, h, ondo_books, trades, ticks, lat, ledger=led,
        ))
        ledgers[fast] = led

    assert reps[False].fills == 1
    assert reps[True].fills == 0
    assert reps[True].reconcile_err <= 1e-6

    for fast, reason in ((False, "guard"), (True, "guard_fast")):
        evs = ledgers[fast].events()
        cancels = [e for e in evs if e["kind"] == "intent" and e.get("action") == "cancel" and e.get("reason") == reason]
        assert len(cancels) >= 1
        c = cancels[0]
        acks = [e for e in evs if e["kind"] == "cancel_ack" and e.get("coid") == c["coid"]]
        assert len(acks) == 1
        assert acks[0]["ts"] - c["ts"] == pytest.approx(0.140, abs=1e-6)
        if fast:
            assert c["ts"] - 136.059 < 0.010
        else:
            assert c["ts"] - 136.059 >= 0.195


def test_lighter_alive_ts_prevents_fake_stale_book():
    ondo_books = [(float(t), {999.9: 10.0, 999.8: 10.0}, {1000.1: 10.0, 1000.2: 10.0}) for t in range(85)]
    lt = [float(t) for t in range(66)] + [float(t) for t in range(80, 85)]
    lb = [999.9] * len(lt)
    la = [1000.1] * len(lt)
    ticks = (lt, lb, [10.0] * len(lt), la, [10.0] * len(lt))
    cfg, h = _cfg(quote={"guard_cancel_bps": 1.0, "guard_place_bps": 2.0, "t_stale_book_sec": 5.0})

    led_no = Ledger(":memory:")
    asyncio.run(run_tick_replay(
        "no-alive", cfg, h, ondo_books, [], ticks, LatencyModel.for_cfg(cfg), ledger=led_no,
    ))
    no_fair_no = [
        e for e in led_no.events("intent")
        if e.get("action") == "cancel" and e.get("reason") == "no_fair"
    ]
    assert len(no_fair_no) >= 1

    led_yes = Ledger(":memory:")
    asyncio.run(run_tick_replay(
        "with-alive", cfg, h, ondo_books, [], ticks, LatencyModel.for_cfg(cfg),
        ledger=led_yes, lighter_alive_ts=[float(t) for t in range(66, 81, 2)],
    ))
    no_fair_yes = [
        e for e in led_yes.events("intent")
        if e.get("action") == "cancel" and e.get("reason") == "no_fair"
    ]
    stale_yes = [
        e for e in led_yes.events("risk_level")
        if e.get("active") and e.get("trigger") == "stale_book"
    ]
    assert no_fair_yes == []
    assert stale_yes == []
