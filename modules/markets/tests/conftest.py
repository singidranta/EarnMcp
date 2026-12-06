"""Fake ccxt exchanges and TON HTTP fixtures: no network in tests."""

from __future__ import annotations

import copy
import json
import math
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

FIX = Path(__file__).parent / "fixtures"
HOUR = 3600_000


def make_candles(n: int = 300, start: float = 100.0, tf_ms: int = HOUR, end_ms: int | None = None) -> list[list[float]]:
    """Deterministic wave + trend series, last candle ending now."""
    end_ms = end_ms or (int(time.time() * 1000) // tf_ms) * tf_ms
    first = end_ms - (n - 1) * tf_ms
    out, px = [], start
    for i in range(n):
        o = px
        c = start * (1 + 0.002 * i) + 8 * math.sin(i / 9)
        h, l = max(o, c) * 1.004, min(o, c) * 0.996
        out.append([first + i * tf_ms, o, h, l, c, 10.0 + i % 7])
        px = c
    return out


def make_daily(n: int = 30, price: float = 100.0, range_pct: float = 6.0) -> list[list[float]]:
    """Flat daily candles whose high-low range is range_pct % of price (ATR ~ range)."""
    day = 86_400_000
    end = (int(time.time() * 1000) // day) * day
    half = price * range_pct / 200
    return [[end - (n - 1 - i) * day, price, price + half, price - half, price, 100.0] for i in range(n)]


class World:
    """Shared state of a fake exchange (books, tickers, orders)."""

    def __init__(self, name: str, bid: float, ask: float, funding: float = 0.0001):
        self.name = name
        self.books: dict[str, dict[str, Any]] = {}
        self.tickers: dict[str, dict[str, Any]] = {}
        self.funding: dict[str, float] = {}
        self.candles: dict[tuple[str, str], list[list[float]]] = {}
        self.balance = {"USDT": {"free": 5000.0, "used": 0.0, "total": 5000.0},
                        "BTC": {"free": 0.5, "used": 0.0, "total": 0.5}}
        self.orders: dict[str, dict[str, Any]] = {}
        self.created: list[tuple] = []
        self.calls: list[str] = []
        self.configs: list[dict[str, Any]] = []
        self.fill_on_create = True
        self.track_balances = False  # move base/quote balances on immediate fills
        self.set_market("BTC/USDT", bid, ask)
        self.funding["BTC/USDT:USDT"] = funding

    def set_market(self, symbol: str, bid: float, ask: float, size: float = 1.0, pct: float = 2.5) -> None:
        self.books[symbol] = {
            "bids": [[bid - i * 0.5, size] for i in range(20)],
            "asks": [[ask + i * 0.5, size] for i in range(20)],
        }
        self.tickers[symbol] = {"symbol": symbol, "last": (bid + ask) / 2, "bid": bid, "ask": ask,
                                "percentage": pct, "quoteVolume": 1e6 * (bid / 100), "high": ask * 1.05,
                                "low": bid * 0.95}


class FakeExchange:
    def __init__(self, world: World, cfg: dict[str, Any]):
        self.w = world
        self.cfg = cfg
        world.configs.append(cfg)
        self.markets: dict[str, Any] = {}

    async def load_markets(self):
        self.w.calls.append("load_markets")
        self.markets = {s: {"symbol": s, "taker": 0.001, "maker": 0.0008, "limits": {"cost": {"min": 5}}}
                        for s in [*self.w.books, *self.w.funding]}
        return self.markets

    async def fetch_ticker(self, symbol):
        self.w.calls.append("fetch_ticker")
        return copy.deepcopy(self.w.tickers[symbol])

    async def fetch_tickers(self, symbols=None):
        self.w.calls.append("fetch_tickers")
        return {s: copy.deepcopy(t) for s, t in self.w.tickers.items() if not symbols or s in symbols}

    async def fetch_order_book(self, symbol, limit=None):
        self.w.calls.append("fetch_order_book")
        if symbol not in self.w.books:
            raise ValueError(f"bad symbol {symbol}")
        return copy.deepcopy(self.w.books[symbol])

    async def fetch_ohlcv(self, symbol, timeframe="1h", since=None, limit=None):
        self.w.calls.append("fetch_ohlcv")
        cs = self.w.candles.get((symbol, timeframe), [])
        if since is not None:
            cs = [c for c in cs if c[0] >= since]
        return copy.deepcopy(cs[: (limit or 500)])

    async def fetch_funding_rate(self, symbol):
        self.w.calls.append("fetch_funding_rate")
        return {"symbol": symbol, "fundingRate": self.w.funding[symbol], "interval": "8h",
                "fundingTimestamp": 1, "markPrice": 100.1, "indexPrice": 100.0}

    async def fetch_balance(self):
        self.w.calls.append("fetch_balance")
        b = self.w.balance
        return {**copy.deepcopy(b), "free": {k: v["free"] for k, v in b.items()},
                "used": {k: v["used"] for k, v in b.items()}, "total": {k: v["total"] for k, v in b.items()}}

    def amount_to_precision(self, symbol, amount):
        return f"{amount:.6f}"

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    async def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.w.created.append((symbol, type, side, amount, price, params))
        oid = f"ex{len(self.w.created)}"
        book = self.w.books[symbol]
        best = book["asks"][0][0] if side == "buy" else book["bids"][0][0]
        crosses = (side == "buy" and price >= best) or (side == "sell" and price <= best)
        if crosses and self.w.fill_on_create:
            o = {"id": oid, "status": "closed", "filled": amount, "cost": amount * best, "average": best,
                 "fee": {"cost": amount * best * 0.001, "currency": "USDT"}}
            if self.w.track_balances:
                base, quote = symbol.split("/")
                sign = 1 if side == "buy" else -1
                for asset, d in ((base, sign * amount), (quote, -sign * amount * best - amount * best * 0.001)):
                    b = self.w.balance.setdefault(asset, {"free": 0.0, "used": 0.0, "total": 0.0})
                    b["free"] += d
                    b["total"] += d
        elif (params or {}).get("timeInForce") == "IOC":
            o = {"id": oid, "status": "canceled", "filled": 0.0, "cost": 0.0, "fee": None}
        else:
            o = {"id": oid, "status": "open", "filled": 0.0, "cost": 0.0, "fee": None}
        self.w.orders[oid] = {**o, "price": price, "amount": amount}
        return copy.deepcopy(o)

    async def fetch_order(self, id, symbol=None):
        self.w.calls.append("fetch_order")
        return copy.deepcopy(self.w.orders[id])

    async def cancel_order(self, id, symbol=None):
        self.w.calls.append("cancel_order")
        if self.w.orders[id]["status"] == "open":
            self.w.orders[id]["status"] = "canceled"
        return copy.deepcopy(self.w.orders[id])

    def set_sandbox_mode(self, on):
        self.sandbox = on

    async def close(self):
        pass


@pytest.fixture
def worlds():
    ws = {"binance": World("binance", 100.0, 100.1, funding=0.0005),
          "okx": World("okx", 101.0, 101.2, funding=0.0001)}
    ws["binance"].candles[("BTC/USDT", "1h")] = make_candles(300)
    for w in ws.values():
        w.candles[("BTC/USDT", "1d")] = make_daily()
    ws["binance"].set_market("ETH/USDT", 50.0, 50.05, size=10, pct=-4.0)
    ws["binance"].set_market("SOL/USDT", 20.0, 20.02, size=10, pct=9.0)
    return ws


@pytest.fixture
def daily():
    return make_daily


@pytest.fixture
def factory(worlds):
    def f(ex: str, cfg: dict[str, Any]) -> FakeExchange:
        return FakeExchange(worlds[ex], cfg)
    return f


@pytest.fixture
def ton_http():
    """httpx client answering TonAPI / STON.fi / DeDust from recorded fixtures."""
    def handler(req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        if host == "tonapi.io" and path == "/v2/rates":
            return httpx.Response(200, json=json.loads((FIX / "tonapi_rates.json").read_text()))
        if host == "tonapi.io" and path.startswith("/v2/jettons/"):
            return httpx.Response(200, json=json.loads((FIX / "tonapi_jetton.json").read_text()))
        if host == "api.ston.fi" and path.startswith("/v1/assets/"):
            addr = path.rsplit("/", 1)[1]
            assets = json.loads((FIX / "stonfi_assets.json").read_text())
            return httpx.Response(200, json={"asset": assets[addr]}) if addr in assets \
                else httpx.Response(404, json={"error": "not found"})
        if host == "api.ston.fi" and path.startswith("/v1/pools/by_market/"):
            return httpx.Response(200, json=json.loads((FIX / "stonfi_pools.json").read_text()))
        if host == "api.dedust.io" and path == "/v2/pools":
            return httpx.Response(200, json=json.loads((FIX / "dedust_pools.json").read_text()))
        if host == "api.dedust.io" and path == "/v2/assets":
            return httpx.Response(200, json=json.loads((FIX / "dedust_assets.json").read_text()))
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))
