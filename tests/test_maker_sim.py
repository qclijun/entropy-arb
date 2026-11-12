"""Simulated venue honours the adapter contract: post-only, fills, cursor, cancel."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, REJECTED_POST_ONLY,  # noqa: E402
                                     MarketMeta, OrderRequest)

META = MarketMeta(qty_step=0.001, min_notional=10.0, price_tick=0.01)
BINS = ("0_1", "1_2", "2_3", "3_4", "4_5", "5_10", "10_25")


def depth_row(mid=1000.0, spread_bps=2.0, bid=None, ask=None):
    """Sampler CSV row: notional per bps bin from mid."""
    row = {"market": "SNDK", "mid": str(mid), "spread_bps": str(spread_bps)}
    for side, notional in (("bid", bid or {}), ("ask", ask or {})):
        for b in BINS:
            row[f"{side}_{b}"] = str(notional.get(b, 0))
    return row


def make_sim():
    sim = SimVenue({"SNDK": META})
    # spread 2 bps -> best bid 999.90, best ask 1000.10, $50k in the 1-2 bp bins
    sim.set_depth("SNDK", depth_row(bid={"1_2": 50_000, "5_10": 20_000},
                                    ask={"1_2": 50_000}), ts=0.0)
    return sim


def run(coro):
    return asyncio.run(coro)


def req(coid, side, px, qty=0.01):
    return OrderRequest(coid=coid, market="SNDK", side=side, px=px, qty=qty)


def test_book_is_synthesised_from_depth_bins():
    sim = make_sim()
    book = sim.book("SNDK")
    assert book.best_bid() == 999.9 and book.best_ask() == 1000.1
    assert abs(sum(px * q for px, q in book.sorted_bids()) - 70_000) < 1e-6
    assert book.sorted_bids()[-1][0] < 999.5  # 5-10 bp bin sits further out


def test_post_only_crossing_the_book_is_rejected_not_raised():
    sim = make_sim()
    assert run(sim.place(req("c1", "buy", 1000.1))) == REJECTED_POST_ONLY
    assert run(sim.place(req("c2", "sell", 999.9))) == REJECTED_POST_ONLY
    assert run(sim.place(req("c3", "buy", 999.8))) == ACCEPTED
    assert run(sim.query_order("c1")).state == "rejected"


def test_trade_reaching_our_price_fills_us_and_fills_page_by_cursor():
    sim = make_sim()
    run(sim.place(req("c1", "buy", 999.8, qty=0.05)))
    sim.on_trade("SNDK", ts=5.0, px=999.85, notional=500.0, aggressor="sell")  # above our bid
    sim.on_trade("SNDK", ts=6.0, px=999.80, notional=20.0, aggressor="sell")   # 0.02 at our price
    sim.on_trade("SNDK", ts=7.0, px=999.00, notional=1e6, aggressor="buy")     # wrong aggressor side
    fills, cur = run(sim.fetch_fills("SNDK", None))
    assert [(f.coid, f.side, f.px, round(f.qty, 6), f.ts) for f in fills] == [("c1", "buy", 999.8, 0.02, 6.0)]
    sim.on_trade("SNDK", ts=8.0, px=999.0, notional=1e6, aggressor="sell")     # rest 0.03
    more, cur2 = run(sim.fetch_fills("SNDK", cur))
    assert [round(f.qty, 6) for f in more] == [0.03] and more[0].fill_id != fills[0].fill_id
    assert run(sim.fetch_fills("SNDK", cur2))[0] == []
    assert abs(run(sim.position("SNDK")) - 0.05) < 1e-12
    st = run(sim.query_order("c1"))
    assert st.state == "filled" and abs(st.filled_qty - 0.05) < 1e-12


def test_cancelled_order_no_longer_fills():
    sim = make_sim()
    run(sim.place(req("c1", "sell", 1000.2)))
    assert run(sim.cancel("c1"))
    sim.on_trade("SNDK", ts=5.0, px=1001.0, notional=1e6, aggressor="buy")
    assert run(sim.fetch_fills("SNDK", None))[0] == []
    assert run(sim.query_order("c1")).state == "canceled"
    assert run(sim.query_order("nope")) is None
