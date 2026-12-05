"""Telegram Gifts over MTProto (Telethon raw TL, layer 233).

Read: payments.getStarGifts (collections + floor `resell_min_stars`), payments.getResaleStarGifts
(resale market, filter by model/backdrop/symbol, sort by price), payments.getUniqueStarGift,
payments.getSavedStarGifts / getSavedStarGift (own inventory), payments.getStarsStatus.
Money (only from money-action handlers): payments.getPaymentForm + payments.sendStarsForm with
inputInvoiceStarGiftResale (buy), payments.updateStarGiftPrice (list / unlist),
payments.transferStarGift or inputInvoiceStarGiftTransfer (transfer).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from telethon.tl import functions, types

from earnmod_telegram_nft.account import TelegramAccount
from earnmod_telegram_nft.markets.base import Listing, norm_name
from earnmod_telegram_nft.util import MarketError, dec, fmt, nano_to_ton, ton_to_nano

P = functions.payments

# app-config keys: seller earnings per 1000 (tdlib: gift_resale_{star,ton}_earnings_per_mille)
APP_CONFIG_EARNINGS = {"STARS": "stars_stargift_resale_commission_permille",
                       "TON": "ton_stargift_resale_commission_permille"}


def _ts(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat()
    return datetime.fromtimestamp(int(v), timezone.utc).isoformat()


def _rarity(r: Any) -> str | None:
    if r is None:
        return None
    if isinstance(r, types.StarGiftAttributeRarity):
        return f"{r.permille / 10:g}%"
    return type(r).__name__.replace("StarGiftAttributeRarity", "").lower() or None


def parse_attributes(attrs: list[Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for a in attrs or []:
        if isinstance(a, types.StarGiftAttributeModel):
            out.update(model=a.name, model_rarity=_rarity(getattr(a, "rarity", None)),
                       model_id=getattr(a.document, "id", None))
        elif isinstance(a, types.StarGiftAttributeBackdrop):
            out.update(backdrop=a.name, backdrop_rarity=_rarity(getattr(a, "rarity", None)),
                       backdrop_id=a.backdrop_id)
        elif isinstance(a, types.StarGiftAttributePattern):
            out.update(symbol=a.name, symbol_rarity=_rarity(getattr(a, "rarity", None)),
                       symbol_id=getattr(a.document, "id", None))
    return out


def parse_prices(resell_amount: list[Any] | None) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for a in resell_amount or []:
        if isinstance(a, types.StarsTonAmount):
            out["TON"] = nano_to_ton(a.amount)
        elif isinstance(a, types.StarsAmount):
            out["STARS"] = Decimal(a.amount) + Decimal(a.nanos or 0) / Decimal(10**9)
    return out


def _peer_id(p: Any) -> int | None:
    for attr in ("user_id", "channel_id", "chat_id"):
        if p is not None and hasattr(p, attr):
            return getattr(p, attr)
    return None


def parse_unique(g: Any) -> dict[str, Any]:
    prices = parse_prices(getattr(g, "resell_amount", None))
    d: dict[str, Any] = {
        "slug": g.slug, "collection": g.title, "num": g.num, "gift_id": g.gift_id, "id": g.id,
        **parse_attributes(g.attributes),
        "for_sale": bool(prices),
        "price_stars": fmt(prices.get("STARS")), "price_ton": fmt(prices.get("TON")),
        "ton_only": bool(getattr(g, "resale_ton_only", False)),
        "owner_id": _peer_id(getattr(g, "owner_id", None)),
        "owner_name": getattr(g, "owner_name", None),
        "on_chain_address": getattr(g, "gift_address", None),
        "issued": f"{g.availability_issued}/{g.availability_total}",
    }
    if getattr(g, "value_usd_amount", None):
        d["telegram_value_usd"] = fmt(Decimal(g.value_usd_amount) / 100)
    return {k: v for k, v in d.items() if v is not None}


def unique_to_listing(g: Any) -> Listing | None:
    prices = parse_prices(getattr(g, "resell_amount", None))
    if not prices:
        return None
    a = parse_attributes(g.attributes)
    ton_only = bool(getattr(g, "resale_ton_only", False))
    cur = "TON" if ton_only or "STARS" not in prices else "STARS"
    extra = {"gift_id": g.gift_id, "ton_only": ton_only,
             "price_stars": fmt(prices.get("STARS")), "price_ton": fmt(prices.get("TON")),
             "model_rarity": a.get("model_rarity"), "backdrop_rarity": a.get("backdrop_rarity"),
             "symbol_rarity": a.get("symbol_rarity")}
    return Listing(market="telegram", item_id=g.slug, collection=g.title, price=prices[cur],
                   currency=cur, num=g.num, slug=g.slug, model=a.get("model"),
                   backdrop=a.get("backdrop"), symbol=a.get("symbol"),
                   seller=str(_peer_id(getattr(g, "owner_id", None)) or "") or None,
                   extra={k: v for k, v in extra.items() if v is not None})


def parse_saved(sg: Any) -> dict[str, Any]:
    g = sg.gift
    if isinstance(g, types.StarGiftUnique):
        d = {"unique": True, **parse_unique(g)}
    else:
        d = {"unique": False, "gift_id": g.id, "collection": getattr(g, "title", None),
             "stars": g.stars, "limited": bool(getattr(g, "limited", False))}
    d.update({
        "msg_id": sg.msg_id, "saved_id": sg.saved_id, "date": _ts(sg.date),
        "convert_stars": sg.convert_stars, "can_upgrade": bool(sg.can_upgrade),
        "upgrade_stars": sg.upgrade_stars, "transfer_stars": sg.transfer_stars,
        "can_transfer_at": _ts(sg.can_transfer_at), "can_resell_at": _ts(sg.can_resell_at),
        "can_export_at": _ts(sg.can_export_at), "hidden": bool(sg.unsaved),
    })
    return {k: v for k, v in d.items() if v not in (None, False) or k in ("unique",)}


def invoice_total(invoice: Any) -> tuple[Decimal, str]:
    """Total of a payment form invoice in our currency units (XTR -> STARS, TON nano -> TON)."""
    total = sum(int(p.amount) for p in invoice.prices)
    if invoice.currency.upper() == "TON":
        return nano_to_ton(total), "TON"
    return Decimal(total), "STARS"


class GiftsService:
    def __init__(self, account: TelegramAccount, cache_ttl: float = 600):
        self.acc = account
        self.cache_ttl = cache_ttl
        self._collections: tuple[float, list[Any]] | None = None
        self._attrs: dict[int, tuple[float, list[Any]]] = {}

    # catalogue -------------------------------------------------------------
    async def _gift_types(self, refresh: bool = False) -> list[Any]:
        if refresh or self._collections is None or time.time() - self._collections[0] > self.cache_ttl:
            res = await self.acc.invoke(P.GetStarGiftsRequest(hash=0))
            gifts = [g for g in getattr(res, "gifts", []) if isinstance(g, types.StarGift)]
            self._collections = (time.time(), gifts)
        return self._collections[1]

    async def collections(self, only_resale: bool = True, refresh: bool = False) -> list[dict[str, Any]]:
        out = []
        for g in await self._gift_types(refresh):
            if only_resale and not g.availability_resale:
                continue
            out.append({k: v for k, v in {
                "gift_id": g.id, "collection": g.title, "on_resale": g.availability_resale,
                "floor_stars": g.resell_min_stars, "total": g.availability_total,
                "original_price_stars": g.stars, "sold_out": bool(g.sold_out)}.items()
                if v is not None})
        out.sort(key=lambda d: -(d.get("on_resale") or 0))
        return out

    async def gift_type(self, collection: str | int) -> Any:
        gifts = await self._gift_types()
        if isinstance(collection, int) or str(collection).isdigit():
            for g in gifts:
                if g.id == int(collection):
                    return g
        want = norm_name(str(collection))
        for g in gifts:
            if g.title and norm_name(g.title) == want:
                return g
        names = sorted(g.title for g in gifts if g.title and g.availability_resale)
        close = [n for n in names if want[:4] in norm_name(n)][:10]
        raise LookupError(f"unknown gift collection {collection!r}; similar: {close or names[:15]}")

    async def _attributes(self, gift_id: int) -> list[Any]:
        hit = self._attrs.get(gift_id)
        if hit and time.time() - hit[0] < self.cache_ttl * 6:
            return hit[1]
        res = await self.acc.invoke(P.GetResaleStarGiftsRequest(
            gift_id=gift_id, offset="", limit=1, attributes_hash=0, sort_by_price=True))
        attrs = list(getattr(res, "attributes", None) or [])
        self._attrs[gift_id] = (time.time(), attrs)
        return attrs

    async def attribute_ids(self, gift_id: int, model: str | None, backdrop: str | None,
                            symbol: str | None) -> list[Any]:
        if not (model or backdrop or symbol):
            return []
        attrs = await self._attributes(gift_id)
        out = []
        for wanted, cls, mk in (
                (model, types.StarGiftAttributeModel,
                 lambda a: types.StarGiftAttributeIdModel(document_id=a.document.id)),
                (backdrop, types.StarGiftAttributeBackdrop,
                 lambda a: types.StarGiftAttributeIdBackdrop(backdrop_id=a.backdrop_id)),
                (symbol, types.StarGiftAttributePattern,
                 lambda a: types.StarGiftAttributeIdPattern(document_id=a.document.id))):
            if not wanted:
                continue
            found = [a for a in attrs if isinstance(a, cls) and norm_name(a.name) == norm_name(wanted)]
            if not found:
                names = sorted(a.name for a in attrs if isinstance(a, cls))
                raise LookupError(f"no {cls.__name__.replace('StarGiftAttribute', '').lower()} "
                                  f"{wanted!r} in this collection; known: {names[:40]}")
            out.append(mk(found[0]))
        return out

    async def attribute_names(self, collection: str) -> dict[str, list[str]]:
        g = await self.gift_type(collection)
        attrs = await self._attributes(g.id)
        return {
            "models": sorted(a.name for a in attrs if isinstance(a, types.StarGiftAttributeModel)),
            "backdrops": sorted(a.name for a in attrs if isinstance(a, types.StarGiftAttributeBackdrop)),
            "symbols": sorted(a.name for a in attrs if isinstance(a, types.StarGiftAttributePattern)),
        }

    # resale market ---------------------------------------------------------
    async def resale(self, collection: str | int, model: str | None = None,
                     backdrop: str | None = None, symbol: str | None = None, limit: int = 20,
                     sort: str = "price", stars_only: bool = False) -> tuple[list[Listing], int]:
        g = await self.gift_type(collection)
        attr_ids = await self.attribute_ids(g.id, model, backdrop, symbol)
        out: list[Listing] = []
        offset, total = "", 0
        while len(out) < limit:
            res = await self.acc.invoke(P.GetResaleStarGiftsRequest(
                gift_id=g.id, offset=offset, limit=min(100, limit - len(out)),
                sort_by_price=True if sort == "price" else None,
                sort_by_num=True if sort == "num" else None,
                stars_only=True if stars_only else None,
                attributes=attr_ids or None))
            total = getattr(res, "count", 0) or total
            for u in res.gifts:
                if isinstance(u, types.StarGiftUnique):
                    lst = unique_to_listing(u)
                    if lst is not None:
                        out.append(lst)
            offset = getattr(res, "next_offset", None) or ""
            if not offset or not res.gifts:
                break
        return out[:limit], total

    async def unique(self, slug: str) -> Any:
        res = await self.acc.invoke(P.GetUniqueStarGiftRequest(slug=slug))
        return res.gift

    # inventory / balances --------------------------------------------------
    async def my_gifts(self, limit: int = 50, offset: str = "",
                       unique_only: bool = False) -> dict[str, Any]:
        res = await self.acc.invoke(P.GetSavedStarGiftsRequest(
            peer=types.InputPeerSelf(), offset=offset, limit=limit,
            exclude_unlimited=True if unique_only else None,
            exclude_upgradable=True if unique_only else None,
            exclude_unupgradable=True if unique_only else None))
        return {"count": res.count, "gifts": [parse_saved(s) for s in res.gifts],
                "next_offset": getattr(res, "next_offset", None)}

    async def saved(self, slug: str) -> Any:
        res = await self.acc.invoke(P.GetSavedStarGiftRequest(
            stargift=[types.InputSavedStarGiftSlug(slug=slug)]))
        if not res.gifts:
            raise LookupError(f"gift {slug} is not in your account")
        return res.gifts[0]

    async def balances(self) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for ton in (False, True):
            st = await self.acc.invoke(P.GetStarsStatusRequest(peer=types.InputPeerSelf(),
                                                              ton=True if ton else None))
            bal = st.balance
            if isinstance(bal, types.StarsTonAmount):
                out["TON"] = nano_to_ton(bal.amount)
            else:
                out["STARS"] = Decimal(bal.amount) + Decimal(getattr(bal, "nanos", 0) or 0) / Decimal(10**9)
        return out

    async def seller_fees_from_app_config(self) -> dict[str, Decimal]:
        """Resale commission (percent kept by Telegram) per currency, read from help.getAppConfig."""
        res = await self.acc.invoke(functions.help.GetAppConfigRequest(hash=0))
        cfg = getattr(res, "config", None)
        values = {v.key: getattr(v.value, "value", None) for v in getattr(cfg, "value", []) or []}
        out = {}
        for cur, key in APP_CONFIG_EARNINGS.items():
            permille = values.get(key)
            if isinstance(permille, (int, float)) and 0 < permille <= 1000:
                out[cur] = Decimal(100) - Decimal(str(permille)) / 10
        return out

    # money (called ONLY from money-action handlers) ---------------------------
    async def buy(self, slug: str, currency: str, max_price: Decimal) -> dict[str, Any]:
        currency = currency.upper()
        g = await self.unique(slug)
        prices = parse_prices(getattr(g, "resell_amount", None))
        if currency not in prices:
            raise MarketError(f"{slug} is not for sale in {currency} (prices: "
                              f"{ {k: fmt(v) for k, v in prices.items()} })")
        me = (self.acc.me_info or {}).get("id")
        if me is not None and _peer_id(getattr(g, "owner_id", None)) == me:
            raise MarketError(f"{slug} is your own listing; buying it would be wash trading")
        if prices[currency] > max_price:
            raise MarketError(f"price rose to {fmt(prices[currency])} {currency} > max {fmt(max_price)}")
        invoice = types.InputInvoiceStarGiftResale(slug=slug, to_id=types.InputPeerSelf(),
                                                   ton=True if currency == "TON" else None)
        form = await self.acc.invoke(P.GetPaymentFormRequest(invoice=invoice))
        total, cur = invoice_total(form.invoice)
        if cur != currency or total > max_price:
            raise MarketError(f"payment form asks {fmt(total)} {cur}, allowed {fmt(max_price)} {currency}")
        await self.acc.invoke(P.SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
        return {"bought": slug, "paid": total, "currency": cur, "collection": g.title, "num": g.num}

    async def set_price(self, slug: str, price: Decimal | None, currency: str = "STARS") -> dict[str, Any]:
        """price=None (or 0) removes the gift from sale."""
        currency = currency.upper()
        if not price:
            amount: Any = types.StarsAmount(amount=0, nanos=0)
        elif currency == "TON":
            amount = types.StarsTonAmount(amount=ton_to_nano(price))
        else:
            if price != price.to_integral_value():
                raise ValueError("Stars price must be a whole number")
            amount = types.StarsAmount(amount=int(price), nanos=0)
        await self.acc.invoke(P.UpdateStarGiftPriceRequest(
            stargift=types.InputSavedStarGiftSlug(slug=slug), resell_amount=amount))
        return {"slug": slug, "listed": bool(price), "price": fmt(dec(price)) if price else None,
                "currency": currency if price else None}

    async def transfer_fee(self, slug: str) -> int:
        sg = await self.saved(slug)
        return int(sg.transfer_stars or 0)

    async def transfer(self, slug: str, to: str, max_fee_stars: int) -> dict[str, Any]:
        sg = await self.saved(slug)
        peer = await self.acc.input_peer(to)
        stargift = types.InputSavedStarGiftSlug(slug=slug)
        fee = int(sg.transfer_stars or 0)
        if fee > max_fee_stars:
            raise MarketError(f"transfer costs {fee} Stars > allowed {max_fee_stars}")
        if fee:
            invoice = types.InputInvoiceStarGiftTransfer(stargift=stargift, to_id=peer)
            form = await self.acc.invoke(P.GetPaymentFormRequest(invoice=invoice))
            total, _ = invoice_total(form.invoice)
            if total > max_fee_stars:
                raise MarketError(f"transfer form asks {total} Stars > allowed {max_fee_stars}")
            await self.acc.invoke(P.SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
            fee = int(total)
        else:
            await self.acc.invoke(P.TransferStarGiftRequest(stargift=stargift, to_id=peer))
        return {"transferred": slug, "to": to, "fee_stars": fee}
