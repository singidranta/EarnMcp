"""Technical indicators on numpy arrays. Values before the warm-up period are NaN.

All functions take 1-D float arrays (oldest first) and return arrays of the same length.
"""

from __future__ import annotations

import math

import numpy as np

TIMEFRAME_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "8h": 28800, "12h": 43200,
    "1d": 86400, "3d": 259200, "1w": 604800,
}
YEAR_SECONDS = 365 * 86400


def timeframe_seconds(tf: str) -> int:
    if tf not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe {tf!r}; use one of {', '.join(TIMEFRAME_SECONDS)}")
    return TIMEFRAME_SECONDS[tf]


def periods_per_year(tf: str) -> float:
    return YEAR_SECONDS / timeframe_seconds(tf)


def _arr(x) -> np.ndarray:
    return np.asarray(x, dtype=float)


def sma(x, n: int) -> np.ndarray:
    x = _arr(x)
    out = np.full(x.shape, np.nan)
    if n <= 0 or len(x) < n:
        return out
    c = np.cumsum(np.insert(x, 0, 0.0))
    out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def ema(x, n: int) -> np.ndarray:
    """EMA seeded with the SMA of the first n values (alpha = 2/(n+1))."""
    x = _arr(x)
    out = np.full(x.shape, np.nan)
    if n <= 0 or len(x) < n:
        return out
    a = 2.0 / (n + 1)
    out[n - 1] = x[:n].mean()
    for i in range(n, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def _wilder(x: np.ndarray, n: int, start: int) -> np.ndarray:
    """Wilder smoothing (RMA) of x, first value = mean of x[start:start+n]."""
    out = np.full(x.shape, np.nan)
    if len(x) < start + n:
        return out
    out[start + n - 1] = x[start:start + n].mean()
    for i in range(start + n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def rsi(close, n: int = 14) -> np.ndarray:
    """Wilder's RSI (0..100)."""
    c = _arr(close)
    out = np.full(c.shape, np.nan)
    if len(c) <= n:
        return out
    d = np.diff(c, prepend=np.nan)
    gain = np.where(d > 0, d, 0.0)
    loss = np.where(d < 0, -d, 0.0)
    ag = _wilder(gain, n, 1)
    al = _wilder(loss, n, 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = ag / al
        out = 100 - 100 / (1 + rs)
    out = np.where((al == 0) & ~np.isnan(ag), 100.0, out)
    out = np.where((al == 0) & (ag == 0), 50.0, out)
    out[:n] = np.nan
    return out


def true_range(high, low, close) -> np.ndarray:
    h, l, c = _arr(high), _arr(low), _arr(close)
    prev = np.concatenate([[np.nan], c[:-1]])
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev), np.abs(l - prev)]), axis=0)
    return tr


def atr(high, low, close, n: int = 14) -> np.ndarray:
    tr = true_range(high, low, close)
    return _wilder(tr, n, 0) if len(tr) >= n else np.full(tr.shape, np.nan)


def bollinger(close, n: int = 20, k: float = 2.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(middle, upper, lower) with population std over the window."""
    c = _arr(close)
    mid = sma(c, n)
    sd = np.full(c.shape, np.nan)
    if len(c) >= n:
        w = np.lib.stride_tricks.sliding_window_view(c, n)
        sd[n - 1:] = w.std(axis=1)
    return mid, mid + k * sd, mid - k * sd


def log_returns(close) -> np.ndarray:
    c = _arr(close)
    return np.diff(np.log(c))


def realized_volatility(close, timeframe: str, window: int | None = None) -> float:
    """Annualized stdev of log returns over the last `window` bars (all bars if None)."""
    r = log_returns(close)
    if window:
        r = r[-window:]
    if len(r) < 2:
        return float("nan")
    return float(r.std(ddof=1) * math.sqrt(periods_per_year(timeframe)))


def last(x) -> float | None:
    """Last value as a float, or None if NaN / empty."""
    a = _arr(x)
    if not len(a) or math.isnan(a[-1]):
        return None
    return float(a[-1])
