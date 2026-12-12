"""Queue/latency replay: arrival, rejection, queue consumption, cancels, markouts."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.arcus_l2 import Event, Rebuilder  # noqa: E402
from entropy_arb.cross.l2sim import Sim, lognormal_sampler, markouts  # noqa: E402


def book(rb, seq, ts, bids=(), asks=()):
    c = {"bids": [list(x) for x in bids], "asks": [list(x) for x in asks], "lastSequenceId": seq, "timestamp": ts}
    (rb.on_snapshot if seq == 1 else rb.on_delta)(c)
    return Event(0, ts, "book", seq, c)


def trade(ts, side, px, sz):
    return Event(0, ts, "trade", None, [{"side": side, "price": str(px), "size": str(sz)}])


def setup(queue="averse"):
    rb = Rebuilder("ANT-USD")
    sim = Sim(feed_us=0, entry_us=100, cancel_us=50, queue=queue)
    sim.on_event(book(rb, 1, 0, [("1.00", "5")], [("1.01", "5")]), rb)
    return rb, sim


def test_joins_back_of_level_and_fills_after_queue_ahead_trades():
    rb, sim = setup()
    sim.requote(0, "buy", (1.00, 2))
    sim.on_event(book(rb, 2, 200, asks=[("1.01", "6")]), rb)          # arrives at 100: ahead = 5
    assert sim.live("buy").ahead == 5
    sim.on_event(trade(300, "SELL", 1.00, 3), rb)                       # taker sells into bids
    assert sim.live("buy").ahead == 2 and not sim.fills
    sim.on_event(trade(400, "SELL", 1.00, 3), rb)
    assert [(f.qty, f.px) for f in sim.fills] == [(1.0, 1.00)]


def test_sampler_delays_entry_beyond_fixed_default():
    rb = Rebuilder("ANT-USD")
    delays = {"feed": 0, "entry": 1000, "cancel": 5000}
    sim = Sim(feed_us=0, entry_us=100, cancel_us=50, sampler=lambda kind: delays[kind])
    sim.on_event(book(rb, 1, 0, [("1.00", "5")], [("1.01", "5")]), rb)
    sim.requote(0, "buy", (1.00, 2))
    sim.on_event(book(rb, 2, 200, asks=[("1.01", "6")]), rb)
    assert sim.live("buy") is not None and sim.live("buy").state == "pending"   # arrives at 1000, not 100
    sim.on_event(book(rb, 3, 2000, asks=[("1.01", "7")]), rb)
    assert sim.live("buy").state == "resting"


def test_sampler_feed_shifts_strategy_clock():
    rb = Rebuilder("ANT-USD")
    sim = Sim(feed_us=10, entry_us=100, cancel_us=50, sampler=lambda kind: 250 if kind == "feed" else 0)
    seen = []
    sim.on_event(book(rb, 1, 1000, [("1.00", "5")], [("1.01", "5")]), rb,
                 strategy=lambda now, r, s: seen.append(now))
    assert seen == [1250]


def test_lognormal_sampler_is_deterministic_per_seed():
    a = lognormal_sampler(42, {"entry": 10_000})
    b = lognormal_sampler(42, {"entry": 10_000})
    assert [a("entry") for _ in range(5)] == [b("entry") for _ in range(5)]
    draws = [a("entry") for _ in range(2000)]
    assert all(v > 0 for v in draws)
    assert len(set(draws)) > 100                                   # actually random, not constant
    assert 5_000 < sorted(draws)[1000] < 20_000                    # median near the 10ms parameter


def test_sampler_cancel_delays_cancellation():
    rb = Rebuilder("ANT-USD")
    delays = {"feed": 0, "entry": 0, "cancel": 5000}
    sim = Sim(feed_us=0, entry_us=100, cancel_us=50, sampler=lambda kind: delays[kind])
    sim.on_event(book(rb, 1, 0, [("1.00", "5")], [("1.01", "5")]), rb)
    sim.requote(0, "buy", (1.00, 2))
    sim.on_event(book(rb, 2, 10, asks=[("1.01", "6")]), rb)      # arrives (entry sampled 0) and rests
    assert sim.live("buy").state == "resting"
    sim.requote(100, "buy", (1.01, 1))                            # price change: cancel old at 100+5000
    old = sim.orders[0]
    assert old.cancel_at_us == 5100
    sim.on_event(book(rb, 3, 200, asks=[("1.02", "6")]), rb)
    assert old.state == "resting"                                  # sampled cancel has not landed yet
    sim.on_event(book(rb, 4, 6000, asks=[("1.02", "6")]), rb)
    assert old.state == "canceled"


def test_alo_that_would_cross_on_arrival_is_rejected():
    rb, sim = setup()
    sim.requote(0, "buy", (1.01, 1))
    sim.on_event(book(rb, 2, 200, [("1.00", "6")]), rb)
    assert sim.rejected == 1 and sim.live("buy") is None


def test_trade_through_our_price_fills_in_full():
    rb, sim = setup()
    sim.requote(0, "sell", (1.02, 2))
    sim.on_event(book(rb, 2, 200, [("1.00", "6")]), rb)
    sim.on_event(trade(300, "BUY", 1.03, 1), rb)
    assert sum(f.qty for f in sim.fills) == 2


def test_cancels_shrink_queue_only_in_prop_mode():
    for queue, want in (("averse", 5.0), ("prop", 5 - 4 * 5 / 10)):
        rb, sim = setup(queue)
        sim.on_event(book(rb, 2, 10, [("1.00", "10")]), rb)
        sim.requote(10, "buy", (1.00, 1))
        sim.on_event(book(rb, 3, 200, asks=[("1.01", "6")]), rb)        # arrives: ahead = 10
        sim.live("buy").ahead = 5.0                                    # pretend 5 traded ahead of us
        sim.live("buy").last_lvl = 10.0
        sim.on_event(book(rb, 4, 300, [("1.00", "6")]), rb)            # 4 leave without trades
        assert abs(sim.live("buy").ahead - want) < 1e-9


def test_fill_before_cancel_lands_counts():
    rb, sim = setup()
    sim.requote(0, "buy", (1.00, 1))
    sim.on_event(book(rb, 2, 200, [("1.00", "0.5")]), rb)              # arrives with ahead 0.5
    sim.requote(250, "buy", None)                                      # cancel lands at 300
    sim.on_event(trade(280, "SELL", 1.00, 2), rb)
    assert sum(f.qty for f in sim.fills) == 1


def test_markout_spread_and_adverse_signs():
    rb, sim = setup()
    sim.requote(0, "buy", (1.00, 1))
    sim.on_event(book(rb, 2, 200, asks=[("1.01", "6")]), rb)
    sim.on_event(trade(300, "SELL", 1.00, 9), rb)                      # filled at 1.00, mid 1.005
    sim.on_event(book(rb, 3, 1_000_000, [("1.00", "0"), ("0.99", "1")],
                      [("1.01", "0"), ("1.00", "1")]), rb)             # 0.7 s later the mid is 0.995
    m = markouts(sim, horizons_s=(1,))
    assert m["spread_bp"] > 0 and m["adverse_1s_bp"] > 0
