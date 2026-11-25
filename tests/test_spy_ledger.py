"""Ledger dedup, out-of-order fill sorting, and open batch derivation (ticket 01)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.venue import Fill  # noqa: E402


def test_book_fill_dedups_order_trade_id_and_preserves_batch_metadata():
    led = Ledger(":memory:")
    f1 = Fill("ord1:tr1", "c1", "SPY-USD", "buy", 714.50, 0.5, 100.0, fee=0.0)
    assert led.book_fill("arcus", f1, batch_id="b1", first_fill_ts=100.0)
    assert not led.book_fill("arcus", f1, batch_id="b1", first_fill_ts=100.0)
    (ev,) = led.events("fill")
    assert ev["fill_id"] == "ord1:tr1" and ev["batch_id"] == "b1" and ev["first_fill_ts"] == 100.0


def test_open_batch_sorts_by_venue_time_and_fill_id_not_insert_order():
    led = Ledger(":memory:")
    # Later fill arrives first, earlier fill arrives second
    f_late = Fill("ord1:tr2", "c1", "SPY-USD", "buy", 714.60, 0.3, 200.0)
    f_early = Fill("ord1:tr1", "c1", "SPY-USD", "buy", 714.50, 0.5, 100.0)
    assert led.book_fill("arcus", f_late, batch_id="b-late", first_fill_ts=200.0)
    assert led.book_fill("arcus", f_early, batch_id="b-early", first_fill_ts=100.0)
    batch = led.open_batch("SPY-USD", "arcus")
    assert batch["side"] == "buy"
    assert abs(batch["net_qty"] - 0.8) < 1e-12
    assert batch["first_fill_ts"] == 100.0
    assert batch["batch_id"] == "b-early"

    # Closing fills reset open batch; opposite flip opens new batch with its timestamp
    assert led.book_fill("arcus", Fill("ord2:tr3", "c2", "SPY-USD", "sell", 715.0, 0.8, 300.0))
    assert led.open_batch("SPY-USD", "arcus")["net_qty"] == 0.0
    assert led.open_batch("SPY-USD", "arcus")["first_fill_ts"] is None

    assert led.book_fill("arcus", Fill("ord3:tr4", "c3", "SPY-USD", "sell", 715.1, 0.4, 400.0),
                         batch_id="b2")
    b2 = led.open_batch("SPY-USD", "arcus")
    assert b2["side"] == "sell" and abs(b2["net_qty"] + 0.4) < 1e-12 and b2["first_fill_ts"] == 400.0
