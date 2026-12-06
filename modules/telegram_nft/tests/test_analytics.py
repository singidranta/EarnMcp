import time
from decimal import Decimal

from earncore.testing import ctx_tool, make_runtime_for_test
from tnft_fakes import login

from earnmod_telegram_nft.analytics import Fees, PriceStore, scan
from earnmod_telegram_nft.markets.base import Listing

GG_COLL = "EQAOQdwdw8kGftJCSFgOErM1mBjYPe4DBPq8-AhF6vr9si5N"


def L(slug, price, model="Cozy", seller="7", cur="STARS", market="telegram", **extra):
    num = int(slug.split("-")[1])
    return Listing(market=market, item_id=slug, collection="Plush Pepe", price=Decimal(price), currency=cur,
                   num=num, slug=slug, model=model, backdrop="Black", symbol="Star", seller=seller, extra=extra)


def seed(store: PriceStore) -> None:
    now = int(time.time())
    store.record([L("PlushPepe-10", 1400), L("PlushPepe-2", 1500), L("PlushPepe-3", 1700),
                  L("PlushPepe-4", 5000, model="Gold")], now - 3600)
    store.record([L("PlushPepe-1", 1000), L("PlushPepe-2", 1500), L("PlushPepe-3", 1600),
                  L("PlushPepe-4", 5000, model="Gold")], now)


async def test_scan_math_is_conservative_and_after_fees(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    store = ctx.module.prices
    seed(store)
    fees = Fees.from_config(None)
    deals = scan(store, fees, max_age_s=600, lookback_hours=2, min_snapshots=2, min_discount_pct=Decimal(15))
    assert len(deals) == 1
    d = deals[0]
    # next cheapest Cozy now = 1500, median Cozy floor excluding the item = median(1400, 1500) = 1450
    assert d["key"] == "plushpepe-1" and d["fair_price"] == "1450"
    assert d["fair_basis"]["next_cheapest_same_model"] == "1500"
    assert d["discount_pct"] == "31"
    assert d["confidence"] == "medium" and "2 snapshot(s)" in d["why"]
    assert d["expected_profit"] == "160"  # 1450 * (1 - 20%) - 1000
    assert d["roi_pct"] == "16"
    # filters
    assert scan(store, fees, max_age_s=600, lookback_hours=2, min_snapshots=2, max_price=Decimal(900)) == []
    assert scan(store, fees, max_age_s=600, lookback_hours=2, min_snapshots=2, exclude_sellers={"7"}) == []
    assert scan(store, fees, max_age_s=600, lookback_hours=2, min_snapshots=2, min_discount_pct=Decimal(40)) == []
    # higher fees eat the edge
    pricey = Fees.from_config({"telegram": {"sell_pct": 35}})
    assert scan(store, pricey, max_age_s=600, lookback_hours=2, min_snapshots=2) == []
    # a lone item with no comparables gets no estimate
    store.record([L("PlushPepe-50", 10, model="Rare")])
    assert all(x["model"] != "Rare" for x in scan(store, fees, max_age_s=600, lookback_hours=2, min_snapshots=2,
                                                  min_discount_pct=Decimal(0)))


async def test_history_and_opportunities(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path,
                                    modules={"telegram_nft": {"min_snapshots": 2}})
    seed(ctx.module.prices)
    hist = await ctx_tool(ctx, "price_history")(collection="plush pepe", model="Cozy", hours=2)
    assert [h["floor"] for h in hist] == ["1400", "1000"] and hist[-1]["listings_seen"] == 3
    deals = (await ctx_tool(ctx, "scan_deals")(min_discount_pct=15))["deals"]
    assert deals[0]["tool"] == "telegram_nft_buy_gift"
    assert deals[0]["params"] == {"slug": "PlushPepe-1", "currency": "STARS", "max_price": "1000"}
    ops = await ctx.module.opportunities(ctx)
    assert len(ops) == 1
    op = ops[0]
    assert op.action == "buy_gift" and op.params["slug"] == "PlushPepe-1"
    assert str(op.expected_profit) == "160 STARS" and str(op.cost) == "1000 STARS"
    assert op.risk == "high"  # only 2 comparables / 2 snapshots
    # the opportunity's params are directly runnable through the guard
    res = await ctx.run_money_action(op.action, op.params, cost=op.cost)
    assert res["status"] == "pending"  # default mode=manual


async def test_opportunities_respect_max_price_config(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path,
                                    modules={"telegram_nft": {"max_price": {"STARS": 500},
                                                              "min_snapshots": 2}})
    seed(ctx.module.prices)
    assert await ctx.module.opportunities(ctx) == []


async def test_collect_now_spread_and_collector_job(make_module, world, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, modules={"telegram_nft": {
        "watch_collections": ["Plush Pepe"], "getgems_collections": {"Plush Pepe": GG_COLL}}})
    assert "telegram_nft.collector" in rt.scheduler.jobs
    res = await ctx_tool(ctx, "collect_now")()
    assert "telegram" in res["errors"] and "portals" in res["errors"]  # not logged in yet
    assert res["rows"] == 2  # getgems still works without Telegram
    await login(ctx)
    res = await ctx_tool(ctx, "collect_now")()
    assert res["errors"] == {} and res["rows"] == 2 + 6 + 2  # portals 2, telegram 5 + 1 TON row, getgems 2

    sp = await ctx_tool(ctx, "spread")(collection="Plush Pepe")
    assert sp["floors_ton"] == {"portals": "2.95", "getgems": "2.5"}
    assert sp["buy_on"] == "getgems" and sp["sell_on"] == "portals"
    assert sp["net_spread_ton"] == "0.3025" and sp["profitable"] is True
    same = {s["key"]: s["prices"] for s in sp["same_item_multi_market"]}
    assert same["plushpepe-1"] == {"telegram": "1.5", "portals": "2.95"}

    fl = await ctx_tool(ctx, "floor")(collection="Plush Pepe", model="Gold")
    assert {f["market"]: f["price"] for f in fl["floors"]} == {"telegram": "5000", "getgems": "2.5"}
    health = (await rt.status())["modules"]["telegram_nft"]["health"]
    assert health["collector"]["rows"] == 10 and health["ok"]
