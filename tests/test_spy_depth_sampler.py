"""spy_depth_sampler binned-book wear: worked examples, not the formula restated."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from spy_depth_sampler import COLS, book_wear, walk_bps  # noqa: E402


def row(spread, **bins):
    r = {c: 0 for c in COLS[4:]}
    r.update(bins, spread_bps=spread)
    return r


def test_walk_prices_bins_and_reports_short_depth():
    r = row(0.2, bid_0_1=1000, bid_1_2=3000)
    assert walk_bps(r, "bid", 1000) == 0.5           # all inside 0-1 bps, priced at 0.5
    assert walk_bps(r, "bid", 2000) == 1.0           # half at 0.5, half at 1.5
    assert walk_bps(r, "bid", 2000, at="hi") == 1.5  # half at 1, half at 2
    assert walk_bps(r, "bid", 5000) is None          # only $4k within 25 bps


def test_book_wear_four_fill_example():
    deep = dict(bid_0_1=10**6, ask_0_1=10**6)
    # $2k: Arcus exit 0.5 - spread/2 0.1 = 0.4, RH 0.5 + 0.5, fee 2.25 -> 3.65 bps = $0.73
    assert abs(book_wear(row(0.2, **deep), row(0.4, **deep), "buy", 2000) - 0.73) < 1e-9
    assert book_wear(row(0.2, **deep), row(0.4, bid_0_1=10**6), "buy", 2000) is None  # RH ask empty
