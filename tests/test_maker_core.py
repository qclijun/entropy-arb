"""Core: runtime reconciliation against venue positions, and the startup sequence."""
import asyncio
import datetime
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.core import Core, StartupError  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import Fill, MarketMeta  # noqa: E402
from entropy_arb.maker.window import Weekend  # noqa: E402

M, H = "SNDK-USD.P", "SNDK"
CFG = {
    "maker": {"instance": "t1", "market": M, "ledger": ":memory:"},
    "quote": {"size_usd": 100.0, "pos_cap_usd": 1000.0, "d_target_bps": 3.0, "d_cap_bps": 4.5,
              "d_min_bps": 2.0, "d_max_bps": 4.0, "ahead_depth_min_usd": 1000.0,
              "t_stale_book_sec": 1e9},
    "lifecycle": {"t_min_rest_sec": 5.0, "min_reprice_bps": 0.5, "n_reject": 3,
                  "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 10.0},
    "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001},
    "hedge": {"market": H, "slip_bps": 5.0, "push_confirm_sec": 10.0,
              "unwind_slip_bps": 10.0},
    "risk": {"t_cool_sec": 60.0, "ondo_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0, "n_err": 3,
             "unhedged_alarm_usd": 1000.0, "t_hedge_timeout_sec": 10.0, "vol_1m_bps": 50.0,
             "vol_cool_sec": 300.0, "basis_dev_bps": 40.0, "basis_window_sec": 3600.0,
             "basis_cool_sec": 300.0, "margin_l2": 0.6, "t_force_sec": 300.0,
             "weekly_loss_usd": 1e9, "total_loss_usd": 1e9},
    "loss": {"ondo_exit_bps": 0.0, "hedge_exit_bps": 0.0},
    "window": {"start_offset_sec": 300.0},
}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")
DEPTH = {"market": "SNDK", "mid": "1000", "spread_bps": "2"} | {
    f"{s}_{b}": "50000" if b == "1_2" else "0" for s in ("bid", "ask") for b in BINS}


class World:
    def __init__(self, cfg=CFG, weekend=None):
        self.cfg, self.weekend = cfg, weekend
        self.alerts = []
        self.ondo = SimVenue({M: MarketMeta(0.001, 10.0, 0.01)}, name="ondo")
        self.lighter = SimVenue({H: MarketMeta(0.0001, 10.0, 0.01, 0.0035)}, name="lighter")
        self.ondo.set_depth(M, DEPTH, ts=0.0)
        self.lighter.set_top(H, bid=999.9, ask=1000.1, notional=1e6, ts=0.0)
        self.ledger = Ledger(":memory:")
        self.core = self.new_core()
        asyncio.run(self.core.start())

    def new_core(self):
        async def alert(text):
            self.alerts.append(text)
        return Core(self.ondo, self.lighter, self.ledger, self.cfg, clock=lambda: self.ondo.now,
                    alert=alert, weekend=self.weekend)

    def step(self, ts, depth=True, hedge_notional=1e6, ondo_depth=DEPTH):
        self.ondo.now = self.lighter.now = ts
        if depth:  # fresh books on both venues
            self.ondo.set_depth(M, ondo_depth, ts=ts)
            self.lighter.set_top(H, bid=999.9, ask=1000.1, notional=hedge_notional, ts=ts)
        asyncio.run(self.core.step())

    def risk(self):
        return [(e["trigger"], e["level"], e["active"]) for e in self.ledger.events("risk_level")]

    def fill_our_bid(self, ts):
        self.ondo.on_trade(M, ts=ts, px=999.0, notional=1e6, aggressor="sell")

    def booked(self, venue, market):
        return round(self.ledger.inventory(market, venue), 6)

    def held(self, sim, market):
        return round(asyncio.run(sim.position(market)), 6)


def test_persistent_ondo_deviation_is_adjusted_cancels_quotes_and_rehedges():
    w = World()
    w.step(0.0)
    assert len(w.ondo.open_orders(M)) == 2
    w.ondo.inject_position(M, 0.5)                   # a fill REST will never report
    w.step(30.0)                                     # first sighting: only suspected
    assert w.ledger.events("reconcile_adjust") == [] and w.booked("lighter", H) == 0.0
    w.step(60.0)                                     # still there: adjust, alert, rehedge
    (adj,) = w.ledger.events("reconcile_adjust")
    assert (adj["venue"], adj["side"], round(adj["qty"], 6)) == ("ondo", "buy", 0.5)
    assert w.ledger.events("alert") and w.ondo.open_orders(M) == []
    assert w.booked("ondo", M) == 0.5 and w.booked("lighter", H) == -0.5
    w.step(61.0)
    assert len(w.ondo.open_orders(M)) == 2           # quoting resumes


def test_hedge_venue_deviation_is_adjusted_and_rehedged():
    w = World()
    w.step(0.0)
    w.lighter.inject_position(H, -0.2)
    w.step(30.0)
    w.step(60.0)
    assert w.booked("lighter", H) == 0.0 and w.held(w.lighter, H) == 0.0  # bought 0.2 back


def test_deviation_that_clears_before_the_second_check_is_not_adjusted():
    w = World()
    w.step(0.0)
    w.ondo.inject_position(M, 0.5)
    w.step(30.0)
    w.ondo.inject_position(M, -0.5)
    w.step(60.0)
    w.step(90.0)
    assert w.ledger.events("reconcile_adjust") == []


def test_restart_cancels_leftovers_backfills_fills_and_reconciles():
    w = World()
    w.step(0.0)
    w.ondo.on_trade(M, ts=5.0, px=999.0, notional=1e6, aggressor="sell")  # fills our bid
    # crash: the fill is never pulled, our ask is still resting
    w.core = w.new_core()
    asyncio.run(w.core.start())
    assert w.ondo.open_orders(M) == []
    assert w.booked("ondo", M) == w.held(w.ondo, M) == 0.1
    assert [e["kind"] for e in w.ledger.events() if e["kind"].startswith("startup")] == ["startup_ok"] * 2
    w.step(6.0)
    assert w.booked("lighter", H) == -0.1           # first step hedges the backfilled fill


def test_restart_is_refused_when_ledger_and_venue_disagree():
    w = World()
    w.step(0.0)
    w.lighter.inject_position(H, 0.3)
    w.core = w.new_core()
    with pytest.raises(StartupError):
        asyncio.run(w.core.start())
    assert w.ledger.events("startup_refused")
    with pytest.raises(StartupError):              # no quoting after a refused start
        w.step(1.0)
    assert w.risk() == [("startup_reconcile", "HALT", True)] and "HALT" in w.alerts[-1]


def test_restart_resumes_the_fill_cursor_from_the_ledger():
    w = World()
    w.step(0.0)
    w.ondo.on_trade(M, ts=5.0, px=999.0, notional=1e6, aggressor="sell")
    w.step(5.0)
    fills_before = len(w.ledger.events("fill"))
    w.core = w.new_core()
    pulled = []
    real = w.ondo.fetch_fills

    async def spy(market, cursor):
        out = await real(market, cursor)
        pulled.extend(out[0])
        return out

    w.ondo.fetch_fills = spy
    asyncio.run(w.core.start())
    assert pulled == [] and len(w.ledger.events("fill")) == fills_before


STALE5 = {**CFG, "quote": {**CFG["quote"], "t_stale_book_sec": 5.0}}


def test_l1_stale_book_pauses_quotes_keeps_hedging_and_cools_down():
    w = World(STALE5)
    w.step(0.0)
    w.fill_our_bid(8.0)
    w.lighter.set_top(H, bid=999.9, ask=1000.1, notional=1e6, ts=8.0)
    w.step(10.0, depth=False)                     # Ondo book 10 s old
    assert w.risk() == [("stale_book", "L1", True)]
    (ev,) = w.ledger.events("risk_level")
    assert ev["value"] == 10.0 and ev["threshold"] == 5.0
    assert w.ondo.open_orders(M) == [] and w.booked("lighter", H) == -0.1   # still hedged
    assert len(w.alerts) == 1 and "[L1]" in w.alerts[0] and "stale_book" in w.alerts[0]
    w.step(11.0)
    w.step(70.0)
    assert w.ondo.open_orders(M) == []            # 59 s clean < T_cool
    w.step(72.0)
    assert w.risk()[-1] == ("stale_book", "L1", False) and len(w.ondo.open_orders(M)) == 2
    w.step(90.0, depth=False)                     # flaps again 82 s after the push
    assert w.risk()[-1] == ("stale_book", "L1", True) and len(w.alerts) == 1   # throttled


def test_l2_cancels_the_account_alerts_keeps_hedging_and_latches():
    w = World()
    w.step(0.0)
    w.fill_our_bid(1.0)
    w.ondo.margin = 0.7
    w.step(30.0)                                  # margin is polled with the reconcile
    assert ("margin", "L2", True) in w.risk() and w.ondo.open_orders(M) == []
    assert w.ledger.events("cancel_all")[-1]["ts"] == 30.0
    assert w.booked("lighter", H) == -0.1 and "L2" in w.alerts[-1] and "margin" in w.alerts[-1]
    w.ondo.margin = 0.1
    w.step(500.0)
    assert w.ondo.open_orders(M) == []            # no automatic recovery


def test_halt_sends_nothing_not_even_hedges():
    w = World()
    w.step(0.0)
    w.lighter.liquidating = True
    w.step(1.0)
    assert ("liquidation", "HALT", True) in w.risk() and w.ondo.open_orders(M) == []
    w.lighter.liquidating = False
    w.fill_our_bid(2.0)
    w.step(3.0)                                   # the bid was cancelled: nothing fills
    w.ondo.inject_position(M, 0.2)                # even a real exposure is not hedged
    w.step(40.0)
    w.step(80.0)
    assert w.booked("lighter", H) == 0.0 and w.ondo.open_orders(M) == []
    assert "HALT" in w.alerts[-1]


def test_place_failure_is_an_unknown_order_and_counts_toward_n_err():
    w = World()
    w.ondo.inject_error(2)                        # both quotes fail in transport
    w.step(0.0)
    assert w.core.lifecycle.errors == 2 and len(w.ledger.events("venue_error")) == 2
    assert [e["result"] for e in w.ledger.events("place_result")] == ["unknown", "unknown"]
    w.ondo.inject_error(4)
    w.step(11.0)                                  # lost: cancels by id and re-places fail too
    w.step(12.0)
    assert ("api_errors", "L2", True) in w.risk()


def test_push_outage_is_l1_until_reconnected_and_reconciled():
    w = World()
    w.step(0.0)
    w.ondo.down_since = 1.0
    w.step(12.0)
    assert ("push_down", "L1", True) in w.risk() and w.ondo.open_orders(M) == []
    w.ondo.down_since = None
    w.step(13.0)                                  # reconnected: a fresh reconcile clears it
    w.step(14.0)
    assert w.risk()[-1] == ("push_down", "L1", False) and len(w.ondo.open_orders(M)) == 2


def test_l2_from_a_previous_run_refuses_restart_until_acknowledged():
    w = World()
    w.step(0.0)
    w.ondo.margin = 0.7
    w.step(30.0)
    w.ondo.margin = 0.0
    w.core = w.new_core()
    with pytest.raises(StartupError, match="L2 margin"):
        asyncio.run(w.core.start())
    asyncio.run(w.core.start(ack_risk=True))
    assert w.ledger.events("risk_ack")[-1]["cleared"] == ["margin"]
    w.step(31.0)
    assert len(w.ondo.open_orders(M)) == 2
    w.core = w.new_core()
    asyncio.run(w.core.start())                   # acknowledged once is enough


def test_failed_account_cancel_is_retried_next_step():
    w = World()
    w.step(0.0)
    w.ondo.margin = 0.7
    w.ondo.inject_error(1)
    w.step(30.0)
    assert [e["call"] for e in w.ledger.events("venue_error")] == ["cancel_all"]
    w.step(31.0)
    assert [e.get("level") for e in w.ledger.events("cancel_all")][-1] == "L2"


BIG = {**CFG, "quote": {**CFG["quote"], "size_usd": 1500.0, "pos_cap_usd": 5000.0}}


def test_account_cancel_uses_ack_clock_for_the_ledger_event():
    w = World()
    w.ondo.now = 30

    async def cancel_all(market):
        w.ondo.now = 32

    w.ondo.cancel_all = cancel_all
    asyncio.run(w.core._cancel_all(29, reason="window_close"))
    event = w.ledger.events("cancel_all")[-1]
    assert (event["requested_ts"], event["ack_ts"], event["ts"]) == (30, 32, 32)


def unwinds(w):
    return [e for e in w.ledger.events("intent") if e.get("reduce_only")]


def lighter_fails_into_l3(w):
    """Ondo +3.0 vs Lighter -1.5 with every Lighter order failing; L2 at 12."""
    w.step(0.0)
    w.fill_our_bid(1.0)
    w.step(1.0)                                   # hedged: lighter -1.5
    w.lighter.inject_error(10**6)                 # from here every Lighter order fails
    w.fill_our_bid(2.0)
    for t in (2.0, 12.0, 100.0, 200.0, 311.0):
        w.step(t)
    assert ("hedge_failed", "L3", True) not in w.risk()


def test_l3_with_lighter_failing_reduces_ondo_only_to_match_the_lighter_leg():
    w = World(BIG)
    lighter_fails_into_l3(w)
    w.step(313.0)                                 # L2 at 12 + T_force
    assert ("hedge_failed", "L3", True) in w.risk() and "L3" in w.alerts[-1]
    (ct,) = w.ledger.events("close_target")
    assert (ct["target"], ct["hedge_tradable"]) == (1.5, False)
    assert w.booked("ondo", M) == w.held(w.ondo, M) == 1.5 and w.held(w.lighter, H) == -1.5
    assert all(e["ioc"] for e in unwinds(w)) and w.ondo.open_orders(M) == []
    w.step(400.0)
    assert w.held(w.ondo, M) == 1.5               # matched: nothing more to do without Lighter
    w.core = w.new_core()
    with pytest.raises(StartupError, match="L3 hedge_failed"):
        asyncio.run(w.core.start())


def test_l3_with_both_venues_tradable_closes_both_legs():
    w = World(BIG)
    w.step(0.0)
    w.fill_our_bid(1.0)
    for t in range(1, 312, 10):                   # Lighter so thin each IOC fills ~$1
        w.step(float(t), hedge_notional=1.0)
    assert ("hedge_failed", "L3", True) in w.risk()
    (ct,) = w.ledger.events("close_target")
    assert (ct["target"], ct["hedge_tradable"]) == (0.0, True)
    assert w.held(w.ondo, M) == 0.0 and unwinds(w)
    # live 2026-11-20: Ondo refused every coid carrying the '.' of 'SNDK-USD.P'
    assert all(re.fullmatch(r"[A-Za-z0-9-]+", e["coid"]) for e in w.ledger.events("intent")
               if e["venue"] == "ondo")
    w.step(312.0)                                 # Lighter follows the unwind back to flat
    assert w.held(w.lighter, H) == 0.0 and w.booked("lighter", H) == 0.0


def test_l3_unwind_waits_while_a_pushed_fill_is_unconfirmed():
    w = World(BIG)
    lighter_fails_into_l3(w)
    w.ondo.push_phantom(Fill("p1", "x", M, "sell", 999.0, 0.2, 312.0))
    w.step(313.0)                                 # true position unclear: no unwind yet
    assert ("hedge_failed", "L3", True) in w.risk() and unwinds(w) == []
    w.step(324.0)                                 # push dropped after push_confirm_sec
    assert w.held(w.ondo, M) == 1.5


DAY = datetime.date(2026, 11, 16)
WK = Weekend(open_ts=100.0, close_ts=1000.0, check_ts=1900.0, sunday_ts=900.0,
             trading_open_ts=5000.0, unwind_deadline_ts=6000.0,
             cash_close_ts=7000.0, trading_day=DAY)


def test_quotes_only_inside_the_window_and_closes_flat_and_terminal():
    w = World(weekend=WK)
    w.step(50.0)
    assert w.ondo.open_orders(M) == []            # before the open
    w.step(100.0)
    assert len(w.ondo.open_orders(M)) == 2
    w.fill_our_bid(500.0)
    w.step(500.0)
    w.step(1000.0)                                # the close: cancel everything
    assert w.ondo.open_orders(M) == [] and w.ledger.events("window_close")
    assert w.ledger.events("window_closed_ok") == []   # not yet REST-confirmed after the close
    w.step(1001.0)
    (ok,) = w.ledger.events("window_closed_ok")
    assert abs(ok["net_qty"]) < 0.01 and w.booked("lighter", H) == -0.1
    w.step(1900.0)
    (chk,) = w.ledger.events("window_check")
    assert chk["ok"] and not any(t == "weekend_close" for t, _, _ in w.risk())
    w.step(2000.0)
    assert w.ondo.open_orders(M) == [] and w.held(w.ondo, M) == 0.1   # hedged legs carried over


def test_unhedged_at_the_1945_check_is_l3_matching_lighter_even_if_lighter_trades():
    wk = Weekend(open_ts=0.0, close_ts=200.0, check_ts=250.0, sunday_ts=250.0,
                 trading_open_ts=5000.0, unwind_deadline_ts=6000.0,
             cash_close_ts=7000.0, trading_day=DAY)
    w = World(BIG, weekend=wk)
    w.step(0.0)
    w.fill_our_bid(1.0)
    for t in range(1, 242, 10):                   # Lighter so thin each IOC fills ~$1
        w.step(float(t), hedge_notional=1.0)
    assert w.ondo.open_orders(M) == [] and w.ledger.events("window_closed_ok") == []
    lighter = w.booked("lighter", H)
    w.step(251.0, hedge_notional=1.0)
    assert ("weekend_close", "L3", True) in w.risk() and "L3" in w.alerts[-1]
    w.step(252.0, hedge_notional=1.0)             # L3 acts from the next step
    lighter = w.booked("lighter", H)
    ct = w.ledger.events("close_target")[0]
    assert ct["hedge_tradable"] and round(ct["target"], 6) == round(-lighter, 6) > 0   # no Sunday close to 0
    assert w.held(w.ondo, M) == round(-lighter, 6)


def test_ineligible_weekend_never_opens_and_alerts():
    w = World(weekend=WK)
    asyncio.run(w.core.refuse_window("SNDK not in eligible_markets"))
    (ev,) = w.ledger.events("window_refused")
    assert ev["reason"] == "SNDK not in eligible_markets" and "eligible" in w.alerts[-1]
    w.step(100.0)
    w.step(500.0)
    assert w.ondo.open_orders(M) == []


def test_hedge_ioc_still_unknown_at_the_check_is_l3():
    wk = Weekend(open_ts=0.0, close_ts=1000.0, check_ts=1005.0, sunday_ts=0.0,
                 trading_open_ts=5000.0, unwind_deadline_ts=6000.0,
             cash_close_ts=7000.0, trading_day=DAY)
    w = World(weekend=wk)
    w.step(0.0)
    w.fill_our_bid(999.0)
    w.lighter.inject_unknown(executed=False)      # the hedge IOC times out, venue never saw it
    w.step(999.0)
    w.step(1000.0)
    w.step(1005.0)                                # still unconfirmed: $100 net but not terminal
    (chk,) = w.ledger.events("window_check")
    assert not chk["ok"] and chk["live_orders"] and ("weekend_close", "L3", True) in w.risk()


def test_l3_on_sunday_keeps_the_hedged_part_even_before_the_check():
    wk = Weekend(open_ts=0.0, close_ts=900.0, check_ts=950.0, sunday_ts=0.0,
                 trading_open_ts=5000.0, unwind_deadline_ts=6000.0,
             cash_close_ts=7000.0, trading_day=DAY)
    w = World(BIG, weekend=wk)
    w.step(0.0)
    w.fill_our_bid(1.0)
    for t in range(1, 322, 10):                   # thin Lighter: hedge_failed L3 at ~311
        w.step(float(t), hedge_notional=1.0)
    assert ("hedge_failed", "L3", True) in w.risk()
    ct = w.ledger.events("close_target")[0]
    assert ct["hedge_tradable"] and ct["keep_hedged"] and ct["target"] > 0


MON = Weekend(open_ts=0.0, close_ts=100.0, check_ts=150.0, sunday_ts=90.0, trading_open_ts=1000.0,
              unwind_deadline_ts=2000.0, cash_close_ts=3000.0, trading_day=DAY)
NO_NEAR_BIDS = DEPTH | {"spread_bps": "40"}   # touch 20 bps out: nothing within the 10 bps IOC limit


def weekend_then_monday(w):
    """Weekend: one bid fill (ondo +0.1, lighter -0.1), close, check; then Monday 09:30."""
    w.step(0.0)
    w.fill_our_bid(10.0)
    for t in (10.0, 100.0, 101.0, 150.0, 500.0):
        w.step(t)
    assert w.ondo.open_orders(M) == [] and w.held(w.lighter, H) == -0.1
    w.step(1000.0)


def test_monday_quotes_reduce_only_on_the_reducing_side_and_lighter_follows_fills():
    w = World(weekend=MON)
    weekend_then_monday(w)
    ((req, left),) = w.ondo.open_orders(M)
    assert (req.side, req.px, left, req.reduce_only, req.post_only) == ("sell", 1000.1, 0.1, True, True)
    w.ondo.on_trade(M, ts=1001.0, px=1000.1, notional=40.0, aggressor="buy")   # 0.039 of it
    w.step(1001.0)
    assert w.held(w.ondo, M) == 0.061 and w.held(w.lighter, H) == -0.061
    w.step(2000.0)                                # 15:30: the rest goes by reduce-only IOC
    assert w.ondo.open_orders(M) == [] and w.held(w.ondo, M) == 0.0 and w.held(w.lighter, H) == 0.0
    w.step(3000.0)
    assert w.ledger.events("carry_over") == []


def test_residual_after_the_ioc_fallback_is_carried_and_alerted_at_the_cash_close():
    w = World(weekend=MON)
    weekend_then_monday(w)
    for t in (2000.0, 2500.0, 2999.0):
        w.step(t, ondo_depth=NO_NEAR_BIDS)
    assert w.held(w.ondo, M) == 0.1
    w.step(3000.0, ondo_depth=NO_NEAR_BIDS)
    (c,) = w.ledger.events("carry_over")
    assert (c["position"], c["hedge_position"]) == (0.1, -0.1) and "carry" in w.alerts[-1]
    w.step(3100.0, ondo_depth=NO_NEAR_BIDS)
    assert len(w.ledger.events("carry_over")) == 1 and w.held(w.lighter, H) == -0.1  # still hedged


def test_carried_position_counts_against_the_next_weekends_cap():
    cap = {**CFG, "quote": {**CFG["quote"], "pos_cap_usd": 150.0}}
    w = World(cap, weekend=MON)
    weekend_then_monday(w)
    for t in (2000.0, 3000.0):
        w.step(t, ondo_depth=NO_NEAR_BIDS)
    w.weekend = Weekend(open_ts=4000.0, close_ts=5000.0, check_ts=5100.0, sunday_ts=4900.0,
                        trading_open_ts=6000.0, unwind_deadline_ts=7000.0, cash_close_ts=8000.0,
                        trading_day=DAY)
    w.core = w.new_core()
    asyncio.run(w.core.start())
    w.step(4000.0)
    sides = {r.side: left for r, left in w.ondo.open_orders(M)}
    assert sides["sell"] == 0.099 and 0 < sides["buy"] < 0.06  # $100 carried of a $150 cap


def test_monday_quote_pauses_under_l1_but_the_deadline_ioc_still_runs():
    w = World(STALE5, weekend=MON)
    weekend_then_monday(w)
    w.step(1010.0, depth=False)                   # Ondo book 10 s old: L1
    assert w.ondo.open_orders(M) == []
    w.lighter.set_top(H, bid=999.9, ask=1000.1, notional=1e6, ts=2000.0)
    w.ondo.set_depth(M, DEPTH, ts=2000.0)
    w.step(2000.0, depth=False)                   # book fresh again but L1 still cooling
    assert ("stale_book", "L1", True) in w.risk() and w.held(w.ondo, M) == 0.0


def test_restart_on_monday_does_not_redo_the_sunday_close_or_check():
    w = World(weekend=MON)
    weekend_then_monday(w)
    w.core = w.new_core()
    asyncio.run(w.core.start())
    w.step(1001.0)
    assert len(w.ledger.events("window_close")) == 1 and len(w.ledger.events("window_check")) == 1
    assert [r.side for r, _ in w.ondo.open_orders(M)] == ["sell"]


def test_monday_quote_waits_while_lighter_cannot_follow():
    w = World(weekend=MON)
    weekend_then_monday(w)
    w.lighter.down_since = 1001.0
    w.step(1002.0)
    assert w.ondo.open_orders(M) == []


LOSSY = {**CFG, "risk": {**CFG["risk"], "weekly_loss_usd": 40.0},
         "loss": {"ondo_exit_bps": 5000.0, "hedge_exit_bps": 0.0}}


def test_weekly_loss_limit_is_l2_stops_quotes_and_does_not_recover_this_week():
    w = World(LOSSY)
    w.step(0.0)
    w.fill_our_bid(1.0)                            # 0.1 SNDK at 999: exit cost ~50 > 40
    w.step(2.0)
    assert ("weekly_loss", "L2", True) in w.risk() and not w.core.disabled
    assert w.ondo.open_orders(M) == []
    assert w.booked("lighter", H) == -0.1          # hedging still runs under L2
    w.step(100.0)
    assert w.ondo.open_orders(M) == []             # no automatic recovery


DISABLED = {**CFG, "risk": {**CFG["risk"], "total_loss_usd": 40.0},
            "loss": {"ondo_exit_bps": 5000.0, "hedge_exit_bps": 0.0}}


def test_total_loss_limit_disables_the_strategy_and_restart_needs_ack():
    w = World(DISABLED)
    w.step(0.0)
    w.fill_our_bid(1.0)
    w.step(2.0)
    assert ("total_loss", "L2", True) in w.risk() and w.core.disabled
    (event,) = w.ledger.events("strategy_disabled")
    assert event["limit"] == 40.0 and event["total_loss"] > 40.0
    assert w.ondo.open_orders(M) == []
    w.core = w.new_core()
    with pytest.raises(StartupError, match="unacknowledged"):
        asyncio.run(w.core.start())


def test_lighter_guard_quotes_only_after_a_minute_of_basis_and_logs_fill_context():
    quote = {**CFG["quote"], "guard_cancel_bps": 1.0, "guard_place_bps": 2.0}
    w = World(cfg={**CFG, "quote": quote})

    def places():
        return [e for e in w.ledger.events("intent")
                if e.get("venue") == "ondo" and e.get("action") == "place"]

    for t in range(1, 50):
        w.step(float(t))
    assert not places()  # no basis median yet: no fair price, no quotes
    for t in range(50, 70):
        w.step(float(t))
    assert places()
    w.fill_our_bid(70.0)
    push = w.ledger.events("fill_push")[-1]
    assert push["hedge_mid"] == 1000.0 and abs(push["fair"] - 1000.0) < 1e-6 and push["px"]


def test_strategy_sees_the_lifecycle_min_rest_for_the_anti_flicker_hold():
    assert World().core._strategy_cfg()["t_min_rest_sec"] == CFG["lifecycle"]["t_min_rest_sec"]
    cfg = {**CFG, "hedge": {**CFG["hedge"], "idle_sync_sec": 7.0}}
    assert World(cfg).core.hedger.idle_sync_sec == 7.0
    assert World().core.hedger.idle_sync_sec == 0.0  # absent (SPY schema): pull every step


def test_passive_fills_are_pulled_on_a_push_or_once_per_interval():
    # live 2026-12-05: a REST pull on every push-driven step drew Ondo 429s
    w = World()
    w.core = Core(w.ondo, w.lighter, w.ledger, w.cfg, clock=lambda: w.ondo.now,
                  weekend=w.weekend, passive_pull_sec=1.0)
    asyncio.run(w.core.start())
    pulls = []
    real = w.ondo.fetch_fills

    async def counting(market, cursor):
        pulls.append(w.ondo.now)
        return await real(market, cursor)

    w.ondo.fetch_fills = counting
    for ts in (1.0, 1.2, 1.4):
        w.step(ts)
    assert pulls == [1.0]                              # no push: one pull per second
    w.fill_our_bid(1.5)
    w.step(1.6)
    assert pulls == [1.0, 1.6]                         # a waiting push is booked at once
    assert w.booked("ondo", M) > 0
    w.step(2.7)
    assert pulls[-1] == 2.7


def test_direct_push_hedge_fires_during_inflight_lifecycle_and_before_pull_fills():
    cfg = {**CFG, "hedge": {**CFG["hedge"], "direct_push_hedge": True}}
    w = World(cfg)

    async def go():
        await w.core.step()

        cancel_entered = asyncio.Event()
        cancel_release = asyncio.Event()
        orig_cancel = w.ondo.cancel
        order_log = []

        async def blocked_cancel(coid):
            cancel_entered.set()
            await cancel_release.wait()
            return await orig_cancel(coid)

        orig_place = w.lighter.place
        orig_pull = w.ondo.fetch_fills

        async def spy_place(req):
            order_log.append(("hedge_place", req.coid))
            return await orig_place(req)

        async def spy_pull(market, cursor):
            order_log.append(("ondo_pull", market))
            return await orig_pull(market, cursor)

        w.ondo.cancel = blocked_cancel
        w.lighter.place = spy_place
        w.ondo.fetch_fills = spy_pull

        # Trigger an in-flight cancel in lifecycle.apply while step() runs:
        w.ondo.set_depth(M, {**DEPTH, "mid": "1001"}, ts=1.0)
        w.ondo.now = w.lighter.now = 10.0
        step_task = asyncio.create_task(w.core.step())
        await cancel_entered.wait()

        # While lifecycle.apply is blocked waiting on Ondo cancel, a fill push arrives!
        order_log.clear()
        w.fill_our_bid(10.0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(order_log) == 1 and order_log[0][0] == "hedge_place"
        assert w.booked("lighter", H) == -0.1  # hedged BEFORE cancel returned or ondo_pull ran

        cancel_release.set()
        await step_task
        await w.core.close_tasks()
        assert w.booked("lighter", H) == -0.1  # no duplicate hedge

    asyncio.run(go())

    # Synchronous step() fallback + HALT safety:
    w2 = World(cfg)
    w2.step(0.0)
    calls = []
    orig_place2 = w2.lighter.place
    orig_pull2 = w2.ondo.fetch_fills

    async def place_spy(req):
        calls.append("hedge_place")
        return await orig_place2(req)

    async def pull_spy(market, cursor):
        calls.append("ondo_pull")
        return await orig_pull2(market, cursor)

    w2.lighter.place = place_spy
    w2.ondo.fetch_fills = pull_spy
    w2.fill_our_bid(1.0)
    calls.clear()
    w2.step(2.0)
    assert calls[0] == "hedge_place" and "ondo_pull" in calls
    assert w2.booked("lighter", H) == -0.1

    # HALT blocks direct push hedge (both async _on_push and synchronous step()):
    w2.lighter.liquidating = True
    w2.step(3.0)
    assert w2.core.gate.level >= 4
    w2.lighter.liquidating = False
    calls.clear()

    async def push_under_halt():
        w2.ondo._subs[0](Fill("f-halt", "c-halt", M, "buy", 999.0, 0.2, 4.0))
        await asyncio.sleep(0)
        await w2.core.close_tasks()

    asyncio.run(push_under_halt())
    w2.step(4.0)
    assert "hedge_place" not in calls and w2.booked("lighter", H) == -0.1


def test_band_holds_exposure_until_window_close_or_l2():
    wk = Weekend(
        open_ts=0.0, close_ts=100.0, check_ts=200.0, sunday_ts=50.0,
        trading_open_ts=250.0, unwind_deadline_ts=280.0, cash_close_ts=300.0,
        trading_day=datetime.date(2026, 11, 16),
    )
    cfg = {**CFG, "hedge": {**CFG["hedge"], "band_usd": 150.0}}
    w = World(cfg, weekend=wk)
    w.step(1.0)
    w.fill_our_bid(2.0)  # 0.1 * 999 = $99.9 < $150 band
    w.step(3.0)
    assert w.booked("ondo", M) == 0.1 and w.booked("lighter", H) == 0.0
    w.step(100.0)  # window close -> force=True bypasses band
    assert w.booked("lighter", H) == -0.1

    # L2 also forces hedge across band:
    w2 = World(cfg)
    w2.step(1.0)
    w2.fill_our_bid(2.0)
    w2.step(3.0)
    assert w2.booked("lighter", H) == 0.0
    w2.ondo.margin = 0.7
    w2.step(31.0)
    assert ("margin", "L2", True) in w2.risk() and w2.booked("lighter", H) == -0.1


def test_fair_source_microprice_weights_top_sizes():
    cfg = {**CFG, "quote": {**CFG["quote"], "guard_cancel_bps": 1.0, "guard_place_bps": 2.0,
                            "fair_source": "microprice"}}
    w = World(cfg)
    for t in range(1, 65):
        w.ondo.now = w.lighter.now = float(t)
        w.ondo.set_depth(M, DEPTH, ts=float(t))
        w.lighter.set_top(H, bid=999.9, ask=1000.1, notional=1e6, ts=float(t))
        asyncio.run(w.core.step())
    hb = w.lighter.book(H)
    hb.bids = {999.9: 9.0}
    hb.asks = {1000.1: 1.0}
    fair = w.core._fair(hb)
    assert fair == pytest.approx((999.9 * 1.0 + 1000.1 * 9.0) / 10.0)


def test_fast_cancel_sends_guard_cancel_once_and_step_finalises_it():
    cfg = {**CFG, "quote": {**CFG["quote"], "guard_cancel_bps": 1.0, "guard_place_bps": 2.0}}
    w = World(cfg)
    for t in range(1, 65):
        w.step(float(t))
    ask = w.core.lifecycle.live["sell"]
    w.core.fast_cancel()
    assert not w.core._fast_tasks  # no breach, nothing sent

    w.lighter.set_top(H, bid=1000.12, ask=1000.32, notional=1e6, ts=64.0)  # ask now 0.8 bps from fair

    async def push():
        w.core.fast_cancel()
        w.core.fast_cancel()  # same push burst: the order is already claimed
        await asyncio.gather(*w.core._fast_tasks)
    asyncio.run(push())
    fast = [e for e in w.ledger.events("intent") if e.get("reason") == "guard_fast"]
    assert [e["coid"] for e in fast] == [ask.coid]
    assert fast[0]["gap_bps"] < 1.0 and fast[0]["book_ts"] > 0
    assert ask.state == "cancel_pending" and not ask.cancelling
    assert "buy" in w.core.lifecycle.live and w.core.lifecycle.live["buy"].state == "live"

    w.step(64.5)
    cancels = [e for e in w.ledger.events("intent") if e.get("action") == "cancel" and e["coid"] == ask.coid]
    assert len(cancels) == 1  # the step finalised it without a second cancel
    assert w.core.lifecycle.live.get("sell") is None or w.core.lifecycle.live["sell"].coid != ask.coid


def test_needs_urgent_step_detects_pushes_guard_and_touch_breaches():
    cfg = {**CFG, "quote": {**CFG["quote"], "guard_cancel_bps": 1.0, "guard_place_bps": 2.0},
           "hedge": {**CFG["hedge"], "book_ws_fills": True}}
    w = World(cfg)
    for t in range(1, 65):
        w.step(float(t))
    assert len(w.ondo.open_orders(M)) == 2
    assert not w.core.needs_urgent_step()

    # Guard breach on Lighter push: Lighter mid jumps to 1000.22 -> ask 1000.30 is 0.8 bps < 1.0
    w.lighter.set_top(H, bid=1000.12, ask=1000.32, notional=1e6, ts=64.0)
    assert w.core.needs_urgent_step()
    w.lighter.set_top(H, bid=999.9, ask=1000.1, notional=1e6, ts=64.0)
    assert not w.core.needs_urgent_step()

    # Touch breach on Ondo push: spread widens to 8 bps (other bid 999.6) so our 999.7 becomes touch
    w.ondo.set_depth(M, {**DEPTH, "spread_bps": "8"}, ts=64.0)
    assert w.core.needs_urgent_step()
    w.ondo.set_depth(M, DEPTH, ts=64.0)
    assert not w.core.needs_urgent_step()

    # Unconfirmed Ondo fill push
    w.fill_our_bid(65.0)
    assert w.core.needs_urgent_step()
    w.step(66.0)
    assert not w.core.needs_urgent_step()

    # Lighter WS pushed fill pending booking
    w.core.hedger._pushed.append(Fill("lf1", "hc1", H, "sell", 1000.0, 0.1, 66.5))
    assert w.core.needs_urgent_step()
