"""Create modules/<name>/ from the template:  uv run python scripts/new_module.py markets"""

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    if len(sys.argv) != 2 or not re.fullmatch(r"[a-z][a-z0-9_]*", sys.argv[1]):
        sys.exit("usage: new_module.py <name>   (lowercase, a-z0-9_)")
    name = sys.argv[1]
    dst = ROOT / "modules" / name
    if dst.exists():
        sys.exit(f"{dst} already exists")
    shutil.copytree(ROOT / "modules" / "_template", dst,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    pkg = f"earnmod_{name}"
    (dst / "src" / "earnmod_template").rename(dst / "src" / pkg)
    cls = "".join(p.title() for p in name.split("_")) + "Module"
    for f in dst.rglob("*"):
        if f.is_file() and f.suffix in {".py", ".toml", ".md"}:
            t = f.read_text()
            t = (t.replace("earnmod_template", pkg).replace("earnmod-template", f"earnmod-{name.replace('_', '-')}")
                  .replace("TemplateModule", cls).replace('name = "template"', f'name = "{name}"')
                  .replace("template = ", f"{name} = ").replace("template:fake", f"{name}:fake"))
            f.write_text(t)
    print(f"created {dst}\nnext: uv sync --all-packages && add \"{name}\" to [modules].enabled in config.toml")


if __name__ == "__main__":
    main()
