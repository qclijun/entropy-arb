import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import forward_replay as fr  # noqa: E402
from entropy_arb.cross import store  # noqa: E402

T0 = fr.XB_TRUSTED_FROM  # first trusted minute; a minute boundary
STALE = fr.XB_MAX_AGE_MS + 500


def write(root, ts, entropy, hedge):
    store.write_manifest(root, store.day_of(ts), [], {"interval": 10})
    store.append(root, ts, [("hl-io.SNDK", *entropy), ("hl-xyz.SNDK", *hedge)])


def book(bid, ask, age=100):
    return age, [(bid, 1.0)], [(ask, 1.0)]


def test_xbooks_rows_keep_fresh_close_and_count_seconds(tmp_path):
    write(tmp_path, T0, book(100.0, 100.2), book(100.1, 100.3))
    write(tmp_path, T0 + 10, book(100.0, 100.2, age=STALE), book(100.1, 100.3))   # stale entropy
    write(tmp_path, T0 + 20, book(101.0, 101.2), book(90.0, 90.2))                # legs 11% apart
    write(tmp_path, T0 + 30, book(100.0, 100.2), book(100.1, 100.3, age=STALE))   # stale hedge
    write(tmp_path, T0 + 50, book(100.4, 100.6), book(100.5, 100.7))              # minute close
    write(tmp_path, T0 + 60, book(100.0, 100.2), book(100.1, 100.3))              # next minute
    rows = fr.xbooks_rows("SNDK", "tradexyz", tmp_path)
    assert [(r["minute_ts"], r["entropy_bid"], r["hedge_ask"], r["samples"]) for r in rows] == [
        (str(T0), "100.4", "100.7", "20"), (str(T0 + 60), "100", "100.3", "10")]
    assert fr.clean(rows) == rows                       # passes the same filter as collect.py rows
    assert fr.xbooks_rows("SNDK", "unknown-venue", tmp_path) == []


def test_xbooks_rows_drop_ticks_before_the_age_fix(tmp_path):
    assert T0 == 1796101320 and fr.XB_MAX_AGE_MS == 1000  # 2026-12-01T05:02Z; sim.Params default
    write(tmp_path, T0 - 86400, book(100.0, 100.2), book(100.1, 100.3))  # earlier day
    write(tmp_path, T0 - 10, book(100.0, 100.2), book(100.1, 100.3))     # same day, before the fix
    write(tmp_path, T0, book(100.0, 100.2), book(100.1, 100.3))
    rows = fr.xbooks_rows("SNDK", "tradexyz", tmp_path)
    assert [r["minute_ts"] for r in rows] == [str(T0)]


def test_split_adjust_only_before_the_split():
    at, ratio = fr.SPLITS["SNDK"]
    rows = [{"minute_ts": str(t), "entropy_bid": "800", "entropy_ask": "800.8",
             "hedge_bid": "799.2", "hedge_ask": "800", "premium_close_bps": "1.5"} for t in (at - 60, at)]
    out = fr.split_adjust("SNDK", rows)
    assert out[0]["entropy_bid"] == "100" and out[0]["hedge_ask"] == "100" and ratio == 8.0
    assert out[0]["premium_close_bps"] == "1.5" and out[1] is rows[1] and rows[0]["entropy_bid"] == "800"
    assert fr.split_adjust("DRAM", rows) is rows


def test_exclusion_is_per_symbol_and_half_open():
    a, b = fr.EXCLUDE["SNDK"][0]
    assert fr.excluded("SNDK", a) and fr.excluded("SNDK", b - 60) and not fr.excluded("SNDK", b)
    assert not fr.excluded("SNDK", a - 60) and not fr.excluded("DRAM", a)
