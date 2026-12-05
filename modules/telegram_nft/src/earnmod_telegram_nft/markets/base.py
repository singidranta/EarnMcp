"""Common interface for gift / NFT markets.

Every market (Telegram's native resale, Portals, Getgems, Tonnel, MRKT) is one adapter.
Unofficial APIs live only inside their adapter: an adapter that breaks raises, the module
catches it per market, and the rest keeps working.

Money-moving methods (`buy`, `list_for_sale`, `cancel`) are called ONLY from money-action
handlers registered with the guard.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from earncore import Money

from earnmod_telegram_nft.util import MarketUnsupported, fmt


@dataclass
class Listing:
    market: str
    item_id: str  # what this market's buy() takes
    collection: str  # human collection name, e.g. "Plush Pepe"
    price: Decimal
    currency: str  # STARS / TON
    num: int | None = None
    slug: str | None = None  # Telegram slug "PlushPepe-123" when known
    model: str | None = None
    backdrop: str | None = None
    symbol: str | None = None
    seller: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """Market-independent identity of the item (same gift on two markets -> same key)."""
        if self.slug:
            return self.slug.lower()
        if self.num is not None:
            return f"{norm_name(self.collection)}-{self.num}"
        return f"{self.market}:{self.item_id}"

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["price"] = fmt(self.price)
        d["key"] = self.key
        return {k: v for k, v in d.items() if v not in (None, {}, "")}


def norm_name(name: str) -> str:
    """'Plush Pepe' / "Durov's Cap" / 'plushpepe' -> 'plushpepe'."""
    return "".join(ch for ch in name.lower() if ch.isalnum())


def match_attr(value: str | None, wanted: str | None) -> bool:
    if not wanted:
        return True
    return value is not None and norm_name(value) == norm_name(wanted)


class RateLimiter:
    """At most one request per `min_interval` seconds (per adapter)."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        if self.min_interval <= 0:
            return
        async with self._lock:
            delta = time.monotonic() - self._last
            if delta < self.min_interval:
                await asyncio.sleep(self.min_interval - delta)
            self._last = time.monotonic()


class MarketAdapter(ABC):
    name: str = ""
    currency: str = "TON"  # main settlement currency
    official: bool = False  # official API (Telegram MTProto, Getgems public API) or reverse-engineered
    implemented: frozenset[str] = frozenset()  # which of the operations below really work

    @abstractmethod
    async def available(self) -> tuple[bool, str]:
        """(usable now?, reason if not) - e.g. not logged in, no API key."""

    async def list_listings(self, collection: str, model: str | None = None,
                            backdrop: str | None = None, symbol: str | None = None,
                            limit: int = 20, max_price: Decimal | None = None) -> list[Listing]:
        """Cheapest listings first."""
        raise MarketUnsupported(f"{self.name}: list_listings is not implemented")

    async def floor(self, collection: str, model: str | None = None, backdrop: str | None = None,
                    symbol: str | None = None) -> Listing | None:
        res = await self.list_listings(collection, model, backdrop, symbol, limit=1)
        return res[0] if res else None

    async def get_listing(self, item_id: str) -> Listing | None:
        """Current state of one listing (None if not for sale)."""
        raise MarketUnsupported(f"{self.name}: get_listing is not implemented")

    async def buy(self, item_id: str, max_price: Decimal) -> dict[str, Any]:
        """Buy at most for max_price. Returns {"paid": Decimal, "currency": str, ...}."""
        raise MarketUnsupported(f"{self.name}: buy is not implemented")

    async def list_for_sale(self, item_id: str, price: Decimal) -> dict[str, Any]:
        raise MarketUnsupported(f"{self.name}: list_for_sale is not implemented")

    async def cancel(self, item_id: str) -> dict[str, Any]:
        raise MarketUnsupported(f"{self.name}: cancel is not implemented")

    async def balances(self) -> list[Money]:
        return []

    async def close(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        ok, why = await self.available()
        d: dict[str, Any] = {"market": self.name, "available": ok, "currency": self.currency,
                             "official_api": self.official, "implemented": sorted(self.implemented)}
        if why:
            d["reason"] = why
        return d
