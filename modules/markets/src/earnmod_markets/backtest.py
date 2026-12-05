"""A small, honest long-only backtester for a few built-in strategies.

Rules (no look-ahead):
- the strategy decides on the CLOSE of bar i; the order fills at the OPEN of bar i+1,
  worse by `slippage` (buy higher, sell lower), and pays `fee` (taker, fraction) on notional;
- all-in / all-out with the whole equity, no leverage, no shorting;
- an open position at the end is marked at the last close MINUS exit fee and slippage.
Results are in-sample on the data given: they are not a forecast.
"""

from __future__ import annotations

import math
from typing import Any, Callable

import numpy as np

from earnmod_markets import indicators as ind


def _sma_cross(o, h, l, c, fast: int = 20, slow: int = 50) -> np.ndarray:
    if fast >= slow:
        raise ValueError("fast must be < slow")
    f, s = ind.sma(c, int(fast)), ind.sma(c, int(slow))
    with np.errstate(invalid="ignore"):
        return np.where(np.isnan(f) | np.isnan(s), 0, (f > s).astype(int))


def _rsi_reversion(o, h, l, c, period: int = 14, lower: float = 30, upper: float = 70) -> np.ndarray:
    if lower >= upper:
        raise ValueError("lower must be < upper")
    r = ind.rsi(c, int(period))
    pos = np.zeros(len(c), dtype=int)
    held = 0
    for i, v in enumerate(r):
        if not math.isnan(v):
            if not held and v < lower:
                held = 1
            elif held and v > upper:
                held = 0
        pos[i] = held
    return pos


def _breakout(o, h, l, c, lookback: int = 20, exit_lookback: int = 10) -> np.ndarray:
    lookback, exit_lookback = int(lookback), int(exit_lookback)
    pos = np.zeros(len(c), dtype=int)
    held = 0
    for i in range(len(c)):
        if i >= lookback and not held and c[i] > h[i - lookback:i].max():
            held = 1
        elif i >= exit_lookback and held and c[i] < l[i - exit_lookback:i].min():
            held = 0
        pos[i] = held
    return pos


STRATEGIES: dict[str, tuple[Callable[..., np.ndarray], dict[str, Any], str]] = {
    "sma_cross": (_sma_cross, {"fast": 20, "slow": 50},
                  "long while SMA(fast) > SMA(slow)"),
    "rsi_reversion": (_rsi_reversion, {"period": 14, "lower": 30, "upper": 70},
                      "buy when RSI < lower, sell when RSI > upper"),
    "breakout": (_breakout, {"lookback": 20, "exit_lookback": 10},
                 "buy when close > highest high of `lookback` bars, sell when close < lowest low of `exit_lookback` bars"),
}


def run_backtest(candles: list[list[float]], strategy: str, params: dict[str, Any] | None,
                 timeframe: str, fee: float, slippage: float,
                 initial: float = 10_000.0) -> dict[str, Any]:
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}; available: {', '.join(STRATEGIES)}")
    fn, defaults, _ = STRATEGIES[strategy]
    p = {**defaults, **(params or {})}
    unknown = set(p) - set(defaults)
    if unknown:
        raise ValueError(f"unknown params for {strategy}: {sorted(unknown)}")
    if len(candles) < 3:
        raise ValueError("need at least 3 candles")
    a = np.asarray(candles, dtype=float)
    ts, o, h, l, c = a[:, 0], a[:, 1], a[:, 2], a[:, 3], a[:, 4]
    target = fn(o, h, l, c, **p)

    cash, qty = float(initial), 0.0
    entry_cost = 0.0
    fees_paid = 0.0
    equity = np.zeros(len(c))
    trades: list[dict[str, Any]] = []
    entry_ts, entry_px = None, 0.0
    bars_in = 0
    for i in range(len(c)):
        if i > 0:
            want = int(target[i - 1])
            if want and qty == 0 and cash > 0:
                px = o[i] * (1 + slippage)
                qty = cash / (px * (1 + fee))
                fee_amt = qty * px * fee
                fees_paid += fee_amt
                entry_cost, cash, entry_ts = cash, 0.0, ts[i]
                entry_px = px
            elif not want and qty > 0:
                px = o[i] * (1 - slippage)
                gross = qty * px
                fee_amt = gross * fee
                fees_paid += fee_amt
                cash = gross - fee_amt
                trades.append({"entry_ts": int(entry_ts), "exit_ts": int(ts[i]),
                               "entry_price": round(entry_px, 8), "exit_price": round(px, 8),
                               "return_pct": round((cash / entry_cost - 1) * 100, 4)})
                qty = 0.0
        if qty > 0:
            bars_in += 1
        equity[i] = cash + qty * c[i]

    open_pos = qty > 0
    if open_pos:  # liquidation value, not the optimistic mark
        px = c[-1] * (1 - slippage)
        gross = qty * px
        equity[-1] = gross - gross * fee
        trades.append({"entry_ts": int(entry_ts), "exit_ts": None, "entry_price": round(entry_px, 8),
                       "exit_price": round(px, 8), "open": True,
                       "return_pct": round((equity[-1] / entry_cost - 1) * 100, 4)})

    rets = np.diff(equity) / equity[:-1]
    sd = rets.std(ddof=1) if len(rets) > 1 else 0.0
    sharpe = float(rets.mean() / sd * math.sqrt(ind.periods_per_year(timeframe))) if sd > 0 else None
    peak = np.maximum.accumulate(equity)
    mdd = float(((equity - peak) / peak).min())
    wins = [t for t in trades if t["return_pct"] > 0]
    total = equity[-1] / initial - 1
    years = (ts[-1] - ts[0]) / 1000 / ind.YEAR_SECONDS
    warnings = ["in-sample result on past data; not a forecast"]
    if len(trades) < 10:
        warnings.append(f"only {len(trades)} trades: statistically meaningless")
    if open_pos:
        warnings.append("position still open at the end: valued at liquidation (last close - slippage - fee)")
    return {
        "strategy": strategy, "params": p, "description": STRATEGIES[strategy][2],
        "timeframe": timeframe, "bars": int(len(c)),
        "start_ts": int(ts[0]), "end_ts": int(ts[-1]),
        "fee_pct": fee * 100, "slippage_pct": slippage * 100,
        "initial_equity": initial, "final_equity": round(float(equity[-1]), 2),
        "total_return_pct": round(total * 100, 4),
        "cagr_pct": round(((1 + total) ** (1 / years) - 1) * 100, 4) if years > 0.05 and total > -1 else None,
        "buy_and_hold_return_pct": round((c[-1] / c[0] - 1) * 100, 4),
        "max_drawdown_pct": round(mdd * 100, 4),
        "sharpe": round(sharpe, 4) if sharpe is not None else None,
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else None,
        "avg_trade_return_pct": round(float(np.mean([t["return_pct"] for t in trades])), 4) if trades else None,
        "fees_paid": round(fees_paid, 4),
        "exposure_pct": round(bars_in / len(c) * 100, 2),
        "last_trades": trades[-10:],
        "warnings": warnings,
    }
