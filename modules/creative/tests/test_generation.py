import json
from pathlib import Path

from earncore.testing import ctx_tool




async def test_meshy_text_to_3d_full_flow(make, api, keys):
    rt, ctx = make(mode="auto")
    res = await ctx_tool(ctx, "generate_3d")(prompt="low poly wooden barrel", provider="meshy",
                                             target_polycount=5000)
    assert res["status"] == "executed", res
    job = ctx_tool(ctx, "jobs")
    sent = json.loads(api.bodies("api.meshy.ai", "/openapi/v2/text-to-3d")[0].content)
    assert sent["prompt"] == "low poly wooden barrel" and sent["target_polycount"] == 5000
    assert sent["texture_model"] and sent["should_texture"] is True
    assert (await job())[0]["status"] == "submitted"
    assert rt.ledger.pnl()["total"]["USD"]["spent"] == "0.60"

    polled = await ctx_tool(ctx, "poll_jobs")()
    assert polled["changed"] == [{"job_id": res["job_id"], "status": "downloaded"}]
    asset = await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"])
    assert asset["status"] == "ready" and asset["cost_spent"] == "0.60"
    assert {"model.glb", "model.obj", "textures/base-color.png"} <= set(asset["files"])
    assert asset["previews"] == ["previews/provider.png"]
    for rel in asset["files"]:
        assert (Path(asset["folder"]) / rel).is_file()
    # signed CDN links never receive our API key
    for r in api.bodies("cdn.example.com"):
        assert "authorization" not in {k.lower() for k in r.headers}
    for r in api.bodies("api.meshy.ai"):
        assert r.headers["authorization"] == f"Bearer {keys['CREATIVE_MESHY_KEY']}"
    info = await ctx_tool(ctx, "inspect_model")(asset_id=res["asset_id"])
    assert info["faces"] == 12 and info["watertight"] is True


async def test_meshy_image_to_3d_uses_data_uri(make, api, keys, tmp_path, png):
    img = tmp_path / "ref.png"
    img.write_bytes(png())
    rt, ctx = make(mode="auto")
    res = await ctx_tool(ctx, "generate_3d")(image_path=str(img), provider="meshy")
    assert res["status"] == "executed"
    body = json.loads(api.bodies("api.meshy.ai", "/openapi/v1/image-to-3d")[0].content)
    assert body["image_url"].startswith("data:image/png;base64,")
    await ctx_tool(ctx, "poll_jobs")()
    assert api.bodies("api.meshy.ai", "/openapi/v1/image-to-3d/mi-1")


async def test_tripo_image_to_3d_uploads_then_polls(make, api, keys, tmp_path, png):
    img = tmp_path / "ref.png"
    img.write_bytes(png())
    rt, ctx = make(mode="auto", config={"cost_per_3d": {"tripo": "0.25"}})
    res = await ctx_tool(ctx, "generate_3d")(image_path=str(img), provider="tripo")
    assert res["status"] == "executed"
    gen = json.loads(api.bodies("openapi.tripo3d.ai", "/v3/generation/image-to-model")[0].content)
    assert gen["input"] == "file_abc" and gen["model"]
    assert rt.ledger.pnl()["total"]["USD"]["spent"] == "0.25"
    await ctx_tool(ctx, "poll_jobs")()
    asset = await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"])
    assert "model.glb" in asset["files"] and asset["status"] == "ready"


async def test_manual_mode_waits_for_approval(make, api, keys):
    rt, ctx = make(mode="manual")
    res = await ctx_tool(ctx, "generate_3d")(prompt="a chair")
    assert res["status"] == "pending"
    assert not api.bodies("api.meshy.ai")  # nothing paid yet
    job = (await ctx_tool(ctx, "jobs")())[0]
    assert job["status"] == "awaiting_approval" and job["approval_id"] == res["approval_id"]
    dec = await rt.guard.approve(res["approval_id"])
    assert dec.status == "executed"
    assert (await ctx_tool(ctx, "jobs")())[0]["status"] == "submitted"
    # approving twice can't submit (and pay) twice
    assert (await rt.guard.approve(res["approval_id"])).status == "denied"


async def test_dry_run_returns_placeholder_without_calling_provider(make, api):
    rt, ctx = make(mode="auto", dry_run=True)  # no keys at all
    res = await ctx_tool(ctx, "generate_3d")(prompt="a lamp")
    assert res["status"] == "simulated"
    assert not api.requests
    asset = await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"])
    assert asset["files"] == ["model.glb"] and asset["simulated"] == 1
    assert (await ctx_tool(ctx, "inspect_model")(asset_id=res["asset_id"]))["faces"] > 0
    assert rt.ledger.pnl(simulated=True)["total"]["USD"]["spent"] == "0.60"
    assert rt.ledger.pnl()["total"] == {}


async def test_failed_task_is_refunded(make, api, keys):
    api.meshy_status = "FAILED"
    rt, ctx = make(mode="auto")
    res = await ctx_tool(ctx, "generate_3d")(prompt="x")
    await ctx_tool(ctx, "poll_jobs")()
    job = (await ctx_tool(ctx, "jobs")())[0]
    assert job["status"] == "failed" and job["error"] == "bad prompt"
    assert rt.ledger.pnl()["total"]["USD"]["net"] == "0.00"
    assert (await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"]))["cost_spent"] == "0.00"


async def test_missing_key_is_reported(make, api):
    rt, ctx = make(mode="auto")
    res = await ctx_tool(ctx, "generate_3d")(prompt="x", provider="tripo")
    assert "CREATIVE_TRIPO_KEY" in res["error"]
    assert (await ctx_tool(ctx, "generate_3d")())["error"].startswith("give a prompt")


async def test_generate_image_and_sticker_pack(make, api, keys):
    rt, ctx = make(mode="auto", config={"cost_per_image": "0.04"})
    res = await ctx_tool(ctx, "generate_image")(prompt="cute cat sticker", n=3, transparent=True)
    assert res["status"] == "executed"
    body = json.loads(api.bodies("api.openai.com")[0].content)
    assert body["background"] == "transparent" and body["n"] == 3
    assert rt.ledger.pnl()["total"]["USD"]["spent"] == "0.12"
    pack = await ctx_tool(ctx, "make_sticker_pack")(source_asset_ids=[res["asset_id"]],
                                                    title="Cats", fmt="webp")
    assert len(pack["stickers"]) == 3
    for s in pack["stickers"]:
        assert s["ok"] and max(s["width"], s["height"]) == 512 and s["format"] == "WEBP"
    a = await ctx_tool(ctx, "get_asset")(asset_id=pack["asset_id"])
    assert a["kind"] == "sticker_pack" and a["cost_spent"] == "0.12"
    assert "@Stickers" in pack["how_to_publish"]


async def test_capabilities_never_leak_secrets(make, api, keys):
    rt, ctx = make()
    caps = await ctx_tool(ctx, "capabilities")()
    text = json.dumps(caps, default=str)
    for v in keys.values():
        assert v not in text
    assert caps["generators_3d"]["meshy"]["configured"] is True
    assert caps["blender"]["available"] in (True, False)
    health = await ctx.module.health(ctx)
    assert health["ok"] and health["generators_3d"] == {"meshy": True, "tripo": True}
