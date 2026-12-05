import math

import numpy as np
import pytest

from earnmod_markets import backtest as bt
from earnmod_markets import book as bk
from earnmod_markets import indicators as ind


def test_sma_ema_basic():
    x = [1, 2, 3, 4, 5]
    s = ind.sma(x, 3)
    assert np.isnan(s[1]) and s[2] == 2 and s[4] == 4
    e = ind.ema(x, 3)
    assert e[2] == 2  # seeded with SMA
    assert e[3] == pytest.approx(0.5 * 4 + 0.5 * 2)


def test_rsi_extremes_and_known_value():
    up = np.arange(1, 40, dtype=float)
    assert ind.last(ind.rsi(up, 14)) == 100
    flat = np.ones(40)
    assert ind.last(ind.rsi(flat, 14)) == 50
    alt = np.array([10, 11] * 20, dtype=float)  # equal gains and losses
    assert ind.last(ind.rsi(alt, 14)) == pytest.approx(50, abs=5)


def test_atr_bollinger_vol():
    h = np.array([11.0] * 30)
    l = np.array([9.0] * 30)
    c = np.array([10.0] * 30)
    assert ind.last(ind.atr(h, l, c, 14)) == pytest.approx(2.0)
    mid, up, lo = ind.bollinger(c, 20)
    assert ind.last(mid) == 10 and ind.last(up) == 10 and ind.last(lo) == 10
    assert ind.realized_volatility(c, "1d") == 0
    with pytest.raises(ValueError):
        ind.timeframe_seconds("7m")


def test_book_walk_and_summary():
    asks = [[100, 1], [101, 1], [102, 1]]
    w = bk.walk(asks, amount=1.5)
    assert w.complete and w.cost == pytest.approx(100 + 50.5) and w.worst_price == 101
    w = bk.walk(asks, amount=5)
    assert not w.complete and w.filled == 3
    w = bk.walk(asks, amount=5, limit_price=100.5)
    assert w.filled == 1
    w = bk.walk(asks, notional=150)
    assert w.complete and w.cost == pytest.approx(150)
    s = bk.summary({"bids": [[99, 2], [98, 1]], "asks": [[101, 1], [103, 5]]}, depth_pct=1.5)
    assert s["mid"] == 100 and s["spread_bps"] == 200
    assert s["bid_depth_base"] == 2 and s["ask_depth_base"] == 1


def _trend(n=400):
    out = []
    for i in range(n):
        c = 100 + 20 * math.sin(i / 25) + i * 0.05
        o = c - 0.1
        out.append([i * 3600_000, o, c + 0.5, c - 0.5, c, 1])
    return out


def test_backtest_metrics_and_fees_matter():
    cs = _trend()
    free = bt.run_backtest(cs, "sma_cross", {"fast": 5, "slow": 20}, "1h", fee=0.0, slippage=0.0)
    paid = bt.run_backtest(cs, "sma_cross", {"fast": 5, "slow": 20}, "1h", fee=0.002, slippage=0.001)
    assert free["trades"] >= 3
    assert paid["total_return_pct"] < free["total_return_pct"]
    assert paid["fees_paid"] > 0
    assert paid["max_drawdown_pct"] <= 0
    assert paid["sharpe"] is not None
    for s in ("rsi_reversion", "breakout"):
        r = bt.run_backtest(cs, s, None, "1h", 0.001, 0.0005)
        assert r["bars"] == len(cs) and "warnings" in r


def test_backtest_no_lookahead():
    # price jumps at bar 30; the strategy can only enter at the OPEN of the following bar
    cs = [[i, 100, 100, 100, 100, 1] for i in range(30)] + [[30, 100, 200, 100, 200, 1]] + \
         [[i, 200, 200, 200, 200, 1] for i in range(31, 40)]
    r = bt.run_backtest(cs, "breakout", {"lookback": 5, "exit_lookback": 3}, "1h", 0.0, 0.0)
    assert r["total_return_pct"] == pytest.approx(0.0)  # bought at 200, never profited from the jump
    assert r["last_trades"][0]["entry_price"] == 200


def test_backtest_bad_input():
    with pytest.raises(ValueError):
        bt.run_backtest(_trend(), "nope", None, "1h", 0, 0)
    with pytest.raises(ValueError):
        bt.run_backtest(_trend(), "sma_cross", {"fast": 50, "slow": 20}, "1h", 0, 0)
    with pytest.raises(ValueError):
        bt.run_backtest(_trend(), "sma_cross", {"bogus": 1}, "1h", 0, 0)
