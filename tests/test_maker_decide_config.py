"""Strategy decide (pure) and the maker config loader."""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.config import ConfigError  # noqa: E402
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.strategy import Quote, decide  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

META = MarketMeta(qty_step=0.001, min_notional=10.0, price_tick=0.01)
QUOTE = {"d_target_bps": 3.0, "size_usd": 2000.0}


def book(bid, ask):
    b = OrderBook()
    if bid:
        b.bids[bid] = 1.0
    if ask:
        b.asks[ask] = 1.0
    return b


def test_bid_rests_d_target_below_mid_rounded_away_and_sized_down():
    d = decide(book(999.9, 1000.1), META, QUOTE)
    # mid 1000, 3 bps -> 999.70; $2000 / 999.7 = 2.0006 -> 2.000
    assert d.bid == Quote(px=999.7, qty=2.0)
    assert d.ask is None


def test_no_quote_without_two_sided_book_or_below_min_notional():
    assert decide(book(999.9, None), META, QUOTE).bid is None
    assert decide(book(999.9, 1000.1), META, {**QUOTE, "size_usd": 9.0}).bid is None


GOOD = """
maker: {instance: t1, market: SNDK-USD.P, ledger: logs/maker.db}
quote: {d_target_bps: 3, size_usd: 2000}
sim: {qty_step: 0.001, min_notional_usd: 10, price_tick: 0.01}
hedge: {market: SNDK, slip_bps: 5, push_confirm_sec: 10}
sim_hedge: {qty_step: 0.0001, min_qty: 0.0035, min_notional_usd: 10, price_tick: 0.01,
            top_notional_usd: 500000}
replay: {depth_csv: logs/ondo-depth.csv, trades_csv: logs/t.csv, hedge_book_csv: logs/h.csv}
"""


def write(text):
    path = os.path.join(tempfile.mkdtemp(), "maker.yaml")
    with open(path, "w") as f:
        f.write(text)
    return path


def test_config_loads_and_hash_is_stable_across_formatting():
    cfg, h = load_maker_config(write(GOOD))
    assert cfg["quote"]["size_usd"] == 2000
    assert load_maker_config(write(GOOD.replace("size_usd: 2000", "size_usd:   2000")))[1] == h
    assert load_maker_config(write(GOOD.replace("2000", "2001")))[1] != h


@pytest.mark.parametrize("text, msg", [
    (GOOD.replace("size_usd", "size_usdd"), "unknown config key"),
    (GOOD.replace(", size_usd: 2000", ""), "missing config key 'quote.size_usd'"),
])
def test_config_rejects_unknown_and_missing_keys(text, msg):
    with pytest.raises(ConfigError, match=msg):
        load_maker_config(write(text))
