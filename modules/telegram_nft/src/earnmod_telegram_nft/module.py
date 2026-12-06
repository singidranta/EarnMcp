"""telegram_nft: Telegram account (userbot) + reselling Telegram Gifts and TON NFTs.

Layers (each injectable for tests):
  account.TelegramAccount   Telethon login/session/flood-wait + chats/messages tools
  gifts.GiftsService        Telegram Gifts over MTProto (resale market, inventory, Stars)
  markets.*                 one MarketAdapter per market (telegram, portals, getgems, stubs)
  ton.TonWalletService      W5 wallet from mnemonic, signs Getgems-prepared transactions
  analytics                 snapshots, floors, history, spread, deal scanner

Every money movement is a money action run through ctx.run_money_action.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any

import httpx

from earncore import ActionResult, LedgerEntry, Module, ModuleContext, Money, Opportunity
from earncore.models import ActionKind

from earnmod_telegram_nft.account import ClientFactory, TelegramAccount, telethon_factory
from earnmod_telegram_nft.analytics import Fees, PriceStore, q, scan
from earnmod_telegram_nft.collector import WatchList
from earnmod_telegram_nft.gifts import GiftsService, parse_unique, unique_to_listing
from earnmod_telegram_nft.markets.base import Listing, MarketAdapter
from earnmod_telegram_nft.markets.getgems import GetgemsClient, GetgemsMarket, parse_item
from earnmod_telegram_nft.markets.portals import APP as PORTALS_APP
from earnmod_telegram_nft.markets.portals import BOT as PORTALS_BOT
from earnmod_telegram_nft.markets.portals import PortalsMarket
from earnmod_telegram_nft.markets.stubs import mrkt, tonnel
from earnmod_telegram_nft.markets.telegram import TelegramMarket
from earnmod_telegram_nft.ton import TonWalletService
from earnmod_telegram_nft.util import (
    MarketError, MarketUnsupported, NotLoggedIn, dec, fmt, friendly_errors, log,
)

S = "TELEGRAM_NFT_"
DEFAULT_MARKETS = ["telegram", "portals", "getgems"]


def counterparty_of(to: str) -> str:
    """Canonical whitelist form for a Telegram recipient: 'tg:<username lowercase>' or 'tg:<id>'."""
    t = to.strip()
    for p in ("https://t.me/", "t.me/", "@"):
        if t.startswith(p):
            t = t[len(p):]
    return f"tg:{t.lower()}"


class _Wallet:
    def __init__(self, name: str, fn: Any):
        self.name = name
        self._fn = fn

    async def balances(self) -> list[Money]:
        return await self._fn()


class TelegramNftModule(Module):
    name = "telegram_nft"
    description = ("Telegram account + Telegram Gifts / TON NFT reselling "
                   "(Telegram resale market, Portals, Getgems)")

    def __init__(self, client_factory: ClientFactory | None = None,
                 http_transport: httpx.AsyncBaseTransport | None = None,
                 ton_wallet: Any = None, sleep: Any = None, min_interval_s: float | None = None):
        self._client_factory = client_factory
        self._transport = http_transport
        self._ton = ton_wallet
        self._sleep = sleep
        self._min_interval = min_interval_s  # tests: 0 (no rate-limit sleeps)

    # ------------------------------------------------------------------------------
    def setup(self, ctx: ModuleContext) -> None:  # noqa: C901 (tool registry)
        cfg = ctx.config
        sec = ctx.secret
        factory = self._client_factory or telethon_factory(
            lambda: sec(f"{S}API_ID") or "", lambda: sec(f"{S}API_HASH") or "")
        kw = {"sleep": self._sleep} if self._sleep else {}
        acc = self.acc = TelegramAccount(ctx.data_dir, factory, int(cfg.get("flood_sleep_max_s", 30)), **kw)
        gifts = self.gifts = GiftsService(acc)
        testnet = bool(cfg.get("ton_testnet", False))
        ton = self.ton = self._ton or TonWalletService(
            lambda: sec(f"{S}TON_MNEMONIC", required=False), testnet=testnet,
            api_key=lambda: sec(f"{S}TONCENTER_API_KEY", required=False),
            version=str(cfg.get("ton_wallet_version", "v5r1")))
        gas = dec(cfg.get("getgems_gas_ton", "0.25"))
        def interval(key: str, default: float) -> float:
            return self._min_interval if self._min_interval is not None else float(cfg.get(key, default))

        self.gg = GetgemsClient(lambda: sec(f"{S}GETGEMS_API_KEY", required=False), testnet=testnet,
                                transport=self._transport,
                                min_interval=interval("getgems_min_interval_s", 0.8))
        enabled = [m for m in cfg.get("markets", DEFAULT_MARKETS)]
        all_markets: dict[str, MarketAdapter] = {
            "telegram": TelegramMarket(gifts),
            "portals": PortalsMarket(
                lambda: acc.webapp_init_data(PORTALS_BOT, PORTALS_APP),
                lambda: acc.logged_in, transport=self._transport,
                drop_auth=lambda: acc.drop_webapp_cache(PORTALS_BOT),
                min_interval=interval("portals_min_interval_s", 1.0),
                api_url=cfg.get("portals_api_url") or None),
            "getgems": GetgemsMarket(self.gg, ton, cfg.get("getgems_collections") or {},
                                     max_pages=int(cfg.get("getgems_max_pages", 3)), gas_allowance=gas),
            "tonnel": tonnel(), "mrkt": mrkt(),
        }
        self.markets = all_markets
        self.enabled = [m for m in enabled if m in all_markets]
        self.prices = prices = PriceStore(ctx.store)
        self.fees = Fees.from_config(cfg.get("fees"))
        self.watch = WatchList(ctx.store, prices, gifts, lambda: acc.logged_in,
                               spend_room=ctx.spend_room)
        last = self.watch.last()
        self.collect_state: dict[str, Any] = {"last_run": last.get("ts"), "errors": last.get("errors") or {},
                                              "rows": last.get("rows", 0)}
        self._collect_lock = asyncio.Lock()
        scan_limit = int(cfg.get("scan_limit", 50))

        def _mk(name: str, need: str) -> MarketAdapter:
            m = all_markets.get(name)
            if m is None:
                raise LookupError(f"unknown market {name!r}; known: {sorted(all_markets)}")
            if name not in self.enabled:
                raise MarketUnsupported(f"market {name} is disabled in config (markets = {self.enabled})")
            if need not in m.implemented:
                raise MarketUnsupported(f"{name}: {need} is not supported "
                                        f"(implemented: {sorted(m.implemented) or 'nothing'})")
            return m

        ctx.add_wallet(_Wallet("telegram:balance", self._tg_balances))
        ctx.add_wallet(_Wallet("ton:wallet", self._ton_balances))
        ctx.add_wallet(_Wallet("portals:balance", self._portals_balances))

        # ================= account ===================================================
        @ctx.tool()
        @friendly_errors
        async def login_start(phone: str) -> dict[str, Any]:
            """Start logging the user's Telegram account in. phone: international format, e.g. +491701234567.
            Telegram sends a login code to the user's Telegram app; then call telegram_nft_login_code.
            Needs TELEGRAM_NFT_API_ID / TELEGRAM_NFT_API_HASH in .env (from my.telegram.org)."""
            return await acc.login_start(phone)

        @ctx.tool()
        @friendly_errors
        async def login_code(code: str) -> dict[str, Any]:
            """Second login step: the code Telegram sent. May answer password_needed (2FA) ->
            call telegram_nft_login_password. The session is stored locally (chmod 600)."""
            res = await acc.login_code(code)
            if res.get("status") == "logged_in":
                await self._after_login(ctx)
            return res

        @ctx.tool()
        @friendly_errors
        async def login_password(password: str) -> dict[str, Any]:
            """Third login step, only if the account has two-step verification: the cloud password."""
            res = await acc.login_password(password)
            if res.get("status") == "logged_in":
                await self._after_login(ctx)
            return res

        @ctx.tool()
        @friendly_errors
        async def logout() -> dict[str, Any]:
            """Log out of Telegram and delete the local session file."""
            return await acc.logout()

        @ctx.tool()
        @friendly_errors
        async def me() -> dict[str, Any]:
            """Who is logged in (id, username, premium). Tells you if login is needed."""
            if not acc.logged_in:
                raise NotLoggedIn()
            return {"logged_in": True, **(acc.me_info or {})}

        @ctx.tool()
        @friendly_errors
        async def dialogs(limit: int = 30) -> Any:
            """Recent chats of the account: id, name, type (user/group/channel), username, unread count."""
            return await acc.dialogs(min(limit, 200))

        @ctx.tool()
        @friendly_errors
        async def read_messages(chat: str, limit: int = 20, search: str | None = None,
                                offset_id: int = 0) -> Any:
            """Messages from a chat (newest first). chat: @username, t.me link, numeric id, or 'me'
            (Saved Messages). search: only messages containing this text. offset_id: page older."""
            return await acc.messages(chat, min(limit, 100), search, offset_id)

        @ctx.tool()
        @friendly_errors
        async def send_message(chat: str, text: str, reply_to: int | None = None) -> Any:
            """Send a text message from the user's account. Use responsibly: no spam, no mass
            messaging, only chats the user would write to themselves."""
            return await acc.send(chat, text, reply_to)

        @ctx.tool()
        @friendly_errors
        async def search_messages(query: str, limit: int = 20) -> Any:
            """Search messages across all chats the account is in."""
            return await acc.search_messages(query, min(limit, 100))

        @ctx.tool()
        @friendly_errors
        async def search_channels(query: str, limit: int = 20) -> Any:
            """Search public channels, groups, bots and users by name/username."""
            return await acc.search_public(query, min(limit, 50))

        @ctx.tool()
        @friendly_errors
        async def join_channel(target: str) -> Any:
            """Join a public channel/group (@name or t.me link) or a private one by invite link (t.me/+...)."""
            return await acc.join(target)

        @ctx.tool()
        @friendly_errors
        async def resolve(target: str) -> Any:
            """Resolve @username / t.me link / id to an entity (id, type, name, username)."""
            return await acc.resolve(target)

        # ================= Telegram gifts (read) =====================================
        @ctx.tool()
        @friendly_errors
        async def gift_collections(only_resale: bool = True) -> Any:
            """Gift collections with resale activity: name, gift_id, number on resale and the
            Telegram floor in Stars (floor_stars). Use the name in other tools."""
            return await gifts.collections(only_resale)

        @ctx.tool()
        @friendly_errors
        async def gift_attributes(collection: str) -> Any:
            """All models, backdrops and symbols of a gift collection (valid filter values)."""
            return await gifts.attribute_names(collection)

        @ctx.tool()
        @friendly_errors
        async def resale_listings(collection: str, model: str | None = None, backdrop: str | None = None,
                                  symbol: str | None = None, limit: int = 20, sort: str = "price",
                                  stars_only: bool = False) -> Any:
            """Telegram's native resale market for one gift collection, cheapest first (sort='price')
            or by number (sort='num'). Filters by model/backdrop/symbol names. Prices in STARS
            (price_ton also shown when the seller accepts TON)."""
            lst, total = await gifts.resale(collection, model, backdrop, symbol, min(limit, 200), sort,
                                            stars_only)
            return {"total_on_sale": total, "listings": [x.as_dict() for x in lst]}

        @ctx.tool()
        @friendly_errors
        async def gift_info(slug: str) -> Any:
            """A unique (collectible) gift by slug, e.g. 'PlushPepe-123' (from t.me/nft/<slug>):
            attributes with rarity, owner, resale price."""
            return parse_unique(await gifts.unique(slug))

        @ctx.tool()
        @friendly_errors
        async def my_gifts(limit: int = 50, unique_only: bool = False, offset: str = "") -> Any:
            """Gifts on the logged-in account: slug, attributes, resale price if listed,
            can_resell_at / can_transfer_at, transfer fee. Use next_offset to page."""
            return await gifts.my_gifts(min(limit, 100), offset, unique_only)

        @ctx.tool()
        @friendly_errors
        async def stars_balance() -> Any:
            """Telegram Stars balance and Telegram in-app TON balance of the account."""
            return {k: fmt(v) for k, v in (await gifts.balances()).items()}

        # ================= Telegram gifts (money) ====================================
        async def _sim_buy_gift(p: dict[str, Any]) -> ActionResult:
            note = "dry run: nothing bought"
            paid = dec(p["max_price"])
            if acc.logged_in:
                g = await gifts.unique(p["slug"])
                lst = unique_to_listing(g)
                cur_price = None if lst is None else (
                    lst.price if lst.currency == p["currency"] else dec(lst.extra.get("price_ton") or 0) or None)
                if cur_price is None:
                    return ActionResult(ok=False, error=f"{p['slug']} is not for sale in {p['currency']}")
                if cur_price > paid:
                    return ActionResult(ok=False, error=f"price {fmt(cur_price)} > max {p['max_price']}")
                paid = cur_price
            self._position_bought("telegram", p["slug"], paid, p["currency"], simulated=True)
            return ActionResult(data={"would_buy": p["slug"], "price": fmt(paid), "note": note},
                                ledger=[LedgerEntry(amount=-paid, currency=p["currency"], ref=p["slug"],
                                                    note=f"buy gift {p['slug']} (simulated)")])

        @ctx.money_action("buy_gift", kind=ActionKind.PURCHASE, simulate=_sim_buy_gift,
                          description="buy a gift on Telegram's resale market (Stars or TON)")
        async def _buy_gift(p: dict[str, Any]) -> ActionResult:
            res = await gifts.buy(p["slug"], p["currency"], dec(p["max_price"]))
            self._position_bought("telegram", p["slug"], res["paid"], res["currency"], simulated=False)
            return ActionResult(data={**res, "paid": fmt(res["paid"])},
                                ledger=[LedgerEntry(amount=-res["paid"], currency=res["currency"],
                                                    ref=p["slug"], note=f"buy gift {p['slug']}")])

        @ctx.tool()
        @friendly_errors
        async def buy_gift(slug: str, currency: str = "STARS", max_price: str | None = None) -> Any:
            """Buy a collectible gift from Telegram's resale market. currency: STARS or TON (only if the
            seller accepts it). max_price: the most you pay in that currency (default: current price).
            Goes through the money guard: may be simulated (dry run) or wait for approval."""
            currency = currency.upper()
            g = await gifts.unique(slug)
            lst = unique_to_listing(g)
            if lst is None:
                return {"error": f"{slug} is not for sale"}
            price = lst.price if lst.currency == currency else (
                dec(lst.extra["price_ton"]) if currency == "TON" and lst.extra.get("price_ton") else None)
            if price is None:
                return {"error": f"{slug} cannot be bought for {currency}",
                        "listing": lst.as_dict()}
            cap = dec(max_price) if max_price is not None else price
            if price > cap:
                return {"error": f"current price {fmt(price)} {currency} is above max_price {fmt(cap)}"}
            return await ctx.run_money_action(
                "buy_gift", {"slug": slug, "currency": currency, "max_price": fmt(cap)},
                cost=Money(amount=cap, currency=currency),
                summary=f"buy gift {slug} ({lst.model}/{lst.backdrop}/{lst.symbol}) for "
                        f"{fmt(price)} {currency} (max {fmt(cap)})")

        async def _sim_list_gift(p: dict[str, Any]) -> ActionResult:
            if acc.logged_in:
                await gifts.saved(p["slug"])  # raises if not ours
            return ActionResult(data={"would_list": p["slug"], "price": p.get("price"),
                                      "currency": p.get("currency")})

        @ctx.money_action("list_gift", kind=ActionKind.SALE, simulate=_sim_list_gift,
                          description="put an owned gift on Telegram's resale market / change its price")
        async def _list_gift(p: dict[str, Any]) -> ActionResult:
            res = await gifts.set_price(p["slug"], dec(p["price"]), p["currency"])
            prices.mark_position(p["slug"].lower(), False, "listed", dec(p["price"]), "telegram")
            return ActionResult(data=res)

        @ctx.tool()
        @friendly_errors
        async def list_gift(slug: str, price: str, currency: str = "STARS") -> Any:
            """List an owned collectible gift for sale on Telegram (or change its price).
            price: whole Stars for STARS, or TON amount for TON (buyer pays in TON only).
            Telegram keeps a commission from the seller (see fees in telegram_nft_markets)."""
            currency = currency.upper()
            if currency not in ("STARS", "TON"):
                return {"error": "currency must be STARS or TON"}
            if dec(price) <= 0:
                return {"error": "price must be > 0 (use unlist_gift to remove from sale)"}
            sg = await gifts.saved(slug)
            fee_pct = self.fees.get("telegram")["sell_pct"]
            return await ctx.run_money_action(
                "list_gift", {"slug": slug, "price": fmt(dec(price)), "currency": currency},
                summary=f"list gift {slug} for {price} {currency} (net ≈ "
                        f"{fmt(q(self.fees.net_sell('telegram', dec(price)), currency))} after "
                        f"{fmt(fee_pct)}% fee)" + (f"; can resell from {sg.can_resell_at}"
                                                   if getattr(sg, "can_resell_at", None) else ""))

        @ctx.money_action("unlist_gift", kind=ActionKind.SALE,
                          simulate=lambda p: _sim_ok({"would_unlist": p["slug"]}),
                          description="remove an owned gift from Telegram's resale market")
        async def _unlist_gift(p: dict[str, Any]) -> ActionResult:
            res = await gifts.set_price(p["slug"], None)
            prices.mark_position(p["slug"].lower(), False, "held")
            return ActionResult(data=res)

        @ctx.tool()
        @friendly_errors
        async def unlist_gift(slug: str) -> Any:
            """Remove an owned gift from sale on Telegram's resale market."""
            return await ctx.run_money_action("unlist_gift", {"slug": slug},
                                              summary=f"unlist gift {slug} from Telegram resale")

        async def _sim_transfer(p: dict[str, Any]) -> ActionResult:
            return ActionResult(data={"would_transfer": p["slug"], "to": p["to"]},
                                ledger=[LedgerEntry(amount=-Decimal(p["max_fee_stars"]), currency="STARS",
                                                    category="fee", ref=p["slug"], note="transfer fee")]
                                if int(p["max_fee_stars"]) else [])

        @ctx.money_action("transfer_gift", kind=ActionKind.TRANSFER, simulate=_sim_transfer,
                          description="send an owned gift to another Telegram account (whitelist only)")
        async def _transfer_gift(p: dict[str, Any]) -> ActionResult:
            res = await gifts.transfer(p["slug"], p["to"], int(p["max_fee_stars"]))
            prices.mark_position(p["slug"].lower(), False, "transferred")
            fee = int(res["fee_stars"])
            return ActionResult(data=res, ledger=[LedgerEntry(
                amount=-Decimal(fee), currency="STARS", category="fee", ref=p["slug"],
                note=f"transfer fee {p['slug']}")] if fee else [])

        @ctx.tool()
        @friendly_errors
        async def transfer_gift(slug: str, to: str) -> Any:
            """Give an owned gift to another Telegram user/channel (@username or id). The recipient
            must be in money.whitelist as 'tg:<username lowercase>' or 'tg:<id>'. Telegram may
            charge a transfer fee in Stars (shown and booked)."""
            fee = await gifts.transfer_fee(slug)
            return await ctx.run_money_action(
                "transfer_gift", {"slug": slug, "to": to, "max_fee_stars": fee},
                cost=Money(amount=Decimal(fee), currency="STARS") if fee else None,
                counterparty=counterparty_of(to),
                summary=f"transfer gift {slug} to {to}" + (f" (fee {fee} Stars)" if fee else ""))

        # ================= external markets ==========================================
        @ctx.tool()
        @friendly_errors
        async def markets() -> Any:
            """Markets this module knows: availability (login / API key), which operations work,
            whether the API is official, and the fee assumptions used for profit estimates."""
            out = []
            for name, m in all_markets.items():
                st = await m.status()
                st["enabled"] = name in self.enabled
                st["fees_pct"] = {k: fmt(v) for k, v in self.fees.get(name).items()}
                out.append(st)
            return out

        @ctx.tool()
        @friendly_errors
        async def market_listings(market: str, collection: str, model: str | None = None,
                                  backdrop: str | None = None, symbol: str | None = None,
                                  limit: int = 20, max_price: str | None = None) -> Any:
            """Cheapest listings of a gift/NFT collection on one market (telegram, portals, getgems).
            For getgems, collection = collection address or a name from getgems_collections config.
            Prices in the market currency (TON for portals/getgems)."""
            m = market_for_read(market)
            res = await m.list_listings(collection, model, backdrop, symbol, min(limit, 100),
                                        dec(max_price) if max_price else None)
            return [x.as_dict() for x in res]

        def market_for_read(name: str) -> MarketAdapter:
            return _mk(name, "list_listings")

        async def _sim_market_buy(p: dict[str, Any]) -> ActionResult:
            m = all_markets[p["market"]]
            paid = dec(p["max_price"])
            if "get_listing" in m.implemented and (await m.available())[0]:
                lst = await m.get_listing(p["item_id"])
                if lst is None:
                    return ActionResult(ok=False, error="not for sale anymore")
                if lst.price > paid:
                    return ActionResult(ok=False, error=f"price {fmt(lst.price)} > max {p['max_price']}")
                paid = lst.price
            self._position_bought(p["market"], p["item_id"], paid, p["currency"], simulated=True,
                                  key=p.get("key"))
            return ActionResult(data={"would_buy": p["item_id"], "market": p["market"], "price": fmt(paid)},
                                ledger=[LedgerEntry(amount=-paid, currency=p["currency"], ref=p["item_id"],
                                                    note=f"buy on {p['market']} (simulated)")])

        @ctx.money_action("market_buy", kind=ActionKind.PURCHASE, simulate=_sim_market_buy,
                          description="buy a listing on an external market (portals, getgems)")
        async def _market_buy(p: dict[str, Any]) -> ActionResult:
            m = _mk(p["market"], "buy")
            res = await m.buy(p["item_id"], dec(p["max_price"]))
            paid = dec(res["paid"])
            ledger = [LedgerEntry(amount=-paid, currency=res.get("currency", "TON"), ref=p["item_id"],
                                  note=f"buy on {p['market']}")]
            if res.get("gas"):
                ledger.append(LedgerEntry(amount=-dec(res["gas"]), currency="TON", category="fee",
                                          ref=res.get("tx_hash"), note="network/contract gas (excess refunded)"))
            self._position_bought(p["market"], p["item_id"], paid, res.get("currency", "TON"),
                                  simulated=False, key=p.get("key"))
            return ActionResult(data=_jsonable(res), ledger=ledger)

        @ctx.tool()
        @friendly_errors
        async def market_buy(market: str, item_id: str, max_price: str, key: str | None = None) -> Any:
            """Buy a listing on an external market. item_id: from market_listings / scan_deals.
            max_price (TON): the most to pay; on Portals it must equal the listed price (Portals pays
            exactly the price sent). Paid from the Portals balance (portals) or the TON wallet
            (getgems, plus gas up to getgems_gas_ton). Goes through the money guard."""
            m = _mk(market, "buy")
            cap = dec(max_price)
            extra = self.gas_allowance(market)
            return await ctx.run_money_action(
                "market_buy", {"market": market, "item_id": item_id, "max_price": fmt(cap),
                               "currency": m.currency, "key": key},
                cost=Money(amount=cap + extra, currency=m.currency),
                summary=f"buy {key or item_id} on {market} for ≤ {fmt(cap)} {m.currency}"
                        + (f" + ≤ {fmt(extra)} TON gas" if extra else ""))

        @ctx.money_action("market_list", kind=ActionKind.SALE,
                          simulate=lambda p: _sim_ok({"would_list": p["item_id"], "market": p["market"],
                                                      "price": p["price"]}),
                          description="list an owned item for sale on an external market")
        async def _market_list(p: dict[str, Any]) -> ActionResult:
            m = _mk(p["market"], "list_for_sale")
            res = await m.list_for_sale(p["item_id"], dec(p["price"]))
            return ActionResult(data=_jsonable(res), ledger=_gas_ledger(res, p["item_id"]))

        @ctx.tool()
        @friendly_errors
        async def market_list(market: str, item_id: str, price: str) -> Any:
            """List an item you own on an external market (portals: nft id from Portals; getgems: NFT
            address in your TON wallet) at price TON. Also changes the price of an existing listing
            on portals. Getgems needs a small TON gas fee (≤ getgems_gas_ton)."""
            m = _mk(market, "list_for_sale")
            if dec(price) <= 0:
                return {"error": "price must be > 0"}
            extra = self.gas_allowance(market)
            net = self.fees.net_sell(market, dec(price))
            return await ctx.run_money_action(
                "market_list", {"market": market, "item_id": item_id, "price": fmt(dec(price))},
                cost=Money(amount=extra, currency="TON") if extra else None,
                summary=f"list {item_id} on {market} for {price} {m.currency} (net ≈ {fmt(q(net, 'TON'))})")

        @ctx.money_action("market_cancel", kind=ActionKind.SALE,
                          simulate=lambda p: _sim_ok({"would_cancel": p["item_id"], "market": p["market"]}),
                          description="remove a listing from an external market")
        async def _market_cancel(p: dict[str, Any]) -> ActionResult:
            m = _mk(p["market"], "cancel")
            res = await m.cancel(p["item_id"])
            return ActionResult(data=_jsonable(res), ledger=_gas_ledger(res, p["item_id"]))

        @ctx.tool()
        @friendly_errors
        async def market_cancel(market: str, item_id: str) -> Any:
            """Cancel your listing on an external market (getgems; portals unlisting is unsupported)."""
            _mk(market, "cancel")
            extra = self.gas_allowance(market)
            return await ctx.run_money_action(
                "market_cancel", {"market": market, "item_id": item_id},
                cost=Money(amount=extra, currency="TON") if extra else None,
                summary=f"cancel listing {item_id} on {market}")

        # ================= TON / Getgems ==============================================
        @ctx.tool()
        @friendly_errors
        async def ton_wallet() -> Any:
            """The TON wallet (from TELEGRAM_NFT_TON_MNEMONIC): address, balance, network."""
            if not ton.configured():
                return {"configured": False, "hint": "set TELEGRAM_NFT_TON_MNEMONIC in .env"}
            return {"configured": True, "address": ton.address(), "balance_ton": fmt(await ton.balance()),
                    "network": "testnet" if testnet else "mainnet"}

        @ctx.tool()
        @friendly_errors
        async def getgems_collection(collection: str) -> Any:
            """Getgems collection info + stats (floor TON, items, holders, volume) + attribute floors.
            collection: address or a name from getgems_collections config."""
            gm: GetgemsMarket = all_markets["getgems"]  # type: ignore[assignment]
            addr = gm.resolve(collection)
            info, st, attrs = await self.gg.collection(addr), await self.gg.stats(addr), \
                await self.gg.attributes(addr)
            return {"address": addr, "info": info, "stats": st, "attribute_floors": [
                {"trait": a.get("traitType"), "values": [
                    {"value": v.get("value"), "count": v.get("count"),
                     "floor_ton": fmt(dec(v["minPriceNano"]) / 10**9) if v.get("minPriceNano") else v.get("minPrice")}
                    for v in a.get("values") or []]} for a in attrs]}

        @ctx.tool()
        @friendly_errors
        async def getgems_nft(address: str) -> Any:
            """One NFT on Getgems: name, collection, owner, attributes, sale (price TON, fees)."""
            return _jsonable(parse_item(await self.gg.nft(address)))

        @ctx.tool()
        @friendly_errors
        async def getgems_gift_collections(limit: int = 100) -> Any:
            """Telegram gift collections that exist on-chain on Getgems, with their addresses
            (put them in getgems_collections config to watch them by name)."""
            return [{"name": c.get("name"), "address": c.get("address")}
                    for c in await self.gg.gift_collections(min(limit, 100))]

        # ================= analytics ==================================================
        @ctx.tool()
        @friendly_errors
        async def floor(collection: str, model: str | None = None, backdrop: str | None = None,
                        symbol: str | None = None, markets: list[str] | None = None) -> Any:
            """Live floor (cheapest listing) for a collection, optionally for one model / backdrop /
            symbol, on every available market. Prices in each market's currency (Telegram also TON)."""
            out, errs = [], {}
            for name in markets or self.enabled:
                try:
                    m = _mk(name, "floor")
                    if not (await m.available())[0]:
                        continue
                    lst = await m.floor(collection, model, backdrop, symbol)
                    if lst is not None:
                        out.append(lst.as_dict())
                except Exception as e:  # noqa: BLE001  (one market failing must not hide the others)
                    errs[name] = f"{type(e).__name__}: {e}"
            return {"floors": out, **({"errors": errs} if errs else {})}

        @ctx.tool()
        @friendly_errors
        async def price_history(collection: str, model: str | None = None, backdrop: str | None = None,
                                symbol: str | None = None, market: str | None = None,
                                currency: str | None = None, hours: float = 48) -> Any:
            """Floor history from the background collector's snapshots (per market and currency):
            ts (unix), floor, median listed price, listings seen. Collections must be in
            watch_collections (or fetched via collect_now)."""
            return prices.history(collection, hours, market, currency, model, backdrop, symbol)

        @ctx.tool()
        @friendly_errors
        async def spread(collection: str, model: str | None = None, backdrop: str | None = None,
                         symbol: str | None = None) -> Any:
            """Cross-market spread in TON for a collection (+ optional attributes): floor per market,
            where to buy, where to sell, net spread after fees, and identical items listed on
            several markets at different prices. Moving a gift between markets takes a transfer /
            deposit (and on-chain export for Getgems) - check before acting."""
            floors: dict[str, Decimal] = {}
            listings: dict[str, Listing] = {}
            errs = {}
            for name in self.enabled:
                try:
                    m = _mk(name, "floor")
                    if not (await m.available())[0]:
                        continue
                    lst = await m.floor(collection, model, backdrop, symbol)
                except Exception as e:  # noqa: BLE001
                    errs[name] = f"{type(e).__name__}: {e}"
                    continue
                if lst is None:
                    continue
                ton_price = lst.price if lst.currency == "TON" else (
                    dec(lst.extra["price_ton"]) if lst.extra.get("price_ton") else None)
                if ton_price is not None:
                    floors[name], listings[name] = ton_price, lst
            res: dict[str, Any] = {"floors_ton": {k: fmt(v) for k, v in floors.items()}}
            if len(floors) >= 2:
                buy_m = min(floors, key=lambda k: self.fees.gross_buy(k, floors[k]))
                sell_m = max(floors, key=lambda k: self.fees.net_sell(k, floors[k]))
                cost = self.fees.gross_buy(buy_m, floors[buy_m])
                net = self.fees.net_sell(sell_m, floors[sell_m])
                res.update(buy_on=buy_m, buy_item=listings[buy_m].as_dict(), sell_on=sell_m,
                           gross_spread_ton=fmt(floors[sell_m] - floors[buy_m]),
                           net_spread_ton=fmt(q(net - cost, "TON")),
                           profitable=buy_m != sell_m and net > cost)
            # the same gift listed on several markets (from the latest collector snapshots)
            rows = [r for r in prices.latest(int(cfg.get("snapshot_max_age_s", 3600)), collection=collection)
                    if r["currency"] == "TON"]
            by_key: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                by_key.setdefault(r["item_key"], []).append(r)
            same = [{"key": k, "prices": {r["market"]: r["price"] for r in v}}
                    for k, v in by_key.items() if len({r["market"] for r in v}) > 1]
            if same:
                res["same_item_multi_market"] = same
            if errs:
                res["errors"] = errs
            return res

        @ctx.tool()
        @friendly_errors
        async def scan_deals(max_price: str | None = None, min_discount_pct: float = 15,
                             currency: str | None = None, market: str | None = None,
                             collection: str | None = None, refresh: bool = False, limit: int = 20,
                             include_over_limit: bool = False,
                             allow_low_confidence: bool = False) -> Any:
            """Underpriced listings from recent snapshots: fair price estimated from the next-cheapest
            listing with the same model and the median model floor over lookback_hours, minus market
            fee + royalty (configurable). max_price in the listing currency (STARS or TON).
            refresh=True collects fresh snapshots first. Each deal has the tool + params to take it,
            plus confidence (high/medium/low) and why. A deal needs min_snapshots (config, default 3)
            snapshots of the model floor; low-confidence deals (e.g. a single snapshot) are hidden
            unless allow_low_confidence=True -- treat those as unverified, not as underpriced.
            By default only deals you can take now are returned: cost incl. buy fees/gas <= cap per
            currency (the lowest of module max_price and what the money limits leave: per-action,
            daily, bankroll). include_over_limit=True shows the rest too (marked over_limit).
            Returns {"deals": [...], "cap": {currency: max cost}, "filtered_over_limit": N, "note"}
            (with include_over_limit: "over_limit": N instead of filtered_over_limit)."""
            if refresh:
                await self.collect(ctx, [collection] if collection else None)
            caps = self._spend_caps(ctx, {"TON", "STARS"})
            deals = self._scan(ctx, max_price=dec(max_price) if max_price else None,
                               min_discount_pct=dec(min_discount_pct), currency=currency,
                               market=market, collection=collection,
                               allow_low_confidence=allow_low_confidence,
                               prefer=lambda d: self._fits(d, caps))
            shown, over = [], 0
            for d in deals:
                fits = self._fits(d, caps)
                if not fits:
                    over += 1
                    if not include_over_limit:
                        continue
                shown.append({**self._deal_public(d), **({} if fits else {"over_limit": True})})
            res: dict[str, Any] = {"deals": shown[:limit]}
            seen_cur = {d["currency"] for d in deals}
            caps = {c: v for c, v in caps.items() if c in seen_cur}  # report caps that mattered
            if caps:
                res["cap"] = {c: fmt(v) for c, (v, _) in caps.items()}
            if over:
                res["over_limit" if include_over_limit else "filtered_over_limit"] = over
                why = ", ".join(f"{c}: {fmt(v)} ({src})" for c, (v, src) in caps.items())
                res["note"] = (f"{over} deal(s) cost more than you can spend now ({why})"
                               + ("; they are marked over_limit and would not run on their own"
                                  if include_over_limit else
                                  "; pass include_over_limit=true to see them"))
            if not shown and not res.get("note"):
                res["note"] = self._why_no_deals(collection)
            return res

        @ctx.tool()
        @friendly_errors
        async def collect_now(collections: list[str] | None = None) -> Any:
            """Take a price snapshot now for the given collections (default: the watch-list =
            watch_collections + auto-picked affordable, liquid collections if watch_auto = true)
            on every available market. Feeds price_history / scan_deals. The result says what
            is watched and why."""
            res = await self.collect(ctx, collections)
            if not collections:
                res = {**res, "watching": await self.watch.resolve(ctx.config)}
            return res

        @ctx.tool()
        @friendly_errors
        async def positions() -> Any:
            """Items bought through this module (cost basis), their status (held/listed/sold/
            transferred) and the current floor of their model where known, for P&L decisions."""
            out = []
            for r in prices.positions(ctx.dry_run):
                d = {k: r[k] for k in ("item_key", "market", "item_id", "collection", "model", "cost",
                                       "currency", "status", "list_price", "list_market")}
                hist = prices.history(r["collection"] or "", 24, r["market"], r["currency"], r["model"]) \
                    if r["collection"] and r["model"] else []
                if hist:
                    d["model_floor_now"] = hist[-1]["floor"]
                out.append(d)
            return {"simulated": ctx.dry_run, "positions": out}

        # ================= background collector ======================================
        # Ticks often and from the start (non-blocking task), but only collects when the last
        # full snapshot (persisted in the store) is older than collect_every_s and the markets
        # are reachable: a short stdio session still collects, frequent restarts do not hammer.
        every = max(60, int(cfg.get("collect_every_s", 900)))
        tick = max(5, min(every, int(cfg.get("collector_tick_s", 60))))

        @ctx.background(interval=tick, run_at_start=True)
        async def collector() -> None:
            await self.collector_tick(ctx, every)

        self._scan_limit = scan_limit

    # ------------------------------------------------------------------------------
    # wallets for earn_status: empty when the account / key is not set up
    async def _tg_balances(self) -> list[Money]:
        return await self.markets["telegram"].balances()

    async def _ton_balances(self) -> list[Money]:
        if not self.ton.configured():
            return []
        return [Money(amount=await self.ton.balance(), currency="TON")]

    async def _portals_balances(self) -> list[Money]:
        if "portals" not in self.enabled:
            return []
        return await self.markets["portals"].balances()

    def gas_allowance(self, market: str) -> Decimal:
        m = self.markets.get(market)
        return getattr(m, "gas_allowance", Decimal(0)) if market == "getgems" else Decimal(0)

    def _position_bought(self, market: str, item_id: str, cost: Decimal, currency: str,
                         simulated: bool, key: str | None = None) -> None:
        k = key or (item_id if market == "telegram" else f"{market}:{item_id}")
        if market == "telegram" or key:
            k = k.lower()
        try:
            self.prices.add_position({"key": k, "market": market, "item_id": item_id}, cost, currency,
                                     simulated)
        except Exception:  # noqa: BLE001  (bookkeeping must never break a completed trade)
            log.exception("could not record position")

    async def _after_login(self, ctx: ModuleContext) -> None:
        if ctx.config.get("fees_from_app_config", True):
            try:
                live = await self.gifts.seller_fees_from_app_config()
                # STARS and TON may differ; we keep the more conservative (higher) one
                if live:
                    self.fees.table["telegram"]["sell_pct"] = max(live.values())
            except Exception:  # noqa: BLE001
                log.warning("could not read resale commission from app config; using configured fees")

    async def collector_tick(self, ctx: ModuleContext, every: int) -> dict[str, Any]:
        """One scheduler tick: collect the watch-list if due. Returns why it did / did not."""
        cfg = ctx.config
        if not cfg.get("collector_enabled", True):
            return self._skip("collector_enabled = false")
        due, age = self.watch.due(every)
        if not due:
            return self._skip(f"last snapshot {age}s ago, next in {every - (age or 0)}s")
        if self._collect_lock.locked():
            return self._skip("a collection is already running")
        if not self.acc.logged_in and {"telegram", "portals"} & set(self.enabled):
            return self._skip("waiting for Telegram login (telegram_nft_login_start)")
        wl = await self.watch.resolve(cfg)
        if not wl["collections"]:
            return self._skip("watch-list empty: set watch_collections or watch_auto = true")
        res = await self.collect(ctx, None, wl["collections"])
        self.prices.prune(int(cfg.get("keep_days", 30)))
        return res

    def _why_no_deals(self, collection: str | None) -> str:
        """An empty scan must not read as "the market has no deals" when there is no data."""
        last = self.watch.last_ts()
        if last is None:
            why = self.collect_state.get("skipped") or "the collector has not run yet"
            return (f"no price snapshots yet, so nothing can be judged ({why}). "
                    "This is NOT 'no deals on the market'. Fix the cause, then scan with refresh=true.")
        age = int(time.time()) - last
        return (f"no deal passes the filters in snapshots up to {age}s old"
                + (f" for {collection}" if collection else "")
                + "; a deal needs min_snapshots of history (refresh=true to collect now, "
                  "allow_low_confidence=true to see unverified ones)")

    def _skip(self, why: str) -> dict[str, Any]:
        self.collect_state["skipped"] = why
        return {"skipped": why}

    async def collect(self, ctx: ModuleContext, collections: list[str] | None,
                      _watch: list[str] | None = None) -> dict[str, Any]:
        full = not collections  # the whole watch-list: counts as the scheduled snapshot
        cols = collections or _watch or (await self.watch.resolve(ctx.config))["collections"]
        if not cols:
            return {"error": "no collections: pass some, set watch_collections or watch_auto = true in config"}
        async with self._collect_lock:
            return await self._collect(cols, full)

    async def _collect(self, cols: list[str], full: bool) -> dict[str, Any]:
        rows, errs = 0, {}
        ts = int(time.time())
        for name in self.enabled:
            m = self.markets[name]
            if "list_listings" not in m.implemented:
                continue
            ok, why = await m.available()
            if not ok:
                errs[name] = why
                continue
            for col in cols:
                try:
                    lst = await m.list_listings(col, limit=self._scan_limit)
                    rows += self.prices.record(lst, ts)
                except Exception as e:  # noqa: BLE001  (isolate each market / collection)
                    errs[f"{name}:{col}"] = f"{type(e).__name__}: {e}"[:300]
        self.collect_state = {"last_run": ts, "rows": rows, "errors": errs}
        if full:
            self.watch.mark({"ts": ts, "rows": rows, "errors": errs, "collections": cols})
        return dict(self.collect_state)

    def _own_sellers(self) -> set[str]:
        own = set()
        if self.acc.me_info:
            own.add(str(self.acc.me_info["id"]))
        try:
            if self.ton.configured():
                own.add(self.ton.address())
        except Exception:  # noqa: BLE001
            pass
        return own

    def _scan(self, ctx: ModuleContext, **kw: Any) -> list[dict[str, Any]]:
        cfg = ctx.config
        held = {r["item_key"] for r in self.prices.positions(ctx.dry_run) if r["status"] in ("held", "listed")}
        return scan(self.prices, self.fees, max_age_s=int(cfg.get("snapshot_max_age_s", 3600)),
                    lookback_hours=float(cfg.get("lookback_hours", 48)),
                    min_comparables=int(cfg.get("min_comparables", 2)),
                    min_snapshots=int(cfg.get("min_snapshots", 3)),
                    exclude_sellers=self._own_sellers(), exclude_keys=held, **kw)

    def _deal_cost(self, d: dict[str, Any]) -> Decimal:
        """What taking the deal costs through the guard: price + buy fee + gas allowance."""
        return self.fees.gross_buy(d["market"], dec(d["price"])) + self.gas_allowance(d["market"])

    def _spend_caps(self, ctx: ModuleContext, currencies: set[str]) -> dict[str, tuple[Decimal, str]]:
        """Per currency: (max cost of one deal, where it comes from); absent = no cap."""
        cfg_caps = {k.upper(): dec(v) for k, v in (ctx.config.get("max_price") or {}).items()}
        out: dict[str, tuple[Decimal, str]] = {}
        for cur in sorted(currencies):
            cands = []
            if cur in cfg_caps:
                cands.append((cfg_caps[cur], "module max_price"))
            room = ctx.spend_room(cur)
            if room is not None:
                cands.append((room, "money limits left"))
            if cands:
                out[cur] = min(cands, key=lambda c: c[0])
        return out

    def _fits(self, d: dict[str, Any], caps: dict[str, tuple[Decimal, str]]) -> bool:
        cap = caps.get(d["currency"])
        return cap is None or self._deal_cost(d) <= cap[0]

    def _deal_public(self, d: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in d.items() if not k.startswith("_")}
        tool, action, params = self._take(d)
        out.update(tool=tool, action=action, params=params)
        return out

    def _take(self, d: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        if d["market"] == "telegram":
            return ("telegram_nft_buy_gift", "buy_gift",
                    {"slug": d["item_id"], "currency": d["currency"], "max_price": d["price"]})
        return ("telegram_nft_market_buy", "market_buy",
                {"market": d["market"], "item_id": d["item_id"], "max_price": d["price"], "key": d["key"]})

    # ------------------------------------------------------------------------------
    async def start(self, ctx: ModuleContext) -> None:
        try:
            if await self.acc.connect_existing():
                await self._after_login(ctx)
        except Exception as e:  # noqa: BLE001  (module stays usable for login / Getgems)
            self.acc.last_error = f"{type(e).__name__}: {e}"
            log.warning("telegram session not connected: %s", self.acc.last_error)

    async def stop(self, ctx: ModuleContext) -> None:
        await self.acc.disconnect()
        for m in self.markets.values():
            try:
                await m.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.ton.close()
        except Exception:  # noqa: BLE001
            pass

    async def health(self, ctx: ModuleContext) -> dict[str, Any]:
        from earncore.secrets import mask

        ton_ok = False
        try:
            ton_ok = self.ton.configured()
        except Exception:  # noqa: BLE001
            pass
        tg: dict[str, Any] = {"logged_in": self.acc.logged_in, "session_stored": self.acc.has_session()}
        if self.acc.me_info:
            tg["user"] = self.acc.me_info.get("username") or self.acc.me_info.get("id")
        if not self.acc.logged_in:
            tg["hint"] = "call telegram_nft_login_start(phone)"
        if self.acc.last_error:
            tg["last_error"] = mask(self.acc.last_error)
        return {
            "ok": self.acc.logged_in,
            "telegram": tg,
            "ton_wallet_configured": ton_ok,
            "getgems_api_key": self.gg.configured(),
            "markets_enabled": self.enabled,
            # wallet errors in earn_status show only the exception type; the reason is here
            "market_errors": {n: mask(e) for n in self.enabled
                              if (e := getattr(self.markets[n], "last_error", None))},
            "collector": {**self.collect_state, **await self._watching(ctx)},
        }

    async def _watching(self, ctx: ModuleContext) -> dict[str, Any]:
        try:  # config + cached auto-list only: health does no network I/O
            wl = await self.watch.resolve(ctx.config, cached_only=True)
        except Exception as e:  # noqa: BLE001  (health must never fail)
            return {"watch_collections": ctx.config.get("watch_collections") or [],
                    "watch_error": f"{type(e).__name__}: {e}"[:200]}
        last = self.watch.last_ts()
        return {"watch_collections": wl["collections"], "watching": wl,
                "last_snapshot_age_s": int(time.time()) - last if last else None}

    async def opportunities(self, ctx: ModuleContext) -> list[Opportunity]:
        cfg = ctx.config
        caps = self._spend_caps(ctx, {"TON", "STARS"})
        deals = self._scan(ctx, min_discount_pct=dec(cfg.get("min_discount_pct", 15)),
                           prefer=lambda d: self._fits(d, caps))
        out = []
        for d in deals:
            if not self._fits(d, caps):  # module max_price / money limits: not takeable now
                continue
            tool, action, params = self._take(d)
            risk = "medium" if d["fair_basis"]["comparables_now"] >= 3 and \
                d["fair_basis"]["snapshots"] >= 3 else "high"
            out.append(Opportunity(
                id=f"{d['market']}:{d['key']}:{d['currency']}",
                title=f"{d['collection']} #{d['num']} ({d['model']}) on {d['market']}: "
                      f"{d['price']} {d['currency']} vs fair {d['fair_price']} (-{d['discount_pct']}%)",
                expected_profit=Money(amount=dec(d["expected_profit"]), currency=d["currency"]),
                cost=Money(amount=dec(d["price"]), currency=d["currency"]),
                risk=risk, action=action, params=params,
                details={"tool": tool, **{k: v for k, v in d.items() if not k.startswith("_")}}))
            if len(out) >= int(cfg.get("max_opportunities", 20)):
                break
        return out


async def _sim_ok(data: dict[str, Any]) -> ActionResult:
    return ActionResult(data={**data, "note": "dry run: nothing changed"})


def _gas_ledger(res: dict[str, Any], ref: str) -> list[LedgerEntry]:
    if res.get("gas"):
        return [LedgerEntry(amount=-dec(res["gas"]), currency="TON", category="fee",
                            ref=res.get("tx_hash") or ref, note="network/contract gas (excess refunded)")]
    return []


def _jsonable(d: Any) -> Any:
    if isinstance(d, dict):
        return {k: _jsonable(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_jsonable(v) for v in d]
    if isinstance(d, Decimal):
        return fmt(d)
    return d


__all__ = ["TelegramNftModule", "MarketError"]
