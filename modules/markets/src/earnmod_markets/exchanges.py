"""ccxt (async) clients: public data clients and optional keyed trading clients.

Keys are read from secrets only when a keyed client is first needed and are passed straight
into the ccxt client config. They are never returned, logged or stored.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

ClientFactory = Callable[[str, dict[str, Any]], Any]
SecretFn = Callable[[str], str | None]

DEFAULT_TAKER = 0.001
DEFAULT_MAKER = 0.001


def default_factory(exchange_id: str, cfg: dict[str, Any]) -> Any:
    import ccxt.async_support as ccxt_async

    if exchange_id not in ccxt_async.exchanges:
        raise ValueError(f"unknown exchange {exchange_id!r} (not in ccxt)")
    return getattr(ccxt_async, exchange_id)(cfg)


def perp_symbol(symbol: str) -> str:
    """'BTC/USDT' -> 'BTC/USDT:USDT' (linear perpetual in ccxt notation)."""
    if ":" in symbol:
        return symbol
    base, quote = symbol.split("/")
    return f"{base}/{quote}:{quote}"


def spot_symbol(symbol: str) -> str:
    return symbol.split(":")[0]


def split_symbol(symbol: str) -> tuple[str, str]:
    base, quote = spot_symbol(symbol).split("/")
    return base.upper(), quote.upper()


class ExchangeHub:
    def __init__(self, exchanges: list[str], factory: ClientFactory | None = None,
                 secret: SecretFn | None = None, fees: dict[str, dict[str, float]] | None = None,
                 sandbox: list[str] | None = None, timeout_ms: int = 15000):
        self.exchanges = [e.lower() for e in exchanges]
        self._factory = factory or default_factory
        self._secret = secret or (lambda k: None)
        self._fees = {k.lower(): v for k, v in (fees or {}).items()}
        self._sandbox = {e.lower() for e in (sandbox or [])}
        self._timeout = timeout_ms
        self._public: dict[str, Any] = {}
        self._private: dict[str, Any] = {}
        self._markets_loaded: set[int] = set()
        self._locks: dict[int, asyncio.Lock] = {}
        self.last_ok: dict[str, float] = {}
        self.last_error: dict[str, str] = {}

    # clients ------------------------------------------------------------------
    def check(self, exchange: str) -> str:
        ex = (exchange or "").lower()
        if ex not in self.exchanges:
            raise ValueError(f"exchange {exchange!r} is not configured; configured: {self.exchanges}")
        return ex

    def _make(self, ex: str, extra: dict[str, Any]) -> Any:
        cfg = {"enableRateLimit": True, "timeout": self._timeout, **extra}
        client = self._factory(ex, cfg)
        if ex in self._sandbox and hasattr(client, "set_sandbox_mode"):
            client.set_sandbox_mode(True)
        return client

    def public(self, exchange: str) -> Any:
        ex = self.check(exchange)
        if ex not in self._public:
            self._public[ex] = self._make(ex, {})
        return self._public[ex]

    def key_names(self, exchange: str) -> tuple[str, str, str]:
        p = f"MARKETS_{exchange.upper()}"
        return f"{p}_KEY", f"{p}_SECRET", f"{p}_PASSWORD"

    def has_keys(self, exchange: str) -> bool:
        k, s, _ = self.key_names(exchange.lower())
        return bool(self._secret(k)) and bool(self._secret(s))

    def private(self, exchange: str) -> Any:
        ex = self.check(exchange)
        if ex not in self._private:
            k, s, pw = self.key_names(ex)
            key, sec = self._secret(k), self._secret(s)
            if not key or not sec:
                raise PermissionError(f"no API keys for {ex}: set {k} and {s} in .env "
                                      "(keys WITHOUT withdrawal permission)")
            extra: dict[str, Any] = {"apiKey": key, "secret": sec}
            password = self._secret(pw)
            if password:
                extra["password"] = password
            self._private[ex] = self._make(ex, extra)
        return self._private[ex]

    async def close(self) -> None:
        for c in [*self._public.values(), *self._private.values()]:
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass
        self._public.clear()
        self._private.clear()
        self._markets_loaded.clear()

    # helpers --------------------------------------------------------------------
    async def call(self, exchange: str, method: str, *args: Any, private: bool = False, **kw: Any) -> Any:
        client = self.private(exchange) if private else self.public(exchange)
        await self.ensure_markets(client)
        try:
            res = await getattr(client, method)(*args, **kw)
        except Exception as e:
            self.last_error[exchange.lower()] = f"{type(e).__name__}: {str(e)[:200]}"
            raise
        self.last_ok[exchange.lower()] = time.time()
        return res

    async def ensure_markets(self, client: Any) -> None:
        cid = id(client)
        if cid in self._markets_loaded:
            return
        lock = self._locks.setdefault(cid, asyncio.Lock())
        async with lock:
            if cid not in self._markets_loaded:
                await client.load_markets()
                self._markets_loaded.add(cid)

    async def market(self, exchange: str, symbol: str) -> dict[str, Any]:
        client = self.public(exchange)
        await self.ensure_markets(client)
        m = (client.markets or {}).get(symbol)
        if m is None:
            raise ValueError(f"{symbol} is not listed on {exchange}")
        return m

    async def fee(self, exchange: str, symbol: str | None = None, kind: str = "taker") -> float:
        ex = self.check(exchange)
        override = self._fees.get(ex, {}).get(kind)
        if override is not None:
            return float(override)
        if symbol:
            try:
                m = await self.market(ex, symbol)
                if m.get(kind) is not None:
                    return float(m[kind])
            except Exception:  # noqa: BLE001
                pass
        return DEFAULT_TAKER if kind == "taker" else DEFAULT_MAKER
