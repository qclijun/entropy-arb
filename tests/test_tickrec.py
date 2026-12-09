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


def test_ondo_feed_multi_market_splits_top_csvs(tmp_path):
    import gzip
    from tools.tickrec import OndoFeed
    feed = OndoFeed("CRCL-USD.P,AMD-USD.P", tmp_path)
    batch = (
        '{"type":"update","channel":"depthBooksPerps","data":['
        '{"market":"CRCL-USD.P","time":"2026-12-06T05:00:00.1Z","bids":[["44.20","10"]],"asks":[["44.30","5"]]},'
        '{"market":"AMD-USD.P","time":"2026-12-06T05:00:00.2Z","bids":[["140.0","2"]],"asks":[["140.1","3"]]}'
        ']}'
    )
    dup_and_other = (
        '{"type":"update","channel":"depthBooksPerps","data":['
        '{"market":"CRCL-USD.P","time":"2026-12-06T05:00:01.0Z","bids":[["44.20","10"]],"asks":[["44.30","5"]]},'
        '{"market":"SNDK-USD.P","time":"2026-12-06T05:00:01.0Z","bids":[["103.0","1"]],"asks":[["103.1","1"]]}'
        ']}'
    )
    amd_move = (
        '{"type":"update","channel":"depthBooksPerps","data":['
        '{"market":"AMD-USD.P","time":"2026-12-06T05:00:02.0Z","bids":[["140.02","2"]],"asks":[["140.1","3"]]}'
        ']}'
    )
    for raw in (batch, dup_and_other, amd_move):
        feed.on_frame(raw)
    feed.raw.close()
    for df in feed.tops.values():
        df.close()
    (day,) = os.listdir(tmp_path)
    raws = gzip.open(tmp_path / day / "ondo.raw.tsv.gz", "rt").read().splitlines()
    assert len(raws) == 3
    crcl_rows = (tmp_path / day / "ondo.CRCL.csv").read_text().splitlines()
    amd_rows = (tmp_path / day / "ondo.AMD.csv").read_text().splitlines()
    assert len(crcl_rows) == 2 and crcl_rows[1].split(",", 1)[1] == "1796533200100,44.2,10.0,44.3,5.0"
    assert [r.split(",", 1)[1] for r in amd_rows[1:]] == [
        "1796533200200,140.0,2.0,140.1,3.0",
        "1796533202000,140.02,2.0,140.1,3.0",
    ]



def test_arcus_tick_writes_raw_frames_and_bbo_changes_only(tmp_path):
    import gzip
    from tools.tickrec import ArcusTick
    feed = ArcusTick(["ANT-USD"], tmp_path)
    bbo = ('{"type":"channel_data","channel":"bbo","id":"ANT-USD","contents":{"bestBid":{"price":"121.71",'
           '"size":"87.0"},"bestAsk":{"price":"121.72","size":"15.1"},"timestamp":1796647294181729}}')
    trade = '{"type":"channel_data","channel":"trades","id":"ANT-USD","contents":[{"price":"121.71"}]}'
    other = bbo.replace("ANT-USD", "MU-USD")                             # not recorded: no top file
    for raw in (bbo, trade, bbo, other):
        feed.on_frame(raw)
    feed.raw.close()
    (day,) = os.listdir(tmp_path)
    raws = gzip.open(tmp_path / day / "arcus.raw.tsv.gz", "rt").read().splitlines()
    assert [r.split("\t")[2] for r in raws] == [bbo, trade, bbo, other]
    tops = (tmp_path / day / "arcus.ANT.csv").read_text().splitlines()
    assert len(tops) == 2 and tops[1].split(",", 1)[1] == "1796647294181,121.71,87.0,121.72,15.1"


def test_hl_tick_writes_raw_per_socket_and_fast_top_changes_only(tmp_path):
    import gzip
    from tools.tickrec import HLTick
    feed = HLTick(["io:SNDK"], tmp_path)
    book = ('{"channel":"l2Book","data":{"coin":"io:SNDK","time":1796700000123,"levels":'
            '[[{"px":"95.1","sz":"2.0","n":1}],[{"px":"95.2","sz":"3.5","n":2}]]}}')
    trade = '{"channel":"trades","data":[{"coin":"io:SNDK","px":"95.2","users":["0xa","0xb"]}]}'
    other = book.replace("io:SNDK", "xyz:SNDK")                          # not subscribed: no top file
    for raw in (book, trade, book, other):
        feed.on_frame(raw, fast=True)
    feed.on_frame(book, fast=False)                                      # deep socket: raw only
    for f in feed.raw.values():
        f.close()
    (day,) = os.listdir(tmp_path)
    fast = gzip.open(tmp_path / day / "hl-fast.raw.tsv.gz", "rt").read().splitlines()
    assert [r.split("\t")[2] for r in fast] == [book, trade, book, other]
    assert len(gzip.open(tmp_path / day / "hl-deep.raw.tsv.gz", "rt").read().splitlines()) == 1
    tops = (tmp_path / day / "hl-io.SNDK.csv").read_text().splitlines()
    assert len(tops) == 2 and tops[1].split(",", 1)[1] == "1796700000123,95.1,2.0,95.2,3.5"


def test_arcus_l2_gap_is_logged_and_flagged_for_resync(tmp_path):
    from tools.tickrec import ArcusTick
    feed = ArcusTick(["ANT-USD"], tmp_path, l2=True)
    snap = ('{"type":"subscribed","channel":"l2OrderbookUpdates","id":"ANT-USD","contents":'
            '{"bids":[["1.0","2"]],"asks":[["1.1","3"]],"lastSequenceId":10}}')
    delta = '{"type":"channel_data","channel":"l2OrderbookUpdates","id":"ANT-USD","contents":{"bids":[],"asks":[["1.1","0"]],"lastSequenceId":%d}}'
    assert feed.on_frame(snap) is None
    assert feed.on_frame(delta % 11) is None                               # contiguous
    assert feed.on_frame(delta % 13) == "ANT-USD"                          # gap: resync
    feed.record_snapshot("ANT-USD", {"bids": [], "asks": [], "lastSequenceId": 20})
    assert feed.on_frame(delta % 14) is None                               # gap checks follow the live deltas only
    for f in (feed.raw, feed.gaps):
        f.close()
    (day,) = os.listdir(tmp_path)
    gaps = (tmp_path / day / "arcus.l2gaps.csv").read_text().splitlines()
    assert len(gaps) == 2 and gaps[1].split(",")[1:] == ["ANT-USD", "12", "13"]
