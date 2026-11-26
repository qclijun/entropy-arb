"""SPY strategy, REDUCE_ONLY gate, loss periods, boost window, and core config (ticket 03)."""
import asyncio
import datetime as dt
import os
import sys
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.batch_view import BatchView  # noqa: E402
from entropy_arb.maker.core import Core, StartupError  # noqa: E402
from entropy_arb.maker.corporate import CorporateWatch  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.loss import Leg, LossTracker, taipei_day_start  # noqa: E402
from entropy_arb.maker.ratelimit import RateLimitedVenue  # noqa: E402
from entropy_arb.maker.risk import HALT, L0, L1, L2, L3, REDUCE_ONLY, Observation, RiskGate  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.strategy import Desired, Quote, Snapshot  # noqa: E402
from entropy_arb.maker.strategy_spy import decide, estimate_opening_wear_usd  # noqa: E402
from entropy_arb.maker.venue import Fill, MarketMeta, OrderRequest  # noqa: E402
from entropy_arb.maker.window import BoostSession, BoostWindow  # noqa: E402

TAIPEI = ZoneInfo("Asia/Taipei")
ET = ZoneInfo("America/New_York")


def test_taipei_daily_loss_resets_at_midnight_while_campaign_loss_persists():
    led = Ledger(":memory:")
    legs = (Leg("arcus", "SPY-USD", 2.25), Leg("lighter-rh", "SPY", 0.0))
    marks = {("arcus", "SPY-USD"): 700.0, ("lighter-rh", "SPY"): 700.0}
    tracker = LossTracker(led, legs, period="taipei_daily", campaign_id="camp1")

    t1 = dt.datetime(2026, 11, 25, 10, 0, tzinfo=TAIPEI).timestamp()
    assert taipei_day_start(t1) == dt.datetime(2026, 11, 25, 0, 0, tzinfo=TAIPEI).timestamp()
    snap0 = tracker.snapshot(t1, marks)
    assert snap0.daily_loss == 0.0 and snap0.campaign_loss == 0.0 and snap0.valuation_known

    # Realize a $15 trading loss + $1 fee on 2026-11-25 Taipei time -> daily=16, campaign=16
    led.book_fill("arcus", Fill("o1:1", "c1", "SPY-USD", "buy", 715.0, 1.0, t1 + 10, fee=1.0))
    led.book_fill("arcus", Fill("o2:1", "c2", "SPY-USD", "sell", 700.0, 1.0, t1 + 20, fee=0.0))
    snap1 = tracker.snapshot(t1 + 30, marks)
    assert abs(snap1.daily_loss - 16.0) < 1e-9
    assert abs(snap1.campaign_loss - 16.0) < 1e-9

    # Cross Taipei midnight to 2026-11-26 00:05 -> daily resets to 0, campaign remains 16
    t2 = dt.datetime(2026, 11, 26, 0, 5, tzinfo=TAIPEI).timestamp()
    snap2 = tracker.snapshot(t2, marks)
    assert snap2.daily_loss == 0.0
    assert abs(snap2.campaign_loss - 16.0) < 1e-9

    # Restart on the same ledger preserves campaign_anchor
    restarted = LossTracker(led, legs, period="taipei_daily", campaign_id="camp1")
    snap3 = restarted.snapshot(t2 + 60, marks)
    assert snap3.daily_loss == 0.0 and abs(snap3.campaign_loss - 16.0) < 1e-9

    # Open position without live mark -> valuation_known is False
    led.book_fill("arcus", Fill("o3:1", "c3", "SPY-USD", "buy", 700.0, 0.5, t2 + 70))
    snap_unknown = restarted.snapshot(t2 + 80, {("arcus", "SPY-USD"): None})
    assert not snap_unknown.valuation_known


def test_boost_window_respects_verification_holidays_and_et_dst():
    session = BoostSession(
        tz="America/New_York", start_hhmm="09:30", end_hhmm="16:00",
        holidays=frozenset({"2026-11-26"}),
    )
    unverified = BoostWindow(sessions=(session,), verified=False, active=True)
    inactive = BoostWindow(sessions=(session,), verified=True, active=False)
    active = BoostWindow(sessions=(session,), verified=True, active=True)

    # Regular weekday inside 09:30-16:00 ET (Nov 25, 2026 is EST = UTC-5)
    open_ts = dt.datetime(2026, 11, 25, 10, 0, tzinfo=ET).timestamp()
    assert not unverified.is_open(open_ts)
    assert not inactive.is_open(open_ts)
    assert active.is_open(open_ts)
    # Before open / at close / holiday / weekend
    assert not active.is_open(dt.datetime(2026, 11, 25, 9, 29, tzinfo=ET).timestamp())
    assert not active.is_open(dt.datetime(2026, 11, 25, 16, 0, tzinfo=ET).timestamp())
    assert not active.is_open(dt.datetime(2026, 11, 26, 12, 0, tzinfo=ET).timestamp())
    assert not active.is_open(dt.datetime(2026, 11, 28, 12, 0, tzinfo=ET).timestamp())
    # Summer EDT (UTC-4): 13:30 UTC is 09:30 EDT -> open (not hardcoded UTC-5!)
    summer_open = dt.datetime(2026, 7, 15, 9, 30, tzinfo=ET).timestamp()
    assert active.is_open(summer_open)


def test_rate_limiter_action_priorities_follow_spec_order():
    meta = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01)
    sim = SimVenue({"SPY-USD": meta}, name="arcus")
    sim.set_top("SPY-USD", bid=699.9, ask=700.1, notional=1e6, ts=0.0)
    calls = []
    for name in ("place", "cancel", "cancel_all", "query_order"):
        real = getattr(sim, name)

        async def wrapped(*a, _real=real, _name=name):
            arg = a[0]
            label = arg.coid if hasattr(arg, "coid") else arg
            calls.append(f"{_name}:{label}")
            return await _real(*a)
        setattr(sim, name, wrapped)

    async def main():
        v = RateLimitedVenue(sim, per_sec=20.0, pause_sec=0.1, log=lambda *a, **kw: None)
        await asyncio.gather(*(v.query_order("warm") for _ in range(20)))
        calls.clear()
        tasks = [
            asyncio.create_task(v.place(OrderRequest("open1", "SPY-USD", "buy", 699.5, 0.1))),
            asyncio.create_task(v.place(OrderRequest("redq1", "SPY-USD", "sell", 700.5, 0.1,
                                                     is_reducing=True))),
            asyncio.create_task(v.query_order("q1")),
            asyncio.create_task(v.place(OrderRequest("tak1", "SPY-USD", "sell", 699.0, 0.1,
                                                     post_only=False, reduce_only=True))),
            asyncio.create_task(v.place(OrderRequest("hdg1", "SPY-USD", "sell", 699.0, 0.1,
                                                     post_only=False, reduce_only=False))),
            asyncio.create_task(v.cancel("c1")),
            asyncio.create_task(v.manual_cancel_all("SPY-USD")),
        ]
        await asyncio.gather(*tasks)

    asyncio.run(main())
    assert calls == [
        "cancel_all:SPY-USD",
        "cancel:c1",
        "place:hdg1",
        "place:tak1",
        "query_order:q1",
        "place:redq1",
        "place:open1",
    ]


SPY_RISK_CFG = {
    "t_cool_sec": 60.0, "arcus_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0, "n_err": 3,
    "unhedged_alarm_usd": 500.0, "t_hedge_timeout_sec": 10.0, "vol_1m_bps": 24.0,
    "vol_cool_sec": 300.0, "basis_dev_bps": 10.0, "basis_window_sec": 3600.0,
    "basis_cool_sec": 300.0, "margin_l2": 0.6, "t_force_sec": 120.0,
    "daily_loss_limit_usd": 20.0, "campaign_loss_limit_usd": 150.0,
    "max_batch_hold_sec": 900.0,
}


def spy_obs(now, **kw):
    base = dict(
        now=now, ondo_book_ts=now, ondo_mid=700.0, hedge_mid=700.0,
        ondo_down_since=None, hedge_down_since=None, reconciled_at=now,
        errors={}, unhedged_usd=0.0, margin={}, liquidating=False,
    )
    return Observation(**(base | kw))


def test_spy_risk_gate_reduce_only_triggers_and_escalations():
    g = RiskGate(SPY_RISK_CFG, t_stale_book_sec=5.0, reduce_only_mode=True)
    assert L0 < REDUCE_ONLY < L1 < L2 < L3 < HALT

    # Daily loss >= limit -> REDUCE_ONLY; recovers automatically when daily_loss resets < limit
    (c,) = g.evaluate(spy_obs(10.0, weekly_loss=20.0))
    assert (c.trigger, c.level, c.active) == ("weekly_loss", REDUCE_ONLY, True)
    assert g.level == REDUCE_ONLY
    (c2,) = g.evaluate(spy_obs(20.0, weekly_loss=0.0))
    assert not c2.active and g.level == L0

    # Campaign loss >= limit -> L2 + disabled, never auto-recovers
    (c3,) = g.evaluate(spy_obs(30.0, total_loss=150.0))
    assert (c3.trigger, c3.level) == ("total_loss", L2) and g.disabled
    assert g.evaluate(spy_obs(500.0, total_loss=0.0)) == [] and g.level == L2

    # Arcus unknown 30s -> REDUCE_ONLY, 300s -> L2
    g2 = RiskGate(SPY_RISK_CFG, t_stale_book_sec=5.0, reduce_only_mode=True)
    (u1,) = g2.evaluate(spy_obs(100.0, passive_unknown_sec=30.0))
    assert (u1.trigger, u1.level) == ("arcus_unknown_ro", REDUCE_ONLY)
    (u2,) = g2.evaluate(spy_obs(400.0, passive_unknown_sec=300.0))
    assert (u2.trigger, u2.level) == ("arcus_unknown_l2", L2)

    # Batch hold >= 900s -> hold_expired (REDUCE_ONLY); 120s unresolved with pos -> L3
    g3 = RiskGate(SPY_RISK_CFG, t_stale_book_sec=5.0, reduce_only_mode=True)
    (h1,) = g3.evaluate(spy_obs(1000.0, batch_hold_sec=900.0, has_position=True))
    assert (h1.trigger, h1.level) == ("batch_hold_expired", REDUCE_ONLY) and g3.hold_expired
    (h2,) = g3.evaluate(spy_obs(1120.0, batch_hold_sec=1020.0, has_position=True))
    assert (h2.trigger, h2.level) == ("batch_hold_l3", L3) and g3.level == L3


SPY_META = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
RH_META = MarketMeta(qty_step=0.01, min_notional=10.0, price_tick=0.01, min_qty=0.01)
SPY_STRAT_CFG = {
    "size_usd": 200.0, "pos_cap_usd": 400.0, "t_stale_book_sec": 5.0,
    "max_opening_wear_usd": 2.0, "max_batch_hold_sec": 900.0,
    "min_reprice_bps": 2.0, "t_min_rest_sec": 60.0, "vol_1m_bps": 24.0, "basis_dev_bps": 10.0,
    "arcus_maker_fee_bps": 0.0, "arcus_taker_fee_bps": 2.25, "rh_taker_fee_bps": 0.0,
    "passive_multiplier": 1.0, "hedge_multiplier": 1.0,
}


def _book(bids, asks, ts=100.0):
    b = OrderBook()
    b.bids, b.asks = dict(bids), dict(asks)
    b.ready, b.alive_ts = True, ts
    return b


def test_four_fill_wear_worked_example_and_unknown_rejection():
    # Worked example (05-decide-quote-entry-exit.md):
    # Arcus 100/100.1, RH 102/102.1, q=1 -> buy wear = 0.1 + fees
    a_bids, a_asks = {100.0: 10.0}, {100.1: 10.0}
    rh = _book({102.0: 10.0}, {102.1: 10.0})
    cfg = {
        "arcus_maker_fee_bps": 0.0, "arcus_taker_fee_bps": 2.0,
        "rh_taker_fee_bps": 0.0, "extra_cost_usd": 0.02,
    }
    # fees = 1 * 100 * 2 / 1e4 = 0.02; extra_cost = 0.02 -> total cost 0.04 + RH spread 0.10 = 0.14
    wear = estimate_opening_wear_usd("buy", 1.0, 100.0, a_bids, a_asks, rh, cfg)
    assert wear is not None and abs(wear - 0.14) < 1e-9

    # Missing fee or thin depth -> None (unknown)
    assert estimate_opening_wear_usd("buy", 1.0, 100.0, a_bids, a_asks, rh, {}) is None
    assert estimate_opening_wear_usd("buy", 50.0, 100.0, a_bids, a_asks, rh, cfg) is None


def test_decide_splits_close_and_open_and_drops_open_under_reduce_only_or_wear_cap():
    ab = _book({100.0: 20.0}, {100.1: 20.0})
    rb = _book({100.0: 20.0}, {100.1: 20.0})

    bv_long = BatchView("buy", 1.0, 1.0, 1.0, 90.0, "b1", 0.0, 0.0, 0.0, 0.0, True, False)
    # Long +1.0: ask splits into close_qty=1.0 + open_qty=2.0 (size_usd=200/100.1=1.998)
    snap_ok = Snapshot(
        book=ab, meta=SPY_META, now=100.0, position=1.0, batch_view=bv_long,
        hedge_book=rb, hedge_meta=RH_META, risk_level=L0,
        daily_budget_left=20.0, campaign_budget_left=150.0, boost_window_open=True,
    )
    d = decide(snap_ok, SPY_STRAT_CFG)
    assert d.bid is None  # open buy waiting on position
    assert d.ask is not None and d.ask.px == 100.1
    assert abs(d.ask.qty - (1.0 + 1.998)) < 1e-9
    assert not d.ask.reduce_only and not d.ask.is_reducing

    # Under REDUCE_ONLY: opening part dropped, only verifiable close_qty=1.0 kept (is_reducing=True)
    snap_ro = Snapshot(
        book=ab, meta=SPY_META, now=100.0, position=1.0, batch_view=bv_long,
        hedge_book=rb, hedge_meta=RH_META, risk_level=REDUCE_ONLY,
        daily_budget_left=20.0, campaign_budget_left=150.0, boost_window_open=True,
    )
    d_ro = decide(snap_ro, SPY_STRAT_CFG)
    assert d_ro == Desired(bid=None, ask=Quote(100.1, 1.0, reduce_only=False, is_reducing=True, open_qty=0.0))

    # Outside boost window or wear over cap: same -> close_qty=1.0 only, no opening
    snap_out = Snapshot(
        book=ab, meta=SPY_META, now=100.0, position=1.0, batch_view=bv_long,
        hedge_book=rb, hedge_meta=RH_META, risk_level=L0,
        daily_budget_left=20.0, campaign_budget_left=150.0, boost_window_open=False,
    )
    assert decide(snap_out, SPY_STRAT_CFG) == Desired(
        ask=Quote(100.1, 1.0, reduce_only=False, is_reducing=True, open_qty=0.0),
    )
    wide_rh = _book({98.0: 20.0}, {102.0: 20.0})
    snap_wear = Snapshot(
        book=ab, meta=SPY_META, now=100.0, position=1.0, batch_view=bv_long,
        hedge_book=wide_rh, hedge_meta=RH_META, risk_level=L0,
        daily_budget_left=20.0, campaign_budget_left=150.0, boost_window_open=True,
    )
    assert decide(snap_wear, SPY_STRAT_CFG) == Desired(
        ask=Quote(100.1, 1.0, reduce_only=False, is_reducing=True, open_qty=0.0),
    )


def test_budget_reservation_checks_both_sides_independently_without_netting():
    ab = _book({100.0: 20.0}, {100.1: 20.0})
    # RH spread = 0.50 on $200 (~2 units) -> wear ~$1.045 per side
    rb = _book({99.75: 20.0}, {100.25: 20.0})
    base = dict(book=ab, meta=SPY_META, now=100.0, position=0.0,
                hedge_book=rb, hedge_meta=RH_META, risk_level=L0,
                campaign_budget_left=150.0, boost_window_open=True)

    # Budget $1.50 covers one side (~$1.05) but NOT sum of both (~$2.10) -> at most one side opens
    d_one = decide(Snapshot(**(base | {"daily_budget_left": 1.50})), SPY_STRAT_CFG)
    assert (d_one.bid is not None) ^ (d_one.ask is not None)

    # Budget $0.50 covers neither side -> neither opens
    d_none = decide(Snapshot(**(base | {"daily_budget_left": 0.50})), SPY_STRAT_CFG)
    assert d_none == Desired()

    # Budget $3.00 covers both sides -> both open
    d_both = decide(Snapshot(**(base | {"daily_budget_left": 3.00})), SPY_STRAT_CFG)
    assert d_both.bid is not None and d_both.ask is not None


def _spy_core_cfg(**overrides):
    cfg = {
        "maker": {"instance": "spy1", "market": "SPY-USD", "ledger": ":memory:"},
        "quote": {"size_usd": 1000.0, "pos_cap_usd": 1000.0, "t_stale_book_sec": 90.0},
        "lifecycle": {"t_min_rest_sec": 60.0, "min_reprice_bps": 2.0, "n_reject": 3,
                      "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 30.0},
        "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001, "reconcile_tol_hedge": 0.01,
                 "passive_multiplier": 1.0, "hedge_multiplier": 1.0},
        "risk": {**SPY_RISK_CFG, "max_opening_wear_usd": 5.0},
        "loss": {"arcus_maker_fee_bps": 0.0, "arcus_exit_bps": 2.25, "hedge_exit_bps": 0.0},
        "hedge": {"market": "SPY", "slip_bps": 5.0, "push_confirm_sec": 5.0, "unwind_slip_bps": 15.0},
    }
    for k, v in overrides.items():
        cfg[k] = {**cfg[k], **v}
    return cfg


def test_core_reduce_only_daily_budget_recovers_next_taipei_day_and_campaign_disables():
    arcus = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    rh = SimVenue({"SPY": RH_META}, name="lighter-rh")
    win = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),),
                      verified=True, active=True)
    led = Ledger(":memory:")
    t0 = dt.datetime(2026, 11, 25, 23, 50, tzinfo=TAIPEI).timestamp()
    now = t0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    cfg = _spy_core_cfg(risk={"daily_loss_limit_usd": 20.0, "campaign_loss_limit_usd": 40.0})
    core = Core(arcus, rh, led, cfg, clock=lambda: now, decider=decide, order_chain=True,
                boost_window=win, corporate=CorporateWatch.static())
    asyncio.run(core.start())
    asyncio.run(core.step())
    assert len(arcus.open_orders("SPY-USD")) == 2

    # Open 1.0 long, then realize $25 loss via fees -> hits daily ($20) -> REDUCE_ONLY
    arcus.on_trade("SPY-USD", ts=now, px=700.0, notional=700.0 * 1.0, aggressor="sell")
    led.append("fee", ts=now, market="SPY-USD", venue="arcus", amount=25.0)
    now += 1.0
    arcus.now = rh.now = now
    asyncio.run(core.step())
    assert core.gate.level == REDUCE_ONLY and not core.disabled
    # Only verifiable reducing ask (1.0) remains; opening bid cancelled and hedge ran
    orders = arcus.open_orders("SPY-USD")
    assert len(orders) == 1 and orders[0][0].side == "sell" and abs(orders[0][1] - 1.0) < 1e-9
    assert abs(led.inventory("SPY", "lighter-rh") + 1.0) < 1e-9

    # Cross Taipei midnight -> daily loss resets -> recovers to L0, closed buy chain stays shut until exit
    now = dt.datetime(2026, 11, 26, 0, 1, tzinfo=TAIPEI).timestamp()
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    asyncio.run(core.step())
    assert core.gate.level == L0 and len(arcus.open_orders("SPY-USD")) == 1

    # Exit batch by filling resting reducing ask 1.0 -> flat -> both sides reopen on next step
    arcus.on_trade("SPY-USD", ts=now, px=700.1, notional=700.1 * 1.0, aggressor="buy")
    now += 1.0
    arcus.now = rh.now = now
    asyncio.run(core.step())
    assert abs(led.inventory("SPY-USD", "arcus")) < 1e-9
    assert abs(led.inventory("SPY", "lighter-rh")) < 1e-9
    assert len(arcus.open_orders("SPY-USD")) == 2

    # Realize another $20 loss -> total campaign loss $45 >= $40 -> L2 + disabled
    led.append("fee", ts=now, market="SPY-USD", venue="arcus", amount=20.0)
    now += 1.0
    arcus.now = rh.now = now
    asyncio.run(core.step())
    assert core.gate.level == L2 and core.disabled and arcus.open_orders("SPY-USD") == []

    # Crossing another Taipei midnight does NOT clear campaign L2; restart requires ack_risk
    now = dt.datetime(2026, 11, 27, 0, 1, tzinfo=TAIPEI).timestamp()
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    asyncio.run(core.step())
    assert core.gate.level == L2 and core.disabled

    restarted = Core(arcus, rh, led, cfg, clock=lambda: now, decider=decide, order_chain=True,
                     boost_window=win, corporate=CorporateWatch.static())
    with pytest.raises(StartupError, match="unacknowledged"):
        asyncio.run(restarted.start())


def test_core_halt_blocks_hedges_allows_manual_cancel_and_uses_multipliers_and_per_venue_tol():
    arcus = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    rh = SimVenue({"SPY": RH_META}, name="lighter-rh")
    win = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),),
                      verified=True, active=True)
    led = Ledger(":memory:")
    now = 100.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    cfg = _spy_core_cfg(core={"passive_multiplier": 2.0, "hedge_multiplier": 1.0,
                              "reconcile_tol": 0.001, "reconcile_tol_hedge": 0.01})
    core = Core(arcus, rh, led, cfg, clock=lambda: now, decider=decide, order_chain=True,
                boost_window=win, corporate=CorporateWatch.static())
    asyncio.run(core.start())
    asyncio.run(core.step())

    # 0.5 Arcus fill * m_A (2.0) / m_L (1.0) -> -1.0 RH hedge
    arcus.on_trade("SPY-USD", ts=now, px=700.0, notional=700.0 * 0.5, aggressor="sell")
    now += 1.0
    arcus.now = rh.now = now
    asyncio.run(core.step())
    assert abs(led.inventory("SPY", "lighter-rh") + 1.0) < 1e-9

    # 0.005 RH deviation tolerated (<= 0.01), while 0.005 Arcus deviation adjusts after 2 checks (> 0.001)
    rh.inject_position("SPY", 0.005)
    arcus.inject_position("SPY-USD", 0.005)
    for dt_s in (30.0, 60.0):
        now += dt_s
        arcus.now = rh.now = now
        arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
        rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
        asyncio.run(core.step())
    adjs = led.events("reconcile_adjust")
    assert [a["venue"] for a in adjs] == ["arcus"]

    # HALT blocks step() hedges, but manual_cancel_all still works
    asyncio.run(arcus.place(OrderRequest("extra1", "SPY-USD", "buy", 699.0, 0.1)))
    arcus.liquidating = True
    now += 1.0
    arcus.now = rh.now = now
    asyncio.run(core.step())
    assert core.gate.level == HALT and arcus.open_orders("SPY-USD") == []
    asyncio.run(arcus.place(OrderRequest("extra2", "SPY-USD", "buy", 699.0, 0.1)))
    assert len(arcus.open_orders("SPY-USD")) == 1
    assert asyncio.run(core.manual_cancel_all("operator"))
    assert arcus.open_orders("SPY-USD") == []


def test_core_hold_expiry_taker_unwind_mixed_partial_fill_and_unknown_l2():
    # 1. Hold expiry cancels post-only quotes and executes Arcus taker IOC without thrashing
    arcus = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    rh = SimVenue({"SPY": RH_META}, name="lighter-rh")
    win = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),),
                      verified=True, active=True)
    led = Ledger(":memory:")
    now = 100.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    cfg = _spy_core_cfg(risk={"max_batch_hold_sec": 60.0}, lifecycle={"t_min_rest_sec": 1.0})
    core = Core(arcus, rh, led, cfg, clock=lambda: now, decider=decide, order_chain=True,
                boost_window=win, corporate=CorporateWatch.static())
    asyncio.run(core.start())
    asyncio.run(core.step())
    # Partial fill of 0.5 on buy at t=100; at t=102 ask rises to 700.5 -> cancels ask & places mixed sell (0.5 + 1.427 = 1.927)
    arcus.on_trade("SPY-USD", ts=now, px=700.0, notional=700.0 * 0.5, aggressor="sell")
    now = arcus.now = rh.now = 102.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.5, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.5, notional=1e6, ts=now)
    asyncio.run(core.step())
    sell_rem = [left for r, left in arcus.open_orders("SPY-USD") if r.side == "sell"]
    assert sell_rem and abs(sell_rem[0] - 1.927) < 0.01

    # Partial fill 0.2 on mixed sell -> close_qty=0.3, open_filled=0.0 -> reprice at ask 700.2 places 0.3 + 1.428 = 1.728
    arcus.on_trade("SPY-USD", ts=now, px=700.5, notional=700.5 * 0.2, aggressor="buy")
    now = arcus.now = rh.now = 104.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.2, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.2, notional=1e6, ts=now)
    asyncio.run(core.step())
    sell_rem2 = [left for r, left in arcus.open_orders("SPY-USD") if r.side == "sell"]
    assert sell_rem2 and abs(sell_rem2[0] - 1.728) < 0.01  # never double-counted close_qty

    # Fill 0.4 on mixed sell -> pos=-0.1 (0.3 closed + 0.1 open_filled) -> reprice at ask 700.5 caps sell to 1.327
    arcus.on_trade("SPY-USD", ts=now, px=700.2, notional=700.2 * 0.4, aggressor="buy")
    now = arcus.now = rh.now = 106.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.5, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.5, notional=1e6, ts=now)
    asyncio.run(core.step())
    sell_rem3 = [left for r, left in arcus.open_orders("SPY-USD") if r.side == "sell"]
    assert sell_rem3 and abs(sell_rem3[0] - 1.327) < 0.01

    # Advance past max_batch_hold_sec=60s -> cancels resting quotes and flattens via taker IOC
    now = arcus.now = rh.now = 170.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    asyncio.run(core.step())
    assert core.gate.hold_expired
    assert arcus.open_orders("SPY-USD") == []
    assert abs(led.inventory("SPY-USD", "arcus")) < 1e-9
    assert abs(led.inventory("SPY", "lighter-rh")) < 1e-9

    # 2. Persistent Arcus UNKNOWN past 30s -> REDUCE_ONLY, past 300s (even after LOST) -> L2
    arcus2 = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    rh2 = SimVenue({"SPY": RH_META}, name="lighter-rh")
    led2 = Ledger(":memory:")
    t2 = 100.0
    arcus2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    rh2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    arcus2.inject_unknown(executed=False)
    c2 = Core(arcus2, rh2, led2, _spy_core_cfg(), clock=lambda: t2, decider=decide,
              order_chain=True, boost_window=win, corporate=CorporateWatch.static())
    asyncio.run(c2.start())
    asyncio.run(c2.step())  # places unknown buy at t=100
    t2 = arcus2.now = rh2.now = 131.0
    arcus2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    rh2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    asyncio.run(c2.step())
    assert any(e["trigger"] == "arcus_unknown_ro" for e in led2.events("risk_level"))
    # Even if no new unknown occurs, if unresolved keeps aging past 300s without clean reconcile:
    c2.lifecycle._unknown_since = 100.0
    arcus2.inject_position("SPY-USD", 0.5)  # prevent clean reconcile while unresolved
    t2 = arcus2.now = rh2.now = 405.0
    arcus2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    rh2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    asyncio.run(c2.step())
    assert any(e["trigger"] == "arcus_unknown_l2" and e["level"] == "L2"
               for e in led2.events("risk_level"))






@pytest.mark.parametrize("key", ["max_opening_wear_usd", "max_batch_hold_sec", "min_reprice_bps",
                                 "t_min_rest_sec", "vol_1m_bps", "basis_dev_bps"])
@pytest.mark.parametrize("bad", [None, "drop", 0.0, float("nan")])
def test_any_sampled_param_empty_blocks_opening_but_keeps_close(key, bad):
    ab = _book({100.0: 20.0}, {100.1: 20.0})
    bv_long = BatchView("buy", 1.0, 1.0, 1.0, 90.0, "b1", 0.0, 0.0, 0.0, 0.0, True, False)
    snap = Snapshot(
        book=ab, meta=SPY_META, now=100.0, position=1.0, batch_view=bv_long,
        hedge_book=_book({100.0: 20.0}, {100.1: 20.0}), hedge_meta=RH_META, risk_level=L0,
        daily_budget_left=20.0, campaign_budget_left=150.0, boost_window_open=True,
    )
    assert decide(snap, SPY_STRAT_CFG).ask.open_qty > 0
    cfg = {k: v for k, v in SPY_STRAT_CFG.items() if k != key}
    if bad != "drop":
        cfg[key] = bad
    assert decide(snap, cfg) == Desired(
        ask=Quote(100.1, 1.0, reduce_only=False, is_reducing=True, open_qty=0.0),
    )


def test_core_strategy_cfg_carries_all_sampled_params():
    venue, hedge = SimVenue({"SPY-USD": SPY_META}), SimVenue({"SPY": RH_META}, name="lighter-rh")
    core = Core(venue, hedge, Ledger(":memory:"), _spy_core_cfg(), clock=lambda: 0.0,
                decider=decide, order_chain=True, reduce_only_mode=True)
    got = core._strategy_cfg()
    assert (got["min_reprice_bps"], got["t_min_rest_sec"], got["vol_1m_bps"],
            got["basis_dev_bps"], got["max_batch_hold_sec"]) == (2.0, 60.0, 24.0, 10.0, 900.0)


def test_core_spy_alerts_daily_budget_and_reconcile_but_skips_l1_vol_and_zero_hedge_lost():
    arcus = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    rh = SimVenue({"SPY": RH_META}, name="lighter-rh")
    win = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),),
                      verified=True, active=True)
    led = Ledger(":memory:")
    now = 1000.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    alerts = []

    async def send(msg: str) -> None:
        alerts.append(msg)

    cfg = _spy_core_cfg(risk={"daily_loss_limit_usd": 20.0, "campaign_loss_limit_usd": 150.0})
    core = Core(arcus, rh, led, cfg, clock=lambda: now, alert=send,
                decider=decide, order_chain=True, boost_window=win,
                corporate=CorporateWatch.static())
    asyncio.run(core.start())
    asyncio.run(core.step())
    assert alerts == []

    # 1. L1 (stale_book) and REDUCE_ONLY vol do NOT push Telegram alerts
    now += 10.0
    arcus.now = rh.now = now
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    # arcus book untouched -> stale_book (>5s) -> L1
    asyncio.run(core.step())
    assert alerts == []

    # Recover stale_book (cool 60s), then jump mid +30 bps -> vol REDUCE_ONLY, still no Telegram alert
    now += 65.0
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    asyncio.run(core.step())
    now += 1.0
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=702.2, ask=702.3, notional=1e6, ts=now)
    rh.set_top("SPY", bid=702.2, ask=702.3, notional=1e6, ts=now)
    asyncio.run(core.step())
    assert any(e["trigger"] == "vol" and e["active"] for e in led.events("risk_level"))
    assert alerts == []

    # 2. Daily budget exhausted (REDUCE_ONLY weekly_loss) DOES push Telegram alert
    led.append("fee", ts=now, market="SPY-USD", venue="arcus", amount=25.0)
    now += 1.0
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=702.2, ask=702.3, notional=1e6, ts=now)
    rh.set_top("SPY", bid=702.2, ask=702.3, notional=1e6, ts=now)
    asyncio.run(core.step())
    assert len(alerts) == 1 and "weekly_loss" in alerts[0]

    # 3. Periodic reconcile mismatch DOES push Telegram alert
    alerts.clear()
    arcus.inject_position("SPY-USD", 0.1)
    now += 31.0
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=702.2, ask=702.3, notional=1e6, ts=now)
    rh.set_top("SPY", bid=702.2, ask=702.3, notional=1e6, ts=now)
    asyncio.run(core.step())  # first sighting
    assert alerts == []
    now += 31.0
    arcus.now = rh.now = now
    arcus.set_top("SPY-USD", bid=702.2, ask=702.3, notional=1e6, ts=now)
    rh.set_top("SPY", bid=702.2, ask=702.3, notional=1e6, ts=now)
    asyncio.run(core.step())  # second sighting -> periodic_reconcile + Telegram alert
    assert len(alerts) == 1 and "reconcile" in alerts[0].lower()

    # 4. Zero-deviation hedge_lost does NOT alert, non-zero hedge_lost DOES alert
    alerts.clear()
    led2 = Ledger(":memory:")
    a2 = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    r2 = SimVenue({"SPY": RH_META}, name="lighter-rh")
    t2 = 100.0
    a2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    r2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    alerts2 = []

    async def send2(msg: str) -> None:
        alerts2.append(msg)

    c2 = Core(a2, r2, led2, _spy_core_cfg(hedge={"unknown_settle_sec": 5.0}),
              clock=lambda: t2, alert=send2, decider=decide, order_chain=True,
              boost_window=win, corporate=CorporateWatch.static())
    asyncio.run(c2.start())
    asyncio.run(c2.step())
    # First: fill Arcus buy 0.5, RH IOC goes LOST with 0 deviation
    r2.inject_unknown(executed=False)
    a2.on_trade("SPY-USD", ts=t2, px=700.0, notional=700.0 * 0.5, aggressor="sell")
    t2 = a2.now = r2.now = 101.0
    asyncio.run(c2.step())
    t2 = a2.now = r2.now = 106.0
    a2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    r2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    asyncio.run(c2.step())
    assert any(e.get("source") == "hedge_lost" and abs(e["deviation"]) == 0.0
               for e in led2.events("reconcile_adjust"))
    assert alerts2 == []

    # Second: fill another 0.2 on Arcus -> RH IOC goes LOST with hidden -0.2 execution -> alert!
    r2.inject_unknown(executed=False)
    a2.on_trade("SPY-USD", ts=t2, px=700.0, notional=700.0 * 0.2, aggressor="sell")
    t2 = a2.now = r2.now = 107.0
    a2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    r2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    asyncio.run(c2.step())
    r2.inject_position("SPY", -0.2)
    t2 = a2.now = r2.now = 112.0
    a2.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    r2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t2)
    asyncio.run(c2.step())
    assert len(alerts2) == 1 and "reconcile" in alerts2[0].lower()
    assert any(e.get("source") == "hedge_lost" for e in led2.events("alert"))

    # 5. arcus_split reconcile_adjust does NOT emit a reconcile alert (it emits corporate_event L3)
    led3 = Ledger(":memory:")
    a3 = SimVenue({"SPY-USD": SPY_META}, name="arcus")
    r3 = SimVenue({"SPY": RH_META}, name="lighter-rh")
    t3 = 100.0
    a3.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t3)
    r3.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t3)
    alerts3 = []

    async def send3(msg: str) -> None:
        alerts3.append(msg)

    body = {"corporateActions": []}

    async def actions3():
        return body

    async def status3():
        return "active"

    watch3 = CorporateWatch(actions3, status3, market="SPY-USD", holidays=frozenset(),
                            reviewed_ids=frozenset(), refresh_sec=0.0, max_age_sec=300.0)
    c3 = Core(a3, r3, led3, _spy_core_cfg(), clock=lambda: t3, alert=send3,
              decider=decide, order_chain=True, boost_window=win, corporate=watch3)
    asyncio.run(c3.start())
    asyncio.run(c3.step())
    a3.on_trade("SPY-USD", ts=t3, px=700.0, notional=700.0 * 1.0, aggressor="sell")
    t3 = a3.now = r3.now = 101.0
    a3.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=t3)
    r3.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t3)
    asyncio.run(c3.step())
    body = {"corporateActions": [{
        "id": "ca-split", "marketDisplayName": "SPY-USD", "type": "SPLIT",
        "status": "APPLIED", "version": 1, "exDate": "2026-11-26",
        "effectiveTime": "2026-11-26T01:05:00Z", "splitTime": "1970-01-01T00:02:00Z",
        "ratioNumerator": 2, "ratioDenominator": 1,
    }]}
    a3.inject_position("SPY-USD", 1.0)
    t3 = a3.now = r3.now = 125.0
    a3.set_top("SPY-USD", bid=350.0, ask=350.1, notional=1e6, ts=t3)
    r3.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=t3)
    asyncio.run(c3.step())
    assert any("L3" in a and "corporate_event" in a for a in alerts3)
    assert not any("reconcile" in a.lower() for a in alerts3)
    assert any(e.get("source") == "arcus_split" for e in led3.events("reconcile_adjust"))

    # 6. Ondo mode (reduce_only_mode=False) preserves original behavior: periodic_reconcile does NOT push Telegram
    ondo_alerts = []

    async def send_ondo(msg: str) -> None:
        ondo_alerts.append(msg)

    ondo = SimVenue({"SNDK-USD.P": SPY_META}, name="ondo")
    l_main = SimVenue({"SNDK": RH_META}, name="lighter")
    t4 = 100.0
    ondo.set_top("SNDK-USD.P", bid=700.0, ask=700.1, notional=1e6, ts=t4)
    l_main.set_top("SNDK", bid=700.0, ask=700.1, notional=1e6, ts=t4)
    ondo_cfg = {
        "maker": {"instance": "ondo1", "market": "SNDK-USD.P", "ledger": ":memory:"},
        "quote": {"size_usd": 1000.0, "pos_cap_usd": 2000.0, "d_target_bps": 3.0,
                  "d_cap_bps": 4.5, "d_min_bps": 2.0, "d_max_bps": 4.0,
                  "ahead_depth_min_usd": 1000.0, "t_stale_book_sec": 90.0},
        "lifecycle": {"t_min_rest_sec": 5.0, "min_reprice_bps": 0.5, "n_reject": 3,
                      "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 30.0},
        "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001},
        "risk": {"t_cool_sec": 60.0, "ondo_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0,
                 "n_err": 3, "unhedged_alarm_usd": 500.0, "t_hedge_timeout_sec": 10.0,
                 "vol_1m_bps": 50.0, "vol_cool_sec": 300.0, "basis_dev_bps": 40.0,
                 "basis_window_sec": 3600.0, "basis_cool_sec": 300.0, "margin_l2": 0.6,
                 "t_force_sec": 300.0, "weekly_loss_usd": 40.0, "total_loss_usd": 300.0},
        "loss": {"ondo_exit_bps": 15.0, "hedge_exit_bps": 5.0},
        "hedge": {"market": "SNDK", "slip_bps": 5.0, "push_confirm_sec": 10.0, "unwind_slip_bps": 10.0},
    }
    c_ondo = Core(ondo, l_main, Ledger(":memory:"), ondo_cfg, clock=lambda: t4, alert=send_ondo)
    asyncio.run(c_ondo.start())
    ondo.inject_position("SNDK-USD.P", 0.1)
    for dt_s in (0.0, 31.0, 62.0):
        t4 = ondo.now = l_main.now = 100.0 + dt_s
        ondo.set_top("SNDK-USD.P", bid=700.0, ask=700.1, notional=1e6, ts=t4)
        l_main.set_top("SNDK", bid=700.0, ask=700.1, notional=1e6, ts=t4)
        asyncio.run(c_ondo.step())
    assert ondo_alerts == []
