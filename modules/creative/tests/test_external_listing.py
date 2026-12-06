"""Listings, research and sales done outside the module (e.g. the Gumroad connector in Claude)."""

from decimal import Decimal

from earncore.testing import ctx_tool
from earnmod_creative.external import GUMROAD_HINT, percentile, research_from_listings


async def _asset(ctx):
    a = await ctx_tool(ctx, "generate_image")(prompt="cat sticker")
    if a.get("status") == "executed":
        return a["asset_id"]
    raise AssertionError(a)


async def test_register_listing_appears_and_updates(make, api, keys):
    rt, ctx = make()
    aid = await _asset(ctx)
    r = await ctx_tool(ctx, "register_listing")(asset_id=aid, marketplace="gumroad",
                                                external_id="gc1", url="https://x.gumroad.com/l/a",
                                                price="7.5", currency="usd")
    assert r["created"] and r["listing"]["status"] == "draft"
    ls = await ctx_tool(ctx, "listings")(marketplace="gumroad")
    assert [(x["external_id"], x["price"], x["currency"]) for x in ls] == [("gc1", "7.5", "USD")]
    assert "gumroad_connector" in ls[0]["note"]
    # draft -> live: same row updated, asset marked listed
    r2 = await ctx_tool(ctx, "register_listing")(asset_id=aid, marketplace="gumroad",
                                                 external_id="gc1", status="live")
    assert not r2["created"] and r2["listing"]["status"] == "live"
    assert r2["listing"]["url"] == "https://x.gumroad.com/l/a"
    assert len(await ctx_tool(ctx, "listings")()) == 1
    a = await ctx_tool(ctx, "get_asset")(asset_id=aid)
    assert a["status"] == "listed" and a["price"] == "7.5"
    bad = await ctx_tool(ctx, "register_listing")(asset_id=aid, marketplace="gumroad",
                                                  external_id="gc2", status="published")
    assert "error" in bad


async def test_connector_sales_booked_once(make, api, keys):
    rt, ctx = make()
    aid = await _asset(ctx)
    await ctx_tool(ctx, "register_listing")(asset_id=aid, marketplace="gumroad",
                                            external_id="gc1", price="10", status="live")
    sales = [
        {"ref": "s1", "product_id": "gc1", "amount": "10", "fee": "1.50", "currency": "USD",
         "ts": "2026-12-01T10:00:00Z", "product_name": "Cat"},
        {"id": "s2", "product_id": "gc1", "amount_cents": 1000, "fee_cents": 150},
        {"ref": "s3", "product_id": "gc1", "amount": "10", "refunded": True},
        {"ref": "s4", "product_id": "someone_else", "amount": "5"},
    ]
    r = await ctx_tool(ctx, "record_sales")(marketplace="gumroad", sales=sales)
    assert [b["status"] for b in r["booked"]] == ["executed", "executed"]
    assert r["ignored_refunded_or_zero"] == 1
    assert r["not_from_this_module"] == [{"ref": "s4", "product": ""}]
    again = await ctx_tool(ctx, "record_sales")(marketplace="gumroad", sales=sales)
    assert again["booked"] == [] and again["already_recorded"] == 2
    pnl = await ctx_tool(ctx, "pnl")(asset_id=aid)
    row = pnl["assets"][0]
    assert row["sales_count"] == 2 and row["net_income"] == {"USD": "17.00"}


async def test_record_sale_dedups_by_ref(make, api, keys):
    rt, ctx = make(mode="manual")
    rs = ctx_tool(ctx, "record_sale")
    first = await rs(amount="12", marketplace="gumroad", ref="ord-1", fee="1")
    assert first["status"] == "executed"  # bookkeeping: no approval needed
    second = await rs(amount="12", marketplace="gumroad", ref="ord-1", fee="1")
    assert second["status"] == "failed" and "already" in second["error"]
    other_market = await rs(amount="12", marketplace="cgtrader", ref="ord-1")
    assert other_market["status"] == "executed"
    pnl = await ctx_tool(ctx, "pnl")()
    assert pnl["ledger"]


def test_percentiles_match_linear_interpolation():
    vals = [Decimal(v) for v in ("5", "9", "15", "24", "40")]
    assert percentile(vals, 0.5) == Decimal("15")
    assert percentile(vals, 0.25) == Decimal("9")
    assert percentile([Decimal("10")], 0.75) == Decimal("10")
    r = research_from_listings("q", "gumroad", [{"title": "a", "price": "$4", "currency": "usd"}],
                               "USD")
    assert r["price"] == {"p25": "4", "p50": "4", "p75": "4"} and "warning" in r


async def test_record_research_feeds_opportunities(make, api):
    rt, ctx = make(config={"max_supply": 50, "min_median_price": "5"})
    listings = [
        {"title": "Barrels A", "price": "9", "currency": "USD", "sales": 3, "url": "https://a"},
        {"title": "Barrels B", "price": "15", "currency": "USD", "sales": 40, "url": "https://b"},
        {"title": "Barrels C", "price": "24", "currency": "USD"},
        {"title": "Free pack", "price": "0", "currency": "USD"},
        {"title": "Euro pack", "price": "12", "currency": "EUR"},
    ]
    r = await ctx_tool(ctx, "record_research")(query="low poly barrels", marketplace="gumroad",
                                               listings=listings, total_results=12)
    assert r["stored"] and r["paid_listings"] == 12 and r["sample_size"] == 3
    assert r["price"] == {"p25": "12", "p50": "15", "p75": "19.5"}
    assert r["skipped"] == {"free": 1, "other_currency": 1, "no_price": 0}
    assert r["examples"][0]["name"] == "Barrels B"
    ops = await ctx.module.opportunities(ctx)
    assert len(ops) == 1 and ops[0].details["price_p50"] == "15"
    tpl = await ctx_tool(ctx, "capabilities")()
    assert tpl["hint"] == GUMROAD_HINT  # no token in this test


async def test_hint_when_gumroad_token_missing(make, api, monkeypatch):
    monkeypatch.delenv("CREATIVE_GUMROAD_TOKEN", raising=False)
    monkeypatch.setenv("CREATIVE_OPENAI_KEY", "openai-secret-key-123")
    rt, ctx = make()
    caps = await ctx_tool(ctx, "capabilities")()
    assert "creative_register_listing" in caps["hint"] and "~/.earnmcp/.env" in caps["hint"]
    res = await ctx_tool(ctx, "market_research")(query="barrels")
    assert "error" in res and res["hint"] == GUMROAD_HINT
    sync = await ctx_tool(ctx, "sync_sales")(marketplace="gumroad")
    assert sync["hint"] == GUMROAD_HINT
    aid = await _asset_with_copy_no_token(ctx)
    pub = await ctx_tool(ctx, "publish")(asset_id=aid, marketplace="gumroad", price="5")
    assert "error" in pub and pub["hint"] == GUMROAD_HINT


async def test_no_hint_when_token_set(make, api, keys):
    rt, ctx = make()
    caps = await ctx_tool(ctx, "capabilities")()
    assert "hint" not in caps


async def _asset_with_copy_no_token(ctx):
    aid = await _asset(ctx)
    await ctx_tool(ctx, "set_listing_copy")(asset_id=aid, title="Cat", description="A cat.",
                                            tags=["cat"], price="5")
    return aid
