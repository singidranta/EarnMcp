"""scan_deals / opportunities only offer deals the money limits let the user take."""
import time
from decimal import Decimal

from earncore.testing import ctx_tool, make_runtime_for_test

from earnmod_telegram_nft.markets.base import Listing


def L(slug, price, model="Cozy", cur="TON"):
    return Listing(market="telegram", item_id=slug, collection="Plush Pepe", price=Decimal(price),
                   currency=cur, num=int(slug.split("-")[1]), slug=slug, model=model, backdrop="Black",
                   symbol="Star", seller="7")


def seed(store) -> None:
    """Two deals in TON: a cheap Cozy at 3 (fair ~5) and an expensive Gold at 7000 (fair ~10000)."""
    now = int(time.time())
    for ts in (now - 7200, now - 3600, now):  # 3 snapshots = min_snapshots
        store.record([L("PlushPepe-1", 3), L("PlushPepe-2", 5), L("PlushPepe-3", 5),
                      L("PlushPepe-10", 7000, model="Gold"), L("PlushPepe-11", 10000, model="Gold"),
                      L("PlushPepe-12", 10000, model="Gold")], ts)


def keys(res):
    return [d["key"] for d in res["deals"]]


async def test_deals_over_per_action_limit_are_hidden_by_default(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, mode="limits",
                                    limits={"per_action": {"TON": 5, "STARS": 1000}})
    seed(ctx.module.prices)
    scan_deals = ctx_tool(ctx, "scan_deals")
    res = await scan_deals(min_discount_pct=15)
    assert keys(res) == ["plushpepe-1"]
    assert res["cap"] == {"TON": "5"} and res["filtered_over_limit"] == 1
    assert "include_over_limit" in res["note"]
    # deliberately asking for expensive deals shows them, marked
    res = await scan_deals(min_discount_pct=15, include_over_limit=True)
    assert set(keys(res)) == {"plushpepe-1", "plushpepe-10"}
    over = [d for d in res["deals"] if d.get("over_limit")]
    assert [d["key"] for d in over] == ["plushpepe-10"] and res["over_limit"] == 1
    assert "filtered_over_limit" not in res
    # opportunities apply the same cap
    ops = await ctx.module.opportunities(ctx)
    assert [o.params["slug"] for o in ops] == ["PlushPepe-1"]


async def test_explicit_max_price_lower_than_limit_wins(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, mode="limits",
                                    limits={"per_action": {"TON": 5}})
    seed(ctx.module.prices)
    scan_deals = ctx_tool(ctx, "scan_deals")
    assert keys(await scan_deals(min_discount_pct=15, max_price="2")) == []
    assert keys(await scan_deals(min_discount_pct=15, max_price="2", include_over_limit=True)) == []
    assert keys(await scan_deals(min_discount_pct=15, max_price="4")) == ["plushpepe-1"]


async def test_daily_room_and_module_max_price_tighten_the_cap(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path, mode="limits",
                                    limits={"per_action": {"TON": 50}, "daily": {"TON": 20}},
                                    modules={"telegram_nft": {"max_price": {"TON": 10}}})
    seed(ctx.module.prices)
    res = await ctx_tool(ctx, "scan_deals")(min_discount_pct=15)
    assert keys(res) == ["plushpepe-1"] and res["cap"] == {"TON": "10"}
    assert "module max_price" in res["note"]


async def test_no_limits_means_no_cap(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    seed(ctx.module.prices)
    res = await ctx_tool(ctx, "scan_deals")(min_discount_pct=15)
    assert set(keys(res)) == {"plushpepe-1", "plushpepe-10"}
    assert "cap" not in res and "filtered_over_limit" not in res


async def test_cheaper_listing_of_same_gift_wins_when_best_is_over_cap(make_module, tmp_path):
    """Same gift on two markets: the higher-ROI listing is over the cap, the other fits -> offered."""
    from earnmod_telegram_nft.analytics import scan
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    m = ctx.module
    now = int(time.time())

    def G(market, price, slug="PlushPepe-1", model="Cozy"):
        return Listing(market=market, item_id=slug, collection="Plush Pepe", price=Decimal(price),
                       currency="TON", num=int(slug.split("-")[1]), slug=slug, model=model,
                       backdrop="Black", symbol="Star", seller="7")
    for ts in (now - 7200, now - 3600, now):
        m.prices.record([G("telegram", 3), G("telegram", 10, "PlushPepe-2"), G("telegram", 10, "PlushPepe-3"),
                         G("portals", 6), G("portals", 6.5, "PlushPepe-2"), G("portals", 6.5, "PlushPepe-3")], ts)
    kw = dict(max_age_s=3600, lookback_hours=48, min_discount_pct=Decimal(5), min_snapshots=3)
    best = scan(m.prices, m.fees, **kw)
    assert len(best) == 1 and best[0]["market"] == "telegram"  # higher ROI wins without a preference
    picked = scan(m.prices, m.fees, prefer=lambda d: Decimal(d["price"]) > 5, **kw)
    assert len(picked) == 1 and picked[0]["market"] == "portals"
