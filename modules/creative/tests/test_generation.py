import json
from pathlib import Path

from earncore.testing import ctx_tool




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
    rt, ctx = make(config={"blender_path": "/nonexistent/blender"})
    caps = await ctx_tool(ctx, "capabilities")()
    text = json.dumps(caps, default=str)
    for v in keys.values():
        assert v not in text
    assert "generators_3d" not in caps and "MESHY" not in text
    assert caps["blender"]["available"] is False and "install" in caps["models_3d"]
    health = await ctx.module.health(ctx)
    assert health["ok"] and health["blender"] is False and "Blender" in health["needs_setup"]
