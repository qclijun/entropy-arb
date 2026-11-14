"""Lighter Core hedge adapter: IOC result mapping, fills cursor, position, disconnects."""
import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.hedge import Hedger  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, RATE_LIMITED,  # noqa: E402
                                     UNKNOWN, MarketMeta, OrderRequest)
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402

MARKET = "SNDK"
ACCOUNT = 123


class Signer:
    def create_auth_token_with_expiry(self):
        return "auth-token", None


class Base:
    def __init__(self):
        self.name, self.key, self.market_id = "LIGHTER", "hedge", 139
        self.size_decimals, self.price_decimals = 4, 2
        self.min_base, self.min_quote = 0.0035, 10.0
        self.book = OrderBook()
        self.book.apply_lighter({"bids": [{"price": "999.9", "size": "10"}],
                                 "asks": [{"price": "1000.1", "size": "10"}]}, snapshot=True)
        self.conf = SimpleNamespace(lighter_creds=SimpleNamespace(account_index=ACCOUNT))
        self.signer = Signer()
        self.book_feed = self.orders_feed = None
        self.sent = []
        self.result = {"status": "filled", "filled_base": 1.0, "avg_px": 1000.0,
                       "err": None, "unresolved": False}
        self.responses = {"/api/v1/trades": {"trades": []}}
        self.pos = 0.0
        self.equity = (1000.0, 400.0)
        self._coi = 1000

    def _next_coi(self):
        self._coi += 1
        return self._coi

    async def load_market(self):
        pass

    def px_round(self, px, up):
        return round(px, 2)

    async def send_taker(self, *, is_buy, qty, limit_px, reduce_only=False,
                         client_order_index=None):
        self.sent.append((is_buy, qty, limit_px, reduce_only, client_order_index))
        return dict(self.result)

    async def fetch_position(self):
        return self.pos

    async def fetch_equity(self):
        return self.equity

    async def _get(self, path, params=None, headers=None):
        return self.responses[path]

    def start_tasks(self, stop, notify, live):
        return []


def venue():
    base = Base()
    return LighterHedgeVenue(base, MARKET), base


def req(coid="h1", side="buy", qty=1.0, px=1000.0):
    return OrderRequest(coid, MARKET, side, px, qty, post_only=False)


def acct_order(status="canceled", filled="0.4", initial="1.0", coi=1):
    return {"code": 200, "orders": [{
        "client_order_index": coi, "order_index": 77, "status": status,
        "filled_base_amount": filled, "initial_base_amount": initial}]}


def test_meta_uses_lighter_precision_and_minimums():
    v, _ = venue()
    m = v.meta(MARKET)
    assert (m.qty_step, m.min_qty, m.min_notional, m.price_tick) == (0.0001, 0.0035, 10.0, 0.01)


def test_filled_ioc_maps_to_a_terminal_filled_order():
    v, base = venue()
    assert asyncio.run(v.place(req())) == ACCEPTED
    assert base.sent[0][4] == v._cois["h1"]
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty) == (FILLED, 1.0)


def test_partial_ioc_maps_to_canceled_with_the_filled_quantity():
    v, base = venue()
    base.result = {"status": "canceled", "filled_base": 0.25, "avg_px": 1000.0,
                   "err": None, "unresolved": False}
    assert asyncio.run(v.place(req())) == ACCEPTED
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty) == (CANCELED, 0.25)


def test_timeout_is_unknown_and_the_rest_query_resolves_it():
    v, base = venue()
    base.result = {"status": "timeout", "filled_base": 0.0, "avg_px": None,
                   "err": None, "unresolved": True}
    assert asyncio.run(v.place(req())) == UNKNOWN
    base.responses["/api/v1/accountOrders"] = acct_order(coi=v._cois["h1"])
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty) == (CANCELED, 0.4)


def test_rate_limited_is_not_treated_as_unknown():
    v, base = venue()
    base.result = {"status": "send-failed", "filled_base": 0.0, "avg_px": None,
                   "err": "RATE_LIMITED: 429", "unresolved": False}
    assert asyncio.run(v.place(req())) == RATE_LIMITED


def test_fills_are_pulled_by_timestamp_cursor_and_signed_by_side():
    v, base = venue()
    asyncio.run(v.place(req()))
    base.responses["/api/v1/trades"] = {"trades": [{
        "trade_id": 1, "trade_id_str": "t1", "market_id": 139, "size": "0.5",
        "price": "1000", "usd_amount": "500", "ask_account_id": ACCOUNT,
        "bid_account_id": 999, "ask_client_id_str": str(v._cois["h1"]), "bid_client_id_str": "",
        "is_maker_ask": True, "maker_fee": 0, "taker_fee": 0,
        "timestamp": 1794000000000}]}
    fills, cursor = asyncio.run(v.fetch_fills(MARKET, "ts:1793999999000"))
    (f,) = fills
    assert (f.fill_id, f.coid, f.side, f.qty, f.px, f.fee) == ("t1", "h1", "sell", 0.5, 1000.0, 0.0)
    assert cursor == "ts:1793999999999"
    assert asyncio.run(v.fetch_fills(MARKET, None))[0] == []


def test_position_and_margin_are_read_from_the_account():
    v, base = venue()
    base.pos = -0.75
    assert asyncio.run(v.position(MARKET)) == -0.75
    assert asyncio.run(v.margin_ratio()) == 0.6
    base.equity = (0.0, 0.0)
    assert asyncio.run(v.margin_ratio()) == 1.0


def test_liquidation_reject_sets_the_halt_flag():
    v, base = venue()
    base.result = {"status": "send-failed", "filled_base": 0.0, "avg_px": None,
                   "err": "tx rejected code=account_in_liquidation", "unresolved": False}
    try:
        asyncio.run(v.place(req()))
    except Exception:
        pass
    assert v.in_liquidation()


def test_disconnect_reports_the_earliest_dead_feed():
    v, base = venue()
    assert v.disconnected_at() is None
    base.book_feed = SimpleNamespace(down_since=10.0)
    base.orders_feed = SimpleNamespace(down_since=12.0)
    assert v.disconnected_at() == 10.0
    base.orders_feed.down_since = None
    assert v.disconnected_at() == 10.0
    base.book_feed.down_since = None
    assert v.disconnected_at() is None


def test_the_hedger_switches_between_sim_and_lighter_without_core_changes():
    async def drive(venue_obj):
        led = Ledger(":memory:")
        h = Hedger(venue_obj, led, MARKET, "t1", clock=lambda: 100.0,
                   slip_bps=5.0, unknown_window_sec=10.0)
        await h.step(0.5)
        return led

    base = Base()
    adapter = LighterHedgeVenue(base, MARKET)
    led = asyncio.run(drive(adapter))
    assert [(e["venue"], e["kind"]) for e in led.events("intent")] == [("lighter", "intent")]
    assert any(e["kind"] == "order_final" for e in led.events())

    sim = SimVenue({MARKET: MarketMeta(0.0001, 10.0, 0.01, 0.0035)}, name="lighter")
    sim.now = 100.0
    sim.set_top(MARKET, bid=999.9, ask=1000.1, notional=1e6, ts=100.0)
    led = asyncio.run(drive(sim))
    assert any(e["kind"] == "order_final" for e in led.events())


def test_from_env_builds_the_live_profile(monkeypatch):
    monkeypatch.setenv("LIGHTER_ACCOUNT_INDEX", "7")
    monkeypatch.setenv("LIGHTER_API_KEY_INDEX", "4")
    monkeypatch.setenv("LIGHTER_API_PRIVATE_KEY", "0xabc")
    venue = LighterHedgeVenue.from_env(object(), "SNDK")
    assert venue.market == "SNDK"
    # data collection appends ?readonly=true; the authenticated account feed needs /stream
    assert venue.base.profile.ws_url == "wss://mainnet.zklighter.elliot.ai/stream"
    assert venue.base.conf.lighter_creds.account_index == 7


def test_from_env_requires_credentials(monkeypatch):
    for key in ("LIGHTER_ACCOUNT_INDEX", "LIGHTER_API_KEY_INDEX", "LIGHTER_API_PRIVATE_KEY"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RuntimeError, match="LIGHTER_ACCOUNT_INDEX"):
        LighterHedgeVenue.from_env(None)
