"""Getgems public API (official REST, https://api.getgems.io/public-api, OpenAPI at
/public-api/docs.json). Needs an API key (`Authorization: <key>`, get it at
https://getgems.io/public-api via TON Connect). Rate limit: 400 requests / 5 min per IP.

(Getgems' old GraphQL endpoint is internal and undocumented; the public REST API replaced it
for third parties, so this adapter uses REST.)

Money operations ask Getgems to *prepare* a transaction (buy-fix-price, put-on-sale-fix-price,
cancel-fix-price) and sign it locally with our TON wallet after checking where the TON goes
and that the total stays within the allowed amount.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Callable

import httpx

from earnmod_telegram_nft.markets.base import Listing, MarketAdapter, RateLimiter, match_attr, norm_name
from earnmod_telegram_nft.ton import TonWalletService, tx_total_nano
from earnmod_telegram_nft.util import MarketError, dec, fmt, nano_to_ton, ton_to_nano

MAINNET = "https://api.getgems.io/public-api/"
TESTNET = "https://api.testnet.getgems.io/public-api/"
ADDR_RE = re.compile(r"^(?:[EUk0][Qf][A-Za-z0-9_-]{46}|-?\d:[0-9a-fA-F]{64})$")
TRAITS = {"model": ("model",), "backdrop": ("backdrop", "background"), "symbol": ("symbol", "pattern")}


def is_address(s: str) -> bool:
    return bool(ADDR_RE.match(s.strip()))


def amount_ton(v: Any) -> Decimal:
    """Getgems amounts are nanoTON integers as strings; tolerate decimal TON."""
    s = str(v)
    return dec(s) if "." in s else nano_to_ton(int(s))


def _trait(attrs: list[dict[str, Any]], kind: str) -> str | None:
    for a in attrs or []:
        if str(a.get("traitType", "")).lower() in TRAITS[kind]:
            return a.get("value")
    return None


def parse_item(d: dict[str, Any], collection_name: str | None = None) -> dict[str, Any]:
    sale = d.get("sale") or {}
    name = d.get("name") or ""
    m = re.search(r"#\s*(\d+)", name)
    out: dict[str, Any] = {
        "address": d.get("address"), "name": name,
        "collection": (d.get("collection") or {}).get("name") or collection_name,
        "collection_address": d.get("collectionAddress"), "owner": d.get("actualOwnerAddress") or d.get("ownerAddress"),
        "num": int(m.group(1)) if m else None,
        "model": _trait(d.get("attributes"), "model"),
        "backdrop": _trait(d.get("attributes"), "backdrop"),
        "symbol": _trait(d.get("attributes"), "symbol"),
        "attributes": {a.get("traitType"): a.get("value") for a in d.get("attributes") or []},
        "sale_type": sale.get("type"),
    }
    if sale.get("type") == "FixPriceSale":
        out.update(price=amount_ton(sale["fullPrice"]), currency=sale.get("currency", "TON"),
                   marketplace_fee=amount_ton(sale.get("marketplaceFee") or 0),
                   royalty=amount_ton(sale.get("royaltyAmount") or 0), sale_version=sale.get("version"),
                   contract_type=sale.get("contractType"))
    return out


def item_to_listing(it: dict[str, Any]) -> Listing | None:
    if it.get("sale_type") != "FixPriceSale" or it.get("currency") != "TON":
        return None
    coll = it.get("collection") or ""
    slug = re.sub(r"[^A-Za-z0-9]", "", coll) + f"-{it['num']}" if it.get("num") is not None and coll else None
    price = it["price"]
    fee_pct = (it["marketplace_fee"] + it["royalty"]) / price * 100 if price else None
    return Listing(market="getgems", item_id=it["address"], collection=coll, price=price, currency="TON",
                   num=it.get("num"), slug=slug, model=it.get("model"), backdrop=it.get("backdrop"),
                   symbol=it.get("symbol"), seller=it.get("owner"),
                   extra={"seller_fees_pct": fmt(fee_pct.quantize(Decimal("0.01"))) if fee_pct is not None else None,
                          "name": it.get("name")})


class GetgemsClient:
    def __init__(self, api_key: Callable[[], str | None], testnet: bool = False,
                 transport: httpx.AsyncBaseTransport | None = None, min_interval: float = 0.8):
        self._key = api_key
        self._http = httpx.AsyncClient(base_url=TESTNET if testnet else MAINNET, timeout=20,
                                       transport=transport, headers={"Accept": "application/json"})
        self._rl = RateLimiter(min_interval)

    def configured(self) -> bool:
        return bool(self._key())

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        key = self._key()
        if not key:
            raise MarketError("Getgems API key missing: set TELEGRAM_NFT_GETGEMS_API_KEY "
                              "(get one at https://getgems.io/public-api)")
        await self._rl.wait()
        r = await self._http.request(method, path, headers={"Authorization": key}, **kw)
        try:
            data = r.json()
        except ValueError as e:
            raise MarketError(f"getgems {path.split('?')[0]}: HTTP {r.status_code} non-JSON "
                              f"(rate limited?)") from e
        if r.status_code != 200 or not data.get("success", False):
            msg = data.get("errors") or data.get("message") or data
            raise MarketError(f"getgems {path.split('?')[0]}: HTTP {r.status_code}: {str(msg)[:300]}")
        return data.get("response")

    async def collection(self, address: str) -> dict[str, Any]:
        return await self._req("GET", f"v1/collection/basic-info/{address}")

    async def stats(self, address: str) -> dict[str, Any]:
        return await self._req("GET", f"v1/collection/stats/{address}")

    async def attributes(self, address: str) -> list[dict[str, Any]]:
        res = await self._req("GET", f"v1/collection/attributes/{address}")
        return (res or {}).get("attributes") or []

    async def on_sale(self, address: str, limit: int = 100, after: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if after:
            params["after"] = after
        return await self._req("GET", f"v1/nfts/on-sale/{address}", params=params)

    async def nft(self, address: str) -> dict[str, Any]:
        return await self._req("GET", f"v1/nft/{address}")

    async def gift_collections(self, limit: int = 100) -> list[dict[str, Any]]:
        res = await self._req("GET", "v1/gifts/collections", params={"limit": limit})
        return (res or {}).get("items") or []

    # transaction builders (no money moves until the wallet signs) -------------
    async def buy_tx(self, nft: str, version: str) -> dict[str, Any]:
        return await self._req("POST", f"v1/nfts/buy-fix-price/{nft}", json={"version": version})

    async def put_on_sale_tx(self, nft: str, owner: str, price: Decimal) -> dict[str, Any]:
        return await self._req("POST", f"v1/nfts/put-on-sale-fix-price/{nft}", json={
            "ownerAddress": owner, "fullPrice": str(ton_to_nano(price)), "currency": "TON"})

    async def cancel_tx(self, nft: str) -> dict[str, Any]:
        return await self._req("POST", f"v1/nfts/cancel-fix-price/{nft}", json={})

    async def close(self) -> None:
        await self._http.aclose()


class GetgemsMarket(MarketAdapter):
    name = "getgems"
    currency = "TON"
    official = True
    implemented = frozenset({"list_listings", "floor", "get_listing", "buy", "list_for_sale", "cancel"})

    def __init__(self, client: GetgemsClient, wallet: TonWalletService,
                 collections: dict[str, str] | None = None, max_pages: int = 3,
                 gas_allowance: Decimal = Decimal("0.25")):
        self.gg = client
        self.wallet = wallet
        self.collections = {norm_name(k): v for k, v in (collections or {}).items()}
        self.names = {v: k for k, v in (collections or {}).items()}
        self.max_pages = max_pages
        self.gas_allowance = gas_allowance

    async def available(self) -> tuple[bool, str]:
        if not self.gg.configured():
            return False, "no Getgems API key (TELEGRAM_NFT_GETGEMS_API_KEY)"
        return True, ""

    def resolve(self, collection: str) -> str:
        if is_address(collection):
            return collection.strip()
        addr = self.collections.get(norm_name(collection))
        if not addr:
            raise LookupError(f"no Getgems address for {collection!r}: pass the collection address "
                              f"or add it to [modules.telegram_nft.getgems_collections]")
        return addr

    async def list_listings(self, collection: str, model: str | None = None,
                            backdrop: str | None = None, symbol: str | None = None,
                            limit: int = 20, max_price: Decimal | None = None) -> list[Listing]:
        addr = self.resolve(collection)
        name = self.names.get(addr) or (collection if not is_address(collection) else None)
        out: list[Listing] = []
        after = None
        for _ in range(self.max_pages):
            page = await self.gg.on_sale(addr, limit=100, after=after)
            for d in (page or {}).get("items") or []:
                lst = item_to_listing(parse_item(d, name))
                if lst is None or not (match_attr(lst.model, model) and match_attr(lst.backdrop, backdrop)
                                       and match_attr(lst.symbol, symbol)):
                    continue
                if max_price is not None and lst.price > max_price:
                    continue
                out.append(lst)
            after = (page or {}).get("cursor")
            if not after:
                break
        out.sort(key=lambda lst: lst.price)
        return out[:limit]

    async def floor(self, collection: str, model: str | None = None, backdrop: str | None = None,
                    symbol: str | None = None) -> Listing | None:
        if not (model or backdrop or symbol):
            addr = self.resolve(collection)
            st = await self.gg.stats(addr)
            fp = (st or {}).get("floorPriceNano") or (st or {}).get("floorPrice")
            if fp is None:
                return None
            price = nano_to_ton(int(fp)) if (st or {}).get("floorPriceNano") else dec(fp)
            return Listing(market="getgems", item_id=addr, collection=self.names.get(addr) or collection,
                           price=price, currency="TON", extra={"collection_floor": True})
        return await super().floor(collection, model, backdrop, symbol)

    async def get_listing(self, item_id: str) -> Listing | None:
        return item_to_listing(parse_item(await self.gg.nft(item_id)))

    async def buy(self, item_id: str, max_price: Decimal) -> dict[str, Any]:
        it = parse_item(await self.gg.nft(item_id))
        if it.get("sale_type") != "FixPriceSale" or it.get("currency") != "TON":
            raise MarketError(f"{item_id} is not on a TON fixed-price sale")
        if it.get("owner") and same_owner(it["owner"], self.wallet):
            raise MarketError("this NFT is yours; buying it would be wash trading")
        price: Decimal = it["price"]
        if price > max_price:
            raise MarketError(f"price is {fmt(price)} TON > max {fmt(max_price)}")
        tx = await self.gg.buy_tx(item_id, it["sale_version"])
        msgs = (tx or {}).get("list") or []
        sent = await self.wallet.send(msgs, max_total=price + self.gas_allowance,
                                      expected_from=(tx or {}).get("from"))
        return {"bought": item_id, "paid": price, "currency": "TON",
                "gas": nano_to_ton(tx_total_nano(msgs)) - price, **sent}

    async def list_for_sale(self, item_id: str, price: Decimal) -> dict[str, Any]:
        tx = await self.gg.put_on_sale_tx(item_id, self.wallet.address(), price)
        msgs = (tx or {}).get("list") or []
        sent = await self.wallet.send(msgs, max_total=self.gas_allowance,
                                      expected_from=(tx or {}).get("from"))
        return {"listed": item_id, "price": fmt(price), "currency": "TON",
                "gas": nano_to_ton(tx_total_nano(msgs)), **sent}

    async def cancel(self, item_id: str) -> dict[str, Any]:
        tx = await self.gg.cancel_tx(item_id)
        msgs = (tx or {}).get("list") or []
        sent = await self.wallet.send(msgs, max_total=self.gas_allowance,
                                      expected_from=(tx or {}).get("from"))
        return {"unlisted": item_id, "gas": nano_to_ton(tx_total_nano(msgs)), **sent}

    async def close(self) -> None:
        await self.gg.close()


def same_owner(owner: str, wallet: TonWalletService) -> bool:
    from earnmod_telegram_nft.ton import same_address

    if not wallet.configured():
        return False
    try:
        return same_address(owner, wallet.address())
    except Exception:  # noqa: BLE001
        return False
