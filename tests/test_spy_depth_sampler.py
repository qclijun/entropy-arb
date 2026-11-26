"""spy_depth_sampler binned-book wear: worked examples, not the formula restated."""
import argparse
import csv
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from spy_depth_sampler import COLS, book_wear, check_coverage, coverage, walk_bps  # noqa: E402


def row(spread, **bins):
    r = {c: 0 for c in COLS[4:]}
    r.update(bins, spread_bps=spread)
    return r


def test_walk_prices_bins_and_reports_short_depth():
    r = row(0.2, bid_0_1=1000, bid_1_2=3000)
    assert walk_bps(r, "bid", 1000) == 0.5           # all inside 0-1 bps, priced at 0.5
    assert walk_bps(r, "bid", 2000) == 1.0           # half at 0.5, half at 1.5
    assert walk_bps(r, "bid", 2000, at="hi") == 1.5  # half at 1, half at 2
    assert walk_bps(r, "bid", 5000) is None          # only $4k within 25 bps


def test_book_wear_four_fill_example():
    deep = dict(bid_0_1=10**6, ask_0_1=10**6)
    # $2k: Arcus exit 0.5 - spread/2 0.1 = 0.4, RH 0.5 + 0.5, fee 2.25 -> 3.65 bps = $0.73
    assert abs(book_wear(row(0.2, **deep), row(0.4, **deep), "buy", 2000) - 0.73) < 1e-9
    assert book_wear(row(0.2, **deep), row(0.4, bid_0_1=10**6), "buy", 2000) is None  # RH ask empty


def _write_depth_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for ts_iso, venue in rows:
            w.writerow([ts_iso, venue, "700", "1.0"] + ["0"] * (len(COLS) - 4))


def test_check_coverage_handles_missing_gaps_and_staleness(tmp_path):
    missing = tmp_path / "missing.csv"
    st_missing = check_coverage(str(missing), gap_min=5, max_age_min=10, now=1_795_000_000.0)
    assert not st_missing.ok and st_missing.total_both == 0
    assert coverage(argparse.Namespace(out=str(missing), gap_min=5, max_age_min=10)) == 1

    csv_path = tmp_path / "spy-depth.csv"
    # Aligned pairs at RTH (2026-11-24T15:00Z, 15:01Z, 15:09Z -> 8m gap > 5m) and single-venue 15:05Z ignored
    _write_depth_csv(csv_path, [
        ("2026-11-24T15:00:00Z", "arcus"),
        ("2026-11-24T15:00:00Z", "rh"),
        ("2026-11-24T15:01:00Z", "arcus"),
        ("2026-11-24T15:01:00Z", "rh"),
        ("2026-11-24T15:05:00Z", "arcus"),
        ("2026-11-24T15:09:00Z", "arcus"),
        ("2026-11-24T15:09:00Z", "rh"),
    ])
    last_epoch = time.mktime(time.strptime("2026-11-24T15:09:00Z", "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    fresh = check_coverage(str(csv_path), gap_min=5, max_age_min=10, now=last_epoch + 180)
    assert fresh.ok and fresh.total_both == 3
    assert fresh.by_session["rth"] == 3 and fresh.by_session["offhours"] == 0
    assert len(fresh.gaps) == 1 and fresh.gaps[0][2] == 8
    assert abs(fresh.age_min - 3.0) < 1e-6

    stale = check_coverage(str(csv_path), gap_min=5, max_age_min=10, now=last_epoch + 900)
    assert not stale.ok and abs(stale.age_min - 15.0) < 1e-6
    assert coverage(argparse.Namespace(out=str(csv_path), gap_min=5, max_age_min=10)) == 1

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time() // 60 * 60)))
    _write_depth_csv(csv_path, [(now_iso, "arcus"), (now_iso, "rh")])
    assert coverage(argparse.Namespace(out=str(csv_path), gap_min=5, max_age_min=10)) == 0
