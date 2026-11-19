"""Ondo LP research tool: depth binning, mid proxy, and maker fill simulation."""
import argparse
import csv
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from entropy_arb.maker.replay import load_trades  # noqa: E402
from ondo_lp import (COLS, HEDGE_COLS, TRADE_COLS, band_depth, bin_book,  # noqa: E402
                     dump_trades, find_lighter_market_id, hedge_sample,
                     merge_trades, mid_proxy, parse_lighter_top,
                     read_trades_csv, simulate, write_trades_csv)


def test_bin_book_bins_by_distance_and_drops_far_levels():
    # mid 100; bid 99.995 = 0.5 bp (bin 0-1), 99.965 = 3.5 bp (bin 3-4), 99 = 100 bp (dropped)
    mid, spread, bins = bin_book([["99.995", "1"], ["99.965", "2"], ["99", "9"]], [["100.005", "1"]])
    assert round(mid, 6) == 100 and round(spread, 6) == 1
    bids, asks = bins[:7], bins[7:]
    assert round(bids[0], 3) == 99.995 and round(bids[3], 2) == 199.93 and sum(bids) < 300
    assert round(asks[0], 3) == 100.005 and sum(asks[1:]) == 0


def test_mid_proxy_needs_both_sides_fresh():
    trades = [(0, 100.1, 1, "buy"), (1, 99.9, 1, "sell"), (2, 100.1, 1, "buy"), (500, 100.1, 1, "buy")]
    assert mid_proxy(trades) == [None, None, 100.0, None]


def test_simulate_fills_only_trades_reaching_quote_and_signs_markout():
    trades = [(0, 100.1, 1, "buy"), (1, 99.9, 1, "sell"),
              (10, 99.9, 50, "sell"),    # mid 100, our bid at 1 bp = 99.99 -> filled
              (11, 100.01, 50, "buy"),   # mid 100, our ask at 100.01 -> filled (at price)
              (12, 99.96, 50, "buy"),    # mid now 99.955, our ask 99.965 -> not reached
              (400, 101.1, 1, "buy"), (401, 100.9, 1, "sell"), (402, 100.9, 1, "sell")]
    f = simulate(trades, 1, horizon=300)
    assert [(t, c) for t, c, _ in f] == [(10, 50), (11, 50)]
    # mid later moves up to 101: our bid fill gains ~100 bps, our ask fill loses ~-99 bps
    assert f[0][2] > 99 and f[1][2] < -98


def test_band_depth_limits_to_the_requested_window(tmp_path):
    path = tmp_path / "depth.csv"
    row = {"market": "SNDK", "mid": "1000", "spread_bps": "2"} | {
        f"{s}_{lo}_{hi}": "1000" for s in ("bid", "ask")
        for lo, hi in zip((0, 1, 2, 3, 4), (1, 2, 3, 4, 5))}
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        w.writerow(row | {"time_utc": "2026-11-10T12:00:00+00:00"})  # Tuesday: weekday
        w.writerow(row | {"time_utc": "2026-11-14T12:00:00+00:00"})  # Saturday: weekend
    whole = band_depth(path, "SNDK")
    assert whole[False][0] == 10000 and whole[True][0] == 10000  # 5 bins * 2 sides * $1k
    weekday = band_depth(path, "SNDK", start=dt.datetime(2026, 11, 10, tzinfo=dt.UTC).timestamp(),
                         end=dt.datetime(2026, 11, 11, tzinfo=dt.UTC).timestamp())
    assert weekday[False][1] == 1 and weekday[True][1] == 0


def test_merge_trades_upgrades_legacy_rows_and_preserves_distinct_ids():
    existing = [
        (100.0, 780.0, 50.0, "buy", ""),
        (105.0, 781.0, 20.0, "sell", ""),
        (105.0, 781.0, 20.0, "sell", ""),  # two identical legacy rows at same ts
    ]
    incoming = [
        (105.0, 781.0, 20.0, "sell", "id-a"),
        (105.0, 781.0, 20.0, "sell", "id-b"),
        (105.0, 781.0, 20.0, "sell", "id-a"),  # duplicate id must collapse
        (110.0, 782.0, 30.0, "buy", "id-c"),
    ]
    merged = merge_trades(existing, incoming)
    assert [(r[0], r[4]) for r in merged] == [
        (100.0, ""),
        (105.0, "id-a"),
        (105.0, "id-b"),
        (110.0, "id-c"),
    ]


def test_merge_trades_preserves_precision_and_existing_legacy_alongside_existing_id():
    existing = [
        (100.123456789, 780.123456789, 50.123456789, "buy", ""),
        (105.0, 781.0, 20.0, "sell", "id-old"),
        (105.0, 781.0, 20.0, "sell", ""),  # distinct un-upgraded legacy fill at same fp
    ]
    incoming = [
        (105.0, 781.0, 20.0, "sell", "id-old"),  # re-fetched existing id must NOT delete legacy row
        (106.0, 781.5, 10.0, "buy", ""),         # two id-less incoming rows must both survive
        (106.0, 781.5, 10.0, "buy", ""),
    ]
    merged = merge_trades(existing, incoming)
    assert merged[0] == (100.123456789, 780.123456789, 50.123456789, "buy", "")
    assert [r[4] for r in merged] == ["", "", "id-old", "", ""]


def test_dump_trades_incremental_extends_legacy_csv_atomically(tmp_path):
    path = tmp_path / "ondo-trades-SNDK.csv"
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "price", "notional", "aggressor"])
        w.writerow([1000.0, 780.5, 100.0, "buy"])
        w.writerow([1200.0, 781.0, 200.0, "sell"])

    calls = []

    def fake_pull(market, days=None, *, since_ts=None):
        calls.append((market, days, since_ts))
        return [
            (1200.0, 781.0, 200.0, "sell", "fill-1200"),
            (1250.0, 781.5, 150.0, "buy", "fill-1250"),
        ]

    args = argparse.Namespace(
        market="SNDK-USD.P", days=7, out=str(path), incremental=True, overlap_sec=300.0
    )
    dump_trades(args, fetcher=fake_pull)
    assert calls == [("SNDK-USD.P", 7, 900.0)]
    rows = read_trades_csv(path)
    assert rows == [
        (1000.0, 780.5, 100.0, "buy", ""),
        (1200.0, 781.0, 200.0, "sell", "fill-1200"),
        (1250.0, 781.5, 150.0, "buy", "fill-1250"),
    ]
    assert list(csv.reader(path.open()))[0] == TRADE_COLS
    assert load_trades(str(path), 0.0, 2000.0) == [
        (1000.0, 780.5, 100.0, "buy"),
        (1200.0, 781.0, 200.0, "sell"),
        (1250.0, 781.5, 150.0, "buy"),
    ]
    assert not path.with_suffix(".csv.tmp").exists()
    # Direct write_trades_csv round-trip check
    write_trades_csv(path, rows[:1])
    assert read_trades_csv(path) == rows[:1]


def test_find_lighter_market_id_requires_active_perp():
    payload = {
        "order_books": [
            {"symbol": "SNDK/USDG", "market_id": 2071, "market_type": "spot", "status": "active"},
            {"symbol": "SNDK", "market_id": 139, "market_type": "perp", "status": "inactive"},
            {"symbol": "BTC", "market_id": 1, "market_type": "perp", "status": "active"},
        ]
    }
    assert find_lighter_market_id(payload, "SNDK") is None
    assert find_lighter_market_id(payload, "BTC") == 1


def test_parse_lighter_top_extracts_best_positive_non_crossed_quotes():
    assert parse_lighter_top({
        "bids": [
            {"price": "100.5", "remaining_base_amount": "0"},
            {"price": "100.1", "remaining_base_amount": "2.0"},
            {"price": "99.9", "remaining_base_amount": "5.0"},
        ],
        "asks": [
            {"price": "100.2", "remaining_base_amount": "0"},
            {"price": "100.3", "remaining_base_amount": "1.5"},
            {"price": "100.6", "remaining_base_amount": "4.0"},
        ],
    }) == (100.1, 100.3)
    # Crossed or one-sided books must be rejected
    assert parse_lighter_top({
        "bids": [{"price": "100.4", "remaining_base_amount": "1"}],
        "asks": [{"price": "100.3", "remaining_base_amount": "1"}],
    }) is None
    assert parse_lighter_top({"bids": [], "asks": [{"price": "100.3", "remaining_base_amount": "1"}]}) is None


def test_hedge_sample_writes_valid_book_and_skips_inactive_without_dirty_rows(tmp_path):
    out = tmp_path / "lighter-book-SNDK.csv"
    markets_inactive = {"order_books": [{"symbol": "SNDK", "market_id": 139, "market_type": "perp", "status": "inactive"}]}
    markets_active = {"order_books": [{"symbol": "SNDK", "market_id": 139, "market_type": "perp", "status": "active"}]}
    book_payload = {
        "bids": [{"price": "98.5", "remaining_base_amount": "1.2"}],
        "asks": [{"price": "98.7", "remaining_base_amount": "1.4"}],
    }
    args = argparse.Namespace(symbol="SNDK", out=str(out), interval=60, once=True, base_url="https://example.invalid")

    # Inactive market writes only header (or no data row) and exits cleanly
    hedge_sample(args, fetch_markets=lambda: markets_inactive, fetch_book=lambda _mid: book_payload)
    lines = list(csv.reader(out.open()))
    assert lines == [HEDGE_COLS]

    # Active market appends one valid top-of-book row with sub-cent precision > $1000
    high_px_book = {
        "bids": [{"price": "1234.567", "remaining_base_amount": "1.2"}],
        "asks": [{"price": "1234.891", "remaining_base_amount": "1.4"}],
    }
    hedge_sample(args, fetch_markets=lambda: markets_active, fetch_book=lambda _mid: high_px_book)
    lines = list(csv.reader(out.open()))
    assert len(lines) == 2 and lines[1][2] == "SNDK" and lines[1][3] == "1234.567" and lines[1][4] == "1234.891"
    assert int(lines[1][0]) > 0 and lines[1][1].endswith("+00:00")


def test_hedge_sample_rechecks_market_status_every_round(tmp_path, monkeypatch):
    out = tmp_path / "lighter-book-SNDK.csv"
    calls = {"n": 0}
    markets_active = {"order_books": [{"symbol": "SNDK", "market_id": 139, "market_type": "perp", "status": "active"}]}
    markets_inactive = {"order_books": [{"symbol": "SNDK", "market_id": 139, "market_type": "perp", "status": "inactive"}]}
    book_payload = {
        "bids": [{"price": "100.0", "remaining_base_amount": "1.0"}],
        "asks": [{"price": "100.2", "remaining_base_amount": "1.0"}],
    }

    def fetch_markets():
        calls["n"] += 1
        return markets_active if calls["n"] == 1 else markets_inactive

    def stop_sleep(_sec):
        if calls["n"] >= 2:
            raise KeyboardInterrupt()

    monkeypatch.setattr("ondo_lp.time.sleep", stop_sleep)
    args = argparse.Namespace(symbol="SNDK", out=str(out), interval=60, once=False, base_url="https://example.invalid")
    try:
        hedge_sample(args, fetch_markets=fetch_markets, fetch_book=lambda _mid: book_payload)
    except KeyboardInterrupt:
        pass
    lines = list(csv.reader(out.open()))
    # Round 1 recorded, round 2 saw inactive immediately (no stale cache for 10 rounds)
    assert calls["n"] == 2 and len(lines) == 2
