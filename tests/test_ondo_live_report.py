import asyncio
import gzip
import json

import pytest

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.venue_ondo import OndoCredentials, OndoRest
from tools import ondo_live_report as report


MARKET = "SNDK-USD.P"


def test_cli_recounts_cross_window_quotes_fills_and_missing_book(tmp_path):
    db = tmp_path / "maker.db"
    ledger = Ledger(str(db))

    def add(kind, ts, *, venue="ondo", coid=None, fill_id=None, **data):
        ledger.append(kind, ts=ts, venue=venue, market=MARKET if venue == "ondo" else "SNDK",
                      coid=coid, fill_id=fill_id, **data)

    def place(coid, side, price, ts):
        add("intent", ts - .1, coid=coid, action="place", side=side, px=price, qty=1)
        add("place_result", ts, coid=coid, result="accepted")

    place("bid", "buy", 99.955, 99)
    place("ask", "sell", 100.06, 101)
    add("fill", 99.5, coid="pre", fill_id="pre", side="buy", px=100, qty=.25, fee=0)
    add("fill", 102, coid="bid", fill_id="o1", side="buy", px=100, qty=.5, fee=.01)
    add("fill", 103, venue="lighter", fill_id="l1", side="sell", px=99, qty=.75, fee=0)
    add("fill", 106, coid="bid", fill_id="o2", side="buy", px=100, qty=.5, fee=.01)
    add("fill", 107, venue="lighter", fill_id="l2", side="sell", px=99, qty=.5, fee=0)
    add("cancel_all", 105, requested_ts=105, ack_ts=108)
    place("legacy", "buy", 99.955, 109)
    add("cancel_all", 110)
    ledger.close()

    day = tmp_path / "1970-01-01"
    day.mkdir()
    with gzip.open(day / "ondo.raw.tsv.gz", "wt") as stream:
        for ts in (99, 106):
            frame = {"type": "update", "channel": "depthBooksPerps",
                     "data": [{"market": MARKET, "bids": [[99.99, 1]], "asks": [[100.01, 1]]}]}
            stream.write(f"{ts * 1000}\t0\t{json.dumps(frame)}\n")

    out = tmp_path / "report.json"
    report.main(["--start", "1970-01-01T00:01:40Z", "--end", "1970-01-01T00:01:53Z",
                 "--ledger", str(db), "--ticks", str(tmp_path), "--output", str(out)])
    result = json.loads(out.read_text())

    assert result["quote_terminal_counts"] == {
        "full_fill": 1, "cancel_all_ack": 1, "cancel_all_legacy_estimate": 1,
    }
    assert result["coverage_seconds"] == {
        "any": 9, "off": 4, "buy": 2, "sell": 2, "buy+sell": 5,
        "buy_total": 7, "sell_total": 7,
    }
    assert result["quote_offset_seconds"] == {"4–5": 5, "5–10": 5, "unknown": 4}
    assert result["volume"]["ondo"]["total"]["qty"] == 1
    assert result["hedge_cost"]["qty"] == 1.25
    assert result["hedge_cost"]["total_cost_usd"] == pytest.approx(1.27)
    assert result["unmatched"] == []


def test_funding_uses_signed_settlements_and_preserves_unknown():
    data = {"ondo_funding": {"market": MARKET, "start": 100, "end": 114,
                            "rows": [{"time": "1970-01-01T00:01:41Z", "amount": "-0.02"},
                                     {"time": "1970-01-01T00:01:42Z", "amount": "0.03"},
                                     {"time": "1970-01-01T00:01:54Z", "amount": "10"}]}}
    matched = report.funding(data, MARKET, 100, 114, [], [], 5)
    insufficient = report.funding(data, MARKET, 99, 114, [], [], 5)
    assert (matched["ondo"]["status"], matched["ondo"]["received_usd"],
            matched["lighter"]["received_usd"], insufficient["ondo"]["received_usd"]) == (
                "settled", .01, None, None,
            )


def test_ledger_snapshot_honors_sequence_watermark_and_market(tmp_path):
    path = tmp_path / "ledger.db"
    ledger = Ledger(str(path))
    ledger.append("fill", ts=100, market=MARKET, venue="ondo", fill_id="before")
    ledger.append("fill", ts=101, market="OTHER-USD.P", venue="ondo", fill_id="other")
    ledger.append("fill", ts=99, market=MARKET, venue="ondo", fill_id="late")
    ledger.close()
    events, seq, _ = report.ledger_snapshot(path, MARKET, "SNDK", 103, 2)
    assert (seq, [e["fill_id"] for e in events]) == (2, ["before"])


def test_funding_fee_endpoint_is_an_authenticated_get_with_paging():
    calls = []

    async def transport(method, path, headers, body):
        calls.append((method, path, bool(headers.get("ONDO-SIGN")), body))
        return 200, {"success": True, "result": [], "pageInfo": {"nextCursor": "next"}}

    rest = OndoRest(OndoCredentials("test", "secret"), transport=transport)
    result = asyncio.run(rest.funding_fees(MARKET, 1000, 2000, cursor="first"))
    assert (calls, result["pageInfo"]) == (
        [("GET", "/v1/perps/funding_fees?market=SNDK-USD.P&startTime=1000&endTime=2000"
          "&limit=1000&cursor=first", True, b"")],
        {"nextCursor": "next"},
    )
