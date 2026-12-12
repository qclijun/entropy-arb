import numpy as np
import pytest

from entropy_arb.cross.discovery import (Top, hy_crosscorr, incremental_r2, information_share,
                                         information_share_windows, ofi_increment, ols)


def _walk(inc, t0=0, bin_ms=10):
    """log-price series from per-bin increments at bin edges."""
    t = t0 + bin_ms * np.arange(len(inc) + 1)
    px = np.concatenate([[0.0], np.cumsum(inc)])
    return t, px


def test_hy_peak_at_known_lead():
    # y increments occur 30ms before x increments (y leads x by 3 bins).
    rng = np.random.default_rng(7)
    n = 200_000
    rx = rng.normal(0, 1e-4, n)
    ry = np.roll(rx, -3)          # ry[t] = rx[t+3] -> y leads by 30ms
    ry[:3] = 0.0
    tx, lx = _walk(rx)
    ty, ly = _walk(ry)
    lags, corr = hy_crosscorr([(tx, lx, ty, ly)], max_lag_ms=500, bin_ms=10)
    peak = lags[int(np.argmax(corr))]
    assert peak == 30               # positive lag = y (lighter side) leads x
    assert corr.max() > 0.9


def test_hy_symmetric_when_no_lead():
    rng = np.random.default_rng(3)
    n = 50_000
    rx = rng.normal(0, 1e-4, n)
    tx, lx = _walk(rx)
    ty, ly = _walk(rx)              # identical series: peak at lag 0
    lags, corr = hy_crosscorr([(tx, lx, ty, ly)], max_lag_ms=200, bin_ms=10)
    assert lags[int(np.argmax(corr))] == 0
    assert corr[lags == 0][0] == pytest.approx(1.0, abs=1e-9)


def test_ofi_increment_cases():
    prev = Top(100.0, 10.0, 101.0, 20.0)          # bid, bid_sz, ask, ask_sz
    # bid improves up: +new bid size; ask unchanged price: -(same size diff)=0
    assert ofi_increment(prev, Top(100.5, 4.0, 101.0, 20.0)) == 4.0
    # bid same price, size grows by 3; ask same price, size shrinks by 5 -> -(-5)=+5  => 3+5
    assert ofi_increment(prev, Top(100.0, 13.0, 101.0, 15.0)) == 8.0
    # bid drops: -prev bid size; ask improves down: -new ask size
    assert ofi_increment(prev, Top(99.0, 7.0, 100.5, 6.0)) == -16.0
    # ask lifts up: +prev ask size
    assert ofi_increment(prev, Top(100.0, 10.0, 102.0, 6.0)) == 20.0


def test_information_share_bounds_identify_driver():
    # x is the efficient price; y is x plus stationary noise -> x must dominate IS.
    rng = np.random.default_rng(11)
    n = 20_000
    f = np.cumsum(rng.normal(0, 1e-3, n))
    noise = np.zeros(n)
    for i in range(1, n):
        noise[i] = 0.9 * noise[i - 1] + rng.normal(0, 2e-3)
    (lo_x, hi_x), (lo_y, hi_y) = information_share(f, f + noise)
    assert lo_x > 0.5
    assert hi_y < 0.5
    assert lo_x <= hi_x and lo_y <= hi_y
    assert lo_x + hi_y == pytest.approx(1.0, abs=1e-6)
    assert hi_x + lo_y == pytest.approx(1.0, abs=1e-6)


def test_information_share_windows_no_cross_join_diffs():
    # Each window: x efficient, y = x + stationary noise, plus a level jump
    # between windows. Joined diffs would inject a spurious common jump;
    # windowed rows must still attribute the permanent component to x.
    rng = np.random.default_rng(21)
    windows = []
    for level in (0.0, 0.05, -0.03):
        n = 8000
        f = level + np.cumsum(rng.normal(0, 1e-3, n))
        noise = np.zeros(n)
        for i in range(1, n):
            noise[i] = 0.9 * noise[i - 1] + rng.normal(0, 2e-3)
        windows.append((f, f + noise))
    (lo_x, hi_x), (lo_y, hi_y) = information_share_windows(windows)
    assert lo_x > 0.5
    assert hi_y < 0.5


def test_ols_recovers_known_coefficients():
    rng = np.random.default_rng(5)
    n = 4000
    x1, x2 = rng.normal(0, 1, n), rng.normal(0, 1, n)
    y = 2.0 + 3.0 * x1 - 1.5 * x2 + rng.normal(0, 0.05, n)
    X = np.column_stack([np.ones(n), x1, x2])
    fit = ols(y, X)
    assert fit["coef"] == pytest.approx([2.0, 3.0, -1.5], abs=0.05)
    assert fit["r2"] > 0.99


def test_incremental_r2_detects_added_signal():
    rng = np.random.default_rng(9)
    n = 4000
    x1, x2 = rng.normal(0, 1, n), rng.normal(0, 1, n)
    y = x2 + rng.normal(0, 0.05, n)                 # only x2 matters
    r2_base, r2_full = incremental_r2(y, x1[:, None], x2[:, None])
    assert r2_base < 0.05
    assert r2_full > 0.95
    assert r2_full - r2_base > 0.9
