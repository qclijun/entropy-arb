"""Tick recorder: one row per top-of-book change, ms stamps, daily files."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.symbols import Market  # noqa: E402
from tools.tickrec import TickFeed  # noqa: E402


def frame(kind_ts, bids, asks, nonce, begin=None):
    ob = {"bids": [{"price": p, "size": s} for p, s in bids],
          "asks": [{"price": p, "size": s} for p, s in asks], "nonce": nonce}
    if begin is not None:
        ob["begin_nonce"] = begin
    return {"channel": "order_book:7", "timestamp": kind_ts, "order_book": ob}


def test_records_only_top_changes(tmp_path):
    feed = TickFeed("lighter", [Market("lighter", "SNDK", "7")], tmp_path)
    feed.on_book(frame(1000, [("100.0", "2")], [("100.2", "3")], 1), snapshot=True)
    feed.on_book(frame(1001, [("99.0", "5")], [], 2, begin=2), snapshot=False)       # below the touch
    feed.on_book(frame(1002, [("100.0", "1")], [], 3, begin=3), snapshot=False)      # touch size
    feed.on_book(frame(1003, [], [("100.2", "0")], 5, begin=5), snapshot=False)      # gap: dropped
    (day,) = os.listdir(tmp_path)
    rows = (tmp_path / day / "lighter.SNDK.csv").read_text().splitlines()
    assert rows[0] == "recv_ms,srv_ms,bid,bid_sz,ask,ask_sz"
    assert [r.split(",", 1)[1] for r in rows[1:]] == ["1000,100.0,2.0,100.2,3.0",
                                                       "1002,100.0,1.0,100.2,3.0"]
