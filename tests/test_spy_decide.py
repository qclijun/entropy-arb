"""SPY strategy (tickets 01/03): pure two-sided post-only quoting, no I/O."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.batch_view import BatchView  # noqa: E402
from entropy_arb.maker.strategy import Desired, Quote, Snapshot  # noqa: E402
from entropy_arb.maker.strategy_spy import decide  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

META = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
RH_META = MarketMeta(qty_step=0.01, min_notional=10.0, price_tick=0.01, min_qty=0.01)
CFG = {
    "size_usd": 2000.0, "pos_cap_usd": 2000.0, "t_stale_book_sec": 5.0,
    "max_opening_wear_usd": 10.0, "max_batch_hold_sec": 900.0,
    "min_reprice_bps": 2.0, "t_min_rest_sec": 60.0, "vol_1m_bps": 24.0, "basis_dev_bps": 10.0,
    "arcus_maker_fee_bps": 0.0, "arcus_taker_fee_bps": 2.25, "rh_taker_fee_bps": 0.0,
}
BIDS = {714.60: 10.0, 714.50: 10.0}
ASKS = {714.70: 10.0, 714.80: 10.0}


def snap(bids=None, asks=None, position=0.0, resting=Desired(), age=0.0, meta=META,
         chain_remaining=None, boost_window_open=True, daily_budget_left=20.0,
         campaign_budget_left=150.0, with_hedge=True, batch_view=None):
    b = OrderBook()
    b.bids = dict(BIDS if bids is None else bids)
    b.asks = dict(ASKS if asks is None else asks)
    for q, levels in ((resting.bid, b.bids), (resting.ask, b.asks)):
        if q:
            levels[q.px] = levels.get(q.px, 0.0) + q.qty
    b.ready, b.alive_ts = True, 100.0
    hb = None
    if with_hedge:
        hb = OrderBook()
        hb.bids, hb.asks = {714.60: 20.0}, {714.70: 20.0}
        hb.ready, hb.alive_ts = True, 100.0
    return Snapshot(
        book=b, meta=meta, now=100.0 + age, position=position, resting=resting,
        chain_remaining=chain_remaining, batch_view=batch_view, hedge_book=hb,
        hedge_meta=RH_META, daily_budget_left=daily_budget_left,
        campaign_budget_left=campaign_budget_left, boost_window_open=boost_window_open,
    )


def test_quotes_best_bid_and_ask_of_others():
    # $2000 / 714.60 = 2.798, $2000 / 714.70 = 2.798
    d = decide(snap(), CFG)
    assert d == Desired(
        bid=Quote(714.60, 2.798, open_qty=2.798),
        ask=Quote(714.70, 2.798, open_qty=2.798),
    )


def test_excludes_own_resting_order_when_picking_best_bid():
    resting = Desired(bid=Quote(714.65, 2.798))
    d = decide(snap(resting=resting), CFG)
    assert d.bid == Quote(714.60, 2.798, open_qty=2.798)


def test_returns_empty_on_stale_one_sided_locked_or_crossed_books():
    assert decide(snap(age=5.1), CFG) == Desired()
    assert decide(snap(bids={}), CFG) == Desired()
    assert decide(snap(asks={}), CFG) == Desired()
    assert decide(snap(bids={714.70: 5.0}, asks={714.70: 5.0}), CFG) == Desired()
    assert decide(snap(bids={714.80: 5.0}, asks={714.70: 5.0}), CFG) == Desired()


def test_respects_min_size_pos_cap_and_venue_minimums():
    d = decide(snap(), {**CFG, "size_usd": 2000.0, "pos_cap_usd": 1000.0})
    assert d.bid == Quote(714.60, 1.399, open_qty=1.399)
    assert d.ask == Quote(714.70, 1.399, open_qty=1.399)
    assert decide(snap(), {**CFG, "size_usd": 4.9}) == Desired()
    high_min = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=5.0)
    assert decide(snap(meta=high_min), CFG) == Desired()
    # Unconfigured / unknown cost, hold limit, or window refuses opening
    assert decide(snap(boost_window_open=None), CFG) == Desired()
    assert decide(snap(with_hedge=False), CFG) == Desired()
    assert decide(snap(), {k: v for k, v in CFG.items() if k != "max_opening_wear_usd"}) == Desired()
    assert decide(snap(), {k: v for k, v in CFG.items() if k != "max_batch_hold_sec"}) == Desired()
    assert decide(snap(), {**CFG, "max_batch_hold_sec": 0.0}) == Desired()
    # Non-zero position without recoverable first_fill_ts blocks opening on opposite side too
    assert decide(snap(position=0.5), CFG).bid is None
    assert decide(snap(position=0.5), CFG).ask == Quote(714.70, 0.5, is_reducing=True, open_qty=0.0)


def test_does_not_top_up_when_chain_remaining_is_given_even_on_price_drop():
    d = decide(snap(bids={500.00: 10.0}, asks={500.10: 10.0},
                    resting=Desired(bid=Quote(714.60, 1.250)),
                    chain_remaining={"buy": 1.250}), CFG)
    assert d.bid == Quote(500.00, 1.250, open_qty=1.250)
    assert decide(snap(chain_remaining={"buy": 0.0}), CFG).bid is None
    assert decide(snap(position=0.5, resting=Desired()), CFG).bid is None
    bv_open_active = BatchView("buy", 0.5, 0.5, 0.5, 90.0, "b1", 0.0, 0.0, 0.0, 0.0, False, False)
    d2 = decide(snap(bids={500.00: 10.0}, asks={500.10: 10.0},
                     position=0.5, resting=Desired(bid=Quote(714.60, 1.250)),
                     batch_view=bv_open_active), CFG)
    assert d2.bid == Quote(500.00, 1.250, open_qty=1.250)
