"""Centralised-exchange listings: unit-prefixed tickers pair, and each venue's frames read."""
import json

from entropy_arb.cross.cex import BinanceFeed, BybitFeed, GateFeed, MexcFeed, OkxFeed
from entropy_arb.cross.symbols import Market, groups, split_unit


def test_split_unit_reads_prefix_and_suffix_multiples():
    assert split_unit("1000PEPE") == ("PEPE", 1000)
    assert split_unit("SHIB1000") == ("SHIB", 1000)
    assert split_unit("1000000MOG") == ("MOG", 1000000)
    assert split_unit("1INCH") == ("1INCH", 1)          # 1 is not a 10^3+ multiple
    assert split_unit("BTC") == ("BTC", 1)


def test_groups_pair_a_token_quoted_in_different_units():
    ms = [Market("binance", "1000PEPE", "1000PEPEUSDT"), Market("okx", "PEPE", "PEPE-USDT-SWAP", ct=1e7),
          Market("hl", "kPEPE", "kPEPE")]
    assert [m.id for m in groups(ms, {})["PEPE"]] == ["binance.1000PEPE", "hl.kPEPE", "okx.PEPE"]


def test_bybit_book_applies_deltas_after_snapshot_and_ignores_them_before():
    f = BybitFeed([Market("bybit", "BTC", "BTCUSDT")])
    frame = lambda kind, b, a, ts: json.dumps(  # noqa: E731
        {"topic": "orderbook.200.BTCUSDT", "type": kind, "ts": ts, "data": {"s": "BTCUSDT", "b": b, "a": a, "u": 5}}, separators=(",", ":"))
    m = f.chunks[0][0]
    f.on_raw(frame("delta", [["99", "1"]], [], 1))
    assert f.snapshot(Market("bybit", "BTC", m), 0) is None
    f.on_raw(frame("snapshot", [["100", "1"], ["99", "2"]], [["101", "3"]], 2))
    assert f.on_raw(frame("delta", [["100", "0"], ["99.5", "4"]], [["100.5", "1"]], 3000)) == 3.0
    _, bids, asks = f.snapshot(Market("bybit", "BTC", m), 3.0)
    assert (bids, asks) == ([("99.5", "4"), ("99", "2")], [("100.5", "1"), ("101", "3")])


def _read(feed, market, frame):
    """Venue time the feed takes from a compact (wire-format) frame, then the sampled levels."""
    ts = feed.on_raw(json.dumps(frame, separators=(",", ":")))
    _, bids, asks = feed.snapshot(market, 0)
    return ts, bids, asks


def test_snapshot_venues_read_their_frames():
    m = Market("okx", "BTC", "BTC-USDT-SWAP", ct=0.01)
    okx = OkxFeed([m])
    assert okx.on_raw('{"event":"subscribe","arg":{"channel":"books5","instId":"BTC-USDT-SWAP"}}') is None
    assert okx.on_raw("pong") is None
    assert _read(okx, m, {"arg": {"channel": "books5", "instId": "BTC-USDT-SWAP"}, "data": [
        {"asks": [["11", "3", "0", "1"]], "bids": [["10", "2", "0", "1"]], "ts": "5000"}]}) == (
        5.0, [("10", "2")], [("11", "3")])
    m = Market("gate", "BTC", "BTC_USDT")
    assert _read(GateFeed([m]), m, {"time": 1, "channel": "futures.order_book", "event": "all", "result": {
        "t": 7000, "id": 3, "contract": "BTC_USDT", "asks": [{"p": "11", "s": 7}], "bids": [{"p": "10", "s": 6}]}}) == (
        7.0, [("10", "6")], [("11", "7")])
    m = Market("mexc", "BTC", "BTC_USDT")
    assert _read(MexcFeed([m]), m, {"symbol": "BTC_USDT", "data": {
        "cts": 9000, "asks": [[11.0, 9, 1]], "bids": [[10.5, 8, 1]]}, "channel": "push.depth.full", "ts": 1}) == (
        9.0, [("10.5", "8")], [("11.0", "9")])
    m = Market("binance", "BTC", "BTCUSDT")
    assert _read(BinanceFeed([m]), m, {"e": "depthUpdate", "E": 1, "T": 4000, "s": "BTCUSDT",
                                       "b": [["10", "1"]], "a": [["11", "2"]]}) == (4.0, [("10", "1")], [("11", "2")])


def test_gate_snapshot_keeps_only_flagged_coins():
    from tools.gate_currencies import flagged
    coins = [{"currency": "BTC", "deposit_disabled": False}, {"currency": "PEPE", "deposit_disabled": True,
                                                              "withdraw_delayed": True, "delisted": False}]
    assert flagged(coins) == {"PEPE": ["deposit_disabled", "withdraw_delayed"]}
