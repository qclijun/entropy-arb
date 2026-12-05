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


def test_ondo_top_and_nanosecond_book_time():
    from tools.tickrec import iso_ms, ondo_top
    assert iso_ms("2026-12-05T06:23:54.525148193Z") == 1796451834525
    assert iso_ms("2026-12-05T06:23:54Z") == 1796451834000 and iso_ms(None) is None
    msg = {"type": "update", "channel": "depthBooksPerps",
           "data": [{"market": "SNDK-USD.P", "time": "2026-12-05T06:23:54.525148193Z",
                     "asks": [["102.11", "271.0"], ["102.1", "0.008"]],
                     "bids": [["102.05", "3"], ["102.08", "1.5"]]}]}
    assert ondo_top(msg) == (1796451834525, (102.08, 1.5, 102.1, 0.008))
    assert ondo_top({"type": "update", "channel": "tradesPerps", "data": []}) is None


def test_ondo_feed_writes_raw_frames_and_top_changes_only(tmp_path):
    import gzip
    from tools.tickrec import OndoFeed
    feed = OndoFeed("SNDK-USD.P", tmp_path)
    book = ('{"type":"update","channel":"depthBooksPerps","data":[{"time":"2026-12-05T06:23:54.5Z",'
            '"asks":[["102.1","1"]],"bids":[["102","2"]]}]}')
    trade = '{"type":"update","channel":"tradesPerps","data":[{"price":"102.1"}]}'
    for raw in (book, trade, book):
        feed.on_frame(raw)
    feed.raw.close()
    (day,) = os.listdir(tmp_path)
    raws = gzip.open(tmp_path / day / "ondo.raw.tsv.gz", "rt").read().splitlines()
    assert [r.split("\t")[2] for r in raws] == [book, trade, book]
    tops = (tmp_path / day / "ondo.SNDK.csv").read_text().splitlines()
    assert len(tops) == 2 and tops[1].split(",", 1)[1] == "1796451834500,102.0,2.0,102.1,1.0"
