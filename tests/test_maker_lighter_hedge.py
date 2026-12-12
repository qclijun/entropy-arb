"""Lighter Core hedge adapter: IOC result mapping, fills cursor, position, disconnects."""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from lighter.models.order import Order
from lighter.models.trade import Trade

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.hedge import Hedger  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.ratelimit import RateLimitedVenue  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, RATE_LIMITED,  # noqa: E402
                                     UNKNOWN, MarketMeta, OrderRequest, RateLimited, VenueError)
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402

MARKET = "SNDK"
ACCOUNT = 123


class Signer:
    def __init__(self):
        self.cancel_calls = []
        self.cancel_all_calls = []
        self.cancel_reply = (None, SimpleNamespace(code=200), None)
        self.cancel_all_reply = (None, SimpleNamespace(code=200), None)

    def create_auth_token_with_expiry(self):
        return "auth-token", None

    async def cancel_order(self, market_index, order_index):
        self.cancel_calls.append((market_index, order_index))
        if isinstance(self.cancel_reply, BaseException):
            raise self.cancel_reply
        return self.cancel_reply

    async def cancel_all_orders(self, time_in_force, timestamp_ms, *, cancel_all_market_index):
        self.cancel_all_calls.append((time_in_force, timestamp_ms, cancel_all_market_index))
        if isinstance(self.cancel_all_reply, BaseException):
            raise self.cancel_all_reply
        return self.cancel_all_reply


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
        self.gets = []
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
        if isinstance(self.result, BaseException):
            raise self.result
        return dict(self.result)

    async def fetch_position(self):
        if isinstance(self.pos, BaseException):
            raise self.pos
        return self.pos

    async def fetch_equity(self):
        if isinstance(self.equity, BaseException):
            raise self.equity
        return self.equity

    async def _get(self, path, params=None, headers=None):
        self.gets.append((path, dict(params or {}), dict(headers or {})))
        item = self.responses[path]
        if callable(item):
            item = item(params)
        if isinstance(item, list):
            item = item.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def start_tasks(self, stop, notify, live):
        return []

    async def warm_signer(self):
        pass


def venue():
    base = Base()
    return LighterHedgeVenue(base, MARKET), base


def req(coid="h1", side="buy", qty=1.0, px=1000.0):
    return OrderRequest(coid, MARKET, side, px, qty, post_only=False)


def acct_order(status="canceled", filled="0.4", initial="1.0", coi=1, filled_quote="400.2"):
    return {"code": 200, "orders": [{
        "client_order_index": coi, "order_index": 77, "status": status,
        "filled_base_amount": filled, "initial_base_amount": initial,
        "filled_quote_amount": filled_quote}]}


def test_meta_uses_lighter_precision_and_minimums():
    v, _ = venue()
    m = v.meta(MARKET)
    assert (m.qty_step, m.min_qty, m.min_notional, m.price_tick) == (0.0001, 0.0035, 10.0, 0.01)


def test_filled_ioc_maps_to_a_terminal_filled_order():
    v, base = venue()
    assert asyncio.run(v.place(req())) == ACCEPTED
    assert base.sent[0][4] == v._cois["h1"]
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty, st.avg_px) == (FILLED, 1.0, 1000.0)


def test_partial_ioc_maps_to_canceled_with_the_filled_quantity():
    v, base = venue()
    base.result = {"status": "canceled", "filled_base": 0.25, "avg_px": 1000.05,
                   "err": None, "unresolved": False}
    assert asyncio.run(v.place(req())) == ACCEPTED
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty, st.avg_px) == (CANCELED, 0.25, 1000.05)


def test_unfilled_ioc_has_no_average_price():
    v, base = venue()
    base.result = {"status": "canceled", "filled_base": 0.0, "avg_px": 0.0,
                   "err": None, "unresolved": False}
    assert asyncio.run(v.place(req())) == ACCEPTED
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty, st.avg_px) == (CANCELED, 0.0, None)


def test_timeout_is_unknown_and_the_rest_query_resolves_it():
    v, base = venue()
    base.result = {"status": "timeout", "filled_base": 0.0, "avg_px": None,
                   "err": None, "unresolved": True}
    assert asyncio.run(v.place(req())) == UNKNOWN
    base.responses["/api/v1/accountOrders"] = acct_order(coi=v._cois["h1"])
    st = asyncio.run(v.query_order("h1"))
    assert (st.state, st.filled_qty) == (CANCELED, 0.4) and st.avg_px == pytest.approx(1000.5)   # 400.2 / 0.4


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
        await h.step(0.5)
        return led

    base = Base()
    adapter = LighterHedgeVenue(base, MARKET)
    led = asyncio.run(drive(adapter))
    assert [(e["venue"], e["kind"]) for e in led.events("intent")] == [("lighter", "intent")]
    # filled per the order, but /trades lists nothing yet: held pending, never resent
    assert not any(e["kind"] == "order_final" for e in led.events())

    sim = SimVenue({MARKET: MarketMeta(0.0001, 10.0, 0.01, 0.0035)}, name="lighter")
    sim.now = 100.0
    sim.set_top(MARKET, bid=999.9, ask=1000.1, notional=1e6, ts=100.0)
    led = asyncio.run(drive(sim))
    assert any(e["kind"] == "order_final" for e in led.events())


def test_from_env_builds_the_live_profile_and_isolates_mainnet_from_rh(monkeypatch):
    # Mainnet (`lighter`) must read LIGHTER_MAIN_* and never fall back to RH LIGHTER_*.
    monkeypatch.setenv("LIGHTER_MAIN_ACCOUNT_INDEX", "769904")
    monkeypatch.setenv("LIGHTER_MAIN_KEY_INDEX", "4")
    monkeypatch.setenv("LIGHTER_MAIN_API_PRIVATE_KEY", "0xmain")
    monkeypatch.setenv("LIGHTER_ACCOUNT_INDEX", "47768")
    monkeypatch.setenv("LIGHTER_API_KEY_INDEX", "4")
    monkeypatch.setenv("LIGHTER_API_PRIVATE_KEY", "0xrh")
    main_v = LighterHedgeVenue.from_env(object(), "SNDK")
    assert main_v.market == "SNDK"
    # data collection appends ?readonly=true; the authenticated account feed needs /stream
    assert main_v.base.profile.ws_url == "wss://mainnet.zklighter.elliot.ai/stream"
    assert (main_v.base.conf.lighter_creds.account_index,
            main_v.base.conf.lighter_creds.api_key_index,
            main_v.base.conf.lighter_creds.api_private_key) == (769904, 4, "0xmain")

    rh_v = LighterHedgeVenue.from_env(object(), "SNDK", profile="lighter-rh")
    assert rh_v.base.profile.ws_url == "wss://api.rh.lighter.xyz/stream"
    assert (rh_v.base.conf.lighter_creds.account_index,
            rh_v.base.conf.lighter_creds.api_key_index,
            rh_v.base.conf.lighter_creds.api_private_key) == (47768, 4, "0xrh")


def test_from_env_requires_profile_specific_credentials(monkeypatch):
    # Even when RH LIGHTER_* keys exist, mainnet (`lighter`) must reject missing LIGHTER_MAIN_*.
    for key in ("LIGHTER_MAIN_ACCOUNT_INDEX", "LIGHTER_MAIN_KEY_INDEX",
                "LIGHTER_MAIN_API_PRIVATE_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LIGHTER_ACCOUNT_INDEX", "47768")
    monkeypatch.setenv("LIGHTER_API_KEY_INDEX", "4")
    monkeypatch.setenv("LIGHTER_API_PRIVATE_KEY", "0xrh")
    with pytest.raises(RuntimeError, match="LIGHTER_MAIN_ACCOUNT_INDEX"):
        LighterHedgeVenue.from_env(None)

    with pytest.raises(RuntimeError, match="unknown Lighter profile"):
        LighterHedgeVenue.from_env(None, profile="unknown")


FIXTURES = Path(__file__).parent / "fixtures"


def test_fetch_fills_walks_desc_pages_without_from_and_stops_at_cursor():
    v, base = venue()

    def trades_page(params):
        cur = params.get("cursor")
        if cur is None:
            return {
                "code": 200,
                "next_cursor": "p2",
                "trades": [
                    {"trade_id": 3, "trade_id_str": "t3", "market_id": 139, "size": "0.3",
                     "price": "1002", "usd_amount": "300.6", "ask_account_id": ACCOUNT,
                     "bid_account_id": 999, "timestamp": 1794000003000},
                    {"trade_id": 2, "trade_id_str": "t2", "market_id": 139, "size": "0.2",
                     "price": "1001", "usd_amount": "200.2", "ask_account_id": 999,
                     "bid_account_id": ACCOUNT, "timestamp": 1794000002000},
                ],
            }
        if cur == "p2":
            return {
                "code": 200,
                "next_cursor": "p3",
                "trades": [
                    {"trade_id": 1, "trade_id_str": "t1", "market_id": 139, "size": "0.1",
                     "price": "1000", "usd_amount": "100.0", "ask_account_id": ACCOUNT,
                     "bid_account_id": 999, "timestamp": 1794000001000},
                    {"trade_id": 0, "trade_id_str": "t0", "market_id": 139, "size": "0.9",
                     "price": "999", "usd_amount": "899.1", "ask_account_id": ACCOUNT,
                     "bid_account_id": 999, "timestamp": 1794000000999},
                ],
            }
        raise AssertionError(f"unexpected extra page requested: {cur}")

    base.responses["/api/v1/trades"] = trades_page
    fills, cursor = asyncio.run(v.fetch_fills(MARKET, "ts:1794000001000"))
    assert [f.fill_id for f in fills] == ["t1", "t2", "t3"]  # chronological oldest-first
    assert cursor == "ts:1794000002999"
    assert len(base.gets) == 2
    for _path, params, _headers in base.gets:
        assert params["sort_by"] == "timestamp"
        assert params["sort_dir"] == "desc"
        assert "from" not in params

    base.gets.clear()
    base.responses["/api/v1/trades"] = {
        "code": 200,
        "next_cursor": "p_older",
        "trades": [
            {"trade_id": 0, "trade_id_str": "t0", "market_id": 139, "size": "0.9",
             "price": "999", "usd_amount": "899.1", "ask_account_id": ACCOUNT,
             "bid_account_id": 999, "timestamp": 1794000000500},
        ],
    }
    fills, cursor = asyncio.run(v.fetch_fills(MARKET, "ts:1794000001000"))
    assert fills == [] and cursor == "ts:1794000001000" and len(base.gets) == 1


def test_fetch_fills_parses_real_recorded_trade_fixture_and_handles_zero_client_id_and_omitted_fees():
    payload = json.loads((FIXTURES / "lighter-trades-sample-2026-11-20.json").read_text())
    for raw in payload["trades"]:
        assert Trade.from_dict(raw) is not None

    # Trade 0: taker bid (is_maker_ask=True) with bid_client_id_str="0" and taker_fee=50
    t_zero = dict(payload["trades"][0], bid_account_id=ACCOUNT, ask_account_id=999999)
    # Trade 1: taker ask (is_maker_ask=False) with omitted taker_fee (0 fee) and maker_fee=32
    t_omitted = dict(payload["trades"][1], ask_account_id=ACCOUNT, bid_account_id=888888)
    v, base = venue()
    base.responses["/api/v1/trades"] = {"code": 200, "trades": [t_zero, t_omitted]}
    fills, _ = asyncio.run(v.fetch_fills(MARKET, "ts:1795113790000"))
    f_omitted, f_zero = fills  # chronological: t_omitted (1795113790785) then t_zero (1795113790842)
    assert f_zero.fill_id == "41518253080"
    assert f_zero.coid == "41518253080"  # "0" falls back to fill_id, never literal "0"
    assert f_zero.side == "buy"
    assert f_zero.fee == pytest.approx(float(t_zero["usd_amount"]) * 50 / 1e6)
    assert f_omitted.fill_id == "41518252964"
    assert f_omitted.side == "sell"
    assert f_omitted.coid == "36979198084326"
    assert f_omitted.fee == 0.0  # taker_fee omitted when 0


def test_fetch_fills_liquidation_trade_trips_in_liquidation():
    v, base = venue()
    assert not v.in_liquidation()
    base.responses["/api/v1/trades"] = {"code": 200, "trades": [{
        "trade_id": 9, "trade_id_str": "liq-1", "type": "liquidation", "market_id": 139,
        "size": "0.1", "price": "1000", "usd_amount": "100",
        "ask_account_id": ACCOUNT, "bid_account_id": 999,
        "is_maker_ask": False, "timestamp": 1794000001000}]}
    fills, _ = asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000"))
    assert len(fills) == 1
    assert v.in_liquidation()


def test_cancel_handles_unknown_missing_terminal_and_open_orders():
    v, base = venue()
    # Unknown coid -> False, zero REST/signer calls
    assert asyncio.run(v.cancel("never-placed")) is False
    assert base.gets == [] and base.signer.cancel_calls == []

    # Cached terminal order -> True without calling REST or signer
    asyncio.run(v.place(req("h-done")))
    assert asyncio.run(v.cancel("h-done")) is True
    assert base.gets == [] and base.signer.cancel_calls == []

    # Timed-out order not found on REST -> True without calling signer
    base.result = {"status": "timeout", "filled_base": 0.0, "avg_px": None,
                   "err": None, "unresolved": True}
    asyncio.run(v.place(req("h-miss")))
    base.responses["/api/v1/accountOrders"] = {"code": 200, "orders": []}
    assert asyncio.run(v.cancel("h-miss")) is True
    assert base.signer.cancel_calls == []

    # Timed-out order already terminal on REST -> cached and True without calling signer
    asyncio.run(v.place(req("h-term")))
    base.responses["/api/v1/accountOrders"] = acct_order(status="canceled", coi=v._cois["h-term"])
    assert asyncio.run(v.cancel("h-term")) is True
    assert base.signer.cancel_calls == []

    # Timed-out order still open on REST -> calls signer.cancel_order(market_id, order_index)
    asyncio.run(v.place(req("h-open")))
    base.responses["/api/v1/accountOrders"] = acct_order(status="open", filled="0", coi=v._cois["h-open"])
    assert asyncio.run(v.cancel("h-open")) is True
    assert base.signer.cancel_calls == [(139, 77)]

    # Signer error / liquidation / missing signer -> VenueError + liquidation flag
    base.signer.cancel_reply = (None, None, "account_in_liquidation")
    with pytest.raises(VenueError):
        asyncio.run(v.cancel("h-open"))
    assert v.in_liquidation()

    base.signer = None
    with pytest.raises(VenueError, match="signer"):
        asyncio.run(v.cancel("h-open"))


def test_cancel_all_passes_zero_timestamp_for_immediate_tif():
    import lighter

    # Lock in the real Go signer requirement: CANCEL_ALL_TIF_IMMEDIATE requires timestamp_ms=0.
    go_signer = lighter.signer_client.get_signer()
    dummy_key = "0x" + "11" * 40
    assert go_signer.CreateClient(b"https://mainnet.zklighter.elliot.ai", dummy_key.encode(),
                                  304, 4, 12345) is None
    bad = go_signer.SignCancelAllOrders(lighter.SignerClient.CANCEL_ALL_TIF_IMMEDIATE,
                                        1794000000000, 139, 0, 1, 4, 12345)
    assert lighter.signer_client.decode_and_free(bad.err) == "CancelAllTime should be nil"
    good = go_signer.SignCancelAllOrders(lighter.SignerClient.CANCEL_ALL_TIF_IMMEDIATE,
                                         0, 139, 0, 1, 4, 12345)
    assert lighter.signer_client.decode_and_free(good.err) is None
    assert lighter.signer_client.decode_and_free(good.txInfo)

    v, base = venue()
    asyncio.run(v.cancel_all(MARKET))
    assert base.signer.cancel_all_calls == [(lighter.SignerClient.CANCEL_ALL_TIF_IMMEDIATE, 0, 139)]

    base.signer.cancel_all_reply = (None, SimpleNamespace(code=400, message="liquidation"), None)
    with pytest.raises(VenueError):
        asyncio.run(v.cancel_all(MARKET))
    assert v.in_liquidation()

    base.signer = None
    with pytest.raises(VenueError, match="signer"):
        asyncio.run(v.cancel_all(MARKET))


def test_rate_limited_rest_and_tx_calls_raise_rate_limited():
    class Http429(RuntimeError):
        status = 429

    v, base = venue()
    base.result = {"status": "timeout", "filled_base": 0.0, "avg_px": None,
                   "err": None, "unresolved": True}
    asyncio.run(v.place(req("h1")))

    base.responses["/api/v1/accountOrders"] = Http429("429 Too Many Requests")
    with pytest.raises(RateLimited):
        asyncio.run(v.query_order("h1"))

    base.responses["/api/v1/trades"] = Http429("too many")
    with pytest.raises(RateLimited):
        asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000"))

    base.responses["/api/v1/accountOrders"] = {"code": 23000, "message": "Too Many Requests"}
    with pytest.raises(RateLimited):
        asyncio.run(v.query_order("h1"))

    base.responses["/api/v1/trades"] = {"code": 23000, "message": "Too Many Requests"}
    with pytest.raises(RateLimited):
        asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000"))

    base.pos = Http429("rate limit")
    with pytest.raises(RateLimited):
        asyncio.run(v.position(MARKET))

    base.equity = Http429("rate limit")
    with pytest.raises(RateLimited):
        asyncio.run(v.margin_ratio())

    base.pos = RuntimeError("connection reset")
    with pytest.raises(VenueError):
        asyncio.run(v.position(MARKET))

    base.equity = RuntimeError("connection reset")
    with pytest.raises(VenueError):
        asyncio.run(v.margin_ratio())

    base.responses["/api/v1/accountOrders"] = acct_order(status="open", filled="0", coi=v._cois["h1"])
    base.signer.cancel_reply = (None, None, "Too Many Requests")
    with pytest.raises(RateLimited):
        asyncio.run(v.cancel("h1"))

    base.signer.cancel_all_reply = (None, SimpleNamespace(code=23000, message="Too Many Requests"), None)
    with pytest.raises(RateLimited):
        asyncio.run(v.cancel_all(MARKET))

    base.result = {"status": "send-failed", "filled_base": 0.0, "avg_px": None,
                   "err": "Too Many Requests", "unresolved": False}
    assert asyncio.run(v.place(req("h2"))) == RATE_LIMITED

    base.result = Http429("429")
    assert asyncio.run(v.place(req("h3"))) == RATE_LIMITED


def test_rate_limited_venue_pauses_when_lighter_place_returns_rate_limited():
    import time
    v, base = venue()
    events = []
    rl = RateLimitedVenue(v, per_sec=20.0, pause_sec=0.1,
                          log=lambda kind, **d: events.append((kind, d)))
    base.result = {"status": "send-failed", "filled_base": 0.0, "avg_px": None,
                   "err": "RATE_LIMITED: 429", "unresolved": False}

    async def main():
        res = await rl.place(req("h1"))
        t0 = time.monotonic()
        await rl.position(MARKET)
        return res, time.monotonic() - t0

    res, elapsed = asyncio.run(main())
    assert res == RATE_LIMITED
    assert elapsed >= 0.09
    assert events == [("rate_limited", {"venue": "lighter", "call": "place", "pause_sec": 0.1})]


class FakeWS:
    def __init__(self, frames, *, on_send=None):
        self._frames = list(frames)
        self._on_send = on_send
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if self._on_send:
            self._on_send(msg)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        item = self._frames.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, str) else json.dumps(item)


def test_account_orders_feed_subscribes_to_notifications_and_detects_live_liquidation(monkeypatch):
    from entropy_arb import venue_lighter as vl

    now = [1000.0]
    wakes = []
    sent_all = []
    stop = asyncio.Event()

    def connect(*_a, **_kw):
        frames = [
            {"type": "connected"},
            {"type": "subscribed/account_orders", "channel": f"account_orders:139:{ACCOUNT}",
             "orders": {}},
            {"type": "subscribed/notification", "channel": f"notification:{ACCOUNT}",
             "notifs": [{
                 "id": "old-1", "kind": "liquidation", "account_index": ACCOUNT,
                 "created_at": "2024-01-15T10:30:00Z", "ack": False,
                 "content": {"id": "old-1", "is_ask": False, "usdc_amount": "100",
                             "size": "0.1", "market_index": 139, "price": "1000",
                             "timestamp": 900, "avg_price": "1000"},
             }]},
            {"type": "update/notification", "channel": f"notification:{ACCOUNT}",
             "notifs": [
                 {"id": "ann-1", "kind": "announcement", "account_index": ACCOUNT,
                  "content": {"title": "note", "content": "hi", "created_at": 1001}},
                 {"id": "del-1", "kind": "deleverage", "account_index": ACCOUNT,
                  "content": {"id": "del-1", "usdc_amount": "10", "size": "0.01",
                              "market_index": 139, "settlement_price": "1000", "timestamp": 1001}},
             ]},
        ]
        ws = FakeWS(frames)

        def check_pre_liq():
            # After historical snapshot, announcement, and deleverage, still not liquidating.
            assert not feed.liquidating
            assert not adapter.in_liquidation()
            now[0] = 1005.0
            return {
                "type": "update/notification", "channel": f"notification:{ACCOUNT}",
                "notifs": [{
                    "id": "liq-live", "kind": "liquidation", "account_index": ACCOUNT,
                    "created_at": "2026-11-20T00:00:00Z", "ack": False,
                    "content": {"id": "liq-live", "is_ask": True, "usdc_amount": "1500.50",
                                "size": "1.5", "market_index": 139, "price": "1000",
                                "timestamp": 1005, "avg_price": "1000"},
                }],
            }

        def finish():
            stop.set()
            raise StopAsyncIteration

        ws._frames.extend([check_pre_liq, finish])
        sent_all.append(ws.sent)
        return ws

    monkeypatch.setattr(vl, "ws_connect", connect)
    v, base = venue()
    feed = vl.AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer(),
                                notify=lambda: wakes.append(1), clock=lambda: now[0])
    base.orders_feed = feed
    adapter = LighterHedgeVenue(base, MARKET)

    asyncio.run(feed.run(stop))
    assert sent_all[0] == [
        {"type": "subscribe", "channel": f"account_orders/139/{ACCOUNT}", "auth": "auth-token"},
        {"type": "subscribe", "channel": f"notification/{ACCOUNT}", "auth": "auth-token"},
        {"type": "subscribe", "channel": f"account_all_trades/{ACCOUNT}", "auth": "auth-token"},
    ]
    assert feed.liquidating is True
    assert adapter.in_liquidation() is True
    assert wakes == [1]


def test_account_orders_feed_snapshot_liquidation_after_start_trips_halt(monkeypatch):
    from entropy_arb import venue_lighter as vl

    now = [1000.0]
    wakes = []
    stop = asyncio.Event()

    def connect(*_a, **_kw):
        def snap():
            stop.set()
            return {
                "type": "subscribed/notification", "channel": f"notification:{ACCOUNT}",
                "notifs": [{
                    "id": "liq-snap", "kind": "liquidation", "account_index": ACCOUNT,
                    "created_at": "1970-01-01T00:16:45.000000123Z", "ack": False,
                    "content": {"id": "liq-snap"},  # missing content.timestamp falls back to created_at (1005s)
                }],
            }

        return FakeWS([{"type": "connected"}, snap])

    monkeypatch.setattr(vl, "ws_connect", connect)
    feed = vl.AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer(),
                                notify=lambda: wakes.append(1), clock=lambda: now[0])
    asyncio.run(feed.run(stop))
    assert feed.liquidating is True and wakes == [1]


def test_account_orders_feed_canceled_liquidation_order_sets_liquidation_flag():
    from entropy_arb import venue_lighter as vl

    wakes = []
    feed = vl.AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer(),
                                notify=lambda: wakes.append(1))
    feed._handle_orders({"orders": {"139": [{"status": "canceled-liquidation"}]}})
    assert feed.liquidating is True and wakes == [1]


def test_account_orders_feed_preserves_down_since_across_failed_reconnects(monkeypatch):
    from entropy_arb import venue_lighter as vl

    now = [10.0]
    seen_down_on_sleep = []
    seen_down_on_connect = []
    stop = asyncio.Event()
    attempt = [0]

    def connect(*_a, **_kw):
        attempt[0] += 1
        seen_down_on_connect.append(feed.down_since)
        if attempt[0] <= 2:
            now[0] += 1.0
            raise RuntimeError(f"fail-{attempt[0]}")
        if attempt[0] == 3:
            def close_after_ready():
                assert feed.down_since is None
                now[0] = 25.0
                raise StopAsyncIteration
            return FakeWS([
                {"type": "connected"},
                {"type": "subscribed/account_orders", "orders": {}},
                close_after_ready,
            ])
        # 4th attempt sees down_since=25.0 from the clean close, then stops
        stop.set()
        return FakeWS([])

    async def fake_sleep(_sec):
        seen_down_on_sleep.append(feed.down_since)
        now[0] += 2.0

    monkeypatch.setattr(vl, "ws_connect", connect)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    feed = vl.AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer(),
                                clock=lambda: now[0])
    asyncio.run(feed.run(stop))
    # Initial down_since at t=10.0 is preserved across fail-1 (t=11) and fail-2 (t=14), not reset!
    assert seen_down_on_sleep == [10.0, 10.0]
    assert seen_down_on_connect[:3] == [10.0, 10.0, 10.0]
    assert seen_down_on_connect[3] == 25.0


def test_lighter_book_feed_preserves_down_since_across_failures_clean_close_and_diff_gap(monkeypatch):
    from entropy_arb import feeds as feeds_mod

    now = [10.0]
    seen_down_on_sleep = []
    down_at_gap = []
    stop = asyncio.Event()
    attempt = [0]
    book = OrderBook()

    def connect(*_a, **_kw):
        attempt[0] += 1
        if attempt[0] <= 2:
            now[0] += 1.0
            raise RuntimeError(f"book-fail-{attempt[0]}")

        def check_after_gap():
            down_at_gap.append(feed.down_since)
            assert feed.down_since == 20.0
            now[0] = 22.0
            return {
                "type": "subscribed/order_book", "channel": "order_book:139",
                "order_book": {"nonce": 10, "bids": [{"price": "100", "size": "1"}],
                               "asks": [{"price": "101", "size": "1"}]},
            }

        def check_resynced_then_clean_close():
            assert feed.down_since is None
            now[0] = 30.0
            raise StopAsyncIteration

        return FakeWS([
            {"type": "connected"},
            {"type": "subscribed/order_book", "channel": "order_book:139",
             "order_book": {"nonce": 1, "bids": [{"price": "100", "size": "1"}],
                            "asks": [{"price": "101", "size": "1"}]}},
            lambda: (now.__setitem__(0, 20.0) or {
                "type": "update/order_book", "channel": "order_book:139",
                "order_book": {"begin_nonce": 5, "nonce": 6, "bids": [], "asks": []},
            }),
            check_after_gap,
            check_resynced_then_clean_close,
        ])

    async def fake_sleep(_sec):
        seen_down_on_sleep.append(feed.down_since)
        if len(seen_down_on_sleep) >= 3:
            stop.set()
        now[0] += 2.0

    monkeypatch.setattr(feeds_mod, "ws_connect", connect)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    feed = feeds_mod.LighterBookFeed("LIGHTER", "wss://example/stream", 139, book,
                                     lambda: None, clock=lambda: now[0])
    asyncio.run(feed.run(stop))
    # Failed reconnects preserve t=10.0; clean close records t=30.0 during backoff sleep; diff gap recorded t=20.0
    assert down_at_gap == [20.0]
    assert seen_down_on_sleep == [10.0, 10.0, 30.0]


def _sdk_order(*, coi, status, filled="0.0000", initial="1.0000", filled_quote="0.000000"):
    raw = {
        "order_index": 777, "client_order_index": coi, "order_id": "777",
        "client_order_id": str(coi), "market_index": 139, "owner_account_index": ACCOUNT,
        "initial_base_amount": initial, "price": "1000.50", "nonce": 1,
        "remaining_base_amount": "0.0000", "is_ask": False, "base_size": 10000,
        "base_price": 100050, "filled_base_amount": filled, "filled_quote_amount": filled_quote,
        "side": "buy", "type": "market", "time_in_force": "immediate-or-cancel",
        "reduce_only": False, "trigger_price": "0.00", "order_expiry": 0,
        "status": status, "trigger_status": "na", "trigger_time": 0,
        "parent_order_index": 0, "parent_order_id": "0",
        "to_trigger_order_id_0": "0", "to_trigger_order_id_1": "0", "to_cancel_order_id_0": "0",
        "block_height": 100, "timestamp": 1794000000, "created_at": 1794000000,
        "updated_at": 1794000000, "transaction_time": 1794000000,
        "integrator_fee_collector_index": "0", "integrator_maker_fee": "0",
        "integrator_taker_fee": "0", "order_flags": 0, "order_version": 0,
        "market_symbol": "SNDK", "market_kind": "perp",
    }
    assert Order.from_dict(raw) is not None
    return raw


def test_real_send_taker_and_account_orders_feed_map_filled_partial_and_timeout_with_sdk_schema():
    from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf
    from entropy_arb.venue_lighter import AccountOrdersFeed, LighterVenue

    conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=MARKET,
                     fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                     lighter_profile=LIGHTER_PROFILES["lighter"],
                     lighter_creds=LighterCreds(ACCOUNT, 4, "0x1"))
    real_base = LighterVenue(conf, session=object(), settle_timeout_sec=0.03)
    real_base.market_id, real_base.size_decimals, real_base.price_decimals = 139, 4, 2
    real_base.min_base, real_base.min_quote = 0.0035, 10.0

    async def go():
        feed = AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer())
        real_base.orders_feed = feed
        planned = []
        rest_orders = {}

        class FakeTxSigner(Signer):
            async def create_order(self, **kw):
                coi = kw["client_order_index"]
                if planned:
                    order = planned.pop(0)
                    order = dict(order, client_order_index=coi, client_order_id=str(coi))
                    assert Order.from_dict(order) is not None
                    feed._handle_orders({"orders": {"139": [order]}})
                return None, SimpleNamespace(code=200), None

        async def fake_get(path, params=None, headers=None):
            if path == "/api/v1/accountOrders":
                coi = int(params["client_order_indexes"])
                return {"code": 200, "orders": [rest_orders[coi]] if coi in rest_orders else []}
            raise AssertionError(path)

        real_base.signer = FakeTxSigner()
        real_base._get = fake_get
        adapter = LighterHedgeVenue(real_base, MARKET)

        # 1. Filled via real send_taker + AccountOrdersFeed
        planned.append(_sdk_order(coi=1, status="filled", filled="1.0000",
                                  filled_quote="1000.000000"))
        assert await adapter.place(req("h-fill")) == ACCEPTED
        st_fill = await adapter.query_order("h-fill")
        assert (st_fill.state, st_fill.filled_qty) == (FILLED, 1.0)

        # 2. Partial IOC (canceled-not-enough-liquidity) via real send_taker + AccountOrdersFeed
        planned.append(_sdk_order(coi=2, status="canceled-not-enough-liquidity",
                                  filled="0.2500", filled_quote="250.000000"))
        assert await adapter.place(req("h-part")) == ACCEPTED
        st_part = await adapter.query_order("h-part")
        assert (st_part.state, st_part.filled_qty) == (CANCELED, 0.25)

        # 3. Settle timeout -> UNKNOWN -> REST /api/v1/accountOrders resolves partial fill
        assert await adapter.place(req("h-timeout")) == UNKNOWN
        coi_to = adapter._cois["h-timeout"]
        rest_orders[coi_to] = _sdk_order(coi=coi_to, status="canceled-too-much-slippage",
                                         filled="0.4000", filled_quote="400.000000")
        st_to = await adapter.query_order("h-timeout")
        assert (st_to.state, st_to.filled_qty) == (CANCELED, 0.4)

    asyncio.run(go())


def test_load_uses_recorded_sndk_orderbook_fixture_and_rejects_inactive_market():
    from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf
    from entropy_arb.venue_lighter import LighterVenue

    ob_fixture = json.loads((FIXTURES / "lighter-orderbook-sndk-2026-11-20.json").read_text())

    def make_adapter(data):
        conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=MARKET,
                         fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                         lighter_profile=LIGHTER_PROFILES["lighter"],
                         lighter_creds=LighterCreds(ACCOUNT, 4, "0x1"))
        base = LighterVenue(conf, session=object(), settle_timeout_sec=1.0)

        async def fake_get(path, params=None, headers=None):
            assert path == "/api/v1/orderBooks"
            return data

        base._get = fake_get
        return LighterHedgeVenue(base, MARKET)

    # Recorded snapshot shows SNDK is currently inactive; load() must refuse to trade it.
    with pytest.raises(RuntimeError, match="inactive"):
        asyncio.run(make_adapter(ob_fixture).load())

    active = {"code": 200, "order_books": [dict(ob_fixture["order_books"][0], status="active")]}
    adapter = make_adapter(active)
    asyncio.run(adapter.load())
    meta = adapter.meta(MARKET)
    assert adapter.base.market_id == 139
    assert (meta.qty_step, meta.min_qty, meta.min_notional, meta.price_tick) == (
        0.0001, 0.0035, 10.0, 0.01)


def test_from_env_rejects_non_integer_indices_and_accepts_explicit_env():
    with pytest.raises(RuntimeError, match="LIGHTER_MAIN_ACCOUNT_INDEX"):
        LighterHedgeVenue.from_env(
            object(), "SNDK",
            env={"LIGHTER_MAIN_ACCOUNT_INDEX": "abc", "LIGHTER_MAIN_KEY_INDEX": "4",
                 "LIGHTER_MAIN_API_PRIVATE_KEY": "0x1"})

    v = LighterHedgeVenue.from_env(
        object(), "SNDK",
        env={"LIGHTER_MAIN_ACCOUNT_INDEX": " 7 ", "LIGHTER_MAIN_KEY_INDEX": " 4 ",
             "LIGHTER_MAIN_API_PRIVATE_KEY": " 0xabc "})
    assert (v.base.conf.lighter_creds.account_index,
            v.base.conf.lighter_creds.api_key_index,
            v.base.conf.lighter_creds.api_private_key) == (7, 4, "0xabc")


def test_close_delegates_to_base_close():
    v, base = venue()
    closed = []

    async def fake_close():
        closed.append(True)

    base.close = fake_close
    asyncio.run(v.close())
    assert closed == [True]


def test_fetch_fills_raises_instead_of_dropping_fills_when_page_cap_reached():
    v, base = venue()

    def endless_newer_pages(params):
        return {
            "code": 200,
            "next_cursor": "more",
            "trades": [{
                "trade_id": 1, "trade_id_str": "t1", "market_id": 139, "size": "0.1",
                "price": "1000", "usd_amount": "100", "ask_account_id": ACCOUNT,
                "bid_account_id": 999, "timestamp": 1794000005000,
            }],
        }

    base.responses["/api/v1/trades"] = endless_newer_pages
    with pytest.raises(VenueError, match="page limit"):
        asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000"))


def test_position_and_margin_raise_rate_limited_on_json_23000_from_real_account_path():
    from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf
    from entropy_arb.venue_lighter import LighterVenue

    conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=MARKET,
                     fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                     lighter_profile=LIGHTER_PROFILES["lighter"],
                     lighter_creds=LighterCreds(ACCOUNT, 4, "0x1"))
    real_base = LighterVenue(conf, session=object(), settle_timeout_sec=1.0)
    real_base.market_id = 139

    async def fake_get(path, params=None, headers=None):
        assert path == "/api/v1/account"
        return {"code": 23000, "message": "Too Many Requests"}

    real_base._get = fake_get
    adapter = LighterHedgeVenue(real_base, MARKET)

    with pytest.raises(RateLimited):
        asyncio.run(adapter.position(MARKET))
    with pytest.raises(RateLimited):
        asyncio.run(adapter.margin_ratio())


def test_recorded_empty_mainnet_account_fixtures_map_cleanly():
    orders_payload = json.loads(
        (FIXTURES / "lighter-account-orders-empty-2026-11-20.json").read_text()
    )
    trades_payload = json.loads(
        (FIXTURES / "lighter-account-trades-empty-2026-11-20.json").read_text()
    )
    v, base = venue()
    base.result = {"status": "timeout", "filled_base": 0.0, "avg_px": None,
                   "err": None, "unresolved": True}
    asyncio.run(v.place(req("h-empty")))
    base.responses["/api/v1/accountOrders"] = orders_payload
    base.responses["/api/v1/trades"] = trades_payload
    assert asyncio.run(v.query_order("h-empty")) is None
    assert asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000")) == ([], "ts:1794000000000")


def test_real_send_taker_refusal_is_venue_rejected_but_a_transport_exception_is_not():
    from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf
    from entropy_arb.maker.venue import VenueError, VenueRejected
    from entropy_arb.venue_lighter import LighterVenue

    conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=MARKET,
                     fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                     lighter_profile=LIGHTER_PROFILES["lighter"],
                     lighter_creds=LighterCreds(ACCOUNT, 4, "0x1"))
    base = LighterVenue(conf, session=object(), settle_timeout_sec=0.03)
    base.market_id, base.size_decimals, base.price_decimals = 139, 4, 2
    base.min_base, base.min_quote = 0.0035, 10.0
    reply = []

    class FakeTxSigner(Signer):
        async def create_order(self, **kw):
            if isinstance(reply[0], Exception):
                raise reply[0]
            return reply[0]

    base.signer = FakeTxSigner()
    adapter = LighterHedgeVenue(base, MARKET)
    # the SDK turns an HTTP 400 (BadRequestException) into (None, None, err): never executed
    reply[:] = [(None, None, "(400) Reason: Bad Request ... invalid nonce")]
    with pytest.raises(VenueRejected):
        asyncio.run(adapter.place(req("h-400")))
    reply[:] = [(None, SimpleNamespace(code=21120, message="invalid nonce"), None)]
    with pytest.raises(VenueRejected):
        asyncio.run(adapter.place(req("h-refused")))
    reply[:] = [ConnectionResetError("connection reset by peer")]  # raised: may have gone out
    with pytest.raises(VenueError) as e:
        asyncio.run(adapter.place(req("h-transport")))
    assert not isinstance(e.value, VenueRejected)


def test_ws_trades_reach_fill_subscribers_with_the_rest_fill_id(monkeypatch):
    from entropy_arb import venue_lighter as vl

    payload = json.loads((FIXTURES / "lighter-trades-sample-2026-11-20.json").read_text())
    ours = dict(payload["trades"][1], ask_account_id=ACCOUNT, bid_account_id=888888)
    other = dict(payload["trades"][0], ask_account_id=1, bid_account_id=2)
    liq = dict(ours, trade_id=7, trade_id_str="7", type="liquidation")
    stop, wakes = asyncio.Event(), []

    def connect(*_a, **_kw):
        def finish():
            stop.set()
            raise StopAsyncIteration
        return FakeWS([
            {"type": "connected"},
            {"type": "subscribed/account_all_trades", "trades": {"139": [ours]}},  # history: skipped
            {"type": "update/account_all_trades", "trades": {"139": [other, ours], "5": [ours]}},
            {"type": "update/account_all_trades", "trades": {"139": [liq]}},
            finish])

    monkeypatch.setattr(vl, "ws_connect", connect)
    v, base = venue()
    feed = vl.AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer(),
                                notify=lambda: wakes.append(1))
    base.start_tasks = lambda stop, notify, live: (setattr(base, "orders_feed", feed), [])[1]
    pushed = []
    v.subscribe_fills(pushed.append)

    async def go():
        tasks = v.start_tasks(stop)                      # includes the keepalive loop
        await feed.run(stop)
        await asyncio.gather(*tasks)

    asyncio.run(go())
    base.responses["/api/v1/trades"] = {"code": 200, "trades": [ours]}
    rest, _ = asyncio.run(v.fetch_fills(MARKET, "ts:0"))
    assert [f.fill_id for f in pushed] == [rest[0].fill_id, "7"] and pushed[0] == rest[0]
    assert v.in_liquidation() and len(wakes) == 2


def test_place_result_carries_the_signing_and_send_tx_stamps():
    v, base = venue()
    now = [100.0]
    v.clock = lambda: now[0]
    real = base.send_taker

    async def send_taker(**kw):
        now[0] = 100.4                                # sign + sendTx took 0.4 s
        base.last_tx_ack = now[0]
        return await real(**kw)

    base.send_taker = send_taker
    led = Ledger(":memory:")
    h = Hedger(RateLimitedVenue(v, per_sec=100.0, pause_sec=0.01, log=lambda kind, **d: None),
               led, MARKET, "t1", clock=lambda: now[0], slip_bps=5.0, unknown_window_sec=10.0)
    asyncio.run(h.step(1.0))
    (res,) = led.events("place_result")
    assert res["t_send"] == 100.0 and res["t_tx_ack"] == 100.4 and v.send_stamps == {}
    base.last_tx_ack = 50.0                           # stale ack from an earlier order: not stamped
    base.send_taker = real
    asyncio.run(v.place(req("h2")))
    assert v.send_stamps["h2"] == {"t_send": 100.4}


def test_auth_refresh_waits_for_the_trade_frame_that_trails_an_order(monkeypatch):
    # live 2026-12-05 15:20: the 8-minute auth refresh fired on the hedge's status frame and
    # dropped its trade frame, so the fill waited for REST
    from entropy_arb import venue_lighter as vl

    payload = json.loads((FIXTURES / "lighter-trades-sample-2026-11-20.json").read_text())
    ours = dict(payload["trades"][1], ask_account_id=ACCOUNT, bid_account_id=888888)
    now, stop, conns = [1000.0], asyncio.Event(), []

    def late():
        now[0] += vl.AUTH_REFRESH_SEC + 1
        return {"type": "update/account_orders", "orders": {"139": [
            {"client_order_index": 5, "status": "filled", "filled_base_amount": "1",
             "filled_quote_amount": "100"}]}}

    def finish():
        stop.set()
        raise StopAsyncIteration

    def connect(*_a, **_kw):
        conns.append(1)
        if len(conns) > 1:                               # reconnected: the trade frame is gone
            return FakeWS([finish])
        return FakeWS([{"type": "connected"},
                       {"type": "subscribed/account_orders", "orders": {}},
                       late,
                       {"type": "update/account_all_trades", "trades": {"139": [ours]}},
                       finish])

    monkeypatch.setattr(vl, "ws_connect", connect)
    feed = vl.AccountOrdersFeed("LIGHTER", "wss://example/stream", 139, ACCOUNT, Signer(),
                                clock=lambda: now[0])
    got = []
    feed.on_trades = got.extend

    async def go():
        fut = feed.watch(5)
        await feed.run(stop)
        return fut.result()

    assert asyncio.run(go())["status"] == "filled"
    assert got == [ours] and len(conns) == 1


def test_start_tasks_keeps_the_send_tx_pool_warm_until_stopped():
    v, base = venue()
    warms = []

    async def warm_signer():
        warms.append(1)

    base.warm_signer = warm_signer
    v.keepalive_sec = 0.01

    async def go():
        stop = asyncio.Event()
        tasks = v.start_tasks(stop)
        await asyncio.sleep(0.055)
        stop.set()
        await asyncio.gather(*tasks)
        n = len(warms)
        await asyncio.sleep(0.03)
        return n

    n = asyncio.run(go())
    assert n >= 3 and len(warms) == n


def test_proxy_propagates_to_rest_signer_keepalive_and_ws_feeds(monkeypatch):
    from entropy_arb import feeds as feeds_mod
    from entropy_arb import venue_lighter as vl
    from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf

    proxy = "http://127.0.0.1:7898"
    conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=MARKET,
                     fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                     lighter_profile=LIGHTER_PROFILES["lighter"],
                     lighter_creds=LighterCreds(ACCOUNT, 1, "deadbeef"))

    class FakeResp:
        status = 200

        def __init__(self, payload):
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def raise_for_status(self):
            pass

        async def json(self):
            return self._payload

        async def read(self):
            return b"ok"

    class FakeSession:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return FakeResp({"ok": True})

    # 1. REST _get & warm_signer proxy handling (set vs unset)
    s_proxy, s_none = FakeSession(), FakeSession()
    lv_proxy = vl.LighterVenue(conf, s_proxy, 10.0, proxy=proxy)
    lv_none = vl.LighterVenue(conf, s_none, 10.0, proxy=None)
    asyncio.run(lv_proxy._get("/api/v1/status"))
    asyncio.run(lv_none._get("/api/v1/status"))
    assert s_proxy.calls[0][1]["proxy"] == proxy
    assert "proxy" not in s_none.calls[0][1]

    # 2. SignerClient gets proxy BEFORE check_client() and warm_signer passes proxy
    pool_proxy = FakeSession()
    checked_with = []

    class FakeSignerClient:
        def __init__(self, **_kw):
            self.api_client = SimpleNamespace(
                configuration=SimpleNamespace(proxy=None),
                rest_client=SimpleNamespace(proxy=None, pool_manager=pool_proxy),
            )

        def check_client(self):
            checked_with.append((self.api_client.configuration.proxy, self.api_client.rest_client.proxy))
            return None

        def create_auth_token_with_expiry(self):
            return "auth-token", None

    import lighter
    monkeypatch.setattr(lighter, "SignerClient", FakeSignerClient)
    lv_proxy.init_signer()
    assert checked_with == [(proxy, proxy)]
    asyncio.run(lv_proxy.warm_signer())
    assert pool_proxy.calls[0][1]["proxy"] == proxy

    # 3. WebSocket feeds pass proxy ONLY when configured (otherwise preserve websockets default proxy=True)
    ws_calls = []

    def fake_ws_connect(url, **kw):
        ws_calls.append((url, kw))

        def finish():
            stop.set()
            raise StopAsyncIteration

        return FakeWS([finish])

    monkeypatch.setattr(feeds_mod, "ws_connect", fake_ws_connect)
    monkeypatch.setattr(vl, "ws_connect", fake_ws_connect)
    stop = asyncio.Event()

    lv_proxy.market_id = 139
    lv_none.market_id = 139
    lv_none.signer = lv_proxy.signer

    async def go_ws():
        for lv, expected in ((lv_proxy, proxy), (lv_none, None)):
            tasks = lv.start_tasks(stop, lambda: None, live=True)
            assert lv.book_feed.proxy == expected and lv.orders_feed.proxy == expected
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            stop.clear()
            await lv.book_feed.run(stop)
            stop.clear()
            await lv.orders_feed.run(stop)

    asyncio.run(go_ws())

    assert ws_calls[0][1]["proxy"] == proxy and ws_calls[1][1]["proxy"] == proxy
    assert "proxy" not in ws_calls[2][1] and "proxy" not in ws_calls[3][1]

    # 4. LighterHedgeVenue.from_env forwards proxy
    env = {"LIGHTER_MAIN_ACCOUNT_INDEX": "123", "LIGHTER_MAIN_KEY_INDEX": "0",
           "LIGHTER_MAIN_API_PRIVATE_KEY": "deadbeef"}
    hv = LighterHedgeVenue.from_env(s_proxy, MARKET, env=env, proxy=proxy)
    assert hv.base.proxy == proxy


def test_keepalive_warms_signer_immediately_on_start():
    v, base = venue()
    warms = []

    async def warm_signer():
        warms.append(1)

    base.warm_signer = warm_signer
    v.keepalive_sec = 60.0

    async def go():
        stop = asyncio.Event()
        tasks = v.start_tasks(stop)
        await asyncio.sleep(0.01)
        stop.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())
    assert len(warms) == 1


def test_warm_http_pings_root_and_warms_signer():
    from entropy_arb import venue_lighter as vl

    lv = object.__new__(vl.LighterVenue)
    lv.name = "LIGHTER"
    lv.signer = None
    gets = []
    warms = []

    async def fake_get(path, params=None, headers=None):
        gets.append(path)
        return {}

    async def fake_warm_signer():
        warms.append(1)

    lv._get = fake_get
    lv.warm_signer = fake_warm_signer
    asyncio.run(lv.warm_http())
    assert gets == ["/"] and len(warms) == 1


def test_a_failed_rest_get_logs_status_edge_headers_and_body_before_raising(caplog):
    # live 2026-12-13: bare "405 Not Allowed" with nothing to tell CloudFront from the origin
    import aiohttp
    from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf
    from entropy_arb.venue_lighter import LighterVenue

    class Resp:
        status, reason = 405, "Not Allowed"
        headers = {"Via": "1.1 x.cloudfront.net (CloudFront)", "X-Cache": "Error from cloudfront",
                   "Server": "nginx"}
        request_info, history = SimpleNamespace(real_url="u"), ()

        async def text(self):
            return "<html>405 Not Allowed</html>" + "x" * 500

        def raise_for_status(self):
            raise aiohttp.ClientResponseError(self.request_info, (), status=405,
                                              message="Not Allowed")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Session:
        def get(self, url, **kw):
            return Resp()

    conf = VenueConf(key="hedge", kind="lighter", label="LIGHTER", symbol=MARKET,
                     fee_bps=0.0, cap_usd=0.0, orders_per_min=60,
                     lighter_profile=LIGHTER_PROFILES["lighter"],
                     lighter_creds=LighterCreds(ACCOUNT, 4, "0x1"))
    base = LighterVenue(conf, session=Session(), settle_timeout_sec=1.0)
    caplog.set_level("WARNING", logger="lighter")
    with pytest.raises(aiohttp.ClientResponseError):
        asyncio.run(base._get("/api/v1/trades"))
    msg = caplog.text
    assert "/api/v1/trades -> 405 Not Allowed" in msg and "Error from cloudfront" in msg
    assert "nginx" in msg and "x" * 200 not in msg            # body prefix only
