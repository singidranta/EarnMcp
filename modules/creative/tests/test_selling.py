"""Catalogue, listing copy, export, publishing, sales and opportunities."""

import json
import zipfile

from earncore.testing import ctx_tool

DISCLOSURE_WORD = "AI generation"

async def _import_box(ctx, source: str = "blender_script", title: str = "Box",
                      brief_id: str = "") -> str:
    """A ready 3D asset in the catalogue (what produce/blender_build would leave behind)."""
    import trimesh

    src = ctx.data_dir / "_src" / f"{title.replace(' ', '_')}.glb"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(trimesh.creation.box().export(file_type="glb"))
    res = await ctx_tool(ctx, "import_asset")(paths=[str(src)], kind="3d", title=title,
                                              source=source, brief_id=brief_id)
    return res["asset_id"]



async def _asset_with_copy(make, mode="auto", dry_run=False, **kw):
    rt, ctx = make(mode=mode, dry_run=dry_run, **kw)
    brief = await ctx_tool(ctx, "create_brief")(niche="low poly barrels", brief="game-ready props",
                                                kind="model3d", count=3, target_price="9")
    # an AI-made import, so the AI-disclosure rules apply
    aid = await _import_box(ctx, source="elevenlabs", title="barrel", brief_id=brief["id"])
    await ctx_tool(ctx, "set_listing_copy")(asset_id=aid, title="Low Poly Barrel",
                                            description="A game-ready barrel.\n\nGLB, OBJ.",
                                            tags=["Barrel", "low poly", "barrel"], price="9.50")
    return rt, ctx, aid


async def test_listing_copy_adds_ai_disclosure_and_template(make, api, keys):
    rt, ctx, aid = await _asset_with_copy(make)
    a = await ctx_tool(ctx, "get_asset")(asset_id=aid)
    assert a["tags"] == ["barrel", "low poly", "ai-generated"]
    assert DISCLOSURE_WORD in a["description"] and a["price"] == "9.50"
    tpl = await ctx_tool(ctx, "listing_template")(asset_id=aid, marketplace="sketchfab")
    assert tpl["facts"]["model"]["faces"] == 12
    assert tpl["rules"]["required_ai_tags"] == ["createdwithai"] and tpl["rules"]["title_max"] == 48
    assert tpl["brief"]["niche"] == "low poly barrels"
    assert set(tpl["fields_to_fill"]) == {"title", "description", "tags", "price"}
    listed = await ctx_tool(ctx, "list_assets")(kind="model3d")
    assert listed[0]["id"] == aid and listed[0]["files"] >= 1


async def test_export_zip_is_marketplace_ready(make, api, keys):
    rt, ctx, aid = await _asset_with_copy(make)
    res = await ctx_tool(ctx, "export_zip")(asset_id=aid, marketplace="cgtrader")
    assert "CGTrader" in res["manual_upload"] and "AI" in res["manual_upload"]
    with zipfile.ZipFile(res["zip"]) as z:
        names = set(z.namelist())
        listing = json.loads(z.read("listing.json"))
        readme = z.read("README.txt").decode()
    assert {"barrel.glb", "listing.json", "README.txt"} <= names
    assert listing["ai_generated"] is True and listing["title"] == "Low Poly Barrel"
    assert DISCLOSURE_WORD in readme


async def test_publish_to_gumroad_and_sync_sales(make, api, keys):
    rt, ctx, aid = await _asset_with_copy(make)
    res = await ctx_tool(ctx, "publish")(asset_id=aid, marketplace="gumroad")
    assert res["status"] == "executed", res
    lst = res["data"]["listing"]
    assert lst["external_id"] == "gp1" and lst["url"] == "https://gum.co/gp1" and lst["status"] == "live"
    body = api.gumroad_products["gp1"]
    assert body["price"] == 950 and body["price_currency_type"] == "usd"
    assert "ai-generated" in body["tags"] and DISCLOSURE_WORD in body["description"]
    assert body["files"] == [{"url": "https://s3.example.com/attachments/x.zip",
                              "display_name": body["files"][0]["display_name"]}]
    for r in api.bodies("s3.example.com"):
        assert "authorization" not in {k.lower() for k in r.headers}
    complete = json.loads(api.bodies("api.gumroad.com", "/v2/files/complete")[0].content)
    assert complete["parts"] == [{"part_number": 1, "etag": "etag-1"}]

    api.sales = [
        {"id": "s1", "product_id": "gp1", "product_name": "Low Poly Barrel", "price": 950,
         "gumroad_fee": 145, "currency": "usd", "created_at": "2026-12-01T10:00:00Z", "refunded": False},
        {"id": "s2", "product_id": "other", "product_name": "Not ours", "price": 500,
         "gumroad_fee": 50, "currency": "usd", "created_at": "2026-12-01T11:00:00Z"},
        {"id": "s3", "product_id": "gp1", "product_name": "Low Poly Barrel", "price": 950,
         "gumroad_fee": 145, "currency": "usd", "created_at": "2026-12-02T11:00:00Z", "refunded": True},
    ]
    sync = await ctx_tool(ctx, "sync_sales")(marketplace="gumroad")
    assert [b["status"] for b in sync["booked"]] == ["executed"]
    assert sync["not_from_this_module"] == [{"ref": "s2", "product": "Not ours"}]
    again = await ctx_tool(ctx, "sync_sales")(marketplace="gumroad")
    assert again["booked"] == [] and again["already_recorded"] == 1
    total = rt.ledger.pnl()["total"]["USD"]
    assert total["income"] == "9.5" and total["spent"] == "1.45"  # only the fee: built locally
    pnl = await ctx_tool(ctx, "pnl")(asset_id=aid)
    row = pnl["assets"][0]
    assert row["sales_count"] == 1 and row["net_income"] == {"USD": "8.05"} and row["profit"] == "8.05"

    rep = await ctx_tool(ctx, "update_price")(listing_id=lst["id"], price="12")
    assert rep["status"] == "executed"
    put = json.loads(api.bodies("api.gumroad.com", "/v2/products/gp1")[-1].content)
    assert put == {"price": 1200}
    assert (await ctx_tool(ctx, "get_asset")(asset_id=aid))["price"] == "12"


async def test_publish_needs_approval_in_manual_mode(make, api, keys):
    rt, ctx, aid = await _asset_with_copy(make, mode="auto")
    rt.guard.tighten("creative", __import__("earncore").Mode.MANUAL)
    res = await ctx_tool(ctx, "publish")(asset_id=aid, marketplace="gumroad")
    assert res["status"] == "pending"
    assert not api.bodies("api.gumroad.com")
    dec = await rt.guard.approve(res["approval_id"])
    assert dec.status == "executed" and api.gumroad_products


async def test_publish_to_sketchfab_marks_ai(make, api, keys):
    rt, ctx, aid = await _asset_with_copy(make)
    res = await ctx_tool(ctx, "publish")(asset_id=aid, marketplace="sketchfab")
    assert res["status"] == "executed"
    assert res["data"]["listing"]["url"] == "https://sketchfab.com/3d-models/sf123"
    req = api.bodies("api.sketchfab.com")[0]
    assert req.headers["authorization"] == f"Token {keys['CREATIVE_SKETCHFAB_TOKEN']}"
    body = req.content.decode(errors="replace")
    assert "createdwithai" in body and 'name="modelFile"; filename="barrel.glb"' in body
    assert (await ctx_tool(ctx, "update_price")(listing_id=res["data"]["listing"]["id"],
                                                price="1"))["error"]


async def test_publish_rejections(make, api, keys):
    rt, ctx = make(mode="auto", dry_run=True)
    aid = await _import_box(ctx)
    assert "listing copy" in (await ctx_tool(ctx, "publish")(asset_id=aid))["error"]
    r = await ctx_tool(ctx, "publish")(asset_id=aid, marketplace="cgtrader")
    assert "no API" in r["error"] and "CGTrader" in r["manual_upload"]
    await ctx_tool(ctx, "set_listing_copy")(asset_id=aid, title="T", description="D", tags=[])
    sim = await ctx_tool(ctx, "publish")(asset_id=aid, marketplace="gumroad", price="5")
    assert sim["status"] == "simulated" and sim["data"]["listing"]["simulated"] == 1
    assert not api.requests


async def test_record_sale_books_income_and_fee(make, api):
    rt, ctx = make(mode="auto")
    res = await ctx_tool(ctx, "record_sale")(amount="20", fee="3", marketplace="cgtrader", ref="o-1")
    assert res["status"] == "executed" and res["data"]["net"] == "17 USD"
    dup = await ctx_tool(ctx, "record_sale")(amount="20", fee="3", marketplace="cgtrader", ref="o-1")
    assert dup["status"] == "failed" and "already" in dup["error"]
    total = rt.ledger.pnl()["total"]["USD"]
    assert total["income"] == "20" and total["spent"] == "3"
    manual = make  # noqa: F841
    assert (await ctx_tool(ctx, "record_sale")(amount="0"))["error"]


async def test_market_research_and_opportunities(make, api, keys):
    rt, ctx = make(config={"max_supply": 50, "min_median_price": "5"})
    assert await ctx.module.opportunities(ctx) == []  # no data -> nothing invented
    r = await ctx_tool(ctx, "market_research")(query="low poly barrels")
    assert r["paid_listings"] == 12 and r["price"] == {"p25": "9", "p50": "15", "p75": "24"}
    ops = await ctx.module.opportunities(ctx)
    assert len(ops) == 1
    o = ops[0]
    assert o.expected_profit is None and o.action == "produce"
    assert o.cost is None and o.details["paid_listings"] == 12 and "produce" in o.details["how"]
    api.comps = {**api.comps, "count": 5000}
    await ctx_tool(ctx, "market_research")(query="low poly barrels")
    assert await ctx.module.opportunities(ctx) == []  # crowded niche now


async def test_background_jobs_registered(make, api):
    rt, ctx = make(config={"watch_queries": ["voxel trees"], "sync_sales_every_s": 3600})
    names = set(rt.scheduler.jobs)
    assert {"creative.research_niches", "creative.sync_sales_job"} <= names
    assert not any("poll_generation" in n for n in names)  # no paid 3D API to poll
