"""Market data and analytics on top of ExchangeHub: cached OHLCV, indicators, spreads, funding."""

from __future__ import annotations

import asyncio
import itertools
import math
import time
from typing import Any

import numpy as np

from earnmod_markets import book as bk
from earnmod_markets import indicators as ind
from earnmod_markets.exchanges import ExchangeHub, perp_symbol, spot_symbol

OHLCV_SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:ohlcv} (
    exchange TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL, ts INTEGER NOT NULL,
    o REAL, h REAL, l REAL, c REAL, v REAL,
    PRIMARY KEY (exchange, symbol, timeframe, ts));
"""
MAX_PAGES = 20


def _r(x: float | None, n: int = 6) -> float | None:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    return round(float(x), n)


class MarketData:
    def __init__(self, hub: ExchangeHub, store: Any, cfg: dict[str, Any]):
        self.hub, self.store, self.cfg = hub, store, cfg
        self.store.migrate(OHLCV_SCHEMA)

    # ---- OHLCV with cache -----------------------------------------------------------
    def stored_ohlcv(self, ex: str, symbol: str, tf: str, limit: int | None = None) -> list[list[float]]:
        sql = "SELECT ts,o,h,l,c,v FROM {t:ohlcv} WHERE exchange=? AND symbol=? AND timeframe=? ORDER BY ts"
        rows = self.store.query(sql, (ex, symbol, tf))
        data = [[r["ts"], r["o"], r["h"], r["l"], r["c"], r["v"]] for r in rows]
        return data[-limit:] if limit else data

    def _upsert(self, ex: str, symbol: str, tf: str, candles: list[list[float]]) -> int:
        n = 0
        for c in candles:
            if c is None or len(c) < 6 or c[4] is None:
                continue
            self.store.execute(
                "INSERT INTO {t:ohlcv}(exchange,symbol,timeframe,ts,o,h,l,c,v) VALUES(?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(exchange,symbol,timeframe,ts) DO UPDATE SET o=excluded.o,h=excluded.h,"
                "l=excluded.l,c=excluded.c,v=excluded.v",
                (ex, symbol, tf, int(c[0]), c[1], c[2], c[3], c[4], c[5] or 0.0))
            n += 1
        return n

    async def ohlcv(self, ex: str, symbol: str, tf: str = "1h", limit: int = 200,
                    refresh: bool = True) -> list[list[float]]:
        """Last `limit` candles [ts_ms, open, high, low, close, volume], served from the local
        cache and topped up from the exchange (the last candle may still be forming)."""
        ex = self.hub.check(ex)
        tf_ms = ind.timeframe_seconds(tf) * 1000
        limit = max(2, min(int(limit), 5000))
        stored = self.stored_ohlcv(ex, symbol, tf)
        key = f"ohlcv_fetched:{ex}:{symbol}:{tf}"
        now_ms = int(time.time() * 1000)
        last_fetch = self.store.get(key)
        fresh = last_fetch is not None and now_ms - last_fetch < min(tf_ms, 60_000)
        have_recent = stored and stored[-1][0] >= now_ms - 2 * tf_ms
        enough = len(stored) >= limit and have_recent
        if refresh and not (enough and fresh):
            if enough:
                since = int(stored[-1][0])
            else:
                since = now_ms - limit * tf_ms
                if stored and stored[0][0] <= since and have_recent:
                    since = int(stored[-1][0])
            for _ in range(MAX_PAGES):
                page = await self.hub.call(ex, "fetch_ohlcv", symbol, tf, since, 1000)
                if not page:
                    break
                self._upsert(ex, symbol, tf, page)
                last_ts = int(page[-1][0])
                if last_ts + tf_ms > now_ms or last_ts < since or len(page) < 2:
                    break
                since = last_ts + tf_ms
            self.store.set(key, now_ms)
        return self.stored_ohlcv(ex, symbol, tf, limit)

    # ---- indicators ------------------------------------------------------------------------
    async def indicator_snapshot(self, ex: str, symbol: str, tf: str = "1h", limit: int = 300) -> dict[str, Any]:
        cs = await self.ohlcv(ex, symbol, tf, max(limit, 60))
        if len(cs) < 30:
            return {"error": f"only {len(cs)} candles available", "symbol": symbol}
        a = np.asarray(cs, dtype=float)
        h, l, c = a[:, 2], a[:, 3], a[:, 4]
        price = float(c[-1])
        mid, up, lo = ind.bollinger(c, 20, 2.0)
        atr = ind.last(ind.atr(h, l, c, 14))
        sma = {n: ind.last(ind.sma(c, n)) for n in (20, 50, 200)}
        ema = {n: ind.last(ind.ema(c, n)) for n in (12, 26)}
        rsi = ind.last(ind.rsi(c, 14))
        bu, bl = ind.last(up), ind.last(lo)
        trend = None
        if sma[20] and sma[50]:
            trend = "up" if price > sma[20] > sma[50] else "down" if price < sma[20] < sma[50] else "mixed"
        return {
            "exchange": ex, "symbol": symbol, "timeframe": tf, "bars": len(cs),
            "last_ts": int(a[-1, 0]), "price": price,
            "sma": {str(k): _r(v) for k, v in sma.items()},
            "ema": {str(k): _r(v) for k, v in ema.items()},
            "macd": _r(ema[12] - ema[26]) if ema[12] and ema[26] else None,
            "rsi14": _r(rsi, 2),
            "atr14": _r(atr), "atr14_pct": _r(atr / price * 100, 3) if atr else None,
            "bollinger20_2": {"middle": _r(ind.last(mid)), "upper": _r(bu), "lower": _r(bl),
                              "percent_b": _r((price - bl) / (bu - bl), 3) if bu and bl and bu != bl else None},
            "volatility_annual_pct": {
                "last_30_bars": _r(ind.realized_volatility(c, tf, 30) * 100, 2),
                "all_bars": _r(ind.realized_volatility(c, tf) * 100, 2)},
            "trend": trend,
            "note": "last bar may still be forming",
        }

    async def metric(self, kind: str, ex: str, symbol: str, tf: str, period: int) -> float | None:
        """Current value of an alert metric."""
        if kind == "price":
            t = await self.hub.call(ex, "fetch_ticker", symbol)
            return t.get("last")
        if kind == "change_24h_pct":
            t = await self.hub.call(ex, "fetch_ticker", symbol)
            return t.get("percentage")
        if kind == "funding_rate_pct":
            fr = await self.hub.call(ex, "fetch_funding_rate", perp_symbol(symbol))
            return fr["fundingRate"] * 100 if fr.get("fundingRate") is not None else None
        cs = await self.ohlcv(ex, symbol, tf, max(period * 5 + 50, 100))
        c = np.asarray([x[4] for x in cs], dtype=float)
        if kind == "rsi":
            return ind.last(ind.rsi(c, period))
        if kind in ("price_vs_sma_pct", "price_vs_ema_pct"):
            m = ind.last((ind.sma if kind == "price_vs_sma_pct" else ind.ema)(c, period))
            return (c[-1] / m - 1) * 100 if m else None
        if kind == "volatility_pct":
            v = ind.realized_volatility(c, tf, period)
            return None if math.isnan(v) else v * 100
        raise ValueError(f"unknown metric {kind}")

    # ---- spreads ------------------------------------------------------------------------------
    async def _books(self, symbol: str, exchanges: list[str], depth: int = 50) -> dict[str, Any]:
        async def one(ex: str) -> tuple[str, Any]:
            try:
                return ex, await self.hub.call(ex, "fetch_order_book", symbol, depth)
            except Exception as e:  # noqa: BLE001
                return ex, e
        return dict(await asyncio.gather(*(one(e) for e in exchanges)))

    async def cross_exchange_spread(self, symbol: str, exchanges: list[str] | None = None,
                                    notional: float | None = None) -> dict[str, Any]:
        exs = [self.hub.check(e) for e in (exchanges or self.hub.exchanges)]
        books = await self._books(symbol, exs)
        errors = {e: f"{type(b).__name__}: {str(b)[:120]}" for e, b in books.items() if isinstance(b, Exception)}
        ok = {e: b for e, b in books.items() if not isinstance(b, Exception) and b.get("bids") and b.get("asks")}
        fees = {e: await self.hub.fee(e, symbol, "taker") for e in ok}
        routes = []
        for a, b in itertools.permutations(ok, 2):
            asks, bids = ok[a]["asks"], ok[b]["bids"]
            if notional:
                buy = bk.walk(asks, notional=notional, side="buy")
                qty = buy.filled
            else:
                qty = min(float(asks[0][1]), float(bids[0][1]))
                buy = bk.walk(asks, amount=qty, side="buy")
            sell = bk.walk(bids, amount=buy.filled, side="sell")
            if not buy.filled or not sell.filled:
                continue
            q = min(buy.filled, sell.filled)
            buy_cost = buy.avg_price * q * (1 + fees[a])
            proceeds = sell.avg_price * q * (1 - fees[b])
            net = proceeds - buy_cost
            routes.append({
                "buy_on": a, "sell_on": b, "amount": q,
                "buy_avg_price": buy.avg_price, "sell_avg_price": sell.avg_price,
                "gross_spread_pct": round((float(bids[0][0]) / float(asks[0][0]) - 1) * 100, 4),
                "taker_fees_pct": round((fees[a] + fees[b]) * 100, 4),
                "net_profit_quote": round(net, 6), "net_pct": round(net / buy_cost * 100, 4),
                "depth_ok": buy.complete and sell.complete,
            })
        routes.sort(key=lambda r: r["net_pct"], reverse=True)
        tops = {e: {"bid": float(b["bids"][0][0]), "ask": float(b["asks"][0][0])} for e, b in ok.items()}
        return {"symbol": symbol, "notional": notional, "top_of_book": tops, "best": routes[0] if routes else None,
                "routes": routes, "errors": errors,
                "caveats": ["needs inventory already on both exchanges (quote on the buy side, base on the "
                            "sell side); transfer/withdrawal fees and time are NOT included",
                            "books move: an edge seen now may be gone when orders arrive"]}

    # ---- funding -------------------------------------------------------------------------------
    async def funding(self, ex: str, symbol: str) -> dict[str, Any]:
        ps = perp_symbol(symbol)
        fr = await self.hub.call(ex, "fetch_funding_rate", ps)
        rate = fr.get("fundingRate")
        interval = fr.get("interval") or "8h"
        try:
            hours = ind.timeframe_seconds(interval) / 3600
        except ValueError:
            hours = 8.0
        return {"exchange": ex, "symbol": ps, "funding_rate_pct": _r(rate * 100 if rate is not None else None, 6),
                "interval_hours": hours,
                "apr_pct": _r(rate * 100 * 24 / hours * 365, 3) if rate is not None else None,
                "next_funding_ts": fr.get("fundingTimestamp") or fr.get("nextFundingTimestamp"),
                "mark_price": fr.get("markPrice"), "index_price": fr.get("indexPrice")}

    async def funding_table(self, symbols: list[str], exchanges: list[str]) -> tuple[list[dict], dict[str, str]]:
        async def one(ex: str, s: str) -> Any:
            try:
                return await self.funding(ex, s)
            except Exception as e:  # noqa: BLE001
                return {"exchange": ex, "symbol": s, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        res = await asyncio.gather(*(one(e, s) for e in exchanges for s in symbols))
        rows = [r for r in res if "error" not in r]
        errs = {f"{r['exchange']}:{r['symbol']}": r["error"] for r in res if "error" in r}
        return rows, errs

    async def funding_arbitrage(self, symbols: list[str], exchanges: list[str], notional: float,
                                hold_intervals: int) -> dict[str, Any]:
        rows, errs = await self.funding_table(symbols, exchanges)
        cands = []
        for r in rows:
            rate = (r["funding_rate_pct"] or 0) / 100
            ex, spot = r["exchange"], spot_symbol(r["symbol"])
            f_spot = await self.hub.fee(ex, spot, "taker")
            f_perp = await self.hub.fee(ex, r["symbol"], "taker")
            fees = 2 * f_spot + 2 * f_perp  # open + close both legs
            gross = abs(rate) * hold_intervals
            net = gross - fees
            basis = None
            if r.get("mark_price") and r.get("index_price"):
                basis = (float(r["mark_price"]) / float(r["index_price"]) - 1) * 100
            cands.append({
                **r,
                "direction": "long spot + short perp (collect funding)" if rate > 0
                else "short spot (needs margin borrow) + long perp",
                "spot_only_feasible": rate > 0,
                "hold_intervals": hold_intervals, "hold_hours": hold_intervals * r["interval_hours"],
                "gross_pct": round(gross * 100, 4), "fees_pct": round(fees * 100, 4),
                "net_pct": round(net * 100, 4),
                "expected_profit_quote": round(net * notional, 4), "notional": notional,
                "basis_pct": _r(basis, 4),
            })
        cands.sort(key=lambda c: c["net_pct"], reverse=True)
        return {"candidates": cands, "errors": errs, "caveats": [
            "assumes the current funding rate persists for the whole hold; it changes every interval",
            "perp leg needs a derivatives account and margin; liquidation risk if the hedge is not maintained",
            "basis (perp vs spot) can move against you before closing; borrow costs for short spot not included"]}

    # ---- movers ------------------------------------------------------------------------------
    async def movers(self, ex: str, symbols: list[str], limit: int = 10) -> dict[str, Any]:
        try:
            tks = await self.hub.call(ex, "fetch_tickers", symbols)
        except Exception:  # noqa: BLE001  (some exchanges reject a symbol list)
            tks = {}
            for s in symbols:
                try:
                    tks[s] = await self.hub.call(ex, "fetch_ticker", s)
                except Exception:  # noqa: BLE001
                    pass
        items = []
        for s, t in tks.items():
            if s not in symbols or t.get("last") is None:
                continue
            qv = t.get("quoteVolume")
            if qv is None and t.get("baseVolume") is not None:
                qv = t["baseVolume"] * t["last"]
            items.append({"symbol": s, "last": t["last"], "change_24h_pct": _r(t.get("percentage"), 3),
                          "quote_volume_24h": _r(qv, 2), "high": t.get("high"), "low": t.get("low")})
        with_chg = [i for i in items if i["change_24h_pct"] is not None]
        return {"exchange": ex, "universe": len(symbols), "seen": len(items),
                "gainers": sorted(with_chg, key=lambda i: i["change_24h_pct"], reverse=True)[:limit],
                "losers": sorted(with_chg, key=lambda i: i["change_24h_pct"])[:limit],
                "top_volume": sorted(items, key=lambda i: i["quote_volume_24h"] or 0, reverse=True)[:limit]}
