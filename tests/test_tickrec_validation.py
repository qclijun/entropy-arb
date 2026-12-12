"""Ticket 05: offline acceptance checks for one day of tickrec output."""
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.validate_tickrec import read_gap_csv, scan_arcus, scan_lighter, validate_day, validate_days  # noqa: E402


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


def test_validate_days_carries_book_and_lighter_nonce_across_midnight(tmp_path):
    d1 = tmp_path / "2026-12-10"
    d2 = tmp_path / "2026-12-11"
    d1.mkdir()
    d2.mkdir()

    def l2_snap(typ: str, seq: int, bid: str, ask: str) -> dict:
        return {"type": typ, "channel": "l2OrderbookUpdates", "id": "ANT-USD",
                "contents": {"bids": [[bid, "2"]], "asks": [[ask, "3"]], "lastSequenceId": seq}}

    def l2_delta(seq: int, bid: str) -> dict:
        return {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
                "contents": {"bids": [[bid, "4"]], "asks": [], "lastSequenceId": seq}}

    def bbo_msg(seq: int, bid: str, bid_sz: str, ask: str) -> dict:
        return {"type": "channel_data", "channel": "bbo", "id": "ANT-USD", "contents": {
            "bestBid": {"price": bid, "size": bid_sz}, "bestAsk": {"price": ask, "size": "3"},
            "lastSequenceId": seq}}

    write_raw(d1 / "arcus.raw.tsv.gz", [
        (1, l2_snap("subscribed", 10, "1.0", "1.1")),
        (2, l2_delta(11, "1.05")),
        (3, bbo_msg(11, "1.05", "4", "1.1")),
    ])
    write_raw(d2 / "arcus.raw.tsv.gz", [
        (4, l2_delta(12, "1.06")),
        (5, bbo_msg(12, "1.06", "4", "1.1")),
        (6, l2_snap("subscribed", 30, "2.0", "2.1")),
        (7, l2_delta(31, "2.05")),
        (8, bbo_msg(31, "2.05", "4", "2.1")),
    ])
    write_raw(d1 / "lighter.raw.tsv.gz", [
        (1, {"type": "subscribed/order_book", "channel": "order_book:1", "order_book": {"nonce": 10}}),
        (2, {"type": "update/order_book", "channel": "order_book:1", "order_book": {"begin_nonce": 11, "nonce": 11}}),
    ])
    write_raw(d2 / "lighter.raw.tsv.gz", [
        (3, {"type": "update/order_book", "channel": "order_book:1", "order_book": {"begin_nonce": 12, "nonce": 12}}),
    ])

    r = validate_days(tmp_path, ["2026-12-10", "2026-12-11"], "ANT-USD", 0.999)
    assert r["pass"]
    day1, day2 = r["days"]["2026-12-10"], r["days"]["2026-12-11"]
    assert day1["arcus"]["bbo_verify"]["rate"] == 1.0 and day1["arcus"]["bbo_verify"]["unverifiable"] == 0
    assert day2["arcus"]["bbo_verify"]["rate"] == 1.0 and day2["arcus"]["bbo_verify"]["unverifiable"] == 0
    assert day2["arcus"]["l2_deltas"] == 2
    assert day2["arcus"]["holes"] == 1
    assert day1["lighter"]["gap_events"] == 0 and day2["lighter"]["gap_events"] == 0

    # Cross-midnight Lighter nonce gap (day 1 ends at 11, day 2 starts at 13 -> missing nonce 12)
    write_raw(d2 / "lighter.raw.tsv.gz", [
        (3, {"type": "update/order_book", "channel": "order_book:1", "order_book": {"begin_nonce": 13, "nonce": 13}}),
    ])
    r_gap = validate_days(tmp_path, ["2026-12-10", "2026-12-11"], "ANT-USD", 0.999)
    assert r_gap["days"]["2026-12-11"]["lighter"]["gap_events"] == 1
    assert r_gap["days"]["2026-12-11"]["lighter"]["missing_nonces"] == 1


def test_bbo_beyond_snapshot_coverage_is_unverifiable_not_mismatch(tmp_path):
    # Ticket 07: rebuilt top outside snapshot-covered range must not count as
    # a mismatch (05's dust-level case) — it is unverifiable.
    day = tmp_path / "2026-12-10"
    day.mkdir()
    snap = {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
            "contents": {"bids": [["1", "2"]], "asks": [["1.1", "3"], ["1.2", "3"]], "lastSequenceId": 10}}
    delta = {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": {"bids": [], "asks": [["1.1", "0"], ["1.2", "0"], ["1.5", "1"]], "lastSequenceId": 11}}
    bbo = {"type": "channel_data", "channel": "bbo", "id": "ANT-USD", "contents": {
        "bestBid": {"price": "1", "size": "2"}, "bestAsk": {"price": "1.4", "size": "1"},
        "lastSequenceId": 11}}
    write_raw(day / "arcus.raw.tsv.gz", [(1, snap), (2, delta), (3, bbo)])
    (day / "arcus.l2gaps.csv").write_text("wall_ms,market,expected,got\n")
    write_raw(day / "lighter.raw.tsv.gz", [
        (1, {"type": "subscribed/order_book", "channel": "order_book:1", "order_book": {"nonce": 10}}),
        (2, {"type": "update/order_book", "channel": "order_book:1",
             "order_book": {"begin_nonce": 11, "nonce": 11}}),
    ])
    r = validate_day(tmp_path, "2026-12-10", "ANT-USD", 0.999)
    v = r["arcus"]["bbo_verify"]
    assert v["checked"] == 0 and v["unverifiable"] == 1 and v["mismatches"] == []
