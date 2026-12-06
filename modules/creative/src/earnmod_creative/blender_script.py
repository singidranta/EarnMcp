"""Runs INSIDE Blender:  blender -b --factory-startup --python blender_script.py -- <job.json>

Not imported by the module (it needs `bpy`). The job file is JSON:
  {"op": "process", "input": "...", "out_dir": "...", "basename": "model",
   "cleanup": true, "decimate_ratio": 0.5 | null, "target_faces": 20000 | null,
   "recenter": true, "target_size": 1.0 | null, "formats": ["glb", "fbx", "obj", "usdz", "stl"]}
  {"op": "render", "input": "...", "out_dir": "...", "frames": 8, "size": 768,
   "engine": "BLENDER_EEVEE_NEXT" | "CYCLES" | "BLENDER_WORKBENCH", "samples": 32}
A JSON report is written to <out_dir>/blender_report.json. Targets Blender 4.x (3.6+ mostly works).
"""

import json
import math
import os
import sys

import bpy  # type: ignore[import-not-found]
from mathutils import Vector  # type: ignore[import-not-found]


def args():
    argv = sys.argv
    job_path = argv[argv.index("--") + 1]
    with open(job_path) as f:
        return json.load(f)


def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def _op(*names):
    """First existing operator among dotted names (APIs moved between Blender versions)."""
    for n in names:
        mod, fn = n.split(".")
        group = getattr(bpy.ops, mod, None)
        if group is not None and hasattr(group, fn):
            return getattr(group, fn)
    raise RuntimeError(f"no operator among {names}")


def import_any(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif ext == ".obj":
        _op("wm.obj_import", "import_scene.obj")(filepath=path)
    elif ext == ".stl":
        _op("wm.stl_import", "import_mesh.stl")(filepath=path)
    elif ext == ".ply":
        _op("wm.ply_import", "import_mesh.ply")(filepath=path)
    elif ext in (".usd", ".usdz", ".usdc", ".usda"):
        bpy.ops.wm.usd_import(filepath=path)
    elif ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=path)
    else:
        raise RuntimeError(f"unsupported input {ext}")
    return [o for o in bpy.context.scene.objects if o.type == "MESH"]


def world_bbox(objs):
    pts = [o.matrix_world @ Vector(c) for o in objs for c in o.bound_box]
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return lo, hi


def face_count(objs):
    return sum(len(o.data.polygons) for o in objs)


def select_only(objs):
    bpy.ops.object.select_all(action="DESELECT")
    for o in objs:
        o.select_set(True)
    bpy.context.view_layer.objects.active = objs[0]


def cleanup(objs):
    for o in objs:
        select_only([o])
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.remove_doubles(threshold=1e-5)  # merge by distance
        bpy.ops.mesh.delete_loose()
        bpy.ops.mesh.normals_make_consistent(inside=False)
        bpy.ops.object.mode_set(mode="OBJECT")


def decimate(objs, ratio):
    for o in objs:
        m = o.modifiers.new("Decimate", "DECIMATE")
        m.ratio = max(0.01, min(1.0, ratio))
        select_only([o])
        bpy.ops.object.modifier_apply(modifier=m.name)


def recenter_and_scale(objs, target_size):
    # parent-less root transform: move bbox bottom-centre to origin, scale largest side
    roots = {o for o in bpy.context.scene.objects if o.parent is None}
    lo, hi = world_bbox(objs)
    offset = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, lo.z))
    for r in roots:
        r.location -= offset
    bpy.context.view_layer.update()
    if target_size:
        lo, hi = world_bbox(objs)
        s = target_size / max(hi - lo)
        for r in roots:
            r.scale *= s
            r.location *= s
        bpy.context.view_layer.update()


def export(fmt, path):
    if fmt == "glb":
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLB")
    elif fmt == "gltf":
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLTF_SEPARATE")
    elif fmt == "fbx":
        bpy.ops.export_scene.fbx(filepath=path, path_mode="COPY", embed_textures=True)
    elif fmt == "obj":
        _op("wm.obj_export", "export_scene.obj")(filepath=path)
    elif fmt == "stl":
        _op("wm.stl_export", "export_mesh.stl")(filepath=path)
    elif fmt == "ply":
        _op("wm.ply_export", "export_mesh.ply")(filepath=path)
    elif fmt in ("usdz", "usd", "usdc"):
        bpy.ops.wm.usd_export(filepath=path)
    elif fmt == "blend":
        bpy.ops.wm.save_as_mainfile(filepath=path, copy=True)
    else:
        raise RuntimeError(f"unsupported export {fmt}")


def op_process(job):
    reset()
    objs = import_any(job["input"])
    if not objs:
        raise RuntimeError("no mesh objects imported")
    report = {"faces_before": face_count(objs)}
    if job.get("cleanup", True):
        cleanup(objs)
    ratio = job.get("decimate_ratio")
    if not ratio and job.get("target_faces"):
        ratio = job["target_faces"] / max(1, face_count(objs))
    if ratio and ratio < 1:
        decimate(objs, ratio)
    if job.get("recenter", True) or job.get("target_size"):
        recenter_and_scale(objs, job.get("target_size"))
    report["faces_after"] = face_count(objs)
    lo, hi = world_bbox(objs)
    report["dimensions"] = [round(v, 5) for v in (hi - lo)]
    outputs = {}
    errors = {}
    for fmt in job.get("formats", ["glb"]):
        path = os.path.join(job["out_dir"], f"{job.get('basename', 'model')}.{fmt}")
        try:
            export(fmt, path)
            outputs[fmt] = path
        except Exception as e:  # keep going: one exporter missing shouldn't kill the rest
            errors[fmt] = f"{type(e).__name__}: {e}"
    report.update(outputs=outputs, errors=errors)
    return report


def op_render(job):
    reset()
    objs = import_any(job["input"])
    if not objs:
        raise RuntimeError("no mesh objects imported")
    scene = bpy.context.scene
    lo, hi = world_bbox(objs)
    center = (lo + hi) / 2
    radius = max((hi - lo).length / 2, 1e-3)
    pivot = bpy.data.objects.new("pivot", None)
    scene.collection.objects.link(pivot)
    pivot.location = center
    cam_data = bpy.data.cameras.new("cam")
    cam_data.lens = 50
    cam = bpy.data.objects.new("cam", cam_data)
    scene.collection.objects.link(cam)
    cam.parent = pivot
    dist = radius / math.tan(cam_data.angle / 2) * 1.15
    elev = math.radians(job.get("elevation_deg", 20))
    cam.location = (0, -dist * math.cos(elev), dist * math.sin(elev))
    track = cam.constraints.new("TRACK_TO")
    track.target = pivot
    track.track_axis = "TRACK_NEGATIVE_Z"
    track.up_axis = "UP_Y"
    scene.camera = cam
    for name, energy, rot in (("key", 3.0, (50, 0, 30)), ("fill", 1.0, (60, 0, -120))):
        ld = bpy.data.lights.new(name, "SUN")
        ld.energy = energy
        lo_ = bpy.data.objects.new(name, ld)
        lo_.rotation_euler = tuple(math.radians(a) for a in rot)
        scene.collection.objects.link(lo_)
    world = bpy.data.worlds.new("w")
    world.color = (0.8, 0.8, 0.8)
    scene.world = world
    engine = job.get("engine", "BLENDER_EEVEE_NEXT")
    try:
        scene.render.engine = engine
    except TypeError:
        scene.render.engine = "BLENDER_EEVEE"
    if scene.render.engine == "CYCLES":
        scene.cycles.samples = job.get("samples", 32)
    size = job.get("size", 768)
    scene.render.resolution_x = scene.render.resolution_y = size
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    frames = job.get("frames", 8)
    outputs = []
    for i in range(frames):
        pivot.rotation_euler = (0, 0, 2 * math.pi * i / frames)
        bpy.context.view_layer.update()
        path = os.path.join(job["out_dir"], f"turntable_{i:02d}.png")
        scene.render.filepath = path
        bpy.ops.render.render(write_still=True)
        outputs.append(path)
    return {"outputs": outputs}


def main():
    job = args()
    os.makedirs(job["out_dir"], exist_ok=True)
    try:
        report = {"op_process": op_process, "op_render": op_render}["op_" + job["op"]](job)
        report["ok"] = True
    except Exception as e:
        report = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    with open(os.path.join(job["out_dir"], "blender_report.json"), "w") as f:
        json.dump(report, f)


main()
