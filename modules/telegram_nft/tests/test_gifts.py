from telethon.tl import functions, types

from earncore.testing import ctx_tool, make_runtime_for_test
from tnft_fakes import login

P = functions.payments


async def _ctx(make_module, tmp_path, **cfg):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, **cfg)
    await login(ctx)
    return rt, ctx


async def test_collections_resale_filters_and_info(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path)
    cols = await ctx_tool(ctx, "gift_collections")()
    assert cols[0] == {"gift_id": 111, "collection": "Plush Pepe", "on_resale": 420, "floor_stars": 900,
                       "total": 10000, "original_price_stars": 350, "sold_out": False}
    res = await ctx_tool(ctx, "resale_listings")(collection="plush pepe", model="cozy")
    assert [x["slug"] for x in res["listings"]] == ["PlushPepe-5", "PlushPepe-1", "PlushPepe-2", "PlushPepe-3"]
    first = res["listings"][1]
    assert first["price"] == "900" and first["currency"] == "STARS" and first["extra"]["price_ton"] == "1.5"
    req = [c for c in world.calls if isinstance(c, P.GetResaleStarGiftsRequest) and c.attributes][-1]
    assert isinstance(req.attributes[0], types.StarGiftAttributeIdModel) and req.sort_by_price
    bad = await ctx_tool(ctx, "resale_listings")(collection="Plush Pepe", model="Nope")
    assert "no model 'Nope'" in bad["error"] and "Cozy" in bad["error"]
    assert "unknown gift collection" in (await ctx_tool(ctx, "resale_listings")(collection="Xyz"))["error"]
    attrs = await ctx_tool(ctx, "gift_attributes")(collection="Plush Pepe")
    assert attrs["models"] == ["Cozy", "Gold"]
    info = await ctx_tool(ctx, "gift_info")(slug="PlushPepe-1")
    assert info["model"] == "Cozy" and info["model_rarity"] == "1.5%" and info["price_ton"] == "1.5"


async def test_my_gifts_and_balances_wallet(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path)
    g = await ctx_tool(ctx, "my_gifts")()
    assert g["gifts"][0]["slug"] == "PlushPepe-9" and g["gifts"][0]["transfer_stars"] == 25
    assert await ctx_tool(ctx, "stars_balance")() == {"STARS": "5000", "TON": "3"}
    wallets = (await rt.status())["modules"]["telegram_nft"]["wallets"]
    assert {"wallet": "telegram:balance", "balances": ["5000 STARS", "3 TON"]} in wallets


async def test_buy_gift_auto_executes_and_books(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="auto", dry_run=False)
    res = await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-1")
    assert res["status"] == "executed", res
    assert world.sold == ["PlushPepe-1"]
    assert rt.ledger.pnl()["total"]["STARS"]["spent"] == "900"
    pos = await ctx_tool(ctx, "positions")()
    assert pos["positions"][0]["item_key"] == "plushpepe-1" and pos["positions"][0]["cost"] == "900"


async def test_buy_gift_for_ton(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="auto", dry_run=False)
    res = await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-1", currency="TON")
    assert res["status"] == "executed" and res["data"]["currency"] == "TON"
    assert rt.ledger.pnl()["total"]["TON"]["spent"] == "1.5"
    assert (await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-2", currency="TON"))["error"].endswith("for TON")


async def test_buy_gift_guards(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="auto", dry_run=False)
    # max below current price -> refused before the guard
    assert "above max_price" in (await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-2", max_price="1000"))["error"]
    # price rises between approval and execution -> the handler refuses
    world.resale[1].resell_amount = [types.StarsAmount(amount=1500, nanos=0)]
    res = await ctx.run_money_action("buy_gift", {"slug": "PlushPepe-2", "currency": "STARS",
                                                  "max_price": "1400"})
    assert res["status"] == "failed" and "price rose" in res["error"]
    # buying our own listing would be wash trading
    res = await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-5")
    assert res["status"] == "failed" and "wash trading" in res["error"]
    assert world.sold == [] and not any(isinstance(c, P.SendStarsFormRequest) for c in world.calls)


async def test_buy_gift_dry_run_never_pays(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="auto", dry_run=True)
    res = await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-1", max_price="1000")
    assert res["status"] == "simulated" and res["data"]["price"] == "900"
    assert not any(isinstance(c, P.SendStarsFormRequest) for c in world.calls)
    assert rt.ledger.pnl(simulated=True)["total"]["STARS"]["spent"] == "900"


async def test_buy_gift_manual_needs_approval(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="manual", dry_run=False)
    res = await ctx_tool(ctx, "buy_gift")(slug="PlushPepe-1")
    assert res["status"] == "pending" and world.sold == []
    dec = await rt.guard.approve(res["approval_id"])
    assert dec.status == "executed" and world.sold == ["PlushPepe-1"]


async def test_list_unlist_gift(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="auto", dry_run=False)
    res = await ctx_tool(ctx, "list_gift")(slug="PlushPepe-9", price="2000")
    assert res["status"] == "executed", res
    req = world.price_updates[-1]
    assert req.stargift.slug == "PlushPepe-9" and req.resell_amount.amount == 2000
    res = await ctx_tool(ctx, "list_gift")(slug="PlushPepe-9", price="2.5", currency="TON")
    assert world.price_updates[-1].resell_amount == types.StarsTonAmount(amount=2_500_000_000)
    assert "whole number" in (await ctx_tool(ctx, "list_gift")(slug="PlushPepe-9", price="2.5"))["error"]
    assert (await ctx_tool(ctx, "unlist_gift")(slug="PlushPepe-9"))["status"] == "executed"
    assert world.price_updates[-1].resell_amount.amount == 0
    # not our gift
    assert "not in your account" in (await ctx_tool(ctx, "list_gift")(slug="PlushPepe-1", price="10"))["error"]


async def test_transfer_gift_whitelist_and_fee(make_module, world, tmp_path):
    rt, ctx = await _ctx(make_module, tmp_path, mode="auto", dry_run=False)
    res = await ctx_tool(ctx, "transfer_gift")(slug="PlushPepe-9", to="@friend")
    assert res["status"] == "denied" and "whitelist" in res["reason"] and not world.transfers

    rt, ctx = make_runtime_for_test(ctx.module.__class__(client_factory=ctx.module.acc._factory),
                                    tmp_path / "b", mode="auto", dry_run=False, whitelist=["tg:friend"],
                                    limits={"per_action": {"STARS": 100}})
    await login(ctx)
    res = await ctx_tool(ctx, "transfer_gift")(slug="PlushPepe-9", to="@Friend")
    assert res["status"] == "executed", res
    assert isinstance(world.transfers[-1], types.InputInvoiceStarGiftTransfer)
    assert rt.ledger.pnl()["total"]["STARS"]["spent"] == "25"
