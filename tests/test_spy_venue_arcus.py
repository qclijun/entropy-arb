"""Arcus adapter tests: Ed25519 signing, 202/UNKNOWN, clientId mapping, WS dedup, dead-man."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, List

import pytest
from Crypto.PublicKey.ECC import import_key
from Crypto.Signature import eddsa

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, RATE_LIMITED,  # noqa: E402
                                     REJECTED_POST_ONLY, UNKNOWN, OrderRequest)
from entropy_arb.maker.venue_arcus import (ArcusCredentials, ArcusError, ArcusRest,  # noqa: E402
                                           ArcusVenue, ArcusWS, build_cancel_sign_payload,
                                           build_place_sign_payload, canonical_json,
                                           derive_ed25519_public_hex)

MARKET = "SPY-USD"
SEED_HEX = "11" * 32
PUB_HEX = derive_ed25519_public_hex(SEED_HEX)
ADDR = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"

SPY_MARKET_FIXTURE = {
    "marketId": 23,
    "marketDisplayName": "SPY-USD",
    "status": "ONLINE",
    "baseAsset": "SPY",
    "quoteAsset": "USD",
    "tickSize": "0.01",
    "stepSize": "0.0000001",
    "minOrderNotional": "5",
    "minOrderSize": "0.001",
    "maxOrderSize": "10000",
}


class FakeTransport:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.calls: List[Any] = []

    async def __call__(self, method, path, headers, body):
        self.calls.append((method, path, dict(headers), body))
        item = self.responses.pop(0)
        if callable(item):
            item = item(method, path, headers, body)
        if isinstance(item, BaseException):
            raise item
        return item


async def _idle_ws(stop: asyncio.Event) -> None:
    await stop.wait()


def make_venue(*responses: Any, place_confirm_sec: float = 0.05, now_sec: float = 1_794_000_000.0,
               ws_runner: Any = _idle_ws):
    t_now = [now_sec]
    tr = FakeTransport((200, {"markets": [SPY_MARKET_FIXTURE]}), *responses)
    creds = ArcusCredentials(ADDR.lower(), 0, SEED_HEX, PUB_HEX)
    rest = ArcusRest(creds, transport=tr, clock_ns=lambda: int(t_now[0] * 1_000_000_000))
    v = ArcusVenue(
        rest,
        MARKET,
        clock=lambda: t_now[0],
        place_confirm_sec=place_confirm_sec,
        fills_page_limit=2,
        ws_runner=ws_runner,
    )
    asyncio.run(v.load())
    return v, tr, t_now


def _verify_sig(pub_hex: str, message: bytes, sig_hex: str) -> None:
    der_prefix = bytes.fromhex("302a300506032b6570032100")
    key = import_key(der_prefix + bytes.fromhex(pub_hex))
    eddsa.new(key, "rfc8032").verify(message, bytes.fromhex(sig_hex))


def test_credentials_name_and_env_isolation():
    env = {
        "ARCUS_ACCOUNT_ADDRESS": ADDR,
        "ARCUS_ACCOUNT_INDEX": "0",
        "ARCUS_API_PRIVATE_KEY": SEED_HEX,
        "ARCUS_API_PUBLIC_KEY": PUB_HEX,
    }
    sb = ArcusCredentials.from_env(env, testnet=True)
    assert sb.venue_name == f"arcus:testnet:{ADDR.lower()}:0"
    mn = ArcusCredentials.from_env(env, testnet=False)
    assert mn.venue_name == f"arcus:mainnet:{ADDR.lower()}:0"
    assert mn.ws_url == "wss://api.arcus.xyz/v1/ws"

    with pytest.raises(RuntimeError, match="does not match"):
        ArcusCredentials.from_env({**env, "ARCUS_API_PUBLIC_KEY": "00" * 32})
    with pytest.raises(RuntimeError):
        ArcusCredentials.from_env({**env, "ARCUS_BASE_URL": "https://api.testnet.arcus.xyz"}, testnet=False)


def test_ed25519_signatures_for_scheme1_place_cancel_and_scheme2_control():
    v, tr, t_now = make_venue(
        (200, {"orderId": "ord-1", "clientId": "SpyBuy-1", "status": "OPEN"}),
        (202, {"orderId": "ord-1", "status": "CANCEL_ACKNOWLEDGED"}),
        (202, {"status": "CANCEL_ALL_ACKNOWLEDGED"}),
    )
    req = OrderRequest("SpyBuy-1", MARKET, "buy", 714.60, 0.5, post_only=True)
    assert asyncio.run(v.place(req)) == ACCEPTED

    method, path, headers, raw_body = tr.calls[1]
    assert method == "POST" and f"address={ADDR.lower()}" in path
    body = json.loads(raw_body.decode())
    assert body["quantity"] == "0.5" and body["price"] == "714.6" and body["timeInForce"] == "ALO"
    assert body["clientId"] == "SpyBuy-1" and int(body["goodTilTime"]) >= int(t_now[0] * 1e6) + 30 * 86400 * 1_000_000
    expected_place_msg = build_place_sign_payload(
        address=ADDR.lower(), account_index=0, market_id=23, side="buy", tif="ALO",
        price_ticks=71460, qty_quantums=5000000, timestamp_ns=int(headers["X-Timestamp"]),
        good_til_us=int(body["goodTilTime"]), reduce_only=False, client_id="SpyBuy-1",
    ).encode()
    _verify_sig(PUB_HEX, expected_place_msg, headers["X-Signature"])

    # cancel uses mapped server orderId -> Scheme 1 op=2 with `id` (and no `c`)
    assert asyncio.run(v.cancel("SpyBuy-1")) is True
    _, c_path, c_hdrs, c_body = tr.calls[2]
    assert c_path.startswith("/v1/cancelOrder")
    c_json = json.loads(c_body.decode())
    assert c_json["kind"] == "orderId" and c_json["orderId"] == "ord-1"
    expected_cancel_msg = build_cancel_sign_payload(
        address=ADDR.lower(), account_index=0, market_id=23,
        timestamp_ns=int(c_hdrs["X-Timestamp"]), order_id="ord-1",
    ).encode()
    _verify_sig(PUB_HEX, expected_cancel_msg, c_hdrs["X-Signature"])

    # cancel_all uses Scheme 2: timestamp + "cancelAllOrders" + canonical_json(body)
    asyncio.run(v.cancel_all(MARKET))
    _, a_path, a_hdrs, a_body = tr.calls[3]
    assert a_path.startswith("/v1/cancelAllOrders")
    expected_legacy = f"{a_hdrs['X-Timestamp']}cancelAllOrders{canonical_json(json.loads(a_body.decode()))}".encode()
    _verify_sig(PUB_HEX, expected_legacy, a_hdrs["X-Signature"])


def test_place_202_ws_confirmation_race_http400_and_unknown_timeout():
    # Case 1: 202 + delayed WS OPEN -> ACCEPTED
    v1, _, _ = make_venue((202, {"orderId": "o-open", "clientId": "c-open", "status": "ACK"}), place_confirm_sec=0.2)

    async def push_after_accept():
        async def _send():
            await asyncio.sleep(0.01)
            v1.apply_orders({
                "type": "channel_data", "channel": "orders", "accountIndex": 0, "market": MARKET,
                "contents": {"sequenceNumber": 1, "orders": [
                    {"orderId": "o-open", "clientId": "c-open", "status": "OPEN", "marketDisplayName": MARKET}
                ]},
            })
        t = asyncio.create_task(_send())
        res = await v1.place(OrderRequest("c-open", MARKET, "buy", 714.60, 0.2, post_only=True))
        await t
        return res

    assert asyncio.run(push_after_accept()) == ACCEPTED

    # Case 2: WS OPEN arrives BEFORE HTTP 202 ACK returns -> 202 ACK must NOT overwrite definitive OPEN
    v_race, _, _ = make_venue(
        lambda m, p, h, b: (
            v_race.apply_orders({
                "type": "channel_data", "channel": "orders", "accountIndex": 0, "market": MARKET,
                "contents": {"sequenceNumber": 1, "orders": [
                    {"orderId": "o-race", "clientId": "c-race", "status": "OPEN", "marketDisplayName": MARKET}
                ]},
            }),
            (202, {"orderId": "o-race", "clientId": "c-race", "status": "ACK"}),
        )[1],
        place_confirm_sec=0.05,
    )
    assert asyncio.run(v_race.place(OrderRequest("c-race", MARKET, "buy", 714.60, 0.2, post_only=True))) == ACCEPTED

    # Case 3: 202 + short-window WS POST_ONLY_WOULD_CROSS + HTTP 400 POST_ONLY_WOULD_CROSS -> REJECTED_POST_ONLY
    v2, _, _ = make_venue(
        (202, {"orderId": "o-rej", "clientId": "c-rej", "status": "ACK"}),
        (400, {"rejectionReason": "POST_ONLY_WOULD_CROSS", "error": "would cross"}),
        place_confirm_sec=0.2,
    )

    async def push_reject():
        async def _send():
            await asyncio.sleep(0.01)
            v2.apply_orders({
                "type": "channel_data", "channel": "orders", "accountIndex": 0, "market": MARKET,
                "contents": {"sequenceNumber": 1, "orders": [
                    {"orderId": "o-rej", "clientId": "c-rej", "status": "REJECTED",
                     "rejectionReason": "POST_ONLY_WOULD_CROSS", "marketDisplayName": MARKET}
                ]},
            })
        t = asyncio.create_task(_send())
        res = await v2.place(OrderRequest("c-rej", MARKET, "buy", 714.60, 0.2, post_only=True))
        await t
        return res

    assert asyncio.run(push_reject()) == REJECTED_POST_ONLY
    assert asyncio.run(v2.place(OrderRequest("c-rej400", MARKET, "buy", 714.60, 0.2, post_only=True))) == REJECTED_POST_ONLY

    # Case 4: 202 (or 200 ACK) without confirmation -> UNKNOWN; 429 -> RATE_LIMITED; non-tick -> ArcusError
    v3, _, _ = make_venue(
        (202, {"orderId": "o-unk", "clientId": "c-unk", "status": "ACK"}),
        (200, {"orderId": "o-ack200", "clientId": "c-ack200", "status": "ACK"}),
        (429, {"error": "slow down"}),
        place_confirm_sec=0.01,
    )
    assert asyncio.run(v3.place(OrderRequest("c-unk", MARKET, "buy", 714.60, 0.2, post_only=True))) == UNKNOWN
    assert asyncio.run(v3.place(OrderRequest("c-ack200", MARKET, "buy", 714.60, 0.2, post_only=True))) == UNKNOWN
    assert asyncio.run(v3.place(OrderRequest("c-rl", MARKET, "buy", 714.60, 0.2, post_only=True))) == RATE_LIMITED
    with pytest.raises(ArcusError):
        asyncio.run(v3.place(OrderRequest("c-tick", MARKET, "buy", 714.605, 0.2, post_only=True)))

    # Case 4b: a 4xx answer is a refusal (certainly not placed); a 5xx may have reached the book
    from entropy_arb.maker.venue import VenueRejected
    v4, _, _ = make_venue((400, {"error": "not enough margin", "code": "INSUFFICIENT_MARGIN"}), (500, {}),
                          place_confirm_sec=0.01)
    with pytest.raises(VenueRejected):
        asyncio.run(v4.place(OrderRequest("c-400", MARKET, "buy", 714.60, 0.2, post_only=False)))
    assert asyncio.run(v4.place(OrderRequest("c-500", MARKET, "buy", 714.60, 0.2, post_only=False))) == UNKNOWN


def test_query_order_fallbacks_already_terminal_cancel_and_positions_margin():
    v, tr, _ = make_venue(
        (202, {"orderId": "o-c", "status": "CANCEL_ACKNOWLEDGED"}),
        (200, {"orderId": "o-c", "clientId": "c-live", "status": "OPEN", "filledSize": "0.1"}),
        (200, {"orderId": "o-c", "clientId": "c-live", "status": "CANCELED", "filledSize": "0.1"}),
        # cancel already-filled 400 -> True (no transport error increment)
        (400, {"code": "ORDER_ALREADY_FILLED", "error": "order already filled"}),
        # Unknown mapping + 400 ORDER_NOT_FOUND -> falls back cleanly to openOrders/orders
        (400, {"code": "ORDER_NOT_FOUND", "error": "missing"}),
        (200, {"orders": []}),
        (200, {"orders": [{"orderId": "o-hist", "clientId": "c-hist", "status": "PARTIALLY_FILLED",
                           "timeInForce": "IOC", "originalSize": "0.5", "remainingSize": "0.15"}]}),
        (200, {"orderId": "o-hist", "clientId": "c-hist", "status": "FILLED", "filledSize": "0.5",
                "avgFillPrice": "720.51"}),
        # position unsigned SHORT size -> -0.75; margin 404 -> 1.0; inWindDown -> liquidating
        (200, {"positions": {"23": {"marketId": 23, "marketDisplayName": MARKET, "side": "SHORT", "size": "0.75"}}}),
        (404, {}),
        (200, {"equity": "1000", "freeCollateral": "200", "marginState": "inWindDown"}),
    )
    v._coid_to_oid["c-live"] = "o-c"
    assert asyncio.run(v.cancel("c-live")) is True
    st1 = asyncio.run(v.query_order("c-live"))
    assert st1 is not None and (st1.state, st1.filled_qty) == (OPEN, 0.1)
    st2 = asyncio.run(v.query_order("c-live"))
    assert st2 is not None and (st2.state, st2.filled_qty) == (CANCELED, 0.1)
    assert asyncio.run(v.cancel("c-live")) is True

    v._coid_to_oid["c-hist"] = "o-stale"
    st_hist = asyncio.run(v.query_order("c-hist"))
    assert st_hist is not None and (st_hist.state, st_hist.filled_qty) == (CANCELED, 0.35)
    st_direct = asyncio.run(v.query_order("c-hist"))
    assert st_direct is not None and (st_direct.state, st_direct.filled_qty, st_direct.avg_px) == (FILLED, 0.5, 720.51)
    assert st1 is not None and st1.avg_px is None                     # no avgFillPrice in the response
    assert "/v1/order/o-hist" in tr.calls[-1][1]

    assert abs(asyncio.run(v.position(MARKET)) + 0.75) < 1e-9
    assert asyncio.run(v.margin_ratio()) == 1.0
    assert not v.in_liquidation()
    assert abs(asyncio.run(v.margin_ratio()) - 0.8) < 1e-9
    assert v.in_liquidation()


def test_fetch_fills_microsecond_pagination_overlap_and_cursor_floor():
    base_us = 1_794_000_000_000_000
    v, tr, _ = make_venue(
        # Page 1: newest fills (t3 @ +3000us, t2 @ +2000us), plus foreign market ignored -> len=2 continues to=t2
        (200, {"fills": [
            {"tradeId": "3", "orderId": "o1", "clientId": "c1", "marketDisplayName": MARKET,
             "side": "SELL", "price": "715.0", "size": "0.3", "fee": "0.05", "createdAt": base_us + 3000},
            {"tradeId": "other", "orderId": "ox", "clientId": "cx", "marketDisplayName": "BTC-USD",
             "side": "BUY", "price": "90000", "size": "1.0", "fee": "0", "createdAt": base_us + 2500},
            {"tradeId": "2", "orderId": "o1", "clientId": "c1", "marketDisplayName": MARKET,
             "side": "BUY", "price": "714.6", "size": "0.2", "fee": "0.0", "createdAt": base_us + 2000},
        ]}),
        # Page 2: inclusive boundary repeats t2 plus older t1 @ +1000us
        (200, {"fills": [
            {"tradeId": "2", "orderId": "o1", "clientId": "c1", "marketDisplayName": MARKET,
             "side": "BUY", "price": "714.6", "size": "0.2", "fee": "0.0", "createdAt": base_us + 2000},
            {"tradeId": "1", "orderId": "o1", "clientId": "c1", "marketDisplayName": MARKET,
             "side": "BUY", "price": "714.5", "size": "0.1", "fee": "0.0", "createdAt": base_us + 1000},
        ]}),
        # Page 3: inclusive repeats t1 -> len=1 < page_limit stops
        (200, {"fills": [
            {"tradeId": "1", "orderId": "o1", "clientId": "c1", "marketDisplayName": MARKET,
             "side": "BUY", "price": "714.5", "size": "0.1", "fee": "0.0", "createdAt": base_us + 1000},
        ]}),
    )
    fills, next_cur = asyncio.run(v.fetch_fills(MARKET, f"us:{base_us}"))
    assert [f.fill_id for f in fills] == ["o1:1", "o1:2", "o1:3"]
    assert [f.qty for f in fills] == [0.1, 0.2, 0.3]
    # Cursor overlaps but NEVER regresses earlier than `from_us=base_us`
    assert next_cur == f"us:{base_us}"
    assert f"to={base_us + 2000}" in tr.calls[2][1]


def test_ws_book_sequence_dedup_reconnect_reset_modify_disabled_and_deadman_task():
    v, tr, t_now = make_venue(
        (200, {"deadline": 1, "status": "ARMED"}),
        (200, {"status": "DISARMED"}),
    )
    assert v.supports_modify is False
    with pytest.raises(NotImplementedError):
        asyncio.run(v.modify_order("c1", qty=1.0))

    # Book ignores foreign market and accepts own market
    v.apply_book({"channel": "l2Orderbook", "id": "BTC-USD", "contents": {"bids": [["90000", "1"]], "asks": [["90001", "1"]]}})
    assert not v.book(MARKET).ready
    v.apply_book({"channel": "l2Orderbook", "id": MARKET, "contents": {"bids": [["714.5", "2"]], "asks": [["714.7", "3"]]}})
    assert (v.book(MARKET).best_bid(), v.book(MARKET).best_ask()) == (714.5, 714.7)

    pushed = []
    v.subscribe_fills(pushed.append)
    # Out-of-order cross-channel arrivals (`orders` seq=10 before `userFills` seq=9) work independently per channel,
    # while stale seq=8 on userFills is dropped, and reset_ws_sequence() allows a fresh reconnect starting at seq=1.
    v.apply_orders({
        "type": "channel_data", "channel": "orders", "accountIndex": 0, "market": MARKET,
        "contents": {"sequenceNumber": 10, "orders": [{"orderId": "o1", "clientId": "c1", "status": "OPEN"}]},
    })
    v.apply_user_fills({
        "type": "channel_data", "channel": "userFills", "accountIndex": 0, "market": MARKET,
        "contents": {"sequenceNumber": 9, "fills": [
            {"tradeId": "t1", "orderId": "o1", "marketDisplayName": MARKET,
             "side": "BUY", "price": "714.6", "size": "0.4", "fee": "0", "createdAt": 1794000000000000}
        ]},
    })
    v.apply_user_fills({
        "type": "channel_data", "channel": "userFills", "accountIndex": 0, "market": MARKET,
        "contents": {"sequenceNumber": 8, "fills": [
            {"tradeId": "t0", "orderId": "o1", "marketDisplayName": MARKET,
             "side": "BUY", "price": "714.6", "size": "0.1", "fee": "0", "createdAt": 1794000000000000}
        ]},
    })
    v.reset_ws_sequence()
    v.apply_user_fills({
        "type": "channel_data", "channel": "userFills", "accountIndex": 0, "market": MARKET,
        "contents": {"sequenceNumber": 1, "fills": [
            {"tradeId": "t2", "orderId": "o1", "marketDisplayName": MARKET,
             "side": "SELL", "price": "714.7", "size": "0.2", "fee": "0", "createdAt": 1794000001000000}
        ]},
    })
    assert [(f.fill_id, f.coid, f.qty) for f in pushed] == [("o1:t1", "c1", 0.4), ("o1:t2", "c1", 0.2)]

    # ArcusWS._parse routes l2Orderbook and handles degraded resubscribe cleanly
    class _FakeWs:
        def __init__(self):
            self.sent = []

        async def send(self, txt):
            self.sent.append(json.loads(txt))

    async def exercise_ws():
        ws_client = ArcusWS(v.rest.creds, MARKET, v.apply_book, lambda f, ch: None, lambda _: None)
        fake_ws = _FakeWs()
        stop_ws = asyncio.Event()
        retries = set()
        ws_client._parse(json.dumps({"type": "degraded", "channel": "l2Orderbook", "retryAfterMs": 1}),
                         ws=fake_ws, retries=retries, stop=stop_ws)
        await asyncio.gather(*list(retries))
        assert fake_ws.sent == [{"type": "subscribe", "channel": "l2Orderbook", "id": MARKET, "nLevels": 100}]

    asyncio.run(exercise_ws())

    # start_tasks exposes deadman task and sends signed scheduleCancel with microsecond deadline + disarm
    async def run_tasks():
        stop = asyncio.Event()
        tasks = v.start_tasks(stop)
        assert any("deadman" in t.get_name() for t in tasks)
        await asyncio.sleep(0.02)
        stop.set()
        await asyncio.gather(*tasks)

    asyncio.run(run_tasks())
    sched_calls = [c for c in tr.calls if "/v1/scheduleCancel" in c[1]]
    assert len(sched_calls) == 2
    arm_body = json.loads(sched_calls[0][3].decode())
    disarm_body = json.loads(sched_calls[1][3].decode())
    assert arm_body["time"] == int((t_now[0] + v.dead_man_timeout_sec) * 1_000_000)
    assert arm_body["marketId"] == 23
    assert "time" not in disarm_body


def test_arcus_rate_limit_and_equity_probes():
    rl_payload = {
        "address": ADDR.lower(),
        "accountIndex": 0,
        "order": {"used": 5, "cap": 20000, "nextAvailableMs": 0},
        "cancel": {"used": 12, "cap": 40000, "nextAvailableMs": 0},
    }
    acc_payload = {"equity": "1012.5", "freeCollateral": "850.25", "marginState": "healthy"}
    v, tr, _ = make_venue(
        (200, rl_payload),
        (404, {"error": "no activity yet"}),
        (200, acc_payload),
    )
    got_rl = asyncio.run(v.rate_limit())
    assert got_rl["order"]["cap"] == 20000 and got_rl["cancel"]["used"] == 12
    assert f"/v1/rateLimit?address={ADDR.lower()}&accountIndex=0" in tr.calls[-1][1]
    assert asyncio.run(v.equity()) is None
    assert asyncio.run(v.equity()) == (1012.5, 850.25)


class _ScriptedWs:
    """One fake connection: frames the test pushes, closed by pushing None."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, txt):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.frames.get()
        if raw is None:
            raise StopAsyncIteration
        return raw


def test_book_is_unusable_while_the_feed_is_down_or_degraded_and_recovers_on_the_next_book(monkeypatch):
    import websockets.asyncio.client as wsc
    conns: list = []

    def fake_connect(*args, **kwargs):
        conns.append(_ScriptedWs())
        return conns[-1]

    monkeypatch.setattr(wsc, "connect", fake_connect)
    book_frame = json.dumps({"type": "channel_data", "channel": "l2Orderbook", "id": MARKET,
                             "contents": {"bids": [["714.5", "2"]], "asks": [["714.7", "3"]]}})
    armed = (200, {"deadline": 1, "status": "ARMED"})
    v, _, _ = make_venue(*[armed] * 20, ws_runner=None)

    async def settle():
        for _ in range(20):
            await asyncio.sleep(0)

    async def scenario():
        stop = asyncio.Event()
        tasks = v.start_tasks(stop)
        await settle()
        conns[0].frames.put_nowait(book_frame)
        await settle()
        book = v.book(MARKET)
        assert book.ready and book.best_bid() == 714.5 and v.disconnected_at() is None

        conns[0].frames.put_nowait(json.dumps({"type": "degraded", "channel": "l2Orderbook",
                                               "id": MARKET, "retryAfterMs": 60000}))
        await settle()
        assert not v.book(MARKET).ready and v.book(MARKET).best_bid() is None   # degraded: no quotes

        conns[0].frames.put_nowait(book_frame)
        await settle()
        assert not v.book(MARKET).ready                                          # a push is not the snapshot
        conns[0].frames.put_nowait(book_frame.replace('"channel_data"', '"subscribed"'))
        await settle()
        assert v.book(MARKET).ready                                              # resubscribed snapshot

        conns[0].frames.put_nowait(None)                                         # connection drops
        await settle()
        assert v.disconnected_at() is not None
        assert not v.book(MARKET).ready and v.book(MARKET).best_bid() is None   # down: no quotes

        for _ in range(30):                                                      # 1 s reconnect backoff
            if len(conns) > 1:
                break
            await asyncio.sleep(0.1)
        await settle()
        conns[1].frames.put_nowait(book_frame)
        await settle()
        assert v.disconnected_at() is None and v.book(MARKET).best_bid() == 714.5   # reconnected

        stop.set()
        for q in conns:
            q.frames.put_nowait(None)
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
