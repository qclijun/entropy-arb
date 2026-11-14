"""Ondo adapter: HMAC signing, REST result mapping, WS message mapping.

The sandbox round trip at the end is skipped unless ONDO_API_KEY_ID and
ONDO_API_SECRET are set; it is the only test that touches the network.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, RATE_LIMITED,  # noqa: E402
                                     REJECTED, REJECTED_POST_ONLY, UNKNOWN, OrderRequest)
from entropy_arb.maker.venue_ondo import OndoCredentials, OndoRest, OndoVenue, sign_ws  # noqa: E402

MARKET = "SNDK-USD.P"
TS = 1700000000000


class Fake:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    async def __call__(self, method, path, headers, body):
        self.calls.append((method, path, dict(headers), body))
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def venue(*responses):
    fake = Fake(*responses)
    rest = OndoRest(OndoCredentials("key", "s3cret"), transport=fake, clock_ms=lambda: TS)
    return OndoVenue(rest, MARKET), fake


def order_req(coid="c1", **over):
    kw = dict(market=MARKET, side="buy", px=999.8, qty=0.1, post_only=True)
    kw.update(over)
    return OrderRequest(coid=coid, **kw)


def test_rest_signature_matches_the_documented_payload():
    v, fake = venue((200, {"success": True, "result": {"orderId": "o1"}}))
    asyncio.run(v.rest.create_order({"market": MARKET, "side": "buy"}))
    method, path, headers, body = fake.calls[0]
    assert (method, path, body) == ("POST", "/v1/perps/orders",
                                    b'{"market":"SNDK-USD.P","side":"buy"}')
    assert headers["ONDO-KEY-ID"] == "key" and headers["ONDO-TIMESTAMP"] == str(TS)
    assert headers["ONDO-SIGN"] == \
        "617b5dcb7eb42d2b952c38a86d4c7b07a2ccf7237d0815c5502701af9ddb8ff7"
    assert sign_ws("s3cret", TS) == \
        "fbe5c275ea654a187bc5474662c22e9803a9495e1edd1926bb11617fe29fe8c2"


def test_credentials_prefer_sandbox_specific_keys():
    c = OndoCredentials.from_env({"ONDO_SANDBOX_API_KEY_ID": "sandbox-key",
                                  "ONDO_SANDBOX_API_SECRET": "sandbox-secret",
                                  "ONDO_API_KEY_ID": "production-key",
                                  "ONDO_API_SECRET": "production-secret"})
    assert (c.key_id, c.secret, c.base_url) == (
        "sandbox-key", "sandbox-secret", "https://api.ondoperps-sandbox.xyz")


def test_post_only_crossing_is_a_result_not_an_exception():
    v, _ = venue((400, {"success": False, "error": "would match",
                        "error_code": "post_only_has_match"}))
    assert asyncio.run(v.place(order_req())) == REJECTED_POST_ONLY


def test_transport_timeout_is_unknown():
    v, _ = venue(asyncio.TimeoutError())
    assert asyncio.run(v.place(order_req())) == UNKNOWN


def test_rate_limit_returns_the_contract_code():
    v, _ = venue((429, {"success": False, "error": "slow down"}))
    assert asyncio.run(v.place(order_req())) == RATE_LIMITED


def test_query_order_maps_status_and_filled_quantity():
    v, _ = venue((200, {"success": True, "result": {
        "orderId": "o1", "status": "fullyfilled", "filledSize": "0.25"}}))
    st = asyncio.run(v.query_order("c1"))
    assert (st.state, st.filled_qty) == (FILLED, 0.25)

    v, _ = venue((400, {"success": False, "error_code": "order_not_found"}))
    assert asyncio.run(v.query_order("c1")) is None

    v, _ = venue((200, {"success": True, "result": {"status": "canceled",
                                                    "filledSize": "0"}}))
    assert asyncio.run(v.query_order("c1")).state == CANCELED


def test_cancel_treats_already_terminal_as_done():
    v, fake = venue((400, {"success": False, "error_code": "order_already_filled"}))
    assert asyncio.run(v.cancel("c1"))
    assert fake.calls[0][1] == "/v1/perps/orders/client:c1"


def test_fetch_fills_uses_a_timestamp_cursor_and_charges_net_fee():
    v, fake = venue((200, {"success": True, "result": [{
        "id": "f1", "orderId": "o1", "clientOrderId": "c1", "market": MARKET,
        "price": "999.8", "size": "0.25", "side": "buy", "fee": "0.57",
        "feeRebate": "0.07", "time": "2026-11-08T12:00:00.123456789Z"}],
        "pageInfo": {"nextCursor": None}}))
    fills, cursor = asyncio.run(v.fetch_fills(MARKET, f"ts:{TS}"))
    assert "startTime=1700000000000" in fake.calls[0][1]
    (f,) = fills
    assert (f.fill_id, f.coid, f.side, f.px, f.qty) == ("f1", "c1", "buy", 999.8, 0.25)
    assert round(f.fee, 6) == 0.5 and f.ts > 0
    assert cursor == f"ts:{int(f.ts * 1000) - 1000}"


def test_positions_are_signed_and_margin_ratio_uses_used_over_balance():
    v, _ = venue((200, {"success": True, "result": [
        {"market": MARKET, "direction": "short", "netQuantity": "1.5"}]}),
                 (200, {"success": True, "result": {
                     "marginBalance": "5000", "usedMargin": "2000",
                     "underLiquidation": False}}))
    assert asyncio.run(v.position(MARKET)) == -1.5
    assert asyncio.run(v.margin_ratio()) == 0.4
    assert not v.in_liquidation()


def test_market_metadata_reads_increments_and_impact_size():
    v, _ = venue((200, {"success": True, "result": {"perps": {"tradingPairs": [{
        "market": MARKET, "baseIncrement": "0.001", "quoteIncrement": "0.1",
        "impactPriceQuoteSize": "1000", "makerFee": "0.0002", "takerFee": "0.0005"}]}}}))
    asyncio.run(v.load())
    meta = v.meta(MARKET)
    assert (meta.qty_step, meta.price_tick, meta.min_notional) == (0.001, 0.1, 10.0)
    assert v.info["impactPriceQuoteSize"] == "1000"


def test_ws_book_and_fill_payloads_map_to_the_contract():
    v, _ = venue()
    v.apply_book([{"market": MARKET, "bids": [["999.8", "2"]],
                   "asks": [["1000.2", "3"]]}])
    assert (v.book(MARKET).best_bid(), v.book(MARKET).best_ask()) == (999.8, 1000.2)

    pushed = []
    v.subscribe_fills(pushed.append)
    v.apply_fills([{"id": "f1", "orderId": "o1", "market": MARKET, "price": "1000",
                    "size": "0.5", "side": "sell", "fee": "0.1", "feeRebate": "0",
                    "time": "2026-11-08T12:00:00Z"}])
    assert [(f.fill_id, f.coid, f.side, f.qty, f.fee) for f in pushed] == [
        ("f1", "o1", "sell", 0.5, 0.1)]


def _has_sandbox_creds():
    if os.getenv("ONDO_SANDBOX_API_KEY_ID") and os.getenv("ONDO_SANDBOX_API_SECRET"):
        return True
    return "sandbox" in os.getenv("ONDO_BASE_URL", "") and bool(os.getenv("ONDO_API_KEY_ID"))


@pytest.mark.skipif(not _has_sandbox_creds(), reason="sandbox-specific Ondo credentials not set")
def test_sandbox_contract_round_trip():
    import aiohttp

    async def fetch_book(v, session):
        for _ in range(30):
            async with session.get(v.rest.creds.base_url + "/v1/perps/depth",
                                   params={"market": MARKET, "depth": 20}) as r:
                v.apply_book([(await r.json())["result"]])
            book = v.book(MARKET)
            if book.best_bid() is not None and book.best_ask() is not None:
                return book
            await asyncio.sleep(1)
        pytest.skip("sandbox book stayed one-sided")

    async def run():
        creds = OndoCredentials.from_env()
        async with aiohttp.ClientSession() as session:
            v = OndoVenue(OndoRest(creds, session=session), MARKET)
            await v.load()
            book = await fetch_book(v, session)
            meta = v.meta(MARKET)
            bid = meta.round_px(book.best_bid() * 0.999, up=False)
            ask = meta.round_px(book.best_ask() * 1.001, up=True)
            try:
                assert await v.place(order_req("sb-buy", side="buy", px=bid, qty=0.02)) == ACCEPTED
                assert await v.place(order_req("sb-sell", side="sell", px=ask, qty=0.02)) == ACCEPTED
                assert await v.query_order("sb-buy") is not None
                assert await v.cancel("sb-buy")
                for _ in range(20):
                    st = await v.query_order("sb-buy")
                    if st is None or st.state == CANCELED:
                        break
                    await asyncio.sleep(0.2)
                assert st is None or st.state == CANCELED
                await v.cancel_all(MARKET)
                crossing = meta.round_px(book.best_ask() * 1.001, up=True)
                assert await v.place(order_req("sb-cross", side="buy", px=crossing,
                                               qty=0.02)) == REJECTED_POST_ONLY
                fills, _ = await v.fetch_fills(MARKET, None)
                assert isinstance(fills, list)
            finally:
                await v.cancel_all(MARKET)

    asyncio.run(run())


def test_first_fetch_seeds_now_and_does_not_import_history():
    v, fake = venue()
    fills, cursor = asyncio.run(v.fetch_fills(MARKET, None))
    assert fills == [] and cursor == f"ts:{TS - 1000}" and fake.calls == []


def test_unknown_order_status_is_terminal_not_open():
    for raw in ("rejected", "expired", "some_future_state"):
        v, _ = venue((200, {"success": True, "result": {"status": raw,
                                                        "filledSize": "0"}}))
        assert asyncio.run(v.query_order("c1")).state == REJECTED
    v, _ = venue((200, {"success": True, "result": {"status": "open",
                                                    "filledSize": "0"}}))
    assert asyncio.run(v.query_order("c1")).state == "open"


def test_empty_order_response_is_not_found():
    v, _ = venue((200, {}))
    assert asyncio.run(v.query_order("c1")) is None


def test_fill_pages_walk_until_the_cursor_is_exhausted():
    one = {"id": "f1", "orderId": "o1", "market": MARKET, "price": "1000", "size": "1",
           "side": "buy", "fee": "0", "feeRebate": "0", "time": "2026-11-08T12:00:00Z"}
    two = dict(one, id="f0", time="2026-11-08T11:59:00Z")
    v, fake = venue((200, {"success": True, "result": [one],
                           "pageInfo": {"nextCursor": "p2"}}),
                    (200, {"success": True, "result": [two],
                           "pageInfo": {"nextCursor": None}}))
    fills, cursor = asyncio.run(v.fetch_fills(MARKET, f"ts:{TS}"))
    assert [f.fill_id for f in fills] == ["f1", "f0"]
    assert "cursor=p2" in fake.calls[1][1] and "startTime=" in fake.calls[1][1]
    assert cursor.startswith("ts:")


def test_successful_envelope_without_the_success_flag_is_accepted():
    v, _ = venue((200, {"result": {"orderId": "o1"}}))
    assert asyncio.run(v.place(order_req())) == ACCEPTED


def test_book_push_wakes_the_live_loop(monkeypatch):
    from entropy_arb.maker import venue_ondo

    seen = {}

    class FakeWS:
        def __init__(self, creds, market, on_book, on_fills, on_orders, on_state):
            seen["on_book"] = on_book

        async def run(self, stop):
            await stop.wait()

    monkeypatch.setattr(venue_ondo, "OndoWS", FakeWS)
    v, _ = venue()

    async def go():
        applied, wakes, stop = [], [], asyncio.Event()
        v.apply_book = applied.append
        tasks = v.start_tasks(stop, lambda: wakes.append(1))
        seen["on_book"](["row"])
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        return applied, wakes

    applied, wakes = asyncio.run(go())
    assert applied == [["row"]] and wakes == [1]  # book applied once, loop woken once


def test_rewards_schedule_is_public():
    v, fake = venue((200, {"success": True, "result": {"weeks": []}}))
    payload = asyncio.run(v.rest.schedule())
    method, path, headers, _ = fake.calls[0]
    assert (method, path) == ("GET", "/v1/rewards/v2/schedule")
    assert "ONDO-KEY-ID" not in headers  # public endpoint: no signature
    assert payload == {"success": True, "result": {"weeks": []}}
