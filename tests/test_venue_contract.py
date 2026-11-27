"""Shared Venue contract test suite run identically against Sim, Ondo, Lighter, and Arcus."""
from __future__ import annotations

import asyncio
import copy
import os
import sys
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.config import LIGHTER_PROFILES, LighterCreds, VenueConf  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED,  # noqa: E402
                                     REJECTED_POST_ONLY, UNKNOWN, Fill, MarketMeta,
                                     OrderRequest, RateLimited, Venue)
from entropy_arb.maker.venue_arcus import ArcusCredentials, ArcusRest, ArcusVenue, derive_ed25519_public_hex  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402
from entropy_arb.maker.venue_ondo import OndoCredentials, OndoRest, OndoVenue  # noqa: E402
from entropy_arb.venue_lighter import LighterVenue  # noqa: E402
from tests.fixtures import clone_recorded, load_spy_fixtures  # noqa: E402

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


async def _ok_lighter_tx(*_args: Any, **_kwargs: Any) -> Any:
    return (None, SimpleNamespace(code=200), None)


def _pop_queued(queue: List[Any], *call_args: Any) -> Any:
    item = queue.pop(0)
    if callable(item):
        item = item(*call_args)
    if isinstance(item, BaseException):
        raise item
    return item


def _make_recorded_lighter_base(fx: Dict[str, Any]) -> tuple[LighterVenue, Dict[str, List[Any]], List[Any]]:
    """Build a real `LighterVenue` wired to queued recorded GET payloads and mocked taker/signer I/O."""
    conf = VenueConf(
        key="hedge",
        kind="lighter",
        label="RH",
        symbol="SPY",
        fee_bps=0.0,
        cap_usd=0.0,
        orders_per_min=60,
        lighter_profile=LIGHTER_PROFILES["lighter-rh"],
        lighter_creds=LighterCreds(47768, 4, "0x1"),
    )
    base = LighterVenue(conf, session=None, settle_timeout_sec=10.0)  # type: ignore[arg-type]
    base.book.apply_lighter(fx["rh_ws_order_book"]["order_book"], snapshot=True)
    gets: Dict[str, List[Any]] = {}
    results: List[Any] = []

    async def fake_get(path: str, params: Any = None, headers: Any = None) -> Any:
        del headers
        return _pop_queued(gets[path], params)

    async def fake_send_taker(*, is_buy: bool, qty: float, limit_px: float,
                              reduce_only: bool = False, client_order_index: Any = None) -> Dict[str, Any]:
        del is_buy, qty, limit_px, reduce_only, client_order_index
        return dict(_pop_queued(results))

    base._get = fake_get  # type: ignore[method-assign]
    base.send_taker = fake_send_taker  # type: ignore[method-assign]
    base.signer = SimpleNamespace(
        create_auth_token_with_expiry=lambda: ("tok", None),
        cancel_order=_ok_lighter_tx,
        cancel_all_orders=_ok_lighter_tx,
    )
    return base, gets, results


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
    fx = load_spy_fixtures()
    base, gets, results = _make_recorded_lighter_base(fx)
    gets["/api/v1/orderBooks"] = [fx["rh_order_books"]]
    v = LighterHedgeVenue(base, "SPY", name="lighter-rh", clock=lambda: TS_MS / 1000.0)
    asyncio.run(v.load())

    ord_tmpl = fx["rh_account_orders"]["orders"][0]
    sell_tmpl, buy_tmpl = fx["rh_trades"]["trades"][0], fx["rh_trades"]["trades"][1]
    acct_tmpl = fx["lighter_rh_flat_account"]["accounts"][0]
    pos_tmpl = acct_tmpl["positions"][0]

    def arrange_place(outcome, req):
        if outcome == ACCEPTED:
            results.append({"status": "filled", "filled_base": req.qty, "err": None, "unresolved": False})
        elif outcome == UNKNOWN:
            results.append({"status": "timeout", "filled_base": 0.0, "err": None, "unresolved": True})
        elif outcome == RATE_LIMITED:
            results.append({"status": "send-failed", "filled_base": 0.0, "err": "RATE_LIMITED: 429", "unresolved": False})

    def _rh_order(coi: int, order_index: int, status: str, filled: str, remaining: str) -> Dict[str, Any]:
        return {
            "code": 200,
            "orders": [clone_recorded(
                ord_tmpl,
                client_order_index=coi,
                client_order_id=str(coi),
                order_index=order_index,
                status=status,
                filled_base_amount=filled,
                initial_base_amount="0.5",
                remaining_base_amount=remaining,
            )],
        }

    def arrange_cancel_flow(coid):
        results.append({"status": "timeout", "filled_base": 0.0, "err": None, "unresolved": True})
        asyncio.run(v.place(OrderRequest(coid, "SPY", "buy", 700.1, 0.5, post_only=False)))
        coi = v._cois[coid]
        gets["/api/v1/accountOrders"] = [
            _rh_order(coi, 88, "open", "0.2", "0.3"),
            _rh_order(coi, 88, "open", "0.2", "0.3"),
            _rh_order(coi, 88, "canceled", "0.2", "0.3"),
        ]

    def arrange_query(state, coid, filled):
        if state == "missing":
            v._cois[coid] = 999999
            gets["/api/v1/accountOrders"] = [{"code": 200, "orders": []}]
            return
        results.append({"status": "timeout", "filled_base": 0.0, "err": None, "unresolved": True})
        asyncio.run(v.place(OrderRequest(coid, "SPY", "buy", 700.1, 0.5, post_only=False)))
        coi = v._cois[coid]
        st_str = "open" if state == OPEN else "filled"
        gets["/api/v1/accountOrders"] = [
            _rh_order(coi, 99, st_str, str(filled), f"{max(0.0, 0.5 - filled):.4f}")
        ]

    def arrange_fills(first_cursor):
        del first_cursor
        t1_ms, t2_ms = TS_MS, TS_MS + 1000
        t2 = clone_recorded(
            sell_tmpl, trade_id=2, trade_id_str="t2", size="0.2", price="700.1",
            usd_amount="140.020000", ask_client_id=0, ask_client_id_str="0",
            bid_client_id=0, bid_client_id_str="0", timestamp=t2_ms,
        )
        t1 = clone_recorded(
            buy_tmpl, trade_id=1, trade_id_str="t1", size="0.1", price="700.0",
            usd_amount="70.000000", ask_client_id=0, ask_client_id_str="0",
            bid_client_id=0, bid_client_id_str="0", timestamp=t1_ms,
        )
        gets["/api/v1/trades"] = [
            {"code": 200, "trades": [t2], "next_cursor": "p2"},
            {"code": 200, "trades": [t2, t1], "next_cursor": None},
        ]

    def arrange_pos_margin(pos, used, bal):
        pos_row = clone_recorded(pos_tmpl, sign=-1 if pos < 0 else 1, position=f"{abs(pos):.4f}")
        acct_payload = {
            "code": 200,
            "total": 1,
            "accounts": [clone_recorded(
                acct_tmpl,
                collateral=f"{bal:.6f}",
                total_asset_value=f"{bal:.6f}",
                available_balance=f"{max(0.0, bal - used):.6f}",
                positions=[pos_row],
            )],
        }
        gets["/api/v1/account"] = [acct_payload, acct_payload]

    return _Harness("lighter", v, "SPY", False, arrange_place, arrange_cancel_flow,
                    arrange_query, arrange_fills, arrange_pos_margin, lambda items: None)


def _arcus_harness() -> _Harness:
    fx = load_spy_fixtures()
    tr = _QueueTransport()
    creds = ArcusCredentials(TEST_ADDR, 0, TEST_SEED, derive_ed25519_public_hex(TEST_SEED))
    rest = ArcusRest(creds, transport=tr, clock_ns=lambda: TS_MS * 1_000_000)
    v = ArcusVenue(rest, MARKET, clock=lambda: TS_MS / 1000.0, place_confirm_sec=0.02, fills_page_limit=2)
    tr.queue((200, fx["arcus_markets"]))
    asyncio.run(v.load())

    ord_fill = fx["arcus_orders"]["filled_ioc"]
    ord_alo = fx["arcus_orders"]["canceled_alo"]
    ord_rej = fx["arcus_orders"]["rejected_post_only"]
    fill_buy, fill_sell = fx["arcus_fills"]["fills"][0], fx["arcus_fills"]["fills"][1]
    pos_tmpl = fx["arcus_positions_open"]["positions"]["23"]

    def arrange_place(outcome, req):
        if outcome == ACCEPTED:
            tr.queue((200, clone_recorded(ord_alo, orderId="ao1", clientId=req.coid, status="OPEN")))
        elif outcome == REJECTED_POST_ONLY:
            tr.queue((200, clone_recorded(ord_rej, orderId="ao2", clientId=req.coid)))
        elif outcome == UNKNOWN:
            tr.queue((202, {"orderId": "ao3", "clientId": req.coid, "status": "ACK"}))
        elif outcome == RATE_LIMITED:
            tr.queue((429, {"error": "rate limit"}))

    def arrange_cancel_flow(coid):
        # Populate mapping via place() rather than touching private internals
        tr.queue(
            (200, clone_recorded(ord_alo, orderId="ao-cancel", clientId=coid, status="OPEN", originalSize="0.5", remainingSize="0.5")),
            (202, {"orderId": "ao-cancel", "status": "CANCEL_ACKNOWLEDGED"}),
            (200, clone_recorded(ord_alo, orderId="ao-cancel", clientId=coid, status="OPEN", originalSize="0.5", filledSize="0.2", remainingSize="0.3")),
            (200, clone_recorded(ord_alo, orderId="ao-cancel", clientId=coid, originalSize="0.5", filledSize="0.2", remainingSize="0.3")),
        )
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, 0.5, post_only=True)))

    def arrange_query(state, coid, filled):
        if state == "missing":
            tr.queue((200, {"orders": []}), (200, {"orders": []}))
            return
        resp = clone_recorded(
            ord_alo,
            orderId=f"ao-{coid}",
            clientId=coid,
            status="OPEN" if state == OPEN else "FILLED",
            originalSize="0.5",
            filledSize=str(filled),
            remainingSize=f"{max(0.0, 0.5 - filled):g}",
        )
        tr.queue(
            (200, clone_recorded(ord_alo, orderId=f"ao-{coid}", clientId=coid, status="OPEN", originalSize="0.5", remainingSize="0.5")),
            (200, resp),
        )
        asyncio.run(v.place(OrderRequest(coid, MARKET, "buy", 700.0, 0.5, post_only=True)))

    def arrange_fills(first_cursor):
        del first_cursor
        t1_us = TS_MS * 1000 + 1000
        t2_us = TS_MS * 1000 + 2000
        f2 = clone_recorded(fill_sell, tradeId="t2", orderId="ao2", clientId="c2", price="700.1", size="0.2", fee="0", createdAt=t2_us)
        f1 = clone_recorded(fill_buy, tradeId="t1", orderId="ao1", clientId="c1", price="700.0", size="0.1", fee="0", createdAt=t1_us)
        tr.queue((200, {"fills": [f2, f1]}), (200, {"fills": [f1]}))

    def arrange_pos_margin(pos, used, bal):
        if pos == 0:
            tr.queue((200, fx["arcus_positions_flat"]))
        else:
            # Pass unsigned size magnitude to verify `side == "SHORT"` negation as well.
            pos_row = clone_recorded(pos_tmpl, side="LONG" if pos >= 0 else "SHORT", size=str(abs(pos)))
            tr.queue((200, {"positions": {"23": pos_row}, "total": 1}))
        tr.queue((200, clone_recorded(fx["arcus_account"], equity=str(bal), freeCollateral=str(max(0.0, bal - used)))))

    def trigger_push(items):
        for idx, it in enumerate(items):
            tmpl = fill_buy if it["side"] == "buy" else fill_sell
            v.apply_user_fills({
                "type": "channel_data",
                "channel": "userFills",
                "accountIndex": 0,
                "market": MARKET,
                "contents": {
                    "sequenceNumber": it.get("seq", idx + 1),
                    "fills": [clone_recorded(
                        tmpl,
                        tradeId=it["id"],
                        orderId="ao1",
                        clientId=it["coid"],
                        price=str(it["px"]),
                        size=str(it["qty"]),
                        fee="0",
                        createdAt=TS_MS * 1000 + idx,
                    )],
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
        assert 0.0 <= mr <= 1.0 and abs(mr - 0.25) < 1e-6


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


def test_clone_recorded_rejects_unrecorded_field_names():
    fx = load_spy_fixtures()
    arcus_pos = fx["arcus_positions_open"]["positions"]["23"]
    arcus_fill = fx["arcus_fills"]["fills"][0]
    rh_trade = fx["rh_trades"]["trades"][0]

    for bad_key in ("avgEntryPrice", "markPrice"):
        with pytest.raises(KeyError, match=bad_key):
            clone_recorded(arcus_pos, **{bad_key: "720.0"})
    with pytest.raises(KeyError, match="liquidity"):
        clone_recorded(arcus_fill, liquidity="TAKER")
    with pytest.raises(KeyError, match="maker_fee"):
        clone_recorded(rh_trade, maker_fee=0)


def test_recorded_spy_fixtures_parse_end_to_end_across_arcus_and_rh():
    fx = load_spy_fixtures()

    tr = _QueueTransport()
    creds = ArcusCredentials(TEST_ADDR, 0, TEST_SEED, derive_ed25519_public_hex(TEST_SEED))
    rest = ArcusRest(creds, transport=tr, clock_ns=lambda: TS_MS * 1_000_000)
    arcus = ArcusVenue(rest, "SPY-USD", clock=lambda: TS_MS / 1000.0)
    ord_alo = fx["arcus_orders"]["canceled_alo"]
    tr.queue(
        (200, fx["arcus_markets"]),
        (200, fx["arcus_positions_open"]),
        (200, fx["arcus_account"]),
        (200, fx["arcus_account"]),
        (200, fx["arcus_rate_limit"]),
        (200, fx["arcus_corporate_actions"]),
        (200, {"orders": []}),
        (200, {"orders": [ord_alo]}),
        (200, fx["arcus_fills"]),
    )
    asyncio.run(arcus.load())
    arcus.apply_book({"channel": "l2Orderbook", "id": "SPY-USD", "contents": fx["arcus_l2_book"]})
    assert (arcus.book("SPY-USD").best_bid(), arcus.book("SPY-USD").best_ask()) == (720.88, 720.89)
    assert abs(asyncio.run(arcus.position("SPY-USD")) - 0.008) < 1e-12
    assert asyncio.run(arcus.equity()) == (11.991591106, 11.991591106)
    assert asyncio.run(arcus.margin_ratio()) == 0.0
    assert asyncio.run(arcus.rate_limit())["cancel"]["cap"] == 40345
    assert asyncio.run(arcus.corporate_actions())["corporateActions"] == []
    st_a = asyncio.run(arcus.query_order(ord_alo["clientId"]))
    assert st_a is not None and st_a.state == CANCELED and st_a.filled_qty == 0.0
    fills_a, _ = asyncio.run(arcus.fetch_fills("SPY-USD", "us:1795719800000000"))
    assert [f.fill_id for f in fills_a] == ["b71d28c2856d47ef:37758354", "1462f678e1ca4380:37758373"]
    assert abs(sum(f.fee for f in fills_a) - 0.0024564) < 1e-9

    base, gets, _ = _make_recorded_lighter_base(fx)
    rh_acct_20 = copy.deepcopy(fx["lighter_rh_pre_account"])
    rh_acct_20["accounts"][0]["positions"][0]["initial_margin_fraction"] = "20.00"
    rh_acct_20["accounts"][0]["positions"][0]["margin_set_flag"] = 1
    gets["/api/v1/orderBooks"] = [fx["rh_order_books"], fx["rh_order_books"]]
    gets["/api/v1/account"] = [
        fx["lighter_rh_pre_account"],
        fx["lighter_rh_pre_account"],
        fx["lighter_rh_pre_account"],
        rh_acct_20,
    ]
    gets["/api/v1/orderBookDetails"] = [fx["rh_order_book_details"], fx["rh_order_book_details"]]
    gets["/api/v1/accountLimits"] = [fx["rh_account_limits"]]
    rh_ord = fx["rh_account_orders"]["orders"][0]
    gets["/api/v1/accountOrders"] = [fx["rh_account_orders"]]
    gets["/api/v1/trades"] = [fx["rh_trades"]]
    rh = LighterHedgeVenue(base, "SPY", name="lighter-rh", clock=lambda: TS_MS / 1000.0)
    asyncio.run(rh.load())
    assert (rh.book("SPY").best_bid(), rh.book("SPY").best_ask()) == (721.25, 721.26)
    # Recorded REST /api/v1/orderBookOrders levels retain `remaining_base_amount` strings distinct from WS `size`.
    ob_rest = fx["rh_order_book_orders"]
    assert (ob_rest["bids"][0]["price"], ob_rest["bids"][0]["remaining_base_amount"]) == ("721.16", "1.3866")
    assert (ob_rest["asks"][0]["price"], ob_rest["asks"][0]["remaining_base_amount"]) == ("721.18", "1.3866")
    assert abs(asyncio.run(rh.position("SPY")) - 0.0146) < 1e-12
    assert asyncio.run(rh.equity()) == (9.981, 4.718722)
    imf, det = asyncio.run(rh.market_imf())
    assert abs(imf - 0.5) < 1e-12 and det["market_id"] == 26
    imf_override, _ = asyncio.run(rh.market_imf())
    assert abs(imf_override - 0.2) < 1e-12
    assert asyncio.run(rh.market_status()) == "active"
    assert asyncio.run(rh.account_limits())["volume_quota_remaining"] == "1021"
    rh._cois["recorded-rh-close"] = int(rh_ord["client_order_index"])
    st_r = asyncio.run(rh.query_order("recorded-rh-close"))
    assert st_r is not None and st_r.state == FILLED and abs(st_r.filled_qty - 0.0146) < 1e-12
    fills_r, _ = asyncio.run(rh.fetch_fills("SPY", "ts:1795720000000"))
    assert [f.side for f in fills_r] == ["buy", "sell"] and all(f.fee == 0.0 for f in fills_r)
