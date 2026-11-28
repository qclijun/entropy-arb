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


def _sql_inventory(led, market, venue):
    """The full-table SUM inventory() used before it became incremental: the reference."""
    (net,) = led._db.execute(
        "SELECT COALESCE(SUM(CASE json_extract(data, '$.side') WHEN 'buy' THEN 1 ELSE -1 END"
        " * json_extract(data, '$.qty')), 0.0)"
        " FROM events WHERE kind IN ('fill', 'reconcile_adjust') AND market = ? AND venue = ?",
        (market, venue)).fetchone()
    return float(net)


KEYS = [(m, v) for m in ("SNDK", "CRCL") for v in ("ondo", "lighter")]


def test_running_inventory_matches_the_full_sum_across_interleaved_reads():
    led = Ledger(":memory:")
    for i in range(40):
        market, venue = KEYS[i % 4]
        side = "buy" if i % 3 else "sell"
        led.append("fill", ts=i, market=market, venue=venue, fill_id=f"f{i}", side=side,
                   qty=0.1 * (i % 5 + 1))
        led.append("fill", ts=i, market=market, venue=venue, fill_id=f"f{i}", side=side, qty=9.0)
        led.append("intent", ts=i, market=market, venue=venue, coid=f"c{i}", side="buy", qty=5.0)
        if i % 7 == 0:
            led.append("reconcile_adjust", ts=i, market=market, venue=venue, side="sell", qty=0.05)
        if i == 20:
            led.append("reconcile_adjust", ts=i, market=market, venue=venue, side="buy", qty=None)
        if i % 2:
            for m, v in KEYS:
                assert abs(led.inventory(m, v) - _sql_inventory(led, m, v)) < 1e-9, (i, m, v)
    for m, v in KEYS:
        assert abs(led.inventory(m, v) - _sql_inventory(led, m, v)) < 1e-9, (m, v)


def test_inventory_sees_writes_from_another_ledger_on_the_same_file(tmp_path):
    path = str(tmp_path / "l.db")
    a, b = Ledger(path), Ledger(path)
    assert b.inventory("SNDK", "ondo") == 0.0
    a.append("fill", ts=1.0, market="SNDK", venue="ondo", fill_id="x", side="buy", qty=2.0)
    assert b.inventory("SNDK", "ondo") == 2.0
