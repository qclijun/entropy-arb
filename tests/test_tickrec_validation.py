"""Ticket 05: offline acceptance checks for one day of tickrec output."""
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.validate_tickrec import read_gap_csv, scan_arcus, scan_lighter, validate_day  # noqa: E402


def write_raw(path: Path, frames: list[dict]) -> None:
    with gzip.open(path, "wt") as f:
        for wall, msg in frames:
            f.write(f"{wall}\t0\t{json.dumps(msg)}\n")


def test_validate_day_reports_arcus_match_and_gap_rate(tmp_path):
    day = tmp_path / "2026-12-10"
    day.mkdir()
    snap = {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
            "contents": {"bids": [["1", "2"]], "asks": [["1.1", "3"]], "lastSequenceId": 10}}
    delta = {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": {"bids": [["1.05", "1"]], "asks": [], "lastSequenceId": 11}}
    bbo = {"type": "channel_data", "channel": "bbo", "id": "ANT-USD", "contents": {
        "bestBid": {"price": "1.05", "size": "1"}, "bestAsk": {"price": "1.1", "size": "3"},
        "lastSequenceId": 11}}
    write_raw(day / "arcus.raw.tsv.gz", [(1, snap), (2, bbo), (3, delta)])
    (day / "arcus.l2gaps.csv").write_text("wall_ms,market,expected,got\n2,ANT-USD,12,14\n2,NVDA-USD,20,25\n")
    write_raw(day / "lighter.raw.tsv.gz", [
        (1, {"type": "subscribed/order_book", "channel": "order_book:1",
             "order_book": {"nonce": 10}}),
        (2, {"type": "update/order_book", "channel": "order_book:1",
             "order_book": {"begin_nonce": 11, "nonce": 11}}),
        (3, {"type": "update/order_book", "channel": "order_book:1",
             "order_book": {"begin_nonce": 13, "nonce": 13}}),
    ])
    r = validate_day(tmp_path, "2026-12-10", "ANT-USD", 0.999)
    assert r["pass"]
    assert r["arcus"]["bbo_verify"]["rate"] == 1.0
    assert r["arcus"]["missing_sequences"] == 2
    assert r["arcus"]["l2_deltas"] is None
    assert r["lighter"]["gap_events"] == 1
    assert r["lighter"]["missing_nonces"] == 1
    assert r["total_bytes"] > 0


def test_read_gap_csv_missing_file_is_zero():
    assert read_gap_csv(Path("/does/not/exist")) == {"events": 0, "missing": 0}
