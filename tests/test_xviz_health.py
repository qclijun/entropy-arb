from __future__ import annotations

import builtins
import gzip
import os
import time
from pathlib import Path

import pytest

from entropy_arb.cross import store
from entropy_arb.cross.symbols import Market
from entropy_arb.xviz import health
from entropy_arb.xviz.health import Acc, Today, level_high, level_low, scan_day, summarize
from entropy_arb.xviz.live import Live

D1, D2 = "2026-01-05", "2026-01-06"
S1, S2 = 1767571200, 1767657600


def test_threshold_boundaries_are_exact():
    up = health.THRESHOLDS["uptime_pct"]
    assert [level_high(v, **up) for v in (99.0, 98.999, 95.0, 94.999)] == ["green", "yellow", "yellow", "red"]
    fr = health.THRESHOLDS["fresh_pct"]
    assert [level_high(v, **fr) for v in (98.0, 97.999, 95.0, 94.999)] == ["green", "yellow", "yellow", "red"]
    gap = health.THRESHOLDS["gap_s"]
    assert [level_low(v, **gap) for v in (299, 300, 1799, 1800)] == ["green", "yellow", "yellow", "red"]
    p95 = health.THRESHOLDS["age_p95_ms"]
    assert [level_low(v, **p95) for v in (999, 1000, 2999, 3000)] == ["green", "yellow", "yellow", "red"]


def test_gaps_skip_single_missed_tick_and_outages_need_three_consecutive():
    acc = Acc(10)
    ticks = [0, 10, 30, 60, 100, 110, 120, 130, 140, 150, 160, 400, 410, 420]   # steps 20 / 30 / 40 / 240
    bad = {100, 110, 130, 140, 150, 400, 410}                                     # 2-run, 3-run, 2-run across a gap
    for t in ticks:
        acc.add(t, -1 if t in bad else 50, True, True)
    gaps = [(g["start"], g["end"]) for g in health._gaps(ticks)]
    assert gaps == [(60, 100), (160, 400)]                     # 20 s and exactly 30 s are not gaps
    v = acc.view()
    assert v["outages"] == 1 and v["longest_outage_s"] == 30
    for t in (430, 440):
        acc.add(t, -1, True, None)
    assert acc.view()["outages"] == 1
    acc.add(450, 9000, True, None)                             # an ongoing run reaching 3 counts too
    assert acc.view()["outages"] == 2 and acc.view()["longest_outage_s"] == 30


def test_dual_coverage_quantiles_and_neg1_are_separate():
    t = Today(D2, 10)
    for i in range(100):
        tick = S2 + 10 * i
        if 40 <= i < 60:
            continue                                           # collector down for 200 s: no rows at all
        t.add("hl.A", tick, -1 if i < 10 else 10 * i, i >= 10, None if i < 10 else True)
        t.add("arcus.A", tick, 100, True, i % 2 == 0)          # every other book too thin for $2000
    s = t.summary(S2 + 1000, "all")
    assert s["ticks"] == 80 and s["expected"] == 100 and s["uptime_pct"] == 80.0 and s["uptime_level"] == "red"
    assert [(g["start"], g["dur_s"]) for g in s["gaps"]] == [(S2 + 390, 210)]
    v = {x["venue"]: x for x in s["venues"]}
    assert v["arcus"]["fresh_pct"] == 100.0                    # collector downtime is not a feed failure
    assert v["arcus"]["shallow"] == 40 and v["arcus"]["shallow_pct"] == 50.0
    assert v["hl"]["neg1"] == 10 and v["hl"]["rows"] == 80 and v["hl"]["fresh"] == 70
    ages = sorted(10 * i for i in range(10, 100) if not 40 <= i < 60)
    assert v["hl"]["p50"] == ages[34] and v["hl"]["max"] == 990 and min(ages) == 100   # -1 never in quantiles
    assert v["hl"]["outages"] == 1 and v["hl"]["longest_outage_s"] == 100


def _write_day(root: Path, day: str, start: int, n: int, markets: list[Market], thin_every: int = 0,
               gz: bool = False) -> None:
    store.write_manifest(root, day, markets, {"interval": 10, "depth_usd": 25000})
    for m in markets:
        lines = [store.HEADER]
        for i in range(n):
            size = "1" if thin_every and i % thin_every == 0 else "1000"
            lines.append(f"{start + 10 * i},{100 + i % 7},99.99:{size},100.01:{size}\n")
        path = root / day / f"{m.id}.csv"
        path.write_text("".join(lines))
        if gz:
            with gzip.open(path.with_suffix(".csv.gz"), "wt") as f:
                f.write("".join(lines))
            path.unlink()


def test_last_hour_window_drops_old_ticks_without_reading_disk(tmp_path, monkeypatch):
    ms = [Market("hl", "ZZ", "ZZ", 1.0), Market("arcus", "ZZ", "ZZ", 1.0)]
    _write_day(tmp_path, D2, S2, 720, ms)                      # two hours
    live = Live(tmp_path)
    live.cold_load(S2 + 7200)

    def no_disk(*a, **k):
        raise AssertionError("health summary touched the disk")

    monkeypatch.setattr(builtins, "open", no_disk)
    monkeypatch.setattr(Path, "open", no_disk)
    hour = live.health_summary(S2 + 7200, "1h")
    day = live.health_summary(S2 + 7200, "all")
    monkeypatch.undo()
    assert {v["venue"]: v["rows"] for v in hour["venues"]} == {"arcus": 359, "hl": 359}   # (now-3600, now]
    assert hour["ticks"] == 359 and hour["expected"] == 360
    assert {v["venue"]: v["rows"] for v in day["venues"]} == {"arcus": 720, "hl": 720}
    assert day["expected"] == 720 and day["uptime_pct"] == 100.0


def test_history_scan_cache_hit_invalidation_and_shallow_from_quotes(tmp_path):
    ms = [Market("hl", "ZZ", "ZZ", 1.0), Market("arcus", "ZZ", "ZZ", 1.0)]
    data, cache, qcache = tmp_path / "xbooks", tmp_path / "health", tmp_path / "quotes"
    _write_day(data, D1, S1, 600, ms, thin_every=5, gz=True)
    first = scan_day(data, D1, cache, qcache)
    assert first["source"] == "scan" and (cache / f"{D1}.json").exists()
    assert first["expected"] == 8640 and first["ticks"] == 600
    assert {v["venue"]: v["shallow"] for v in first["venues"]} == {"arcus": 120, "hl": 120}
    t0 = time.perf_counter()
    again = scan_day(data, D1, cache, qcache)
    assert again["source"] == "cache" and time.perf_counter() - t0 < 0.05
    assert {**again, "source": "scan"} == first
    gz = data / D1 / "hl.ZZ.csv.gz"
    os.utime(gz, ns=(gz.stat().st_atime_ns, gz.stat().st_mtime_ns + 10**9))
    assert scan_day(data, D1, cache, qcache)["source"] == "scan"   # file changed: rebuilt
    (cache / f"{D1}.json").write_text("{broken")
    assert scan_day(data, D1, cache, qcache)["source"] == "scan"


@pytest.mark.parametrize("window", ["all", "1h"])
def test_summarize_flags_anomalous_markets_only(window):
    good, bad = Acc(10), Acc(10)
    for i in range(10):
        good.add(i * 10, 100, True, True)
        bad.add(i * 10, 9000 if i < 4 else 100, True, True)
    s = summarize(D2, {"hl.OK": good, "hl.BAD": bad}, range(0, 100, 10), 10, window, "live")
    assert [m["id"] for m in s["anomalies"]] == ["hl.BAD"]
    assert s["anomalies"][0]["fresh_level"] == "red" and s["anomalies"][0]["outages"] == 1
