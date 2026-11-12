"""Maker ledger: append-only events -> derived net inventory."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.ledger import Ledger  # noqa: E402


def fill(ledger, fill_id, side, qty, ts=1.0):
    return ledger.append("fill", ts=ts, market="SNDK", venue="ondo", coid="c1",
                         fill_id=fill_id, side=side, px=900.0, qty=qty)


def test_inventory_nets_buys_and_sells_and_ignores_duplicate_fill_ids():
    led = Ledger(":memory:")
    assert fill(led, "f1", "buy", 0.5)
    assert fill(led, "f2", "sell", 0.2)
    assert not fill(led, "f1", "buy", 0.5)  # same fill pushed again
    assert abs(led.inventory("SNDK", "ondo") - 0.3) < 1e-12
    assert led.inventory("SNDK", "lighter") == 0.0


def test_events_survive_reopen_and_keep_fill_time():
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "ledger.db")
    led = Ledger(path)
    fill(led, "f1", "buy", 1.0, ts=1234.5)
    led.close()
    led = Ledger(path)
    (ev,) = led.events("fill")
    assert ev["fill_id"] == "f1" and ev["ts"] == 1234.5 and ev["qty"] == 1.0
    assert led.inventory("SNDK", "ondo") == 1.0


def test_same_fill_id_on_two_venues_is_two_fills():
    led = Ledger(":memory:")
    assert fill(led, "7", "buy", 1.0)
    assert led.append("fill", ts=1.0, market="SNDK", venue="lighter", coid="h1",
                      fill_id="7", side="sell", px=900.0, qty=1.0)
    assert led.inventory("SNDK", "ondo") == 1.0 and led.inventory("SNDK", "lighter") == -1.0
