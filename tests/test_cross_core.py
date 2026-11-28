"""Tests for shared cross-venue core: RollingCenter, Parquet quote cache, warmup, and replay."""
from __future__ import annotations

import math
import statistics

import pytest

from entropy_arb.cross import sim


def _ref_center(history: list[tuple[int, float]], t: int, p: sim.Params) -> float | None:
    need = p.min_fill * p.window / p.interval
    vals = [m for ts, m in history if t - p.window < ts < t]
    if len(vals) < need:
        return None
    return float(statistics.median(vals))


def _make_quote(mid_px: float, spread_px: float = 0.02) -> sim.Quote:
    half = spread_px / 2.0
    return (mid_px - half, mid_px + half, mid_px - half * 1.5, mid_px + half * 1.5)


def test_rolling_center_matches_independent_median_across_warmup_gaps_and_duplicates():
    p = sim.Params(notional=1000.0, interval=10, window=100, min_fill=0.5, lag=1)
    # need = 0.5 * 100 / 10 = 5 past points inside (t - 100, t)
    tracker = sim.RollingCenter(p)
    history: list[tuple[int, float]] = []

    # Warmup (ticks 0..40 -> 5 ticks, centers should be None until 5 past points exist at tick 50),
    # then normal with odd/even counts, negatives, duplicates, partial gap, and full gap.
    stream = [
        (1000, -12.5),
        (1010, 5.0),
        (1020, 5.0),      # duplicate
        (1030, -3.25),
        (1040, 18.75),    # 5th tick -> pushes history to 5, still None at push time
        (1050, 40.0),     # first tick with 5 past points -> center excludes 40.0!
        (1060, -20.0),    # 6 past points (even)
        (1070, 5.0),      # duplicate again
        (1120, 9.0),      # partial gap: 1000, 1010, 1020 evicted (<= 1020)
        (1130, 11.0),
        (1300, 1.5),      # full gap (> window): all evicted -> None
        (1310, 2.5),
        (1320, 3.5),
        (1330, 4.5),
        (1340, 5.5),
        (1350, 99.0),     # refilled to 5 past points
    ]

    for idx, (t, mid) in enumerate(stream):
        got = tracker.push(t, mid)
        expected = _ref_center(history, t, p)
        if expected is None:
            assert got is None, f"tick {t} (idx={idx}) expected None, got {got}"
        else:
            assert got is not None
            assert math.isclose(got, expected, rel_tol=0.0, abs_tol=1e-12)
        if idx == 4:
            assert got is None
            assert len(tracker) == 5
        if idx == 5:
            # Strictly excludes current tick (40.0): median of [-12.5, -3.25, 5.0, 5.0, 18.75] == 5.0
            assert got == 5.0
        history.append((t, mid))

    assert len(tracker) == 6  # ticks 1300..1350


def test_rolling_center_requires_strictly_increasing_timestamps():
    p = sim.Params(interval=10, window=100, min_fill=0.5)
    tracker = sim.RollingCenter(p)
    tracker.push(1000, 1.0)
    with pytest.raises(ValueError):
        tracker.push(1000, 2.0)
    with pytest.raises(ValueError):
        tracker.push(990, 2.0)


def test_spreads_matches_incremental_and_supports_warmup_start_ts():
    p = sim.Params(notional=1000.0, interval=10, window=100, min_fill=0.5, lag=1)
    a: dict[int, sim.Quote] = {}
    b: dict[int, sim.Quote] = {}
    # Create ticks across warmup, partial gap, full gap, and boundary
    ticks = [
        1000, 1010, 1020, 1030, 1040, 1050, 1060,
        1110, 1120, 1130, 1140, 1150, 1160,
        1300, 1310, 1320, 1330, 1340, 1350,
    ]
    for i, t in enumerate(ticks):
        bps = (i % 5 - 2) * 12.0 + (25.0 if t in (1060, 1350) else 0.0)
        b[t] = _make_quote(100.0)
        a[t] = _make_quote(100.0 * (1.0 + bps / 1e4))
    # Unmatched ticks on one leg should be ignored identically
    a[1015] = _make_quote(100.5)
    b[1025] = _make_quote(99.5)

    full = sim.spreads(a, b, p)

    # Bit-for-bit match against manual RollingCenter + tick_spreads
    tracker = sim.RollingCenter(p)
    mt, mm, ms, mb, mc = [], [], [], [], []
    for t in sorted(a.keys() & b.keys()):
        mid, sell, buy = sim.tick_spreads(a[t], b[t])
        mt.append(t)
        mm.append(mid)
        ms.append(sell)
        mb.append(buy)
        mc.append(tracker.push(t, mid))

    assert full.t == mt
    assert full.mid == mm
    assert full.sell == ms
    assert full.buy == mb
    assert full.center == mc

    # Warmup start_ts: ticks < 1050 warm up RollingCenter, output starts strictly at >= 1050
    start_ts = 1050
    sliced = sim.spreads(a, b, p, start_ts=start_ts)
    idx0 = full.t.index(start_ts)
    assert sliced.t == full.t[idx0:]
    assert sliced.mid == full.mid[idx0:]
    assert sliced.sell == full.sell[idx0:]
    assert sliced.buy == full.buy[idx0:]
    assert sliced.center == full.center[idx0:]
    assert sliced.center[0] is not None


# ---------------------------------------------------------------------------
# Slice 2: Parquet + snappy quote cache & warmup loader
# ---------------------------------------------------------------------------


def _write_day_rows(
    root,
    day: str,
    market_id: str,
    rows: list[tuple[int, int, list[tuple[str, str]], list[tuple[str, str]]]],
    *,
    compress: bool,
) -> None:
    from entropy_arb.cross import store

    day_dir = root / day
    day_dir.mkdir(parents=True, exist_ok=True)
    csv_path = day_dir / f"{market_id}.csv"
    with csv_path.open("w") as f:
        f.write(store.HEADER)
        for ts, age_ms, bids, asks in rows:
            f.write(f"{ts},{age_ms},{store.encode(bids)},{store.encode(asks)}\n")
    if compress:
        import gzip
        import shutil

        gz_path = day_dir / f"{market_id}.csv.gz"
        with csv_path.open("rb") as src, gzip.open(gz_path, "wb") as dst:
            shutil.copyfileobj(src, dst)
        csv_path.unlink()


def test_quote_cache_hit_schema_compression_and_metadata(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from entropy_arb.cross import quotes, store

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-25"
    ts0 = quotes.day_start_ts(day)
    _write_day_rows(
        root,
        day,
        "arcus.MU",
        [
            (ts0, 120, [("100.0", "30.0")], [("100.2", "30.0")]),
            (ts0 + 10, 150, [("100.1", "10.0"), ("99.9", "20.0")], [("100.3", "10.0"), ("100.5", "20.0")]),
            (ts0 + 20, -1, [], []),           # excluded: age_ms = -1
            (ts0 + 30, 6000, [("100.0", "30.0")], [("100.2", "30.0")]),  # excluded: stale
            (ts0 + 40, 100, [("100.0", "5.0")], [("100.2", "30.0")]),    # excluded: shallow
        ],
        compress=True,
    )
    p = sim.Params(notional=2000.0, max_age_ms=5000)

    uncached = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=None)
    first = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert first == uncached
    assert set(first) == {ts0, ts0 + 10}

    pq_files = list((cache_dir / day).glob("arcus.MU.*.parquet"))
    assert len(pq_files) == 1
    pq_path = pq_files[0]

    schema = pq.read_schema(pq_path)
    assert [(f.name, f.type) for f in schema] == [
        ("t", pa.int64()),
        ("bid", pa.float64()),
        ("ask", pa.float64()),
        ("sell", pa.float64()),
        ("buy", pa.float64()),
    ]
    pf = pq.ParquetFile(pq_path)
    assert pf.metadata.row_group(0).column(0).compression == "SNAPPY"
    meta = {k.decode(): v.decode() for k, v in (schema.metadata or {}).items()}
    assert meta["market"] == "arcus.MU"
    assert meta["day"] == day
    assert meta["max_age_ms"] == "5000"
    assert meta["code_hash"] == quotes.quote_code_hash()
    assert meta["cache_key"] in pq_path.name

    # Second call must hit cache without calling store.read
    monkeypatch.setattr(store, "read", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should hit cache")))
    second = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert second == first


def test_quote_cache_empty_valid_quotes_day_roundtrips(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from entropy_arb.cross import quotes, store

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-25"
    ts0 = quotes.day_start_ts(day)
    _write_day_rows(
        root,
        day,
        "hl.EMPTY",
        [
            (ts0, -1, [], []),
            (ts0 + 10, 9000, [("10.0", "500.0")], [("10.1", "500.0")]),
            (ts0 + 20, 100, [("10.0", "1.0")], [("10.1", "1.0")]),
        ],
        compress=True,
    )
    p = sim.Params(notional=2000.0, max_age_ms=5000)

    first = quotes.load_day_quotes(root, day, "hl.EMPTY", p, cache_dir=cache_dir)
    assert first == {}
    pq_files = list((cache_dir / day).glob("hl.EMPTY.*.parquet"))
    assert len(pq_files) == 1
    schema = pq.read_schema(pq_files[0])
    assert [(f.name, f.type) for f in schema] == [
        ("t", pa.int64()),
        ("bid", pa.float64()),
        ("ask", pa.float64()),
        ("sell", pa.float64()),
        ("buy", pa.float64()),
    ]
    assert pq.ParquetFile(pq_files[0]).metadata.num_rows == 0

    monkeypatch.setattr(store, "read", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should hit cache")))
    second = quotes.load_day_quotes(root, day, "hl.EMPTY", p, cache_dir=cache_dir)
    assert second == {}


def test_quote_cache_invalidates_on_all_key_inputs(tmp_path, monkeypatch):
    import os
    from entropy_arb.cross import quotes, store

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-25"
    ts0 = quotes.day_start_ts(day)
    rows = [
        (ts0, 100, [("100.0", "50.0"), ("99.0", "50.0")], [("100.2", "50.0"), ("101.2", "50.0")]),
        (ts0 + 10, 4000, [("100.0", "50.0")], [("100.2", "50.0")]),
    ]
    _write_day_rows(root, day, "arcus.MU", rows, compress=True)
    gz_path = root / day / "arcus.MU.csv.gz"
    p = sim.Params(notional=2000.0, max_age_ms=5000)

    def current_files() -> set[str]:
        return {f.name for f in (cache_dir / day).glob("*.parquet")}

    quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    files_base = current_files()
    assert len(files_base) == 1

    # 1. notional change
    quotes.load_day_quotes(root, day, "arcus.MU", sim.Params(notional=4000.0, max_age_ms=5000), cache_dir=cache_dir)
    assert len(current_files()) == 2

    # 2. max_age_ms change
    res_age = quotes.load_day_quotes(root, day, "arcus.MU", sim.Params(notional=2000.0, max_age_ms=3000), cache_dir=cache_dir)
    assert set(res_age) == {ts0}
    assert len(current_files()) == 3

    # 3. source mtime change only (same size & bytes)
    st = gz_path.stat()
    os.utime(gz_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert len(current_files()) == 4

    # 4. source size/content change
    rows.append((ts0 + 20, 100, [("100.5", "50.0")], [("100.7", "50.0")]))
    _write_day_rows(root, day, "arcus.MU", rows, compress=True)
    res_size = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert set(res_size) == {ts0, ts0 + 10, ts0 + 20}
    assert len(current_files()) == 5

    # 5. store.decode source change
    orig_decode = store.decode

    def alt_decode(text: str):
        # distinct source hash, identical behavior
        return orig_decode(text)

    with monkeypatch.context() as mp:
        mp.setattr(store, "decode", alt_decode)
        quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
        assert len(current_files()) == 6

    # 6. sim.vwap source change
    orig_vwap = sim.vwap

    def alt_vwap(levels, usd: float):
        # distinct source hash, identical behavior
        return orig_vwap(levels, usd)

    with monkeypatch.context() as mp:
        mp.setattr(sim, "vwap", alt_vwap)
        quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
        assert len(current_files()) == 7

    # 7. sim.quote source change
    orig_quote = sim.quote

    def alt_quote(bids, asks, usd: float):
        # distinct source hash, identical behavior
        return orig_quote(bids, asks, usd)

    with monkeypatch.context() as mp:
        mp.setattr(sim, "quote", alt_quote)
        quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
        assert len(current_files()) == 8


def test_plain_csv_never_writes_cache_and_reads_live_appends(tmp_path):
    from entropy_arb.cross import quotes, store

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-28"
    ts0 = quotes.day_start_ts(day)
    _write_day_rows(
        root,
        day,
        "arcus.MU",
        [(ts0, 100, [("100.0", "50.0")], [("100.2", "50.0")])],
        compress=False,
    )
    p = sim.Params(notional=2000.0, max_age_ms=5000)

    q1 = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert set(q1) == {ts0}
    assert not cache_dir.exists()

    # Append a new row to plain CSV — must show up immediately, still zero cache files
    store.append(root, ts0 + 10, [("arcus.MU", 100, [("101.0", "50.0")], [("101.2", "50.0")])])
    q2 = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert set(q2) == {ts0, ts0 + 10}
    assert not cache_dir.exists()

    # Even if a stale .csv.gz also exists alongside .csv, .csv wins and does not touch cache
    _write_day_rows(
        root,
        day,
        "hl.MU",
        [(ts0, 100, [("100.0", "50.0")], [("100.2", "50.0")])],
        compress=True,
    )
    store.append(root, ts0 + 10, [("hl.MU", 100, [("101.0", "50.0")], [("101.2", "50.0")])])
    q_both = quotes.load_day_quotes(root, day, "hl.MU", p, cache_dir=cache_dir)
    assert set(q_both) == {ts0 + 10}
    assert not cache_dir.exists()


def test_corrupt_parquet_cache_rebuilds_cleanly(tmp_path):
    from entropy_arb.cross import quotes

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-25"
    ts0 = quotes.day_start_ts(day)
    _write_day_rows(
        root,
        day,
        "arcus.MU",
        [(ts0, 100, [("100.0", "50.0")], [("100.2", "50.0")])],
        compress=True,
    )
    p = sim.Params(notional=2000.0, max_age_ms=5000)

    expected = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    pq_path = next((cache_dir / day).glob("arcus.MU.*.parquet"))
    pq_path.write_bytes(b"corrupt-not-parquet")

    rebuilt = quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir)
    assert rebuilt == expected
    assert quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir) == expected


def test_concurrent_quote_cache_writes_atomic_and_clean(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from entropy_arb.cross import quotes

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-25"
    ts0 = quotes.day_start_ts(day)
    rows = [
        (ts0 + 10 * i, 100, [(f"{100.0 + i * 0.01:.2f}", "50.0")], [(f"{100.2 + i * 0.01:.2f}", "50.0")])
        for i in range(40)
    ]
    _write_day_rows(root, day, "arcus.MU", rows, compress=True)
    p = sim.Params(notional=2000.0, max_age_ms=5000)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: quotes.load_day_quotes(root, day, "arcus.MU", p, cache_dir=cache_dir), range(16)))

    assert all(r == results[0] for r in results)
    assert len(results[0]) == 40
    leftover = list((cache_dir / day).iterdir())
    assert len(leftover) == 1 and leftover[0].suffix == ".parquet"
    assert not any(f.name.endswith(".tmp") for f in leftover)


def test_warmup_days_and_golden_warmup_invariant(tmp_path):
    from entropy_arb.cross import quotes

    assert quotes.warmup_days("2026-11-26", 7200) == ["2026-11-25"]
    assert quotes.warmup_days("2026-11-26", 90000) == ["2026-11-24", "2026-11-25"]
    assert quotes.warmup_days("2026-03-01", 7200) == ["2026-02-28"]
    assert quotes.warmup_days("2026-11-26", 0) == []

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day0, day1 = "2026-11-25", "2026-11-26"
    start1 = quotes.day_start_ts(day1)
    p = sim.Params(notional=2000.0, interval=10, window=100, min_fill=0.5, lag=1, max_age_ms=5000)

    # day0 has ticks both before (start1 - window) and inside [start1 - window, start1)
    rows0_a = []
    rows0_b = []
    for ts in range(start1 - 200, start1, 10):
        rows0_b.append((ts, 100, [("99.99", "50.0")], [("100.01", "50.0")]))
        rows0_a.append((ts, 100, [("99.99", "50.0")], [("100.01", "50.0")]))
    rows1_a = []
    rows1_b = []
    for idx, ts in enumerate(range(start1, start1 + 200, 10)):
        bps = 30.0 if 2 <= idx <= 5 else 0.0
        px = 100.0 * (1.0 + bps / 1e4)
        rows1_b.append((ts, 100, [("99.99", "50.0")], [("100.01", "50.0")]))
        rows1_a.append((ts, 100, [(f"{px - 0.01:.6f}", "50.0")], [(f"{px + 0.01:.6f}", "50.0")]))

    _write_day_rows(root, day0, "arcus.MU", rows0_a, compress=True)
    _write_day_rows(root, day0, "lighter.MU", rows0_b, compress=True)
    _write_day_rows(root, day1, "arcus.MU", rows1_a, compress=True)
    _write_day_rows(root, day1, "lighter.MU", rows1_b, compress=True)

    # warmup=True includes [start1 - window, start1) and excludes < start1 - window
    qa_warm = quotes.load_quotes(root, [day1], "arcus.MU", p, cache_dir=cache_dir, warmup=True)
    qb_warm = quotes.load_quotes(root, [day1], "lighter.MU", p, cache_dir=cache_dir, warmup=True)
    assert min(qa_warm) == start1 - p.window
    assert all(ts >= start1 - p.window for ts in qa_warm)

    # warmup=False excludes day0
    qa_cold = quotes.load_quotes(root, [day1], "arcus.MU", p, cache_dir=cache_dir, warmup=False)
    assert min(qa_cold) == start1

    # Missing prior day degrades gracefully
    qa_missing = quotes.load_quotes(root, [day0], "arcus.MU", p, cache_dir=cache_dir, warmup=True)
    assert min(qa_missing) == start1 - 200

    # Golden Warmup Invariant: spreads([day0, day1])[t >= start1] == spreads(load_quotes([day1], warmup=True), start_ts=start1)
    qa_both = quotes.load_quotes(root, [day0, day1], "arcus.MU", p, cache_dir=cache_dir, warmup=False)
    qb_both = quotes.load_quotes(root, [day0, day1], "lighter.MU", p, cache_dir=cache_dir, warmup=False)
    s_both = sim.spreads(qa_both, qb_both, p)
    idx_start = s_both.t.index(start1)

    s_warm = sim.spreads(qa_warm, qb_warm, p, start_ts=start1)
    assert s_warm.t == s_both.t[idx_start:]
    assert s_warm.mid == s_both.mid[idx_start:]
    assert s_warm.sell == s_both.sell[idx_start:]
    assert s_warm.buy == s_both.buy[idx_start:]
    assert s_warm.center == s_both.center[idx_start:]
    assert s_warm.center[0] is not None


# ---------------------------------------------------------------------------
# Slice 3: Shared single-pair replay, fees, warmup boundary & pickleability
# ---------------------------------------------------------------------------


def test_fee_discount_matching_and_overrides():
    from entropy_arb.cross.backtest import resolve_fees, venue_discount
    from entropy_arb.cross.symbols import Market

    discounts = {"hl": 0.04, "hl-xyz": 0.10, "arcus": 0.05}
    assert venue_discount("hl-io", discounts) == 0.04
    assert venue_discount("hl-xyz", discounts) == 0.10   # exact wins over prefix
    assert venue_discount("lighter", discounts) == 0.0

    markets = [
        Market("hl-io", "MU", "io:MU", fee_bps=4.5),
        Market("hl-xyz", "MU", "xyz:MU", fee_bps=4.5),
        Market("arcus", "MU", "MU-USD", fee_bps=2.0),
        Market("lighter", "MU", "1", fee_bps=None),
    ]
    fees = resolve_fees(markets, discounts, overrides={"arcus": 1.25})
    assert math.isclose(fees["hl-io.MU"], 4.5 * 0.96)
    assert math.isclose(fees["hl-xyz.MU"], 4.5 * 0.90)
    assert fees["arcus.MU"] == 1.25
    assert fees["lighter.MU"] == 0.0


def _write_two_day_spike_fixture(root, day1: str, day2: str, *, write_manifest: bool = False) -> int:
    from entropy_arb.cross import quotes, store
    from entropy_arb.cross.symbols import Market

    start2 = quotes.day_start_ts(day2)
    if write_manifest:
        markets = [Market("arcus", "MU", "MU-USD", 0.0), Market("lighter", "MU", "1", 0.0)]
        manifest_params = {"interval": 10, "depth_usd": 25000, "max_levels": 20}
        store.write_manifest(root, day1, markets, manifest_params)
        store.write_manifest(root, day2, markets, manifest_params)

    rows1_a = [(ts, 100, [("99.99", "50.0")], [("100.01", "50.0")]) for ts in range(start2 - 1000, start2, 10)]
    rows1_b = [(ts, 100, [("99.99", "50.0")], [("100.01", "50.0")]) for ts in range(start2 - 1000, start2, 10)]
    rows2_a, rows2_b = [], []
    for idx in range(120):
        ts = start2 + 10 * idx
        bps = 30.0 if 30 <= idx <= 34 else 0.0
        px = 100.0 * (1.0 + bps / 1e4)
        rows2_b.append((ts, 100, [("99.99", "50.0")], [("100.01", "50.0")]))
        rows2_a.append((ts, 100, [(f"{px - 0.01:.6f}", "50.0")], [(f"{px + 0.01:.6f}", "50.0")]))

    _write_day_rows(root, day1, "arcus.MU", rows1_a, compress=True)
    _write_day_rows(root, day1, "lighter.MU", rows1_b, compress=True)
    _write_day_rows(root, day2, "arcus.MU", rows2_a, compress=True)
    _write_day_rows(root, day2, "lighter.MU", rows2_b, compress=True)
    return start2


def test_backtest_pair_warmup_vs_no_warmup_and_replay_start_ts(tmp_path):
    from entropy_arb.cross import backtest, quotes

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day1, day2 = "2026-11-25", "2026-11-26"
    start2 = _write_two_day_spike_fixture(root, day1, day2)
    p = sim.Params(notional=2000.0, interval=10, window=1000, min_fill=0.5, lag=1, max_age_ms=5000)

    cold = backtest.backtest_pair(
        root, [day2], "MU", "arcus.MU", "lighter.MU", 0.0, [15.0], p, cache_dir=cache_dir, warmup=False
    )
    warm = backtest.backtest_pair(
        root, [day2], "MU", "arcus.MU", "lighter.MU", 0.0, [15.0], p, cache_dir=cache_dir, warmup=True
    )
    assert cold is not None and warm is not None
    assert cold.rounds[15.0] == []
    assert len(warm.rounds[15.0]) == 1
    r = warm.rounds[15.0][0]
    assert r.reason == "revert" and r.side == -1 and r.t_in >= start2
    assert math.isclose(warm.stats["hours"], 120 * 10 / 3600, rel_tol=0.0, abs_tol=1e-9)
    assert math.isclose(cold.stats["hours"], warm.stats["hours"], rel_tol=0.0, abs_tol=1e-9)

    # replay_pair with explicit start_ts behaves identically (used by forward testing too)
    qa_all = quotes.load_quotes(root, [day1, day2], "arcus.MU", p, cache_dir=cache_dir, warmup=False)
    qb_all = quotes.load_quotes(root, [day1, day2], "lighter.MU", p, cache_dir=cache_dir, warmup=False)
    direct = backtest.replay_pair("MU", "arcus.MU", "lighter.MU", qa_all, qb_all, 0.0, [15.0], p, start_ts=start2)
    assert direct is not None
    assert direct.rounds == warm.rounds
    assert direct.spreads == warm.spreads


def test_symbol_job_and_run_symbol_are_pickleable(tmp_path):
    import pickle
    from entropy_arb.cross import backtest, quotes
    from entropy_arb.cross.symbols import Market

    root = tmp_path / "xbooks"
    cache_dir = tmp_path / "xcache"
    day = "2026-11-26"
    start = quotes.day_start_ts(day)
    rows_a = [(start + 10 * i, 100, [("99.99", "50.0")], [("100.01", "50.0")]) for i in range(10)]
    rows_b = [(start + 10 * i, 100, [("99.99", "50.0")], [("100.01", "50.0")]) for i in range(10)]
    _write_day_rows(root, day, "arcus.MU", rows_a, compress=True)
    _write_day_rows(root, day, "lighter.MU", rows_b, compress=True)

    p = sim.Params(notional=2000.0, interval=10, window=100, min_fill=0.5, lag=1, max_age_ms=5000)
    job = backtest.SymbolJob(
        root=root,
        days=(day,),
        symbol="MU",
        listings=(Market("arcus", "MU", "MU-USD", 2.0), Market("lighter", "MU", "1", 0.0)),
        fees={"arcus.MU": 2.0, "lighter.MU": 0.0},
        entries=(15.0, 25.0),
        params=p,
        cache_dir=cache_dir,
        warmup=True,
    )
    assert pickle.loads(pickle.dumps(job)) == job
    assert pickle.loads(pickle.dumps(backtest.run_symbol)) is backtest.run_symbol
    result = backtest.run_symbol(job)
    assert pickle.loads(pickle.dumps(result)) == result
    assert result.symbol == "MU" and len(result.rows) == 1
    assert set(result.rows[0]["entries"]) == {"15", "25"}


# ---------------------------------------------------------------------------
# Slice 4: tools/xbacktest.py CLI (--out, stderr progress, default warmup)
# ---------------------------------------------------------------------------


def test_xbacktest_cli_out_json_stderr_progress_and_default_warmup(tmp_path):
    import csv
    import json
    import subprocess
    import sys

    root = tmp_path / "xbooks"
    day1, day2 = "2026-11-25", "2026-11-26"
    _write_two_day_spike_fixture(root, day1, day2, write_manifest=True)

    fees_yaml = tmp_path / "fees.yaml"
    fees_yaml.write_text("discount: {}\n")
    out_warm = tmp_path / "runs" / "warm" / "result.json"
    out_csv = tmp_path / "runs" / "warm" / "out.csv"
    out_cold = tmp_path / "runs" / "cold" / "result.json"

    base_cmd = [
        sys.executable,
        "tools/xbacktest.py",
        "--data", str(root),
        "--days", day2,
        "--window", "1000",
        "--fees", str(fees_yaml),
        "--jobs", "0",
    ]
    res_warm = subprocess.run(
        [*base_cmd, "--symbols", "MU", "--venues", "arcus,lighter", "--out", str(out_warm), "--csv", str(out_csv)],
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run([*base_cmd, "--no-warmup", "--out", str(out_cold)], capture_output=True, text=True, check=True)

    warm_data = json.loads(out_warm.read_text())
    cold_data = json.loads(out_cold.read_text())

    with out_csv.open(newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == 1
    assert {"symbol", "a", "b", "rounds@15", "usd_day@15"}.issubset(csv_rows[0])
    assert csv_rows[0]["rounds@15"] == "1"

    assert warm_data["schema_version"] == 1
    assert warm_data["days"] == [day2]
    assert warm_data["params"]["warmup"] is True
    assert warm_data["params"]["window"] == 1000
    assert warm_data["params"]["primary_entry"] == 15.0
    assert warm_data["params"]["depth_usd"] == 25000.0
    assert warm_data["params"]["entries"] == [15.0, 25.0]
    assert warm_data["params"]["symbols"] == ["MU"]
    assert warm_data["params"]["venues"] == ["arcus", "lighter"]
    assert len(warm_data["rows"]) == 1 and warm_data["apart"] == []
    assert warm_data["rows"][0]["entries"]["15"]["rounds"] == 1
    assert warm_data["summary"]["pairs_ranked"] == 1
    assert warm_data["summary"]["total_rounds"] == 1

    assert cold_data["params"]["warmup"] is False
    assert cold_data["params"]["symbols"] is None
    assert cold_data["params"]["venues"] is None
    assert cold_data["rows"][0]["entries"]["15"]["rounds"] == 0

    stderr_lines = [line for line in res_warm.stderr.strip().splitlines() if line]
    assert stderr_lines[0].startswith("[0/1]")
    assert any(line.startswith("[1/1] MU:") for line in stderr_lines)
    assert any(line.startswith("[1/1] done:") for line in stderr_lines)

    # Quote caches written under tmp_path/xcache/quotes, nothing written inside xbooks
    assert list((tmp_path / "xcache" / "quotes" / day2).glob("*.parquet"))
    assert list((tmp_path / "xcache" / "quotes" / day1).glob("*.parquet"))
    assert not list(root.rglob("*.parquet"))

    # Empty jobs case exits 0 cleanly and writes valid empty JSON
    out_empty = tmp_path / "runs" / "empty" / "result.json"
    res_empty = subprocess.run(
        [*base_cmd, "--symbols", "NO_SUCH_SYM", "--out", str(out_empty)],
        capture_output=True,
        text=True,
        check=True,
    )
    empty_data = json.loads(out_empty.read_text())
    assert empty_data["rows"] == [] and empty_data["apart"] == []
    assert "[0/0] done:" in res_empty.stderr
