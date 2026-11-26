"""RH hedge executor (ticket 05): LOST-first reconcile, non-chasing partial fills, dynamic reduce-only, rate budget, RH env."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any, Dict, List

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.core import Core  # noqa: E402
from entropy_arb.maker.corporate import CorporateWatch  # noqa: E402
from entropy_arb.maker.hedge import Hedger  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.ratelimit import RateLimitedVenue  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.strategy_spy import decide  # noqa: E402
from entropy_arb.maker.venue import MarketMeta, OrderRequest, VenueError  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue, RH_STANDARD_ORDERS_PER_MIN  # noqa: E402
from entropy_arb.maker.window import BoostSession, BoostWindow  # noqa: E402

ARCUS_META = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
RH_META = MarketMeta(qty_step=0.01, min_notional=10.0, price_tick=0.01, min_qty=0.01)


def _setup_hedger(bid: float = 700.0, ask: float = 700.1, notional: float = 1e6):
    sim = SimVenue({"SPY": RH_META}, name="lighter-rh")
    sim.set_top("SPY", bid=bid, ask=ask, notional=notional, ts=0.0)
    led = Ledger(":memory:")
    h = Hedger(
        sim, led, "SPY", "spy1", clock=lambda: sim.now, slip_bps=5.0,
        unknown_window_sec=5.0, reconcile_on_lost=True, dynamic_reduce_only=True,
    )
    return sim, led, h


def test_lost_ioc_blocks_sending_until_reconcile_adjust_lands_with_zero_or_hidden_fills():
    # Case A: Hidden execution (venue actually filled -0.5, REST didn't list it) -> reconcile logs deviation=-0.5, NO duplicate IOC
    sim, led, h = _setup_hedger()
    sim.inject_unknown(executed=False)
    asyncio.run(h.step(-0.5))
    assert len(led.events("intent")) == 1 and h.has_unknown

    # Before settle window ends, no resend
    sim.now = 4.0
    sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=4.0)
    asyncio.run(h.step(-0.5))
    assert len(led.events("intent")) == 1 and h.has_unknown

    # At deadline=5.0, simulate position() failing twice + hidden position -0.5 on venue
    sim.inject_position("SPY", -0.5)
    orig_pos = sim.position
    fail_left = [2]

    async def flaky_pos(market: str) -> float:
        if fail_left[0] > 0:
            fail_left[0] -= 1
            raise VenueError("rh position unavailable")
        return await orig_pos(market)

    sim.position = flaky_pos  # type: ignore[method-assign]
    sim.now = 5.0
    sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=5.0)
    asyncio.run(h.step(-0.5))
    finals = led.events("order_final")
    assert len(finals) == 1 and finals[0]["state"] == "lost"
    assert led.events("reconcile_adjust") == []
    assert h.has_unknown  # STILL blocked waiting for reconcile!
    assert len(led.events("intent")) == 1

    # Another step while position() keeps failing still sends zero replacement orders
    sim.now = 6.0
    asyncio.run(h.step(-0.5))
    assert len(led.events("intent")) == 1 and led.events("reconcile_adjust") == []

    # Position call finally succeeds -> writes traceable reconcile_adjust; NO duplicate IOC needed
    sim.now = 7.0
    asyncio.run(h.step(-0.5))
    assert not h.has_unknown
    (adj,) = led.events("reconcile_adjust")
    assert (adj["source"], adj["ts"], adj["coid"], adj["booked"], adj["venue_position"], adj["deviation"]) == (
        "hedge_lost", 7.0, finals[0]["coid"], 0.0, -0.5, -0.5
    )
    assert len(led.events("intent")) == 1 and abs(led.inventory("SPY", "lighter-rh") + 0.5) < 1e-9

    # Case B: Partial hidden fill (-0.2) -> reconcile writes deviation=-0.2 BEFORE replacement IOC of remaining -0.3
    sim2, led2, h2 = _setup_hedger()
    sim2.inject_unknown(executed=False)
    asyncio.run(h2.step(-0.5))
    sim2.inject_position("SPY", -0.2)
    sim2.now = 5.0
    sim2.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=5.0)
    asyncio.run(h2.step(-0.5))
    (adj2,) = led2.events("reconcile_adjust")
    intents2 = led2.events("intent")
    assert adj2["source"] == "hedge_lost" and abs(adj2["deviation"] + 0.2) < 1e-9
    assert len(intents2) == 2 and intents2[1]["seq"] > adj2["seq"]
    assert abs(intents2[1]["qty"] - 0.3) < 1e-9
    assert abs(led2.inventory("SPY", "lighter-rh") + 0.5) < 1e-9

    # Case C: Zero hidden execution (0.0) -> reconcile_adjust(deviation=0.0) still lands strictly BEFORE replacement -0.5
    sim3, led3, h3 = _setup_hedger()
    sim3.inject_unknown(executed=False)
    asyncio.run(h3.step(-0.5))
    sim3.now = 5.0
    sim3.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=5.0)
    asyncio.run(h3.step(-0.5))
    (adj3,) = led3.events("reconcile_adjust")
    intents3 = led3.events("intent")
    assert adj3["source"] == "hedge_lost" and adj3["deviation"] == 0.0
    assert len(intents3) == 2 and intents3[1]["seq"] > adj3["seq"]
    assert abs(intents3[1]["qty"] - 0.5) < 1e-9


def test_partial_fill_does_not_chase_and_dynamic_reduce_only_tracks_position():
    # Partial fill waits for fresh RH book before sending remaining diff; dynamic_reduce_only only when reducing
    sim, led, h = _setup_hedger(notional=700.0 * 0.4)  # top bid depth only 0.40 SPY
    asyncio.run(h.step(-1.0))  # open 0 -> -1.0: NOT reduce_only
    intents = led.events("intent")
    assert len(intents) == 1 and intents[0]["reduce_only"] is False and abs(led.inventory("SPY", "lighter-rh") + 0.4) < 1e-9

    # Same book timestamp -> does not chase remaining -0.6
    sim.now = 2.0
    asyncio.run(h.step(-1.0))
    assert len(led.events("intent")) == 1

    # Fresh RH book -> sends remaining -0.60, still increasing short -> reduce_only=False
    sim.now = 3.0
    sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=3.0)
    asyncio.run(h.step(-1.0))
    intents = led.events("intent")
    assert len(intents) == 2 and abs(intents[1]["qty"] - 0.6) < 1e-9 and intents[1]["reduce_only"] is False
    assert abs(led.inventory("SPY", "lighter-rh") + 1.0) < 1e-9

    # Strictly reducing (-1.0 -> -0.3 buys 0.7; -0.3 -> 0.0 buys 0.3) -> reduce_only=True
    asyncio.run(h.step(-0.3))
    asyncio.run(h.step(0.0))
    intents = led.events("intent")
    assert (intents[2]["side"], intents[2]["qty"], intents[2]["reduce_only"]) == ("buy", 0.7, True)
    assert (intents[3]["side"], intents[3]["qty"], intents[3]["reduce_only"]) == ("buy", 0.3, True)

    # Crossing zero (+0.4 when flat 0.0, or -0.3 -> +0.5 buy 0.8) -> reduce_only=False
    asyncio.run(h.step(-0.3))
    asyncio.run(h.step(0.5))
    intents = led.events("intent")
    assert intents[-1]["side"] == "buy" and abs(intents[-1]["qty"] - 0.8) < 1e-9 and intents[-1]["reduce_only"] is False


def test_dynamic_reduce_only_is_symmetric_for_long_position():
    sim, led, h = _setup_hedger()
    asyncio.run(h.step(1.0))
    asyncio.run(h.step(0.4))   # long 1.0 -> 0.4 sells 0.6: reducing
    asyncio.run(h.step(-0.5))  # long 0.4 -> -0.5 sells 0.9: crosses zero
    got = [(i["side"], round(i["qty"], 9), i["reduce_only"]) for i in led.events("intent")]
    assert got == [("buy", 1.0, False), ("sell", 0.6, True), ("sell", 0.9, False)]


def test_rh_env_configuration_and_standard_rate_limit(monkeypatch):
    # Ensure RH config uses LIGHTER_* isolated from LIGHTER_MAIN_*, chain 466324, 60 req/min
    monkeypatch.setenv("LIGHTER_MAIN_ACCOUNT_INDEX", "999")
    monkeypatch.setenv("LIGHTER_MAIN_KEY_INDEX", "1")
    monkeypatch.setenv("LIGHTER_MAIN_API_PRIVATE_KEY", "0xmain")
    env = {
        "LIGHTER_ACCOUNT_INDEX": "47768",
        "LIGHTER_API_KEY_INDEX": "4",
        "LIGHTER_API_PRIVATE_KEY": "0xrh",
    }
    v = LighterHedgeVenue.from_rh_env(object(), "SPY", env=env)
    conf = v.base.conf
    assert v.name == "lighter-rh" and v.market == "SPY"
    assert conf.label == "RH"
    assert conf.orders_per_min == RH_STANDARD_ORDERS_PER_MIN == 60
    assert conf.lighter_profile is not None
    assert conf.lighter_profile.api_url == "https://api.rh.lighter.xyz"
    assert conf.lighter_profile.ws_url == "wss://api.rh.lighter.xyz/stream"
    assert conf.lighter_profile.chain_id == 466324
    assert conf.lighter_creds is not None and conf.lighter_creds.account_index == 47768

    # Optional overrides for RH base URL & chain ID derive plain /stream WS
    custom = LighterHedgeVenue.from_rh_env(
        object(), "SPY",
        env={**env, "LIGHTER_RH_BASE_URL": "https://rh-staging.lighter.xyz", "LIGHTER_RH_CHAIN_ID": "466325"},
    )
    assert custom.base.conf.lighter_profile is not None
    assert custom.base.conf.lighter_profile.api_url == "https://rh-staging.lighter.xyz"
    assert custom.base.conf.lighter_profile.ws_url == "wss://rh-staging.lighter.xyz/stream"
    assert custom.base.conf.lighter_profile.chain_id == 466325

    # Whitespace-only overrides fall back to the recorded RH profile
    blank = LighterHedgeVenue.from_rh_env(
        object(), "SPY", env={**env, "LIGHTER_RH_BASE_URL": " ", "LIGHTER_RH_WS_URL": " ", "LIGHTER_RH_CHAIN_ID": " "},
    )
    assert blank.base.conf.lighter_profile == conf.lighter_profile

    with pytest.raises(RuntimeError, match="orders_per_min"):
        LighterHedgeVenue.from_rh_env(object(), "SPY", env=env, orders_per_min=0)
    with pytest.raises(RuntimeError, match="LIGHTER_RH_CHAIN_ID"):
        LighterHedgeVenue.from_rh_env(object(), "SPY", env={**env, "LIGHTER_RH_CHAIN_ID": "bad"})
    with pytest.raises(RuntimeError, match="chain_id"):
        LighterHedgeVenue.from_rh_env(object(), "SPY", env=env, chain_id=0)


def test_single_hedge_chain_never_exceeds_rate_limit_budget():
    sim = SimVenue({"SPY": RH_META}, name="lighter-rh")
    call_ts: List[float] = []
    orig_place = sim.place
    orig_query = sim.query_order
    orig_fetch = sim.fetch_fills
    orig_pos = sim.position

    async def rec_place(req: OrderRequest) -> str:
        call_ts.append(time.monotonic())
        return await orig_place(req)

    async def rec_query(coid: str):
        call_ts.append(time.monotonic())
        return await orig_query(coid)

    async def rec_fetch(market: str, cursor):
        call_ts.append(time.monotonic())
        return await orig_fetch(market, cursor)

    async def rec_pos(market: str) -> float:
        call_ts.append(time.monotonic())
        return await orig_pos(market)

    sim.place = rec_place  # type: ignore[method-assign]
    sim.query_order = rec_query  # type: ignore[method-assign]
    sim.fetch_fills = rec_fetch  # type: ignore[method-assign]
    sim.position = rec_pos  # type: ignore[method-assign]

    rl_events: List[Dict[str, Any]] = []
    # per_sec=10.0 allows rapid deterministic verification (~0.4s) of burst + token-refill enforcement
    limited = RateLimitedVenue(sim, per_sec=10.0, pause_sec=0.05,
                               log=lambda kind, **d: rl_events.append({"kind": kind, **d}))
    led = Ledger(":memory:")
    h = Hedger(
        limited, led, "SPY", "spy1", clock=lambda: sim.now, slip_bps=5.0,
        unknown_window_sec=5.0, reconcile_on_lost=True, dynamic_reduce_only=True,
    )

    async def run_chain() -> None:
        # 1. Partial fill + LOST IOC + reconcile + replacement across 12 rate-budgeted venue calls
        sim.set_top("SPY", bid=700.0, ask=700.1, notional=700.0 * 0.4, ts=1.0)
        await h.step(-1.0)  # fills 0.4
        sim.now = 2.0
        sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=2.0)
        sim.inject_unknown(executed=False)
        await h.step(-1.0)  # remaining -0.6 -> UNKNOWN
        sim.now = 7.0
        sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=7.0)
        await h.step(-1.0)  # settles LOST -> reconcile_adjust -> sends replacement -0.6
        # 2. Injected 429 triggers RateLimitedVenue pause without spinning
        sim.inject_rate_limit(1)
        sim.now = 8.0
        sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=8.0)
        await h.step(-1.5)
        assert len(rl_events) == 1
        sim.now = 9.0
        sim.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=9.0)
        await h.step(-1.5)

    t_start = time.monotonic()
    asyncio.run(run_chain())
    elapsed = max(0.0, call_ts[-1] - t_start)
    # Token bucket starts with burst=per_sec=10 and refills at per_sec=10/s
    max_allowed = 10.0 + elapsed * 10.0 + 1.0
    assert len(call_ts) > 10  # burst alone wouldn't suffice -> throttling definitely engaged
    assert len(call_ts) <= max_allowed
    assert abs(led.inventory("SPY", "lighter-rh") + 1.5) < 1e-9


def test_core_spy_uses_hedge_unknown_settle_sec_and_reconciles_on_lost():
    arcus = SimVenue({"SPY-USD": ARCUS_META}, name="arcus")
    rh = SimVenue({"SPY": RH_META}, name="lighter-rh")
    win = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),),
                      verified=True, active=True)
    led = Ledger(":memory:")
    now = 100.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    cfg = {
        "maker": {"instance": "spy1", "market": "SPY-USD", "ledger": ":memory:"},
        "quote": {"size_usd": 1000.0, "pos_cap_usd": 1000.0, "t_stale_book_sec": 90.0},
        "lifecycle": {"t_min_rest_sec": 60.0, "min_reprice_bps": 2.0, "n_reject": 3,
                      "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 30.0},
        "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001, "reconcile_tol_hedge": 0.01,
                 "passive_multiplier": 2.0, "hedge_multiplier": 1.0},
        "risk": {
            "t_cool_sec": 60.0, "arcus_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0, "n_err": 3,
            "unhedged_alarm_usd": 500.0, "t_hedge_timeout_sec": 10.0, "vol_1m_bps": 24.0, "vol_cool_sec": 300.0,
            "basis_dev_bps": 10.0, "basis_window_sec": 3600.0, "basis_cool_sec": 300.0, "margin_l2": 0.6,
            "t_force_sec": 120.0, "daily_loss_limit_usd": 20.0, "campaign_loss_limit_usd": 150.0,
            "max_opening_wear_usd": 5.0, "max_batch_hold_sec": 900.0,
        },
        "loss": {"arcus_maker_fee_bps": 0.0, "arcus_exit_bps": 2.25, "hedge_exit_bps": 0.0},
        "hedge": {"market": "SPY", "slip_bps": 5.0, "push_confirm_sec": 5.0,
                  "unknown_settle_sec": 5.0, "unwind_slip_bps": 15.0},
    }
    core = Core(arcus, rh, led, cfg, clock=lambda: now, decider=decide, order_chain=True, boost_window=win, corporate=CorporateWatch.static())
    assert core.hedger.unknown_window_sec == 5.0
    assert core.hedger.reconcile_on_lost and core.hedger.dynamic_reduce_only
    asyncio.run(core.start())
    asyncio.run(core.step())

    # Arcus fills 0.5 buy -> m_A/m_L = 2.0 -> RH target -1.0; inject LOST on RH
    rh.inject_unknown(executed=False)
    arcus.on_trade("SPY-USD", ts=now, px=700.0, notional=700.0 * 0.5, aggressor="sell")
    now = arcus.now = rh.now = 101.0
    asyncio.run(core.step())
    assert core.hedger.has_unknown

    # Advance 5s (hedge unknown_settle_sec, before this fixture's 30s Arcus unknown_window_sec) -> settles LOST + reconciles + sends -1.0
    now = arcus.now = rh.now = 106.0
    arcus.set_top("SPY-USD", bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=now)
    asyncio.run(core.step())
    assert any(e.get("source") == "hedge_lost" for e in led.events("reconcile_adjust"))
    assert abs(led.inventory("SPY", "lighter-rh") + 1.0) < 1e-9


def test_rh_account_limits_equity_and_market_imf_probes():
    env = {
        "LIGHTER_ACCOUNT_INDEX": "47768",
        "LIGHTER_API_KEY_INDEX": "4",
        "LIGHTER_API_PRIVATE_KEY": "0xrh",
    }
    v = LighterHedgeVenue.from_rh_env(object(), "SPY", env=env)
    v.base.market_id = 26

    class _FakeSigner:
        def create_auth_token_with_expiry(self):
            return "tok", None

    v.base.signer = _FakeSigner()
    details = {
        "order_book_details": [{
            "symbol": "SPY", "market_id": 26, "status": "active", "is_frozen": False,
            "multiplier": "1.0", "default_initial_margin_fraction": 5000,
            "min_initial_margin_fraction": 200,
            "market_config": {"force_reduce_only": False},
        }]
    }
    acct_state = {
        "code": 200,
        "accounts": [{
            "total_asset_value": "1010.5", "available_balance": "900.0",
            "positions": [],
        }],
    }
    limits = {"code": 200, "user_tier": "standard", "volume_quota_remaining": "950"}

    async def fake_get(path, params=None, headers=None):
        if path == "/api/v1/accountLimits":
            assert headers == {"Authorization": "tok"}
            return limits
        if path == "/api/v1/orderBookDetails":
            return details
        if path == "/api/v1/account":
            return acct_state
        raise AssertionError(f"unexpected path {path}")

    v.base._get = fake_get  # type: ignore[method-assign]

    assert asyncio.run(v.account_limits())["volume_quota_remaining"] == "950"
    assert asyncio.run(v.equity()) == (1010.5, 900.0)
    imf_default, det = asyncio.run(v.market_imf())
    assert abs(imf_default - 0.50) < 1e-9 and det["market_id"] == 26

    # Position entry with explicit 20.00% IMF (5x leverage) overrides the 50% default
    acct_state["accounts"][0]["positions"] = [{
        "market_id": 26, "symbol": "SPY", "initial_margin_fraction": "20.00",
        "margin_set_flag": 1, "position": "0.0000",
    }]
    imf_5x, _ = asyncio.run(v.market_imf())
    assert abs(imf_5x - 0.20) < 1e-9
