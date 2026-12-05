"""Telegram's own gift resale market (official MTProto) as a MarketAdapter.

Buying/listing native gifts has richer options (Stars or TON), so the module exposes dedicated
money actions (`buy_gift`, `list_gift`, `unlist_gift`); this adapter delegates to the same
GiftsService so the analytics see Telegram like any other market.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from earncore import Money

from earnmod_telegram_nft.gifts import GiftsService, unique_to_listing
from earnmod_telegram_nft.markets.base import Listing, MarketAdapter


class TelegramMarket(MarketAdapter):
    name = "telegram"
    currency = "STARS"
    official = True
    implemented = frozenset({"list_listings", "floor", "get_listing", "buy", "list_for_sale", "cancel"})

    def __init__(self, gifts: GiftsService):
        self.gifts = gifts

    async def available(self) -> tuple[bool, str]:
        if not self.gifts.acc.logged_in:
            return False, "not logged in to Telegram"
        return True, ""

    async def list_listings(self, collection: str, model: str | None = None,
                            backdrop: str | None = None, symbol: str | None = None,
                            limit: int = 20, max_price: Decimal | None = None) -> list[Listing]:
        res, _ = await self.gifts.resale(collection, model, backdrop, symbol, limit=limit)
        if max_price is not None:
            res = [r for r in res if r.price <= max_price]
        return res

    async def get_listing(self, item_id: str) -> Listing | None:
        return unique_to_listing(await self.gifts.unique(item_id))

    async def buy(self, item_id: str, max_price: Decimal, currency: str = "STARS") -> dict[str, Any]:
        return await self.gifts.buy(item_id, currency, max_price)

    async def list_for_sale(self, item_id: str, price: Decimal, currency: str = "STARS") -> dict[str, Any]:
        return await self.gifts.set_price(item_id, price, currency)

    async def cancel(self, item_id: str) -> dict[str, Any]:
        return await self.gifts.set_price(item_id, None)

    async def balances(self) -> list[Money]:
        if not self.gifts.acc.logged_in:
            return []
        return [Money(amount=v, currency=k) for k, v in (await self.gifts.balances()).items()]
