"""Ondo LP research tool: depth binning, mid proxy, and maker fill simulation."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from ondo_lp import bin_book, mid_proxy, simulate  # noqa: E402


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
