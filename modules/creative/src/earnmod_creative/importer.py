"""Import files made outside the module (own Blender scripts, other AI tools, hand work)
into the catalogue so the normal pipeline (inspect, Blender, previews, copy, zip, publish)
works on them.

Only regular files with known extensions are taken; symlinks are never followed (neither a
given path nor anything inside a given folder), so an import can't pull in files from
elsewhere on disk. Folders keep their inner layout (a .gltf keeps finding its textures).
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from earnmod_creative import meshtools

TEXTURE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tga", ".exr", ".hdr", ".tif", ".tiff",
                ".bmp", ".ktx2", ".dds"}
MODEL_SIDE_EXTS = {".bin", ".mtl", ".usda", ".abc", ".3mf", ".dae", ".3ds", ".x3d"}
DOC_EXTS = {".txt", ".md", ".pdf"}
IMAGE_KIND_EXTS = {".png", ".jpg", ".jpeg", ".webp"}  # what an `image` asset is made of
MODEL_EXTS = {f".{e}" for e in meshtools.MODEL_EXTS}
ALLOWED_EXTS = {
    "model3d": MODEL_EXTS | MODEL_SIDE_EXTS | TEXTURE_EXTS | DOC_EXTS,
    "image": IMAGE_KIND_EXTS | {".svg", ".gif", ".tif", ".tiff", ".psd"} | DOC_EXTS,
}
KIND_ALIASES = {"3d": "model3d", "model": "model3d", "model3d": "model3d", "mesh": "model3d",
                "image": "image", "images": "image", "img": "image"}
# main model choice: an interchange format first, then the native scene, then the rest
MAIN_MODEL_ORDER = (".glb", ".gltf", ".blend", ".fbx", ".obj", ".usdz", ".usd", ".usdc",
                    ".stl", ".ply", ".off")
# provenance -> AI-generated? (marketplaces require AI tags/disclosure on AI work only)
AI_SOURCES = {"elevenlabs", "meshy", "tripo", "openai", "dalle", "gpt-image", "midjourney",
              "stable_diffusion", "stablediffusion", "flux", "ideogram", "leonardo", "firefly",
              "ai", "ai_generated"}
NON_AI_SOURCES = {"manual", "hand", "handmade", "blender_script", "procedural", "blender",
                  "photo", "scan", "photogrammetry"}
MAX_FILES = 500


class ImportError_(ValueError):  # noqa: N801 - avoid shadowing the builtin
    pass


def normalize_kind(kind: str) -> str:
    k = KIND_ALIASES.get(kind.strip().lower())
    if k is None:
        raise ImportError_(f"kind must be one of 3d|model3d|image, not {kind!r}")
    return k


def infer_ai(source: str, ai_generated: bool | None) -> bool:
    """Explicit flag wins; otherwise known sources decide; unknown sources must say."""
    if ai_generated is not None:
        return bool(ai_generated)
    s = source.strip().lower()
    if s in AI_SOURCES:
        return True
    if s in NON_AI_SOURCES:
        return False
    raise ImportError_(f"source {source!r} is unknown: pass ai_generated=true|false explicitly "
                       "(marketplaces require AI tags on AI-generated work)")


def _regular(p: Path) -> os.stat_result:
    st = p.lstat()  # never follows a symlink
    if stat.S_ISLNK(st.st_mode):
        raise ImportError_(f"{p}: symlinks are not imported")
    if not stat.S_ISREG(st.st_mode):
        raise ImportError_(f"{p}: not a regular file")
    return st


def collect(paths: list[str], kind: str, max_file: int, max_total: int) -> list[tuple[Path, str]]:
    """Validate `paths` (files and/or folders) -> [(source, relative destination)]."""
    if not paths:
        raise ImportError_("no paths given")
    allowed = ALLOWED_EXTS[kind]
    out: list[tuple[Path, str]] = []
    skipped: list[str] = []
    for raw in paths:
        p = Path(os.path.expanduser(str(raw)))
        if not p.is_absolute():
            raise ImportError_(f"{raw}: give an absolute path")
        if not os.path.lexists(p):
            raise ImportError_(f"{raw}: not found")
        if p.is_symlink():
            raise ImportError_(f"{raw}: symlinks are not imported")
        if p.is_dir():
            for root, dirs, files in os.walk(p, followlinks=False):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".")
                                 and not (Path(root) / d).is_symlink())
                for name in sorted(files):
                    f = Path(root) / name
                    if name.startswith(".") or f.suffix.lower() not in allowed or f.is_symlink():
                        skipped.append(str(f))
                        continue
                    out.append((f, str(f.relative_to(p))))
        else:
            if p.suffix.lower() not in allowed:
                raise ImportError_(f"{raw}: extension {p.suffix or '(none)'} not allowed for "
                                   f"{kind} (allowed: {' '.join(sorted(allowed))})")
            out.append((p, p.name))
    if not out:
        raise ImportError_("no importable files found" + (f" (skipped {len(skipped)})" if skipped else ""))
    if len(out) > MAX_FILES:
        raise ImportError_(f"too many files ({len(out)} > {MAX_FILES})")
    total = 0
    for src, _ in out:
        size = _regular(src).st_size
        if size > max_file:
            raise ImportError_(f"{src}: {size / 2**20:.1f} MB is over the {max_file // 2**20} MB limit")
        total += size
    if total > max_total:
        raise ImportError_(f"import is {total / 2**20:.1f} MB, over the {max_total // 2**20} MB limit")
    return out


def copy_into(items: list[tuple[Path, str]], dest_dir: Path) -> list[Path]:
    """Copy files under `dest_dir`, renaming on name clashes. Returns the new paths."""
    dest_root = dest_dir.resolve()
    taken: set[str] = set()
    copied: list[Path] = []
    for src, rel in items:
        target = dest_dir / rel
        stem, suffix, n = target.stem, target.suffix, 1
        while str(target) in taken or target.exists():
            target = target.with_name(f"{stem}_{n}{suffix}")
            n += 1
        if not target.resolve().is_relative_to(dest_root):
            raise ImportError_(f"{rel}: escapes the asset folder")
        target.parent.mkdir(parents=True, exist_ok=True)
        _regular(src)  # re-check right before reading
        shutil.copyfile(src, target, follow_symlinks=False)
        taken.add(str(target))
        copied.append(target)
    return copied


def main_model(files: list[Path]) -> Path | None:
    for ext in MAIN_MODEL_ORDER:
        for p in files:
            if p.suffix.lower() == ext:
                return p
    return None
