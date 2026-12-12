"""Arcus L2 rebuild: contiguity, holes, REST snapshots rolled forward over buffered deltas."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.arcus_l2 import Rebuilder, events, verify_against_bbo  # noqa: E402


def d(seq, bids=(), asks=()):
    return {"bids": [list(x) for x in bids], "asks": [list(x) for x in asks], "lastSequenceId": seq}


def test_contiguous_deltas_apply_absolute_sizes_and_zero_removes():
    rb = Rebuilder("ANT-USD")
    assert rb.on_snapshot(d(10, [("1.0", "2")], [("1.1", "3")]))
    assert rb.on_delta(d(11, [("1.0", "5")]))
    assert rb.on_delta(d(12, asks=[("1.1", "0"), ("1.2", "1")]))
    assert rb.book.top() == (1.0, 5.0, 1.2, 1.0)


def test_gap_invalidates_until_a_bridging_snapshot_rolls_buffered_deltas_forward():
    rb = Rebuilder("ANT-USD")
    rb.on_snapshot(d(10, [("1.0", "2")], [("1.1", "3")]))
    assert not rb.on_delta(d(12, [("1.0", "9")]))          # 11 missing → hole
    assert not rb.valid and rb.holes == 1
    assert not rb.on_delta(d(13, [("0.9", "1")]))
    assert not rb.on_snapshot(d(5, [("1.0", "1")], [("1.1", "1")]))   # older than buffer-1: can't bridge
    assert not rb.valid
    assert rb.on_snapshot(d(12, [("1.0", "9")], [("1.1", "3")]))      # bridges: roll forward 13
    assert rb.valid and rb.seq == 13 and rb.book.bids == {1.0: 9.0, 0.9: 1.0}
    assert rb.on_delta(d(14, asks=[("1.1", "4")]))


def test_verify_against_bbo_counts_matches_by_sequence(tmp_path):
    def frame(m):
        return f"0\t0\t{json.dumps(m)}\n"
    snap = {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
            "contents": d(10, [("1.0", "2")], [("1.1", "3")])}
    delta = {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(11, [("1.05", "1")])}
    bbo_ok = {"type": "channel_data", "channel": "bbo", "id": "ANT-USD", "contents": {
        "bestBid": {"price": "1.05", "size": "1"}, "bestAsk": {"price": "1.1", "size": "3"}, "lastSequenceId": 11}}
    bbo_bad = json.loads(json.dumps(bbo_ok)); bbo_bad["contents"]["bestAsk"]["size"] = "4"
    path = tmp_path / "arcus.raw.tsv.gz"
    with gzip.open(path, "wt") as f:
        for m in (snap, bbo_ok, delta, bbo_bad):              # first bbo arrives before its delta
            f.write(frame(m))
    r = verify_against_bbo([str(path)], "ANT-USD")
    assert (r["checked"], r["match"]) == (2, 1)


def test_subscribed_snapshot_resets_valid_book_across_clean_reconnect(tmp_path):
    rb = Rebuilder("ANT-USD")
    assert rb.on_snapshot(d(10, [("1.0", "2")], [("1.1", "3")]))
    assert rb.on_snapshot(d(50, [("2.0", "4")], [("2.1", "5")]), reset=True)
    assert rb.valid and rb.seq == 50 and rb.holes == 1
    assert rb.on_delta(d(51, [("2.05", "1")]))
    assert rb.book.top() == (2.05, 1.0, 2.1, 5.0)

    def frame(m):
        return f"0\t0\t{json.dumps(m)}\n"

    path = tmp_path / "arcus.raw.tsv.gz"
    with gzip.open(path, "wt") as f:
        for m in (
            {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(10, [("1.0", "2")], [("1.1", "3")])},
            {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(50, [("2.0", "4")], [("2.1", "5")])},
            {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(51, [("2.05", "1")])},
        ):
            f.write(frame(m))
    emitted = [(ev.kind, ev.seq) for ev, _ in events([str(path)], "ANT-USD")]
    assert emitted == [("book", 10), ("hole", 50), ("book", 50), ("book", 51)]


def test_stale_delta_at_or_below_seq_does_not_invalidate_valid_book(tmp_path):
    rb = Rebuilder("ANT-USD")
    assert rb.on_snapshot(d(20, [("1.0", "2")], [("1.1", "3")]))
    assert not rb.on_delta(d(19, [("0.5", "9")]))
    assert not rb.on_delta(d(20, [("0.6", "9")]))
    assert rb.valid and rb.seq == 20 and rb.holes == 0
    assert rb.on_delta(d(21, [("1.05", "4")]))
    assert rb.book.top() == (1.05, 4.0, 1.1, 3.0)

    path = tmp_path / "arcus.raw.tsv.gz"
    with gzip.open(path, "wt") as f:
        for m in (
            {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(20, [("1.0", "2")], [("1.1", "3")])},
            {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(20, [("0.6", "9")])},
            {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(21, [("1.05", "4")])},
        ):
            f.write(f"0\t0\t{json.dumps(m)}\n")
    emitted = [(ev.kind, ev.seq) for ev, _ in events([str(path)], "ANT-USD")]
    assert emitted == [("book", 20), ("book", 21)]


def test_beyond_snapshot_depth_top_is_unreliable_until_price_returns():
    # Snapshot asks only cover up to 1.3; a pre-existing dust level at 2.0 that
    # no delta ever added becomes top only in the server book (ticket 05 finding).
    rb = Rebuilder("ANT-USD")
    assert rb.on_snapshot(d(10, [("1.0", "2")], [("1.1", "3"), ("1.2", "3"), ("1.3", "3")]))
    assert rb.top_reliable and rb.book.top()[2] == 1.1
    # top walks to the snapshot's deepest ask without any delta touching 1.3: still reliable
    assert rb.on_delta(d(11, asks=[("1.1", "0"), ("1.2", "0")]))
    assert rb.top_reliable and rb.book.top()[2] == 1.3
    assert rb.on_delta(d(12, asks=[("1.3", "0"), ("2.0", "1")]))
    assert rb.valid and rb.book.top()[2] == 2.0 and not rb.top_reliable
    assert rb.on_delta(d(13, asks=[("1.15", "5")]))
    assert rb.top_reliable and rb.book.top()[2] == 1.15


def test_coverage_extends_one_tick_at_a_time():
    rb = Rebuilder("ANT-USD")
    assert rb.on_snapshot(d(10, [("1.0", "2")], [("1.1", "3"), ("1.2", "3"), ("1.3", "3")]))
    # removing the whole covered side and adding exactly cov+tick (0.1 grid) extends coverage
    assert rb.on_delta(d(11, asks=[("1.1", "0"), ("1.2", "0"), ("1.3", "0"), ("1.4", "2")]))
    assert rb.top_reliable and rb.book.top()[2] == 1.4
    # jumping two ticks leaves an unknown level between: unreliable
    assert rb.on_delta(d(12, asks=[("1.4", "0"), ("1.6", "2")]))
    assert not rb.top_reliable


def test_bid_side_coverage_mirror():
    rb = Rebuilder("ANT-USD")
    assert rb.on_snapshot(d(10, [("1.0", "2"), ("0.9", "2"), ("0.8", "2")], [("1.5", "3")]))
    assert rb.top_reliable and rb.book.top()[0] == 1.0
    assert rb.on_delta(d(11, bids=[("1.0", "0")]))
    assert rb.top_reliable and rb.book.top()[0] == 0.9
    assert rb.on_delta(d(12, bids=[("0.9", "0"), ("0.8", "0"), ("0.5", "1")]))
    assert rb.valid and rb.book.top()[0] == 0.5 and not rb.top_reliable
    assert rb.on_delta(d(13, bids=[("0.85", "1")]))
    assert rb.top_reliable and rb.book.top()[0] == 0.85


def test_events_emit_hole_when_coverage_lost_and_book_when_regained(tmp_path):
    def frame(m):
        return f"0\t0\t{json.dumps(m)}\n"
    path = tmp_path / "arcus.raw.tsv.gz"
    with gzip.open(path, "wt") as f:
        for m in (
            {"type": "subscribed", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(10, [("1.0", "2")], [("1.1", "3"), ("1.2", "3")])},
            {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(11, asks=[("1.1", "0"), ("1.2", "0"), ("1.5", "1")])},
            {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "ANT-USD",
             "contents": d(12, asks=[("1.05", "4")])},
        ):
            f.write(frame(m))
    emitted = [(ev.kind, ev.seq) for ev, _ in events([str(path)], "ANT-USD")]
    assert emitted == [("book", 10), ("hole", 11), ("book", 12)]
