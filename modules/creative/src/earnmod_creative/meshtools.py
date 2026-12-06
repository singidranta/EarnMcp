"""Pure-Python mesh tools (no Blender needed): inspect, convert, simple turntable previews.

trimesh reads/writes glb, gltf, obj, stl, ply, off. FBX and USDZ need Blender.
The preview renderer is a small flat-shaded software rasteriser on Pillow: good enough
for catalogue thumbnails, not a replacement for a Blender render.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import trimesh
from PIL import Image, ImageDraw

TRIMESH_IN = {"glb", "gltf", "obj", "stl", "ply", "off"}
TRIMESH_OUT = {"glb", "gltf", "obj", "stl", "ply", "off"}
BLENDER_ONLY = {"fbx", "usdz", "usd", "usdc", "blend"}
MODEL_EXTS = TRIMESH_IN | BLENDER_ONLY


def load_mesh(path: str | Path) -> trimesh.Trimesh:
    obj = trimesh.load(str(path))
    if isinstance(obj, trimesh.Scene):
        if not obj.geometry:
            raise ValueError(f"{Path(path).name}: scene has no geometry")
        return obj.to_mesh()
    if not isinstance(obj, trimesh.Trimesh):
        raise ValueError(f"{Path(path).name}: not a triangle mesh ({type(obj).__name__})")
    return obj


def inspect(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    obj = trimesh.load(str(p))
    materials = 0
    textured = False
    if isinstance(obj, trimesh.Scene):
        geoms = list(obj.geometry.values())
        mesh = obj.to_mesh()
    else:
        geoms = [obj]
        mesh = obj
    for g in geoms:
        vis = getattr(g, "visual", None)
        if vis is not None and getattr(vis, "kind", None) == "texture":
            textured = True
            if getattr(vis, "material", None) is not None:
                materials += 1
    ext = mesh.extents
    return {
        "file": p.name, "bytes": p.stat().st_size, "format": p.suffix.lstrip(".").lower(),
        "meshes": len(geoms), "vertices": int(len(mesh.vertices)), "faces": int(len(mesh.faces)),
        "bounds": [[round(float(x), 5) for x in row] for row in mesh.bounds.tolist()],
        "extents": [round(float(x), 5) for x in ext.tolist()],
        "watertight": bool(mesh.is_watertight), "winding_consistent": bool(mesh.is_winding_consistent),
        "textured": textured, "materials": materials,
        "area": round(float(mesh.area), 5),
        "volume": round(float(mesh.volume), 5) if mesh.is_watertight else None,
    }


def convert(src: str | Path, dst: str | Path, recenter: bool = False,
            target_size: float | None = None) -> Path:
    """Convert between trimesh formats. Optionally move the model so its bounding box
    is centred on X/Z with the bottom at Y=0 (glTF is Y-up) and scale its largest side
    to `target_size`. Materials survive glb->glb; other paths may drop textures."""
    src, dst = Path(src), Path(dst)
    fmt = dst.suffix.lstrip(".").lower()
    if fmt not in TRIMESH_OUT:
        raise ValueError(f"{fmt}: pure-Python export supports {sorted(TRIMESH_OUT)}; use Blender for fbx/usdz")
    obj = trimesh.load(str(src))
    if recenter or target_size:
        b = obj.bounds
        center = (b[0] + b[1]) / 2
        center[1] = b[0][1]
        obj.apply_translation(-center)
        if target_size:
            obj.apply_scale(float(target_size) / float(max(obj.extents)))
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = obj.export(file_type=fmt)
    dst.write_bytes(data if isinstance(data, bytes) else data.encode())
    return dst


def _rot_y(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _rot_x(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def render_turntable(path: str | Path, out_dir: str | Path, frames: int = 8, size: int = 512,
                     elevation_deg: float = 20.0, max_faces: int = 60000,
                     color: tuple[int, int, int] = (176, 190, 210)) -> list[Path]:
    """Render `frames` flat-shaded orthographic views around the vertical (Y) axis to PNG."""
    mesh = load_mesh(path)
    if len(mesh.faces) > max_faces:  # keep the software renderer fast
        idx = np.linspace(0, len(mesh.faces) - 1, max_faces).astype(int)
        mesh = trimesh.Trimesh(mesh.vertices, mesh.faces[idx], process=False)
    v = mesh.vertices - mesh.bounds.mean(axis=0)
    radius = float(np.linalg.norm(v, axis=1).max()) or 1.0
    v = v / radius
    faces = mesh.faces
    light = np.array([0.4, 0.7, 0.6])
    light /= np.linalg.norm(light)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    tilt = _rot_x(math.radians(elevation_deg))
    for i in range(frames):
        R = tilt @ _rot_y(2 * math.pi * i / frames)
        pv = v @ R.T
        tri = pv[faces]  # (F,3,3)
        n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        norm = np.linalg.norm(n, axis=1)
        norm[norm == 0] = 1
        n = n / norm[:, None]
        visible = n[:, 2] > 0  # camera looks down -Z
        shade = 0.25 + 0.75 * np.clip(n @ light, 0, 1)
        depth = tri[:, :, 2].mean(axis=1)
        order = np.argsort(depth)  # far -> near (painter's algorithm)
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        half = size / 2 * 0.92
        for f in order:
            if not visible[f]:
                continue
            pts = [(size / 2 + x * half, size / 2 - y * half) for x, y, _ in tri[f]]
            c = tuple(int(ch * shade[f]) for ch in color)
            draw.polygon(pts, fill=c + (255,))
        p = out_dir / f"turntable_{i:02d}.png"
        img.save(p)
        paths.append(p)
    return paths


def quality_report(info: dict[str, Any], min_faces: int = 12, max_faces: int = 200_000,
                   require_watertight: bool = False) -> dict[str, Any]:
    """Deterministic checks on `inspect()` output, so the build -> check -> fix loop does not
    need Claude to read raw stats. issues = must fix before selling; warnings = look at it."""
    issues: list[str] = []
    warnings: list[str] = []
    faces = int(info.get("faces") or 0)
    ext = [float(x) for x in info.get("extents") or [0, 0, 0]]
    if faces == 0:
        issues.append("no geometry")
    elif faces < min_faces:
        issues.append(f"only {faces} faces: too simple to sell")
    if faces > max_faces:
        issues.append(f"{faces} faces > {max_faces}: decimate (target_faces) for a usable asset")
    if faces and ext and min(ext) <= 1e-6:
        issues.append("flat/degenerate: one dimension is zero")
    if ext and faces:
        big = max(ext)
        if big > 100 or big < 0.01:
            warnings.append(f"odd scale (largest side {big:g} m): set target_size")
    if not info.get("watertight", True):
        (issues if require_watertight else warnings).append(
            "not watertight (holes / open edges)" + (": required for 3D printing"
                                                      if require_watertight else ""))
    if not info.get("winding_consistent", True):
        warnings.append("inconsistent face winding / normals (cleanup recalculates normals)")
    return {"passes": not issues, "issues": issues, "warnings": warnings}


def contact_sheet(paths: list[Path], out: Path, cell: int = 256) -> Path | None:
    """All previews on one image: one file to look at instead of N."""
    imgs = [p for p in paths if Path(p).is_file()]
    if not imgs:
        return None
    cols = min(4, len(imgs))
    rows = math.ceil(len(imgs) / cols)
    sheet = Image.new("RGBA", (cols * cell, rows * cell), (245, 245, 245, 255))
    for i, p in enumerate(imgs):
        with Image.open(p) as im:
            im = im.convert("RGBA")
            im.thumbnail((cell, cell))
            x = (i % cols) * cell + (cell - im.width) // 2
            y = (i // cols) * cell + (cell - im.height) // 2
            sheet.alpha_composite(im, (x, y))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.convert("RGB").save(out, "PNG")
    return out
