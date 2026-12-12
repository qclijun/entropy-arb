"""Price-discovery measurements for ticket 06 (exploratory, VPS-recorded data).

Conventions (all offline research, not used by live trading):
- series are (timestamp_ms, log price) samples per venue; sampling onto a grid
  forward-fills the last observation, so a bin increment is the log-price
  change over that bin.
- hy_crosscorr lag L > 0 means the second series (y) leads the first (x):
  C(L) = corr(rx[t], ry[t-L]) peaks at L when y's moves precede x's by L.
- The HY estimator here bins both venues' increments onto one synchronized
  partition (bin_ms); with equal-length bins the Hayashi-Yoshida overlap sum
  reduces to this lagged bin-product sum, computed for all lags at once by FFT.
  It is a binned approximation to HY, not the asynchronous overlap estimator.
"""
from __future__ import annotations

from typing import List, NamedTuple, Sequence, Tuple

import numpy as np


class Top(NamedTuple):
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float


Window = Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]


def sample_ffill(ts: np.ndarray, vals: np.ndarray, grid: np.ndarray) -> np.ndarray:
    """Last observation at or before each grid point; NaN before the first."""
    idx = np.searchsorted(ts, grid, side="right") - 1
    out = np.full(len(grid), np.nan)
    ok = idx >= 0
    out[ok] = vals[idx[ok]]
    return out


def _grid_returns(t: np.ndarray, logpx: np.ndarray, grid: np.ndarray) -> np.ndarray:
    sampled = sample_ffill(t, logpx, grid)
    if np.isnan(sampled).any():
        first = logpx[0] if len(logpx) else 0.0
        sampled = np.where(np.isnan(sampled), first, sampled)
    return np.diff(sampled, prepend=sampled[0] if len(sampled) else 0.0)


def hy_crosscorr(windows: Sequence[Window], max_lag_ms: int = 5000, bin_ms: int = 10
                 ) -> Tuple[np.ndarray, np.ndarray]:
    """Lagged cross-correlation of binned log-price increments, lags in ms."""
    max_lag_bins = max_lag_ms // bin_ms
    lags = np.arange(-max_lag_bins, max_lag_bins + 1) * bin_ms
    num = np.zeros(len(lags))
    den_x = den_y = 0.0
    for tx, lx, ty, ly in windows:
        if len(tx) < 2 or len(ty) < 2:
            continue
        t0 = min(tx[0], ty[0])
        t1 = max(tx[-1], ty[-1])
        grid = np.arange(t0, t1 + 1, bin_ms, dtype=np.float64)
        rx = _grid_returns(tx, lx, grid)
        ry = _grid_returns(ty, ly, grid)
        n = len(rx)
        nfft = 1 << int(np.ceil(np.log2(2 * n))) if n > 1 else 2
        cc = np.fft.ifft(np.fft.fft(rx, nfft) * np.conj(np.fft.fft(ry, nfft))).real
        idx = np.arange(-max_lag_bins, max_lag_bins + 1) % nfft
        num += cc[idx]
        den_x += float(rx @ rx)
        den_y += float(ry @ ry)
    corr = num / np.sqrt(den_x * den_y) if den_x > 0 and den_y > 0 else np.full(len(lags), np.nan)
    return lags, corr


def ofi_increment(prev: Top, cur: Top) -> float:
    """Cont-Kukanov-Stoikov OFI contribution of one top-of-book change, in shares.

    Positive = buy pressure: bid improves or grows, ask lifts or shrinks.
    """
    e_bid = cur.bid_sz if cur.bid > prev.bid else cur.bid_sz - prev.bid_sz if cur.bid == prev.bid else -prev.bid_sz
    e_ask = -(cur.ask_sz if cur.ask < prev.ask else cur.ask_sz - prev.ask_sz if cur.ask == prev.ask else -prev.ask_sz)
    return float(e_bid + e_ask)


def ols(y: np.ndarray, X: np.ndarray) -> dict:
    """OLS with classical standard errors. X must already include any constant."""
    y = np.asarray(y, dtype=float)
    X = np.asarray(X, dtype=float)
    n, k = X.shape
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    dof = max(n - k, 1)
    sigma2 = float(resid @ resid) / dof
    try:
        cov = sigma2 * np.linalg.inv(X.T @ X)
        se = np.sqrt(np.diag(cov))
    except np.linalg.LinAlgError:
        se = np.full(k, np.nan)
    tss = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - float(resid @ resid) / tss if tss > 0 else float("nan")
    return {"coef": coef, "se": se, "r2": r2, "resid": resid}


def incremental_r2(y: np.ndarray, base: np.ndarray, add: np.ndarray) -> Tuple[float, float]:
    """(R2 with base features, R2 with base+add); a constant is included in both."""
    y = np.asarray(y, dtype=float)
    ones = np.ones((len(y), 1))
    rb = ols(y, np.hstack([ones, base]))["r2"]
    rf = ols(y, np.hstack([ones, base, add]))["r2"]
    return float(rb), float(rf)


def _vecm_rows(p: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(X, dp1, dp2) regression rows for one contiguous window of 2-col log prices.

    Row i (i >= 1): Δp_{i+1} on lagged spread (p_i), Δp_i, constant (1-lag VECM).
    """
    dp = np.diff(p, axis=0)
    X = np.column_stack([p[1:-1, 0] - p[1:-1, 1], dp[:-1], np.ones(len(dp) - 1)])
    return X, dp[1:, 0], dp[1:, 1]


def information_share_windows(windows: Sequence[Tuple[np.ndarray, np.ndarray]]
                              ) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Hasbrouck information-share bounds over disjoint contiguous windows.

    VECM rows are built inside each window and only then stacked, so no
    differences are taken across window joins. Imposed cointegration (1,-1);
    bounds from both Cholesky orderings of the residual covariance.
    """
    nan2 = (float("nan"), float("nan"))
    Xs: List[np.ndarray] = []
    Y1: List[np.ndarray] = []
    Y2: List[np.ndarray] = []
    for px, py in windows:
        p = np.column_stack([np.asarray(px, dtype=float), np.asarray(py, dtype=float)])
        if len(p) <= 10 or not np.isfinite(p).all():
            continue
        X, y1, y2 = _vecm_rows(p)
        Xs.append(X)
        Y1.append(y1)
        Y2.append(y2)
    if not Xs:
        return nan2, nan2
    X = np.vstack(Xs)
    alpha = np.empty(2)
    resid = np.empty((len(X), 2))
    for j, ys in enumerate((np.concatenate(Y1), np.concatenate(Y2))):
        fit = ols(ys, X)
        alpha[j] = fit["coef"][0]
        resid[:, j] = fit["resid"]
    denom_alpha = alpha[1] - alpha[0]                # gamma' alpha = 0, gamma' (1,1) = 1
    if abs(denom_alpha) < 1e-12:
        return nan2, nan2
    w = np.array([alpha[1], -alpha[0]]) / denom_alpha
    omega = np.cov(resid.T)
    tot = float(w @ omega @ w)
    if tot <= 0:
        return nan2, nan2
    L = np.linalg.cholesky(omega)                    # ordering (x, y)
    is_x_hi = float((w @ L[:, 0]) ** 2 / tot)
    is_y_lo = float((w @ L[:, 1]) ** 2 / tot)
    perm = omega[::-1, ::-1]                         # ordering (y, x)
    L2 = np.linalg.cholesky(perm)
    wp = w[::-1]
    is_y_hi = float((wp @ L2[:, 0]) ** 2 / tot)
    is_x_lo = float((wp @ L2[:, 1]) ** 2 / tot)
    return (is_x_lo, is_x_hi), (is_y_lo, is_y_hi)


def information_share(px: np.ndarray, py: np.ndarray) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Single-window convenience wrapper over information_share_windows."""
    return information_share_windows([(px, py)])
