import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from earncore.testing import ctx_tool, make_runtime_for_test
from tnft_fakes import login

from earnmod_telegram_nft.ton import TonWalletService
from earnmod_telegram_nft.util import MarketError

GG_COLL = "EQAOQdwdw8kGftJCSFgOErM1mBjYPe4DBPq8-AhF6vr9si5N"
GG_NFT = "EQC8w8ABJR9wt3ZoXkgXdJZmQDU1-_rPggTJ5NtWiC0TxIAw"


async def test_portals_listings_auth_and_refresh(make_module, world, http, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    res = await ctx_tool(ctx, "market_listings")(market="portals", collection="plush pepe")
    assert "error" in res or res == []  # not logged in: no auth possible
    await login(ctx)
    res = await ctx_tool(ctx, "market_listings")(market="portals", collection="plush pepe", model="cozy")
    assert [x["price"] for x in res] == ["2.95", "3.1"]
    assert res[0]["slug"] == "PlushPepe-1" and res[0]["key"] == "plushpepe-1" and res[0]["currency"] == "TON"
    req = http.requests[-1]
    assert req.headers["Authorization"] == "tma query_id=AAH&user=%7B%22id%22%3A42%7D&hash=abc"
    assert "filter_by_collections=Plush+Pepe" in str(req.url) and "filter_by_models=Cozy" in str(req.url)
    webviews = lambda: sum(type(c).__name__ == "RequestAppWebViewRequest" for c in world.calls)  # noqa: E731
    assert webviews() == 1
    http.portals_401_once = True  # expired initData -> fetch a fresh one and retry once
    assert len(await ctx_tool(ctx, "market_listings")(market="portals", collection="Plush Pepe")) == 2
    assert webviews() == 2


async def test_portals_buy_list_cancel(make_module, world, http, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, mode="auto", dry_run=False)
    await login(ctx)
    res = await ctx_tool(ctx, "market_buy")(market="portals", item_id="bbbb", max_price="2.95", key="plushpepe-1")
    assert res["status"] == "executed", res
    body = json.loads(http.requests[-1].content)
    assert body == {"nft_details": [{"id": "bbbb", "price": "2.95"}]}
    assert rt.ledger.pnl()["total"]["TON"]["spent"] == "2.95"
    res = await ctx_tool(ctx, "market_list")(market="portals", item_id="bbbb", price="4")
    assert res["status"] == "executed"
    assert json.loads(http.requests[-1].content) == {"nft_prices": [{"nft_id": "bbbb", "price": "4"}]}
    res = await ctx_tool(ctx, "market_cancel")(market="portals", item_id="bbbb")
    assert res["error"] == "unsupported" and "Mini App" not in res.get("status", "")
    wallets = (await rt.status())["modules"]["telegram_nft"]["wallets"]
    assert {"wallet": "portals:balance", "balances": ["7.25 TON"]} in wallets


async def test_getgems_listings_floor_and_names(make_module, http, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, modules={
        "telegram_nft": {"getgems_collections": {"Plush Pepe": GG_COLL}}})
    res = await ctx_tool(ctx, "market_listings")(market="getgems", collection=GG_COLL)
    assert [(x["num"], x["price"]) for x in res] == [(303, "2.5"), (202, "4")]  # USDT sale skipped
    cozy = await ctx_tool(ctx, "market_listings")(market="getgems", collection="plush pepe", model="cozy")
    assert len(cozy) == 1 and cozy[0]["extra"]["seller_fees_pct"] == "10"
    assert http.requests[-1].headers["Authorization"] == "gg-test-key-123"
    fl = await ctx_tool(ctx, "floor")(collection="Plush Pepe", markets=["getgems"])
    assert fl["floors"][0]["price"] == "2.5"
    nft = await ctx_tool(ctx, "getgems_nft")(address=GG_NFT)
    assert nft["price"] == "4" and nft["royalty"] == "0.2" and nft["model"] == "Cozy"
    assert "no Getgems address" in (await ctx_tool(ctx, "market_listings")(market="getgems",
                                                                             collection="Unknown"))["error"]


async def test_getgems_needs_api_key(make_module, tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_NFT_GETGEMS_API_KEY")
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    res = await ctx_tool(ctx, "getgems_nft")(address=GG_NFT)
    assert "TELEGRAM_NFT_GETGEMS_API_KEY" in res["error"]


async def test_getgems_buy_and_list_sign_with_wallet(make_module, http, tmp_path):
    mod = make_module()
    rt, ctx = make_runtime_for_test(mod, tmp_path, mode="auto", dry_run=False)
    ton = mod.ton
    res = await ctx_tool(ctx, "market_buy")(market="getgems", item_id=GG_NFT, max_price="3")
    assert res["status"] == "failed" and "> max 3" in res["error"] and not ton.sent
    res = await ctx_tool(ctx, "market_buy")(market="getgems", item_id=GG_NFT, max_price="4")
    assert res["status"] == "executed", res
    msgs, max_total = ton.sent[-1]
    assert msgs[0]["amount"] == "4100000000" and max_total == Decimal("4.25")
    assert json.loads(http.requests[-1].content) == {"version": "v1,s:x:TON,m:y"}
    pnl = rt.ledger.pnl()["total"]["TON"]
    assert pnl["spent"] == "4.1"  # 4 price + 0.1 gas booked as fee
    res = await ctx_tool(ctx, "market_list")(market="getgems", item_id=GG_NFT, price="6")
    assert res["status"] == "executed", res
    body = json.loads(http.requests[-1].content)
    assert body == {"ownerAddress": ton.address(), "fullPrice": "6000000000", "currency": "TON"}


async def test_getgems_dry_run_checks_price_without_signing(make_module, http, tmp_path):
    mod = make_module()
    rt, ctx = make_runtime_for_test(mod, tmp_path, mode="auto", dry_run=True)
    res = await ctx_tool(ctx, "market_buy")(market="getgems", item_id=GG_NFT, max_price="5")
    assert res["status"] == "simulated" and res["data"]["price"] == "4" and not mod.ton.sent


async def test_markets_status_and_stubs(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    st = {m["market"]: m for m in await ctx_tool(ctx, "markets")()}
    assert st["telegram"]["official_api"] and not st["telegram"]["available"]
    assert st["getgems"]["available"] and "buy" in st["getgems"]["implemented"]
    assert "cancel" not in st["portals"]["implemented"]
    assert st["tonnel"]["implemented"] == [] and "not implemented" in st["tonnel"]["reason"]
    res = await ctx_tool(ctx, "market_listings")(market="tonnel", collection="x")
    assert res["error"] == "unsupported"
    res = await ctx_tool(ctx, "market_buy")(market="mrkt", item_id="1", max_price="1")
    assert res["error"] == "unsupported"


# --- the real TON signer, offline ------------------------------------------------------
class _FakeTonWallet:
    def __init__(self):
        self.batches = []

    async def batch_transfer_message(self, msgs):
        self.batches.append(msgs)
        return SimpleNamespace(normalized_hash="deadbeef")


@pytest.fixture
def signer(monkeypatch):
    from ton_core import NetworkGlobalID
    from tonutils.clients import ToncenterClient
    from tonutils.contracts.wallet import WalletV5R1

    _, _, _, words = WalletV5R1.create(ToncenterClient(NetworkGlobalID.MAINNET))
    svc = TonWalletService(lambda: " ".join(words))
    fake = _FakeTonWallet()

    async def connected():
        return fake

    monkeypatch.setattr(svc, "_connected", connected)
    return svc, fake


async def test_ton_signer_checks_and_builds_messages(signer):
    svc, fake = signer
    msg = {"to": "EQB5HQfjevz9su4ZQGcDT_4IB0IUGh5PM2vAXPU2e4O6_d2j", "amount": "4100000000",
           "payload": "te6ccgEBAQEADgAAGF/MPRQAAAAAAAAAAA=="}
    with pytest.raises(MarketError, match="allowed"):
        await svc.send([msg], max_total=Decimal("4"))
    with pytest.raises(MarketError, match="another wallet"):
        await svc.send([msg], max_total=Decimal("5"), expected_from=msg["to"])
    with pytest.raises(MarketError, match="messages"):
        await svc.send([msg] * 5, max_total=Decimal("100"))
    res = await svc.send([msg], max_total=Decimal("4.25"), expected_from=svc.address())
    assert res == {"tx_hash": "deadbeef", "sent_ton": Decimal("4.1")}
    wm = fake.batches[0][0]
    assert wm.send_mode == 3 and wm.message.info.value.grams == 4_100_000_000
    assert wm.message.info.dest.to_str() == msg["to"]
    assert wm.message.body.hash == __import__("ton_core").Cell.one_from_boc(
        __import__("base64").b64decode(msg["payload"])).hash
    assert svc.address().startswith("UQ")
