"""Portals (@portals Mini App, portals-market.com) - UNOFFICIAL, reverse-engineered API.

Endpoints and payloads follow the open-source clients `portalsmp` / `aportalsmp`
(github.com/bleach-hub/portalsmp, MIT). Auth: `Authorization: tma <initData>` where initData
comes from messages.requestAppWebView(bot=@portals, app short name "market") made by our
userbot. Prices are in TON and settle from the user's internal Portals balance (deposit TON
in the Mini App first).

Verified operations: search listings, collection floors, buy, list for sale (also used to
change the price), balance. NOT verified: unlisting (no public client implements it), so
`cancel` raises MarketUnsupported. Portals sits behind Cloudflare; plain httpx may be blocked
on some networks - then every call fails cleanly with a MarketError.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus

import httpx

from earncore import Money

from earnmod_telegram_nft.markets.base import Listing, MarketAdapter, RateLimiter
from earnmod_telegram_nft.util import MarketError, MarketUnsupported, dec, fmt

API_URL = "https://portals-market.com/api/"
BOT, APP = "portals", "market"
HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://portals-market.com",
    "Referer": "https://portals-market.com/",
    "User-Agent": ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/137.0 Mobile Safari/537.36"),
}

AuthProvider = Callable[[], Awaitable[str]]  # returns raw initData


def cap(text: str) -> str:
    """Portals expects Title Case names ('plush pepe' -> 'Plush Pepe')."""
    for word in re.findall(r"\w+(?:'\w+)?", text):
        text = text.replace(word, word[0].upper() + word[1:], 1)
    return text


def slug_of(name: str, num: Any) -> str | None:
    if num in (None, ""):
        return None
    return re.sub(r"[^A-Za-z0-9]", "", name) + f"-{num}"


def parse_nft(d: dict[str, Any]) -> Listing:
    attrs = {a.get("type"): a for a in d.get("attributes") or []}

    def val(t: str) -> str | None:
        return (attrs.get(t) or {}).get("value")

    num = d.get("external_collection_number")
    extra = {"floor_price": d.get("floor_price"), "status": d.get("status"),
             "unlocks_at": d.get("unlocks_at"), "tg_id": d.get("tg_id"),
             "model_rarity_permille": (attrs.get("model") or {}).get("rarity_per_mille")}
    return Listing(market="portals", item_id=str(d["id"]), collection=d.get("name") or "",
                   price=dec(d["price"]) if d.get("price") not in (None, "") else Decimal(0),
                   currency="TON", num=int(num) if num not in (None, "") else None,
                   slug=slug_of(d.get("name") or "", num), model=val("model"),
                   backdrop=val("backdrop"), symbol=val("symbol"),
                   extra={k: v for k, v in extra.items() if v is not None})


class PortalsMarket(MarketAdapter):
    name = "portals"
    currency = "TON"
    official = False
    implemented = frozenset({"list_listings", "floor", "buy", "list_for_sale"})

    def __init__(self, auth: AuthProvider | None, is_ready: Callable[[], bool],
                 transport: httpx.AsyncBaseTransport | None = None, min_interval: float = 1.0,
                 drop_auth: Callable[[], None] | None = None):
        self._auth = auth
        self._ready = is_ready
        self._drop_auth = drop_auth
        self._http = httpx.AsyncClient(base_url=API_URL, headers=HEADERS, timeout=20,
                                       transport=transport)
        self._rl = RateLimiter(min_interval)

    async def available(self) -> tuple[bool, str]:
        if self._auth is None or not self._ready():
            return False, "needs the Telegram login (auth is Mini App initData from your account)"
        return True, ""

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        ok, why = await self.available()
        if not ok:
            raise MarketError(f"portals: {why}")
        assert self._auth is not None
        for attempt in range(2):
            await self._rl.wait()
            headers = {"Authorization": f"tma {await self._auth()}"}
            r = await self._http.request(method, path, headers=headers, **kw)
            if r.status_code in (401, 403) and attempt == 0 and self._drop_auth:
                self._drop_auth()  # initData expired: request a fresh one once
                continue
            if r.status_code == 204:
                return None
            if r.status_code != 200:
                raise MarketError(f"portals {method} {path.split('?')[0]}: HTTP {r.status_code} "
                                  f"{r.text[:200]}")
            try:
                return r.json()
            except ValueError as e:
                raise MarketError("portals answered non-JSON (Cloudflare challenge?)") from e
        raise MarketError("portals: auth rejected")

    async def list_listings(self, collection: str, model: str | None = None,
                            backdrop: str | None = None, symbol: str | None = None,
                            limit: int = 20, max_price: Decimal | None = None) -> list[Listing]:
        out: list[Listing] = []
        offset = 0
        while len(out) < limit:
            page = min(20, limit - len(out))
            q = f"nfts/search?offset={offset}&limit={page}&sort_by=price+asc&status=listed"
            q += f"&filter_by_collections={quote_plus(cap(collection))}"
            for key, v in (("models", model), ("backdrops", backdrop), ("symbols", symbol)):
                if v:
                    q += f"&filter_by_{key}={quote_plus(cap(v))}"
            if max_price is not None:
                q += f"&min_price=0&max_price={fmt(max_price)}"
            data = await self._req("GET", q)
            rows = (data or {}).get("results") or []
            out += [parse_nft(r) for r in rows if r.get("price") not in (None, "")]
            if len(rows) < page:
                break
            offset += page
        out.sort(key=lambda lst: lst.price)
        return out[:limit]

    async def collection_floors(self) -> dict[str, Decimal]:
        """{short_name: floor TON} for every collection Portals knows."""
        data = await self._req("GET", "collections/floors")
        return {k: dec(v) for k, v in ((data or {}).get("floorPrices") or {}).items() if v}

    async def floor(self, collection: str, model: str | None = None, backdrop: str | None = None,
                    symbol: str | None = None) -> Listing | None:
        res = await self.list_listings(collection, model, backdrop, symbol, limit=1)
        return res[0] if res else None

    async def buy(self, item_id: str, max_price: Decimal) -> dict[str, Any]:
        # Portals buys at the listed price sent in the request; a changed price is rejected.
        payload = {"nft_details": [{"id": item_id, "price": fmt(max_price)}]}
        res = await self._req("POST", "nfts", json=payload)
        return {"bought": item_id, "paid": max_price, "currency": "TON", "response": res}

    async def list_for_sale(self, item_id: str, price: Decimal) -> dict[str, Any]:
        payload = {"nft_prices": [{"nft_id": item_id, "price": fmt(price)}]}
        res = await self._req("POST", "nfts/bulk-list", json=payload)
        failed = (res or {}).get("failed_nfts") if isinstance(res, dict) else None
        if failed:
            raise MarketError(f"portals refused listing: {failed}")
        return {"listed": item_id, "price": fmt(price), "currency": "TON"}

    async def cancel(self, item_id: str) -> dict[str, Any]:
        raise MarketUnsupported("portals: unlisting is not in any verified public client; "
                                "unlist in the @portals Mini App, or re-list at a new price")

    async def balances(self) -> list[Money]:
        ok, _ = await self.available()
        if not ok:
            return []
        data = await self._req("GET", "users/wallets/")
        if not isinstance(data, dict) or data.get("balance") is None:
            return []
        return [Money(amount=dec(data["balance"]), currency="TON")]

    async def close(self) -> None:
        await self._http.aclose()

