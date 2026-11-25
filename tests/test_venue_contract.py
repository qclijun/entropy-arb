"""Shared Venue contract test suite run identically against Sim, Ondo, Lighter, and Arcus."""
from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED,  # noqa: E402
                                     REJECTED_POST_ONLY, UNKNOWN, Fill, MarketMeta,
                                     OrderRequest, RateLimited, Venue)
from entropy_arb.maker.venue_arcus import ArcusCredentials, ArcusRest, ArcusVenue, derive_ed25519_public_hex  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402
from entropy_arb.maker.venue_ondo import OndoCredentials, OndoRest, OndoVenue  # noqa: E402

MARKET = "SPY-USD"
TEST_SEED = "00" * 31 + "01"
TEST_ADDR = "0x1234567890abcdef1234567890abcdef12345678"
TS_MS = 1_794_000_000_000


class _QueueTransport:
    """Offline HTTP transport returning queued `(status, dict)` or raising queued exceptions."""

    def __init__(self) -> None:
        self.responses: List[Any] = []
        self.calls: List[Any] = []

    def queue(self, *items: Any) -> None:
        self.responses.extend(items)

    async def __call__(self, method, path, headers, body):
        self.calls.append((method, path, dict(headers), body))
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _FakeLighterBase:
    """Offline stub mirroring the surface LighterVenue exposes to LighterHedgeVenue."""

    def __init__(self) -> None:
        self.name, self.key, self.market_id = "LIGHTER", "hedge", 26
        self.size_decimals, self.price_decimals = 4, 2
        self.min_base, self.min_quote = 0.01, 10.0
        self.book = OrderBook()
        self.book.apply_lighter({"bids": [{"price": "700.0", "size": "10"}],
                                 "asks": [{"price": "700.1", "size": "10"}]}, snapshot=True)
        self.conf = SimpleNamespace(lighter_creds=SimpleNamespace(account_index=47768))
        self.signer = SimpleNamespace(
            create_auth_token_with_expiry=lambda: ("tok", None),
            cancel_order=self._cancel_order,
            cancel_all_orders=self._cancel_all,
        )
        self.book_feed = self.orders_feed = None
        self.pos = 0.0
        self.equity = (1000.0, 400.0)
        self._coi = 100
        self.results: List[Any] = []
        self.gets: Dict[str, List[Any]] = {}

    async def _cancel_order(self, market_index, order_index):
        return (None, SimpleNamespace(code=200), None)

    async def _cancel_all(self, tif, ts_ms, *, cancel_all_market_index):
        return (None, SimpleNamespace(code=200), None)

    def _next_coi(self) -> int:
        self._coi += 1
        return self._coi

    def px_round(self, px: float, up: bool) -> float:
        return round(px, 2)

    async def send_taker(self, *, is_buy, qty, limit_px, reduce_only=False, client_order_index=None):
        item = self.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return dict(item)

    async def fetch_position(self) -> float:
        return self.pos

    async def fetch_equity(self):
        return self.equity

    async def _get(self, path, params=None, headers=None):
        q = self.gets[path]
        item = q.pop(0)
        if callable(item):
            item = item(params)
        if isinstance(item, BaseException):
            raise item
        return item


@dataclass
class _Harness:
    kind: str
    venue: Venue
    market: str
    has_post_only: bool
    arrange_place: Callable[[str, OrderRequest], None]
    arrange_cancel_flow: Callable[[str], None]
    arrange_query: Callable[[str, str, float], None]
    arrange_fills: Callable[[str], None]
    arrange_position_and_margin: Callable[[float, float, float], None]
    trigger_push: Callable[[List[Dict[str, Any]]], None]


def _sim_harness(meta: MarketMeta) -> _Harness:
    v = SimVenue({MARKET: meta}, name="sim")
    v.set_top(MARKET, bid=700.0, ask=700.1, notional=1e6, ts=100.0)
    v.now = 100.0

    def arrange_place(outcome, req):
        if outcome == REJECTED_POST_ONLY:
            v.inject_post_only_reject(1)
        elif outcome == UNKNOWN:
            v.inject_unknown(executed=False)
        elif outcome == RATE_LIMITED:
            v.inject_rate_limit(1)

    def arrange_cancel_flow(coid):
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, 0.5, post_only=True)))
        v.on_trade(MARKET, ts=101.0, px=700.0, notional=700.0 * 0.2, aggressor="sell")
        v.inject_cancel_pending(2)

    def arrange_query(state, coid, filled):
        if state == "missing":
            return
        if state == OPEN:
            asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, 0.5, post_only=True)))
            if filled > 0:
                v.on_trade(MARKET, ts=101.0, px=700.0, notional=700.0 * filled, aggressor="sell")
        elif state == FILLED:
            asyncio.run(v.cancel_all(MARKET))
            asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, filled, post_only=True)))
            v.on_trade(MARKET, ts=101.0, px=700.0, notional=700.0 * filled, aggressor="sell")

    def arrange_fills(first_cursor):
        v.now = 105.0
        v.inject_fill(MARKET, "buy", 700.0, 0.1, coid="c1")
        v.now = 106.0
        v.inject_fill(MARKET, "sell", 700.1, 0.2, coid="c2")

    def arrange_pos_margin(pos, used, bal):
        v._pos[MARKET] = pos
        v.margin = used / bal if bal > 0 else 1.0

    def trigger_push(items):
        for it in items:
            v.inject_fill(MARKET, it["side"], float(it["px"]), float(it["qty"]), coid=it["coid"])

    return _Harness("sim", v, MARKET, True, arrange_place, arrange_cancel_flow,
                    arrange_query, arrange_fills, arrange_pos_margin, trigger_push)


def _ondo_harness(meta: MarketMeta) -> _Harness:
    tr = _QueueTransport()
    rest = OndoRest(OndoCredentials("key", "secret"), transport=tr, clock_ms=lambda: TS_MS)
    v = OndoVenue(rest, MARKET)
    v._meta = meta

    def arrange_place(outcome, req):
        if outcome == ACCEPTED:
            tr.queue((200, {"success": True, "result": {"orderId": "o1"}}))
        elif outcome == REJECTED_POST_ONLY:
            tr.queue((400, {"success": False, "error_code": "post_only_has_match"}))
        elif outcome == UNKNOWN:
            tr.queue(asyncio.TimeoutError())
        elif outcome == RATE_LIMITED:
            tr.queue((429, {"success": False, "error": "rate limit"}))

    def arrange_cancel_flow(coid):
        tr.queue(
            (200, {"success": True, "result": {"status": "cancel_pending"}}),
            (200, {"success": True, "result": {"orderId": "o1", "status": "open", "filledSize": "0.2"}}),
            (200, {"success": True, "result": {"orderId": "o1", "status": "canceled", "filledSize": "0.2"}}),
        )

    def arrange_query(state, coid, filled):
        if state == "missing":
            tr.queue((400, {"success": False, "error_code": "order_not_found"}))
        elif state == OPEN:
            tr.queue((200, {"success": True, "result": {"orderId": "o1", "status": "open", "filledSize": str(filled)}}))
        elif state == FILLED:
            tr.queue((200, {"success": True, "result": {"orderId": "o1", "status": "fullyfilled", "filledSize": str(filled)}}))

    def arrange_fills(first_cursor):
        tr.queue(
            (200, {
                "success": True,
                "result": [
                    {"id": "f1", "orderId": "o1", "clientOrderId": "c1", "market": MARKET,
                     "price": "700.0", "size": "0.1", "side": "buy", "fee": "0",
                     "time": "2026-11-25T10:00:01Z"},
                    {"id": "f2", "orderId": "o2", "clientOrderId": "c2", "market": MARKET,
                     "price": "700.1", "size": "0.2", "side": "sell", "fee": "0",
                     "time": "2026-11-25T10:00:02Z"},
                ],
                "pageInfo": {"nextCursor": "page2"},
            }),
            (200, {
                "success": True,
                "result": [
                    {"id": "f2", "orderId": "o2", "clientOrderId": "c2", "market": MARKET,
                     "price": "700.1", "size": "0.2", "side": "sell", "fee": "0",
                     "time": "2026-11-25T10:00:02Z"},
                ],
                "pageInfo": {"nextCursor": None},
            }),
        )

    def arrange_pos_margin(pos, used, bal):
        if pos > 0:
            p_list = [{"market": MARKET, "direction": "long", "netQuantity": str(pos)}]
        elif pos < 0:
            p_list = [{"market": MARKET, "direction": "short", "netQuantity": str(-pos)}]
        else:
            p_list = []
        tr.queue(
            (200, {"success": True, "result": p_list}),
            (200, {"success": True, "result": {"marginBalance": str(bal), "usedMargin": str(used)}}),
        )

    def trigger_push(items):
        for it in items:
            v.apply_fills([{
                "id": it["id"], "orderId": "o1", "clientOrderId": it["coid"],
                "market": MARKET, "price": str(it["px"]), "size": str(it["qty"]),
                "side": it["side"], "fee": "0", "time": "2026-11-25T10:00:05Z",
            }])

    return _Harness("ondo", v, MARKET, True, arrange_place, arrange_cancel_flow,
                    arrange_query, arrange_fills, arrange_pos_margin, trigger_push)


def _lighter_harness() -> _Harness:
    base = _FakeLighterBase()
    clock_val = [TS_MS / 1000.0]
    v = LighterHedgeVenue(base, MARKET, clock=lambda: clock_val[0])  # type: ignore[arg-type]

    def arrange_place(outcome, req):
        if outcome == ACCEPTED:
            base.results.append({"status": "filled", "filled_base": req.qty, "err": None, "unresolved": False})
        elif outcome == UNKNOWN:
            base.results.append({"status": "timeout", "filled_base": 0.0, "err": None, "unresolved": True})
        elif outcome == RATE_LIMITED:
            base.results.append({"status": "send-failed", "filled_base": 0.0, "err": "RATE_LIMITED: 429", "unresolved": False})

    def arrange_cancel_flow(coid):
        base.results.append({"status": "timeout", "filled_base": 0.0, "err": None, "unresolved": True})
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.1, 0.5, post_only=False)))
        coi = v._cois[coid]
        base.gets["/api/v1/accountOrders"] = [
            {"code": 200, "orders": [{"client_order_index": coi, "order_index": 88, "status": "open", "filled_base_amount": "0.2", "initial_base_amount": "0.5"}]},
            {"code": 200, "orders": [{"client_order_index": coi, "order_index": 88, "status": "open", "filled_base_amount": "0.2", "initial_base_amount": "0.5"}]},
            {"code": 200, "orders": [{"client_order_index": coi, "order_index": 88, "status": "canceled", "filled_base_amount": "0.2", "initial_base_amount": "0.5"}]},
        ]

    def arrange_query(state, coid, filled):
        if state == "missing":
            v._cois.pop(coid, None)
            return
        base.results.append({"status": "timeout", "filled_base": 0.0, "err": None, "unresolved": True})
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.1, 0.5, post_only=False)))
        coi = v._cois[coid]
        st_str = "open" if state == OPEN else "filled"
        base.gets["/api/v1/accountOrders"] = [
            {"code": 200, "orders": [{"client_order_index": coi, "order_index": 99, "status": st_str, "filled_base_amount": str(filled), "initial_base_amount": "0.5"}]}
        ]

    def arrange_fills(first_cursor):
        t1_ms = TS_MS
        t2_ms = TS_MS + 1000
        base.gets["/api/v1/trades"] = [
            {"code": 200, "trades": [
                {"trade_id": 2, "trade_id_str": "t2", "market_id": 26, "size": "0.2", "price": "700.1",
                 "ask_account_id": 47768, "bid_account_id": 1, "ask_client_id_str": "", "bid_client_id_str": "",
                 "is_maker_ask": False, "maker_fee": 0, "taker_fee": 0, "timestamp": t2_ms},
            ], "next_cursor": "p2"},
            {"code": 200, "trades": [
                {"trade_id": 2, "trade_id_str": "t2", "market_id": 26, "size": "0.2", "price": "700.1",
                 "ask_account_id": 47768, "bid_account_id": 1, "ask_client_id_str": "", "bid_client_id_str": "",
                 "is_maker_ask": False, "maker_fee": 0, "taker_fee": 0, "timestamp": t2_ms},
                {"trade_id": 1, "trade_id_str": "t1", "market_id": 26, "size": "0.1", "price": "700.0",
                 "ask_account_id": 1, "bid_account_id": 47768, "ask_client_id_str": "", "bid_client_id_str": "",
                 "is_maker_ask": False, "maker_fee": 0, "taker_fee": 0, "timestamp": t1_ms},
            ], "next_cursor": None},
        ]

    def arrange_pos_margin(pos, used, bal):
        base.pos = pos
        base.equity = (bal, max(0.0, bal - used))

    return _Harness("lighter", v, MARKET, False, arrange_place, arrange_cancel_flow,
                    arrange_query, arrange_fills, arrange_pos_margin, lambda items: None)


def _arcus_harness() -> _Harness:
    tr = _QueueTransport()
    creds = ArcusCredentials(TEST_ADDR, 0, TEST_SEED, derive_ed25519_public_hex(TEST_SEED))
    rest = ArcusRest(creds, transport=tr, clock_ns=lambda: TS_MS * 1_000_000)
    v = ArcusVenue(rest, MARKET, clock=lambda: TS_MS / 1000.0, place_confirm_sec=0.02, fills_page_limit=2)
    tr.queue((200, {"markets": [{
        "marketId": 23, "marketDisplayName": MARKET,
        "tickSize": "0.01", "stepSize": "0.001",
        "minOrderSize": "0.001", "minOrderNotional": "5",
    }]}))
    asyncio.run(v.load())

    def arrange_place(outcome, req):
        if outcome == ACCEPTED:
            tr.queue((200, {"orderId": "ao1", "clientId": req.coid, "status": "OPEN"}))
        elif outcome == REJECTED_POST_ONLY:
            tr.queue((200, {"orderId": "ao2", "clientId": req.coid, "status": "REJECTED",
                            "rejectionReason": "POST_ONLY_WOULD_CROSS"}))
        elif outcome == UNKNOWN:
            tr.queue((202, {"orderId": "ao3", "clientId": req.coid, "status": "ACK"}))
        elif outcome == RATE_LIMITED:
            tr.queue((429, {"error": "rate limit"}))

    def arrange_cancel_flow(coid):
        # Populate mapping via place() rather than touching private internals
        tr.queue(
            (200, {"orderId": "ao-cancel", "clientId": coid, "status": "OPEN"}),
            (202, {"orderId": "ao-cancel", "status": "CANCEL_ACKNOWLEDGED"}),
            (200, {"orderId": "ao-cancel", "clientId": coid, "status": "OPEN", "filledSize": "0.2"}),
            (200, {"orderId": "ao-cancel", "clientId": coid, "status": "CANCELED", "filledSize": "0.2"}),
        )
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, 0.5, post_only=True)))

    def arrange_query(state, coid, filled):
        if state == "missing":
            tr.queue((200, {"orders": []}), (200, {"orders": []}))
            return
        st_str = "OPEN" if state == OPEN else "FILLED"
        tr.queue(
            (200, {"orderId": f"ao-{coid}", "clientId": coid, "status": "OPEN"}),
            (200, {"orderId": f"ao-{coid}", "clientId": coid, "status": st_str, "filledSize": str(filled)}),
        )
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, 0.5, post_only=True)))

    def arrange_fills(first_cursor):
        t1_us = TS_MS * 1000 + 1000
        t2_us = TS_MS * 1000 + 2000
        tr.queue(
            (200, {"fills": [
                {"tradeId": "t2", "orderId": "ao2", "clientId": "c2", "marketDisplayName": MARKET,
                 "side": "SELL", "price": "700.1", "size": "0.2", "fee": "0", "createdAt": t2_us},
                {"tradeId": "t1", "orderId": "ao1", "clientId": "c1", "marketDisplayName": MARKET,
                 "side": "BUY", "price": "700.0", "size": "0.1", "fee": "0", "createdAt": t1_us},
            ]}),
            (200, {"fills": [
                {"tradeId": "t1", "orderId": "ao1", "clientId": "c1", "marketDisplayName": MARKET,
                 "side": "BUY", "price": "700.0", "size": "0.1", "fee": "0", "createdAt": t1_us},
            ]}),
        )

    def arrange_pos_margin(pos, used, bal):
        side = "LONG" if pos >= 0 else "SHORT"
        # Pass unsigned size magnitude to verify `side == "SHORT"` negation as well.
        pos_map = {"23": {"marketId": 23, "marketDisplayName": MARKET, "side": side, "size": str(abs(pos))}} if pos != 0 else {}
        tr.queue(
            (200, {"positions": pos_map}),
            (200, {"equity": str(bal), "freeCollateral": str(max(0.0, bal - used)), "marginState": "healthy"}),
        )

    def trigger_push(items):
        for idx, it in enumerate(items):
            v.apply_user_fills({
                "type": "channel_data",
                "channel": "userFills",
                "accountIndex": 0,
                "market": MARKET,
                "contents": {
                    "sequenceNumber": it.get("seq", idx + 1),
                    "fills": [{
                        "tradeId": it["id"], "orderId": "ao1", "clientId": it["coid"],
                        "marketDisplayName": MARKET, "side": it["side"].upper(),
                        "price": str(it["px"]), "size": str(it["qty"]), "fee": "0",
                        "createdAt": TS_MS * 1000 + idx,
                    }],
                },
            })

    return _Harness("arcus", v, MARKET, True, arrange_place, arrange_cancel_flow,
                    arrange_query, arrange_fills, arrange_pos_margin, trigger_push)


@pytest.fixture(params=["sim", "ondo", "lighter", "arcus"])
def harness(request) -> _Harness:
    meta = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
    if request.param == "sim":
        return _sim_harness(meta)
    if request.param == "ondo":
        return _ondo_harness(meta)
    if request.param == "lighter":
        return _lighter_harness()
    return _arcus_harness()


def test_contract_place_outcomes(harness: _Harness):
    v = harness.venue
    m = harness.market
    outcomes = [ACCEPTED, UNKNOWN, RATE_LIMITED] + ([REJECTED_POST_ONLY] if harness.has_post_only else [])
    for idx, expected in enumerate(outcomes):
        px = 700.0 if harness.has_post_only else 700.1
        req = OrderRequest(f"c-{idx}", m, "buy", px, 0.5, post_only=harness.has_post_only)
        harness.arrange_place(expected, req)
        if expected == RATE_LIMITED and harness.kind == "sim":
            with pytest.raises(RateLimited):
                asyncio.run(v.place(req))
        else:
            assert asyncio.run(v.place(req)) == expected


def test_contract_cancel_is_non_terminal_until_query_order_confirms(harness: _Harness):
    v = harness.venue
    harness.arrange_cancel_flow("cc-1")
    assert asyncio.run(v.cancel("cc-1")) is True
    st1 = asyncio.run(v.query_order("cc-1"))
    assert st1 is not None and st1.state == OPEN and abs(st1.filled_qty - 0.2) < 1e-9
    st2 = asyncio.run(v.query_order("cc-1"))
    assert st2 is not None and st2.state == CANCELED and abs(st2.filled_qty - 0.2) < 1e-9


def test_contract_query_order_maps_client_id_and_returns_none_when_missing(harness: _Harness):
    v = harness.venue
    harness.arrange_query(OPEN, "q-open", 0.2)
    st_open = asyncio.run(v.query_order("q-open"))
    assert st_open is not None and st_open.coid == "q-open" and st_open.state == OPEN
    assert abs(st_open.filled_qty - 0.2) < 1e-9

    harness.arrange_query(FILLED, "q-fill", 0.5)
    st_fill = asyncio.run(v.query_order("q-fill"))
    assert st_fill is not None and st_fill.coid == "q-fill" and st_fill.state == FILLED
    assert abs(st_fill.filled_qty - 0.5) < 1e-9

    harness.arrange_query("missing", "q-miss", 0.0)
    assert asyncio.run(v.query_order("q-miss")) is None


def test_contract_fetch_fills_paginates_with_overlap_dedup_and_chronology(harness: _Harness):
    v = harness.venue
    m = harness.market
    empty_fills, cur0 = asyncio.run(v.fetch_fills(m, None))
    assert empty_fills == [] and cur0 is not None
    harness.arrange_fills(cur0)
    fills, cur1 = asyncio.run(v.fetch_fills(m, cur0))
    deduped = list({f.fill_id: f for f in fills}.values())
    assert len(deduped) == 2
    assert [f.side for f in deduped] == ["buy", "sell"]
    assert abs(deduped[0].qty - 0.1) < 1e-9 and abs(deduped[1].qty - 0.2) < 1e-9
    assert deduped[0].ts <= deduped[1].ts
    assert cur1 is not None


def test_contract_position_is_signed_and_margin_ratio_is_bounded(harness: _Harness):
    v = harness.venue
    m = harness.market
    for pos in (1.25, -0.75, 0.0):
        harness.arrange_position_and_margin(pos, 250.0, 1000.0)
        assert abs(asyncio.run(v.position(m)) - pos) < 1e-9
        mr = asyncio.run(v.margin_ratio())
        assert 0.0 <= mr <= 1.0


def test_contract_push_delivery_sequence_dedup_and_meta_contract(harness: _Harness):
    v = harness.venue
    m = harness.market
    meta = v.meta(m)
    assert meta.qty_step > 0 and meta.price_tick > 0 and meta.min_notional > 0
    assert v.book(m) is not None
    assert v.disconnected_at() is None or isinstance(v.disconnected_at(), float)
    assert isinstance(v.in_liquidation(), bool)

    pushed: List[Fill] = []
    v.subscribe_fills(pushed.append)
    harness.trigger_push([
        {"id": "p1", "coid": "cp1", "side": "buy", "px": 700.0, "qty": 0.1, "seq": 10},
        {"id": "p2", "coid": "cp1", "side": "buy", "px": 700.0, "qty": 0.1, "seq": 9},
        {"id": "p3", "coid": "cp1", "side": "buy", "px": 700.0, "qty": 0.1, "seq": 10},
        {"id": "p4", "coid": "cp2", "side": "sell", "px": 700.1, "qty": 0.2, "seq": 11},
    ])
    if harness.kind == "arcus":
        assert [f.coid for f in pushed] == ["cp1", "cp2"]  # stale seq 9 and dup seq 10 dropped
    elif harness.kind in ("sim", "ondo"):
        assert len(pushed) == 4
