"""SPY strategy (ticket 01): pure single-sided post-only bid quoting, no I/O."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.strategy import Desired, Quote, Snapshot  # noqa: E402
from entropy_arb.maker.strategy_spy import decide  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

META = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
CFG = {"size_usd": 2000.0, "pos_cap_usd": 2000.0, "t_stale_book_sec": 5.0}
BIDS = {714.60: 10.0, 714.50: 10.0}
ASKS = {714.70: 10.0, 714.80: 10.0}


def snap(bids=None, asks=None, position=0.0, resting=Desired(), age=0.0, meta=META,
         chain_remaining=None):
    b = OrderBook()
    b.bids = dict(BIDS if bids is None else bids)
    b.asks = dict(ASKS if asks is None else asks)
    for q, levels in ((resting.bid, b.bids), (resting.ask, b.asks)):
        if q:
            levels[q.px] = levels.get(q.px, 0.0) + q.qty
    b.ready, b.alive_ts = True, 100.0
    return Snapshot(book=b, meta=meta, now=100.0 + age, position=position, resting=resting,
                    chain_remaining=chain_remaining)


def test_quotes_best_bid_of_others_and_never_quotes_ask():
    # $2000 / 714.60 = 2.7987685... -> floored to 0.001 step = 2.798
    d = decide(snap(), CFG)
    assert d == Desired(bid=Quote(714.60, 2.798), ask=None)


def test_excludes_own_resting_order_when_picking_best_bid():
    # Our own resting bid is higher at 714.65; others' best bid is still 714.60
    resting = Desired(bid=Quote(714.65, 2.798))
    d = decide(snap(resting=resting), CFG)
    assert d == Desired(bid=Quote(714.60, 2.798), ask=None)


def test_returns_empty_on_stale_one_sided_locked_or_crossed_books():
    assert decide(snap(age=5.1), CFG) == Desired()
    assert decide(snap(bids={}), CFG) == Desired()
    assert decide(snap(asks={}), CFG) == Desired()
    assert decide(snap(bids={714.70: 5.0}, asks={714.70: 5.0}), CFG) == Desired()  # locked
    assert decide(snap(bids={714.80: 5.0}, asks={714.70: 5.0}), CFG) == Desired()  # crossed


def test_respects_min_size_pos_cap_and_venue_minimums():
    # pos_cap_usd tighter than size_usd
    d = decide(snap(), {**CFG, "size_usd": 2000.0, "pos_cap_usd": 1000.0})
    assert d == Desired(bid=Quote(714.60, 1.399), ask=None)
    # below min_notional ($5)
    assert decide(snap(), {**CFG, "size_usd": 4.9}) == Desired()
    # below min_qty
    high_min = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=5.0)
    assert decide(snap(meta=high_min), CFG) == Desired()


def test_does_not_top_up_when_chain_remaining_is_given_even_on_price_drop():
    # Even if price drops to 500.0 (size_usd / 500 = 4.0), chain_remaining=1.250 caps qty
    d = decide(snap(bids={500.00: 10.0}, asks={500.10: 10.0},
                    resting=Desired(bid=Quote(714.60, 1.250)),
                    chain_remaining={"buy": 1.250}), CFG)
    assert d == Desired(bid=Quote(500.00, 1.250), ask=None)
    # chain_remaining == 0 -> no new opening order
    assert decide(snap(chain_remaining={"buy": 0.0}), CFG) == Desired()
    # open position without resting order (fallback when chain_remaining is omitted) -> waits for exit
    assert decide(snap(position=0.5, resting=Desired()), CFG) == Desired()
    # open position with resting order and no chain_remaining -> keeps resting qty without top-up
    d2 = decide(snap(bids={500.00: 10.0}, asks={500.10: 10.0},
                     position=0.5, resting=Desired(bid=Quote(714.60, 1.250))), CFG)
    assert d2 == Desired(bid=Quote(500.00, 1.250), ask=None)
