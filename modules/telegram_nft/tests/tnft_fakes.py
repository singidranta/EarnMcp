"""Fakes for telegram_nft tests: a Telethon-like client answering raw TL requests with real
Telethon TL objects (built offline), recorded market JSON, and a fake TON wallet.
No network anywhere."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telethon import errors
from telethon.tl import functions, types

FIX = Path(__file__).parent / "fixtures"
SESSION_SECRET = "1BVtsOK-fake-session-string-SECRET"
ME_ID = 42


def rarity(permille: int) -> Any:
    return types.StarGiftAttributeRarity(permille=permille)


def unique(slug: str, num: int, model: str, backdrop: str = "Black", symbol: str = "Star",
           stars: int | None = 1000, ton_nano: int | None = None, owner: int = 7,
           title: str = "Plush Pepe", gift_id: int = 111, model_doc: int | None = None) -> Any:
    amounts: list[Any] = []
    if stars is not None:
        amounts.append(types.StarsAmount(amount=stars, nanos=0))
    if ton_nano is not None:
        amounts.append(types.StarsTonAmount(amount=ton_nano))
    return types.StarGiftUnique(
        id=num * 10, gift_id=gift_id, title=title, slug=slug, num=num,
        attributes=[
            types.StarGiftAttributeModel(name=model, document=types.DocumentEmpty(id=model_doc or hash(model) % 10**9),
                                         rarity=rarity(15)),
            types.StarGiftAttributeBackdrop(name=backdrop, backdrop_id=hash(backdrop) % 1000, center_color=1,
                                            edge_color=2, pattern_color=3, text_color=4, rarity=rarity(20)),
            types.StarGiftAttributePattern(name=symbol, document=types.DocumentEmpty(id=hash(symbol) % 10**9),
                                           rarity=rarity(5)),
        ],
        availability_issued=5000, availability_total=10000,
        owner_id=types.PeerUser(user_id=owner), resell_amount=amounts or None)


class World:
    """State of the fake Telegram account + market."""

    def __init__(self) -> None:
        self.authorized_sessions: set[str] = set()
        self.twofa = True
        self.calls: list[Any] = []
        self.flood: list[int] = []  # flood waits to raise on the next raw calls
        self.stars = 5000
        self.ton_nano = 3 * 10**9
        self.gift_types = [types.StarGift(id=111, sticker=types.DocumentEmpty(id=1), stars=350,
                                          convert_stars=300, title="Plush Pepe", availability_resale=420,
                                          availability_total=10000, resell_min_stars=900, limited=True)]
        self.resale = [
            unique("PlushPepe-1", 1, "Cozy", stars=900, ton_nano=int(1.5 * 10**9)),
            unique("PlushPepe-2", 2, "Cozy", stars=1500),
            unique("PlushPepe-3", 3, "Cozy", stars=1600),
            unique("PlushPepe-4", 4, "Gold", stars=5000),
            unique("PlushPepe-5", 5, "Cozy", stars=800, owner=ME_ID),  # our own listing
        ]
        self.saved = {"PlushPepe-9": types.SavedStarGift(
            date=datetime(2026, 1, 1, tzinfo=timezone.utc), gift=unique("PlushPepe-9", 9, "Cozy", stars=None,
                                                                        owner=ME_ID),
            msg_id=77, transfer_stars=25, can_resell_at=None)}
        self.sold: list[str] = []
        self.price_updates: list[Any] = []
        self.transfers: list[Any] = []
        self.app_config = {"stars_stargift_resale_commission_permille": 800,
                           "ton_stargift_resale_commission_permille": 900}

    # raw TL dispatch ------------------------------------------------------------
    def handle(self, req: Any) -> Any:
        self.calls.append(req)
        if self.flood:
            raise errors.FloodWaitError(request=req, capture=self.flood.pop(0))
        P = functions.payments
        if isinstance(req, P.GetStarGiftsRequest):
            return types.payments.StarGifts(hash=1, gifts=self.gift_types, chats=[], users=[])
        if isinstance(req, P.GetResaleStarGiftsRequest):
            items = [g for g in self.resale if g.slug not in self.sold]
            if req.attributes:
                want = {getattr(a, "document_id", None) or getattr(a, "backdrop_id", None) for a in req.attributes}
                items = [g for g in items if all(
                    any((getattr(x, "document", None) and x.document.id == w) or getattr(x, "backdrop_id", None) == w
                        for x in g.attributes) for w in want)]
            if req.sort_by_price:
                items.sort(key=lambda g: g.resell_amount[0].amount)
            attrs = None
            if req.attributes_hash is not None:
                seen, attrs = set(), []
                for g in self.resale:
                    for a in g.attributes:
                        if (type(a), a.name) not in seen:
                            seen.add((type(a), a.name))
                            attrs.append(a)
            start = int(req.offset or 0)
            page = items[start:start + req.limit]
            nxt = str(start + req.limit) if start + req.limit < len(items) else None
            return types.payments.ResaleStarGifts(count=len(items), gifts=page, chats=[], users=[],
                                                  next_offset=nxt, attributes=attrs, attributes_hash=1)
        if isinstance(req, P.GetUniqueStarGiftRequest):
            for g in self.resale + [s.gift for s in self.saved.values()]:
                if g.slug == req.slug:
                    return types.payments.UniqueStarGift(gift=g, chats=[], users=[])
            raise errors.RPCError(req, "STARGIFT_SLUG_INVALID", 400)
        if isinstance(req, P.GetPaymentFormRequest):
            inv = req.invoice
            if isinstance(inv, types.InputInvoiceStarGiftResale):
                g = next(g for g in self.resale if g.slug == inv.slug)
                if inv.ton:
                    amt = next(a.amount for a in g.resell_amount if isinstance(a, types.StarsTonAmount))
                    invoice = types.Invoice(currency="TON", prices=[types.LabeledPrice("gift", amt)])
                else:
                    amt = next(a.amount for a in g.resell_amount if isinstance(a, types.StarsAmount))
                    invoice = types.Invoice(currency="XTR", prices=[types.LabeledPrice("gift", amt)])
                return types.payments.PaymentFormStarGift(form_id=999, invoice=invoice)
            if isinstance(inv, types.InputInvoiceStarGiftTransfer):
                sg = self.saved[inv.stargift.slug]
                return types.payments.PaymentFormStarGift(form_id=555, invoice=types.Invoice(
                    currency="XTR", prices=[types.LabeledPrice("transfer", sg.transfer_stars)]))
        if isinstance(req, P.SendStarsFormRequest):
            inv = req.invoice
            if isinstance(inv, types.InputInvoiceStarGiftResale):
                self.sold.append(inv.slug)
            else:
                self.transfers.append(inv)
            return types.payments.PaymentResult(updates=types.Updates([], [], [], 0, 0))
        if isinstance(req, P.GetSavedStarGiftsRequest):
            return types.payments.SavedStarGifts(count=len(self.saved), gifts=list(self.saved.values()),
                                                 chats=[], users=[])
        if isinstance(req, P.GetSavedStarGiftRequest):
            slug = req.stargift[0].slug
            gifts = [self.saved[slug]] if slug in self.saved else []
            return types.payments.SavedStarGifts(count=len(gifts), gifts=gifts, chats=[], users=[])
        if isinstance(req, P.GetStarsStatusRequest):
            bal = types.StarsTonAmount(amount=self.ton_nano) if req.ton else types.StarsAmount(self.stars, 0)
            return types.payments.StarsStatus(balance=bal, chats=[], users=[])
        if isinstance(req, P.UpdateStarGiftPriceRequest):
            self.price_updates.append(req)
            return types.Updates([], [], [], 0, 0)
        if isinstance(req, P.TransferStarGiftRequest):
            self.transfers.append(req)
            return types.Updates([], [], [], 0, 0)
        if isinstance(req, functions.help.GetAppConfigRequest):
            return types.help.AppConfig(hash=1, config=types.JsonObject(value=[
                types.JsonObjectValue(key=k, value=types.JsonNumber(value=v)) for k, v in self.app_config.items()]))
        if isinstance(req, functions.contacts.SearchRequest):
            return SimpleNamespace(chats=[types.Channel(id=5, title="Gift News", photo=types.ChatPhotoEmpty(),
                                                        date=None, broadcast=True, username="giftnews")],
                                   users=[])
        if isinstance(req, functions.channels.JoinChannelRequest):
            return types.Updates([], [], [], 0, 0)
        if isinstance(req, functions.messages.RequestAppWebViewRequest):
            return types.WebViewResultUrl(url="https://portal-market.com/#tgWebAppData=query_id%3DAAH%26user%3D%257B%2522id%2522%253A42%257D%26hash%3Dabc&tgWebAppVersion=8.0",
                                          fullscreen=None, query_id=None)
        raise NotImplementedError(type(req).__name__)


class FakeSession:
    def __init__(self, s: str | None):
        self.s = s

    def save(self) -> str:
        return SESSION_SECRET


ME = types.User(id=ME_ID, username="me_user", first_name="Me", premium=True)
CHANNEL = types.Channel(id=5, title="Gift News", photo=types.ChatPhotoEmpty(), date=None, broadcast=True,
                        username="giftnews")


def msg(i: int, text: str) -> Any:
    return types.Message(id=i, peer_id=types.PeerChannel(5), date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                         message=text, out=False)


class FakeClient:
    def __init__(self, world: World, session: str | None):
        self.world = world
        self.session = FakeSession(session)
        self.authorized = session in world.authorized_sessions if session else False
        self.sent: list[tuple[Any, str]] = []

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def send_code_request(self, phone: str) -> Any:
        return SimpleNamespace(phone_code_hash="hash1", type=types.auth.SentCodeTypeApp(length=5))

    async def sign_in(self, phone: str | None = None, code: str | None = None,
                      phone_code_hash: str | None = None, password: str | None = None) -> Any:
        if password is None:
            if code != "12345":
                raise errors.PhoneCodeInvalidError(request=None)
            if self.world.twofa:
                raise errors.SessionPasswordNeededError(request=None)
        elif password != "pw":
            raise errors.PasswordHashInvalidError(request=None)
        self.authorized = True
        self.world.authorized_sessions.add(SESSION_SECRET)
        return ME

    async def get_me(self) -> Any:
        return ME

    async def log_out(self) -> bool:
        self.world.authorized_sessions.discard(SESSION_SECRET)
        return True

    async def get_dialogs(self, limit: int = 30) -> list[Any]:
        return [SimpleNamespace(id=-1005, name="Gift News", unread_count=3, entity=CHANNEL,
                                message=msg(10, "Plush Pepe floor down"))]

    async def get_messages(self, entity: Any, limit: int = 20, search: str | None = None,
                           offset_id: int = 0) -> list[Any]:
        if self.world.flood:
            raise errors.FloodWaitError(request=None, capture=self.world.flood.pop(0))
        ms = [msg(10, "Plush Pepe floor down"), msg(9, "hello")]
        return [m for m in ms if not search or search.lower() in m.message.lower()][:limit]

    async def send_message(self, entity: Any, text: str, reply_to: int | None = None) -> Any:
        self.sent.append((entity, text))
        return msg(11, text)

    async def get_entity(self, target: Any) -> Any:
        target = target.lower() if isinstance(target, str) else target  # usernames are case-insensitive
        if target in ("giftnews", "@giftnews", 5):
            return CHANNEL
        if target in ("friend", "@friend"):
            return types.User(id=8, username="friend", first_name="Fr")
        if target in ("portals", "me"):
            return types.User(id=900, username="portals", first_name="Portals", bot=True)
        raise ValueError(f"Cannot find any entity corresponding to {target!r}")

    async def get_input_entity(self, target: Any) -> Any:
        e = await self.get_entity(target)
        if isinstance(e, types.User):
            return types.InputPeerUser(user_id=e.id, access_hash=1)
        return types.InputPeerChannel(channel_id=e.id, access_hash=1)

    async def __call__(self, req: Any) -> Any:
        return self.world.handle(req)


class FakeTon:
    """Stands in for TonWalletService (same interface)."""

    def __init__(self, address: str = "UQBvW8Z5huBkMJYdnfAEM5JqTNkuWX3diqYENkWsIL0XggGG"):
        self.addr = address
        self.sent: list[tuple[list[dict[str, Any]], Any]] = []
        self.testnet = False

    def configured(self) -> bool:
        return True

    def address(self) -> str:
        return self.addr

    async def balance(self) -> Any:
        from decimal import Decimal
        return Decimal("12.5")

    async def send(self, messages: list[dict[str, Any]], max_total: Any, expected_from: str | None = None) -> dict:
        from earnmod_telegram_nft.ton import tx_total_nano
        from earnmod_telegram_nft.util import MarketError, nano_to_ton

        if nano_to_ton(tx_total_nano(messages)) > max_total:
            raise MarketError("over max_total")
        self.sent.append((messages, max_total))
        return {"tx_hash": "abc123", "sent_ton": nano_to_ton(tx_total_nano(messages))}

    async def close(self) -> None: ...


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


class MarketHTTP:
    """httpx MockTransport routing Portals and Getgems requests to recorded fixtures."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.portals_401_once = False
        self.gg_nft = load("getgems_nft.json")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "portal-market.com":
            if self.portals_401_once:
                self.portals_401_once = False
                return httpx.Response(401, json={"detail": "expired"})
            if path == "/api/nfts/search":
                data = load("portals_search.json")
                model = request.url.params.get("filter_by_models")
                if model:
                    data["results"] = [r for r in data["results"]
                                       if any(a["type"] == "model" and a["value"] == model for a in r["attributes"])]
                return httpx.Response(200, json=data)
            if path == "/api/collections":
                return httpx.Response(200, json={"collections": [
                    {"id": "pp-uuid", "name": "Plush Pepe", "short_name": "plushpepe"},
                    {"id": "dc-uuid", "name": "Durov\u2019s Cap", "short_name": "durovscap"}]})
            if path == "/api/collections/floors":
                return httpx.Response(200, json={"floorPrices": {"plushpepe": "2.9"}})
            if path == "/api/nfts" and request.method == "POST":
                return httpx.Response(204)
            if path == "/api/nfts/bulk-list":
                return httpx.Response(200, json={"successful_nfts": ["x"], "failed_nfts": []})
            if path == "/api/users/wallets/":
                return httpx.Response(200, json={"balance": "7.25", "frozen_funds": "0"})
        if host == "api.getgems.io":
            if "Authorization" not in request.headers:
                return httpx.Response(401, json={"name": "Unauthorized"})
            if path.startswith("/public-api/v1/nfts/on-sale/"):
                return httpx.Response(200, json=load("getgems_on_sale.json"))
            if path.startswith("/public-api/v1/collection/stats/"):
                return httpx.Response(200, json={"success": True, "response": {
                    "floorPrice": 2.5, "floorPriceNano": "2500000000", "itemsCount": 10000,
                    "totalVolumeSold": "1", "holders": 3000}})
            if path.startswith("/public-api/v1/nft/"):
                return httpx.Response(200, json={"success": True, "response": self.gg_nft})
            if path.startswith("/public-api/v1/nfts/buy-fix-price/"):
                return httpx.Response(200, json=load("getgems_buy_tx.json"))
            if path.startswith("/public-api/v1/nfts/put-on-sale-fix-price/"):
                body = json.loads(request.content)
                assert body["fullPrice"].isdigit()
                return httpx.Response(200, json={"success": True, "response": {
                    "uuid": "u2", "from": None, "timeout": "1", "list": [
                        {"to": body["ownerAddress"], "amount": "150000000", "payload": None}]}})
        return httpx.Response(404, json={"error": f"no fixture for {request.method} {request.url}"})


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def http() -> MarketHTTP:
    return MarketHTTP()


@pytest.fixture
def make_module(world: World, http: MarketHTTP):
    from earnmod_telegram_nft.module import TelegramNftModule

    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    def make(ton: Any = None) -> Any:
        m = TelegramNftModule(client_factory=lambda s: FakeClient(world, s),
                              http_transport=httpx.MockTransport(http), ton_wallet=ton or FakeTon(),
                              sleep=fake_sleep, min_interval_s=0)
        m.sleeps = sleeps
        return m

    return make


@pytest.fixture(autouse=True)
def _secrets(monkeypatch):
    monkeypatch.setenv("TELEGRAM_NFT_API_ID", "123456")
    monkeypatch.setenv("TELEGRAM_NFT_API_HASH", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("TELEGRAM_NFT_GETGEMS_API_KEY", "gg-test-key-123")


async def login(ctx: Any) -> None:
    from earncore.testing import ctx_tool

    await ctx_tool(ctx, "login_start")(phone="+10000000000")
    r = await ctx_tool(ctx, "login_code")(code="12345")
    if r.get("status") == "password_needed":
        r = await ctx_tool(ctx, "login_password")(password="pw")
    assert r["status"] == "logged_in", r
