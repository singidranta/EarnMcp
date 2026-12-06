"""creative_import_asset / creative_blender_build: outside-made files become catalogue assets."""

import json
import os
import zipfile
from pathlib import Path

import pytest
import trimesh

from earncore.testing import ctx_tool

NO_BLENDER = {"blender_path": "/nonexistent/blender"}


def _write_glb(path: Path) -> Path:
    path.write_bytes(trimesh.creation.box(extents=(1, 2, 3)).export(file_type="glb"))
    return path


def _write_obj(path: Path) -> Path:
    path.write_text(trimesh.creation.icosphere(subdivisions=1).export(file_type="obj"))
    return path


async def test_import_glb_procedural_full_pipeline(make, tmp_path):
    rt, ctx = make(config=NO_BLENDER)
    src = tmp_path / "work"
    src.mkdir()
    glb = _write_glb(src / "retro_tv.glb")
    (src / "retro_tv.blend").write_bytes(b"BLENDER-v400 fake scene")
    res = await ctx_tool(ctx, "import_asset")(
        paths=[str(glb), str(src / "retro_tv.blend")], kind="3d", title="Retro tube TV",
        source="blender_script", license="Royalty-free, no resale of the raw files")
    assert res["status"] == "ready" and res["ai_generated"] is False
    assert res["main_file"] == "retro_tv.glb"  # glb preferred over .blend
    assert res["stats"]["faces"] == 12 and res["stats"]["extents"] == [1.0, 2.0, 3.0]
    aid = res["asset_id"]
    asset = await ctx_tool(ctx, "get_asset")(asset_id=aid)
    assert asset["kind"] == "model3d" and asset["status"] == "ready"
    assert set(asset["files"]) == {"retro_tv.glb", "retro_tv.blend"}
    assert asset["source"]["provider"] == "blender_script" and asset["source"]["imported"]
    assert Path(asset["folder"], "retro_tv.glb").read_bytes() == glb.read_bytes()
    assert glb.exists()  # copied, not moved

    info = await ctx_tool(ctx, "inspect_model")(asset_id=aid)
    assert info["faces"] == 12
    conv = await ctx_tool(ctx, "convert_model")(asset_id=aid, formats=["obj"])
    assert conv["outputs"] == {"obj": "export/model.obj"}
    prev = await ctx_tool(ctx, "render_previews")(asset_id=aid, frames=2, size=64)
    assert len(prev["previews"]) == 2

    tpl = await ctx_tool(ctx, "listing_template")(asset_id=aid, marketplace="sketchfab")
    assert tpl["ai_disclosure"]["ai_generated"] is False
    assert tpl["ai_disclosure"]["required_tags"] == []
    copy = await ctx_tool(ctx, "set_listing_copy")(
        asset_id=aid, title="Retro 1980s tube TV", description="Procedural low-poly TV.",
        tags=["retro", "tv"], price="9")
    assert "ai-generated" not in copy["tags"] and "AI" not in copy["description"]

    z = await ctx_tool(ctx, "export_zip")(asset_id=aid, marketplace="cgtrader")
    with zipfile.ZipFile(z["zip"]) as zf:
        names = set(zf.namelist())
        listing = json.loads(zf.read("listing.json"))
        readme = zf.read("README.txt").decode()
    assert {"retro_tv.glb", "retro_tv.blend", "export/model.obj", "listing.json"} <= names
    assert listing["ai_generated"] is False and listing["generator"] == "blender_script"
    assert "Royalty-free" in readme and "AI generation" not in readme


async def test_import_obj_folder_keeps_layout(make, tmp_path):
    rt, ctx = make(config=NO_BLENDER)
    d = tmp_path / "kit"
    (d / "textures").mkdir(parents=True)
    _write_obj(d / "rock.obj")
    (d / "rock.mtl").write_text("newmtl m\n")
    (d / "textures" / "rock.png").write_bytes(b"\x89PNG fake")
    (d / ".hidden.obj").write_text("x")
    (d / "notes.exe").write_bytes(b"MZ")
    res = await ctx_tool(ctx, "import_asset")(paths=[str(d)], kind="model3d", title="Rock",
                                              source="manual")
    assert res["status"] == "ready" and res["main_file"] == "rock.obj"
    assert set(res["files"]) == {"rock.obj", "rock.mtl", "textures/rock.png"}
    assert res["stats"]["faces"] == 80


async def test_ai_flag_from_source_and_publish_tags(make, tmp_path, png, keys, api):
    rt, ctx = make(mode="auto")
    img = tmp_path / "cat.png"
    img.write_bytes(png())
    res = await ctx_tool(ctx, "import_asset")(paths=[str(img)], kind="image", title="Cat",
                                              source="elevenlabs")
    assert res["status"] == "ready" and res["ai_generated"] is True
    assert res["stats"]["sizes"] == {"cat.png": [800, 600]}
    aid = res["asset_id"]
    tpl = await ctx_tool(ctx, "listing_template")(asset_id=aid, marketplace="gumroad")
    assert tpl["ai_disclosure"]["required_tags"] == ["ai-generated"]
    copy = await ctx_tool(ctx, "set_listing_copy")(asset_id=aid, title="Cat art",
                                                   description="A cat.", tags=["cat"], price="3")
    assert "ai-generated" in copy["tags"] and "AI generation" in copy["description"]
    asset = await ctx_tool(ctx, "get_asset")(asset_id=aid)
    assert asset["previews"] == ["cat.png"]
    # imported images feed the sticker pipeline
    pack = await ctx_tool(ctx, "make_sticker_pack")(source_asset_ids=[aid], title="Cats")
    assert pack["stickers"][0]["ok"]

    # procedural model published to Sketchfab must not carry the AI tag
    glb = _write_glb(tmp_path / "tv.glb")
    m = await ctx_tool(ctx, "import_asset")(paths=[str(glb)], kind="3d", title="TV",
                                            source="procedural")
    await ctx_tool(ctx, "set_listing_copy")(asset_id=m["asset_id"], title="TV",
                                            description="Hand-built TV.", tags=["tv"])
    pub = await ctx_tool(ctx, "publish")(asset_id=m["asset_id"], marketplace="sketchfab")
    assert pub["status"] == "executed"
    body = api.bodies("api.sketchfab.com")[-1].content
    assert b"createdwithai" not in body


async def test_ai_flag_explicit_and_unknown_source(make, tmp_path):
    rt, ctx = make(config=NO_BLENDER)
    glb = _write_glb(tmp_path / "a.glb")
    res = await ctx_tool(ctx, "import_asset")(paths=[str(glb)], kind="3d", title="A",
                                              source="some_tool")
    assert "ai_generated" in res["error"]
    res = await ctx_tool(ctx, "import_asset")(paths=[str(glb)], kind="3d", title="A",
                                              source="some_tool", ai_generated=True)
    assert res["ai_generated"] is True
    res = await ctx_tool(ctx, "import_asset")(paths=[str(glb)], kind="3d", title="A",
                                              source="meshy", ai_generated=False)
    assert res["ai_generated"] is False


async def test_bad_paths_rejected(make, tmp_path):
    rt, ctx = make(config={**NO_BLENDER, "import_max_mb": 1})
    imp = ctx_tool(ctx, "import_asset")
    glb = _write_glb(tmp_path / "ok.glb")
    assert "not found" in (await imp(paths=[str(tmp_path / "nope.glb")], kind="3d", title="x"))["error"]
    assert "absolute" in (await imp(paths=["ok.glb"], kind="3d", title="x"))["error"]
    secret = tmp_path / ".env"
    secret.write_text("KEY=1")
    assert "not allowed" in (await imp(paths=[str(secret)], kind="3d", title="x"))["error"]
    link = tmp_path / "link.glb"
    os.symlink(glb, link)
    assert "symlink" in (await imp(paths=[str(link)], kind="3d", title="x"))["error"]
    # symlinks inside a folder are skipped, not followed
    outside = tmp_path / "outside"
    outside.mkdir()
    _write_glb(outside / "secret.glb")
    d = tmp_path / "dir"
    d.mkdir()
    os.symlink(outside / "secret.glb", d / "linked.glb")
    os.symlink(outside, d / "linkdir")
    assert "no importable files" in (await imp(paths=[str(d)], kind="3d", title="x"))["error"]
    big = tmp_path / "big.glb"
    big.write_bytes(b"0" * (2 * 2**20))
    assert "limit" in (await imp(paths=[str(big)], kind="3d", title="x"))["error"]
    assert "kind" in (await imp(paths=[str(glb)], kind="video", title="x"))["error"]
    assert "title" in (await imp(paths=[str(glb)], kind="3d", title=" "))["error"]
    assert "no brief" in (await imp(paths=[str(glb)], kind="3d", title="x", brief_id="br_x"))["error"]
    # a texture alone is not a model
    tex = tmp_path / "t.png"
    tex.write_bytes(b"x")
    res = await imp(paths=[str(tex)], kind="3d", title="x")
    assert res["status"] == "failed" and "no model" in res["error"]
    assert (await ctx_tool(ctx, "list_assets")(status="ready")) == []


async def test_blend_only_import_without_blender_warns(make, tmp_path):
    rt, ctx = make(config=NO_BLENDER)
    blend = tmp_path / "scene.blend"
    blend.write_bytes(b"BLENDER fake")
    res = await ctx_tool(ctx, "import_asset")(paths=[str(blend)], kind="3d", title="Scene")
    assert res["status"] == "ready" and res["main_file"] == "scene.blend"
    assert "Blender" in res["warnings"][0]


def _fake_blender(tmp_path, calls):
    exe = tmp_path / "blender"
    exe.write_text("#!/bin/sh\n")

    async def runner(argv, timeout):
        calls.append(argv)
        if "--version" in argv:
            return 0, "Blender 4.2.0\n"
        if argv[4].endswith("blender_script.py"):  # module pipeline job (blend -> glb)
            job = json.loads(Path(argv[-1]).read_text())
            out = Path(job["out_dir"])
            _write_glb(out / "model.glb")
            (out / "blender_report.json").write_text(json.dumps(
                {"ok": True, "outputs": {"glb": str(out / "model.glb")}, "errors": {}}))
            return 0, ""
        out = Path(argv[-1])  # user build script: writes into out_dir
        _write_glb(out / "tv.glb")
        (out / "tv.blend").write_bytes(b"BLENDER fake")
        return 0, "built"
    return exe, runner


async def test_blend_only_import_converts_with_blender(make, tmp_path):
    calls = []
    exe, runner = _fake_blender(tmp_path, calls)
    rt, ctx = make(config={"blender_path": str(exe)}, blender_runner=runner)
    blend = tmp_path / "scene.blend"
    blend.write_bytes(b"BLENDER fake")
    res = await ctx_tool(ctx, "import_asset")(paths=[str(blend)], kind="3d", title="Scene")
    assert res["main_file"] == "blender/model.glb" and res["stats"]["faces"] == 12
    assert "warnings" not in res
    assert set(res["files"]) == {"scene.blend", "blender/model.glb"}
    assert calls[-1][4].endswith("blender_script.py")


async def test_blender_build(make, tmp_path):
    script = tmp_path / "retro_tv.py"
    script.write_text("import bpy, sys\nout = sys.argv[-1]\n")
    calls = []
    exe, runner = _fake_blender(tmp_path, calls)

    rt, ctx = make(config={"blender_path": str(exe), "allow_blender_build": False},
                   blender_runner=runner)
    res = await ctx_tool(ctx, "blender_build")(script_path=str(script), title="TV")
    assert "allow_blender_build" in res["error"]

    rt, ctx = make(config={"blender_path": str(exe)}, blender_runner=runner)  # on by default
    res = await ctx_tool(ctx, "blender_build")(script_path=str(script), title="Retro TV")
    assert res["status"] == "ready" and res["ai_generated"] is False
    assert res["main_file"] == "tv.glb" and set(res["files"]) == {"tv.glb", "tv.blend"}
    argv = calls[-1]
    assert argv[:4] == [str(exe), "-b", "--factory-startup", "--python"] and argv[5] == "--"
    asset = await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"])
    assert asset["source"]["provider"] == "blender_script" and asset["source"]["script_sha256"]
    assert Path(asset["folder"], "provenance", "retro_tv.py").read_text() == script.read_text()
    assert not Path(argv[4]).exists()  # build dir cleaned up

    bad = await ctx_tool(ctx, "blender_build")(script_path=str(tmp_path / "x.txt"), title="x")
    assert ".py" in bad["error"]


@pytest.mark.parametrize("kind", ["3d", "image"])
async def test_import_in_dry_run_is_not_simulated(make, tmp_path, png, kind):
    rt, ctx = make(dry_run=True, config=NO_BLENDER)
    p = _write_glb(tmp_path / "m.glb") if kind == "3d" else tmp_path / "i.png"
    if kind == "image":
        p.write_bytes(png())
    res = await ctx_tool(ctx, "import_asset")(paths=[str(p)], kind=kind, title="x",
                                              source="manual")
    asset = await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"])
    assert asset["simulated"] == 0  # real files: publishable for real later


async def test_blender_build_inline_script(make, tmp_path):
    calls = []
    exe, runner = _fake_blender(tmp_path, calls)
    rt, ctx = make(config={"blender_path": str(exe)}, blender_runner=runner)
    code = "import bpy, sys\nbpy.ops.mesh.primitive_cube_add()\n"
    res = await ctx_tool(ctx, "blender_build")(script=code, title="Cube")
    assert res["status"] == "ready" and res["main_file"] == "tv.glb"
    asset = await ctx_tool(ctx, "get_asset")(asset_id=res["asset_id"])
    assert Path(asset["folder"], "provenance", "build_script.py").read_text() == code
    both = await ctx_tool(ctx, "blender_build")(script=code, script_path="/x.py", title="C")
    assert "exactly one" in both["error"]


async def test_produce_one_call_pipeline(make, tmp_path):
    """build -> blender export -> quality -> previews + sheet -> copy -> zip, one call."""
    calls = []
    exe, runner = _fake_blender(tmp_path, calls)
    rt, ctx = make(config={"blender_path": str(exe)}, blender_runner=runner)

    async def no_render(src, out_dir, frames, size):  # fake runner renders nothing
        return {"ok": False, "error": "no render in tests"}
    ctx.module.blender.render = no_render
    res = await ctx_tool(ctx, "produce")(
        title="Retro TV", script="import bpy\n", description="A retro TV.", tags=["TV", "retro"],
        price="7", marketplace="cgtrader")
    assert res["quality"]["passes"] is True, res
    assert res["quality"]["stats"]["faces"] == 12
    assert res["listing"]["title"] == "Retro TV" and res["listing"]["price"] == "7"
    assert res["zip"] and Path(res["zip"]).exists() and "CGTrader" in res["manual_upload"]
    assert "glb" in res["exported"] and any("publish" in n for n in res["next"])


async def test_produce_without_blender_reuses_asset_and_flags_issues(make, tmp_path):
    rt, ctx = make(config={**NO_BLENDER, "min_faces": 100})
    imp = await ctx_tool(ctx, "import_asset")(paths=[str(_write_glb(tmp_path / "b.glb"))],
                                              kind="3d", title="Box", source="manual")
    res = await ctx_tool(ctx, "produce")(title="Box", asset_id=imp["asset_id"], previews=2)
    assert res["quality"]["passes"] is False and "too simple" in res["quality"]["issues"][0]
    assert res["renderer"] == "builtin" and res["previews"] == 2
    assert Path(res["previews_sheet"]).exists()
    assert "zip" not in res and any("fix" in n for n in res["next"])
    assert set(res["exported"]) == {"glb", "obj"} and "fbx" in res["export_errors"]
    nob = await ctx_tool(ctx, "produce")(title="X", script="import bpy")
    assert nob["step"] == "build" and "Blender not found" in nob["error"]
