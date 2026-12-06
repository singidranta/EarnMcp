"""scan() needs real price history before it calls a listing a deal."""

import time
from decimal import Decimal

from earncore.testing import ctx_tool, make_runtime_for_test

from earnmod_telegram_nft.analytics import Fees, PriceStore, scan
from earnmod_telegram_nft.markets.base import Listing


def L(slug, price, model="Cozy"):
    return Listing(market="telegram", item_id=slug, collection="Plush Pepe", price=Decimal(price),
                   currency="STARS", num=int(slug.split("-")[1]), slug=slug, model=model,
                   backdrop="Black", symbol="Star", seller="7")


def book() -> list[Listing]:
    return [L("PlushPepe-1", 1000), L("PlushPepe-2", 1500), L("PlushPepe-3", 1550),
            L("PlushPepe-4", 1600)]


def history(store: PriceStore, n: int, floors: list[int] | None = None) -> None:
    """n older snapshots (one per 10 min) without the cheap item, then the current one with it."""
    now = int(time.time())
    floors = floors or [1500] * n
    for i, f in enumerate(floors):
        store.record([L("PlushPepe-2", f), L("PlushPepe-3", f + 50), L("PlushPepe-4", f + 100)],
                     now - (n - i) * 600)
    store.record(book(), now)


def run(store, **kw):
    return scan(store, Fees.from_config(None), max_age_s=300, lookback_hours=24,
                min_discount_pct=Decimal(10), **kw)


async def test_single_snapshot_is_not_a_deal(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    store = ctx.module.prices
    store.record(book())  # one snapshot: 1000 next to 1500 proves nothing
    assert run(store) == []
    low = run(store, allow_low_confidence=True)
    assert len(low) == 1 and low[0]["confidence"] == "low"
    assert "1 snapshot(s)" in low[0]["why"] and "need 3" in low[0]["why"]
    # the tool hides it by default and shows it, marked, with the flag
    assert (await ctx_tool(ctx, "scan_deals")())["deals"] == []
    shown = (await ctx_tool(ctx, "scan_deals")(allow_low_confidence=True))["deals"]
    assert shown[0]["confidence"] == "low" and shown[0]["why"]
    # opportunities never surface low-confidence deals
    assert await ctx.module.opportunities(ctx) == []


async def test_enough_snapshots_make_a_deal_with_confidence(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    store = ctx.module.prices
    history(store, 2)  # 2 old + current = 3 snapshots of the floor
    deals = run(store)
    assert len(deals) == 1
    d = deals[0]
    assert d["key"] == "plushpepe-1" and d["confidence"] == "medium"
    assert d["fair_basis"]["snapshots"] == 3 and d["fair_basis"]["comparables_now"] == 3
    assert d["fair_price"] == "1500"  # min(next cheapest 1500, median floor 1500)
    assert "3 snapshot(s)" in d["why"]
    deals = (await ctx_tool(ctx, "scan_deals")())["deals"]
    assert deals[0]["confidence"] == "medium" and deals[0]["tool"] == "telegram_nft_buy_gift"


async def test_long_stable_history_is_high_confidence(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    history(ctx.module.prices, 6)
    assert run(ctx.module.prices)[0]["confidence"] == "high"


async def test_min_snapshots_from_config(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path,
                                    modules={"telegram_nft": {"min_snapshots": 5}})
    history(ctx.module.prices, 2)  # 3 snapshots < 5
    assert (await ctx_tool(ctx, "scan_deals")())["deals"] == []
    assert (await ctx_tool(ctx, "scan_deals")(allow_low_confidence=True))["deals"][0]["confidence"] == "low"


async def test_volatile_floor_is_downgraded_and_fair_is_conservative(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    store = ctx.module.prices
    # floor swung 1200 -> 3000: the median is not a price you can count on
    history(store, 4, floors=[1200, 3000, 1300, 2800])
    assert run(store) == []
    d = run(store, allow_low_confidence=True)[0]
    assert d["confidence"] == "low" and "volatile" in d["why"]
    assert Decimal(d["fair_price"]) <= Decimal(1500)  # never above the next-cheapest listing now


async def test_empty_scan_without_data_says_so(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    res = await ctx_tool(ctx, "scan_deals")()
    assert res["deals"] == [] and "no price snapshots yet" in res["note"]
    assert "NOT 'no deals" in res["note"]
