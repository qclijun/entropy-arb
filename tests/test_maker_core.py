"""Core: runtime reconciliation against venue positions, and the startup sequence."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.core import Core, StartupError  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

M, H = "SNDK-USD.P", "SNDK"
CFG = {
    "maker": {"instance": "t1", "market": M, "ledger": ":memory:"},
    "quote": {"size_usd": 100.0, "pos_cap_usd": 1000.0, "d_target_bps": 3.0, "d_cap_bps": 4.5,
              "d_min_bps": 2.0, "d_max_bps": 4.0, "ahead_depth_min_usd": 1000.0,
              "t_stale_book_sec": 1e9},
    "lifecycle": {"t_min_rest_sec": 5.0, "min_reprice_bps": 0.5, "n_reject": 3,
                  "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 10.0},
    "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001},
    "hedge": {"market": H, "slip_bps": 5.0, "push_confirm_sec": 10.0},
}
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")
DEPTH = {"market": "SNDK", "mid": "1000", "spread_bps": "2"} | {
    f"{s}_{b}": "50000" if b == "1_2" else "0" for s in ("bid", "ask") for b in BINS}


class World:
    def __init__(self):
        self.ondo = SimVenue({M: MarketMeta(0.001, 10.0, 0.01)}, name="ondo")
        self.lighter = SimVenue({H: MarketMeta(0.0001, 10.0, 0.01, 0.0035)}, name="lighter")
        self.ondo.set_depth(M, DEPTH, ts=0.0)
        self.lighter.set_top(H, bid=999.9, ask=1000.1, notional=1e6, ts=0.0)
        self.ledger = Ledger(":memory:")
        self.core = self.new_core()
        asyncio.run(self.core.start())

    def new_core(self):
        return Core(self.ondo, self.lighter, self.ledger, CFG, clock=lambda: self.ondo.now)

    def step(self, ts):
        self.ondo.now = self.lighter.now = ts
        asyncio.run(self.core.step())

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
