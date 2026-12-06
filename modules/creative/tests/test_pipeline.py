"""3D processing: trimesh fallback, built-in previews, Blender pipeline with a fake runner."""

import json
from pathlib import Path

import trimesh
from PIL import Image

from earncore.testing import ctx_tool
from earnmod_creative import meshtools
from earnmod_creative.blender import Blender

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



async def _ready_asset(make, **kw):
    rt, ctx = make(mode="auto", dry_run=True, **kw)
    return rt, ctx, await _import_box(ctx)


def test_meshtools_inspect_and_convert(tmp_path):
    src = tmp_path / "box.glb"
    src.write_bytes(trimesh.creation.box(extents=(2, 4, 1)).export(file_type="glb"))
    info = meshtools.inspect(src)
    assert info["faces"] == 12 and info["vertices"] == 8 and info["watertight"]
    assert info["extents"] == [2.0, 4.0, 1.0]
    out = meshtools.convert(src, tmp_path / "out.stl", recenter=True, target_size=1.0)
    m = meshtools.load_mesh(out)
    assert abs(max(m.extents) - 1.0) < 1e-6
    assert abs(m.bounds[0][1]) < 1e-6  # bottom on the ground (Y-up)


async def test_convert_model_trimesh_and_blender_only_formats(make):
    # hermetic: no Blender, whether or not this machine has one installed
    rt, ctx, aid = await _ready_asset(make, config={"blender_path": "/nonexistent/blender"})
    res = await ctx_tool(ctx, "convert_model")(asset_id=aid, formats=["obj", "stl", "fbx"])
    assert set(res["outputs"]) == {"obj", "stl"}
    assert "Blender" in res["errors"]["fbx"]
    asset = await ctx_tool(ctx, "get_asset")(asset_id=aid)
    assert {"export/model.obj", "export/model.stl"} <= set(asset["files"])


async def test_builtin_turntable_previews(make):
    rt, ctx, aid = await _ready_asset(make, config={"blender_path": "/nonexistent/blender"})
    res = await ctx_tool(ctx, "render_previews")(asset_id=aid, frames=4, size=128)
    assert res["renderer"] == "builtin" and len(res["previews"]) == 4
    img = Image.open(Path((await ctx_tool(ctx, "get_asset")(asset_id=aid))["folder"]) / res["previews"][0])
    assert img.size == (128, 128) and img.mode == "RGBA"
    alpha = img.getchannel("A")
    assert alpha.getextrema() == (0, 255)  # transparent background + drawn model


async def test_blender_unavailable_is_reported(make):
    rt, ctx, aid = await _ready_asset(make, config={"blender_path": "/nonexistent/blender"})
    res = await ctx_tool(ctx, "blender_process")(asset_id=aid)
    assert res["available"] is False and "Blender not found" in res["error"]


async def test_blender_pipeline_with_fake_runner(make, tmp_path):
    fake = tmp_path / "blender"
    fake.write_text("#!/bin/sh\n")
    calls = []

    async def runner(argv, timeout):
        calls.append(argv)
        if "--version" in argv:
            return 0, "Blender 4.2.0\n"
        job = json.loads(Path(argv[-1]).read_text())
        out = Path(job["out_dir"])
        outputs = {}
        for fmt in job.get("formats", []):
            p = out / f"{job['basename']}.{fmt}"
            p.write_bytes(b"x")
            outputs[fmt] = str(p)
        (out / "blender_report.json").write_text(json.dumps(
            {"ok": True, "faces_before": 320, "faces_after": 160, "outputs": outputs, "errors": {}}))
        return 0, ""

    rt, ctx, aid = await _ready_asset(make, config={"blender_path": str(fake)}, blender_runner=runner)
    res = await ctx_tool(ctx, "blender_process")(asset_id=aid, formats=["fbx", "usdz"],
                                                 decimate_ratio=0.5, target_size=1.0)
    assert res["ok"] and res["faces_after"] == 160
    assert res["outputs"] == {"fbx": "blender/model.fbx", "usdz": "blender/model.usdz"}
    argv = calls[-1]
    assert argv[:4] == [str(fake), "-b", "--factory-startup", "--python"]
    assert argv[4].endswith("blender_script.py") and argv[5] == "--"
    assert not Path(argv[6]).exists()  # temp job file cleaned up
    caps = await ctx_tool(ctx, "capabilities")()
    assert caps["blender"]["version"] == "Blender 4.2.0"


async def test_blender_failure_report(tmp_path):
    fake = tmp_path / "blender"
    fake.write_text("")

    async def runner(argv, timeout):
        return 1, "Traceback: boom"

    b = Blender(str(fake), runner=runner)
    rep = await b.process(tmp_path / "x.glb", tmp_path / "out", ["glb"])
    assert rep["ok"] is False and "boom" in rep["log_tail"]


def test_blender_script_is_valid_python():
    import ast
    src = Path(meshtools.__file__).with_name("blender_script.py").read_text()
    ast.parse(src)
