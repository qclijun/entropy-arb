"""Arcus L2 rebuild: contiguity, holes, REST snapshots rolled forward over buffered deltas."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.arcus_l2 import Rebuilder, verify_against_bbo  # noqa: E402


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
