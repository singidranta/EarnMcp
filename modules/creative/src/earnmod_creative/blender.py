"""Optional local Blender pipeline (headless `blender -b --python`).

Detects the binary from config `blender_path` or PATH. Every call writes a JSON job file,
runs `blender_script.py` in a subprocess with a timeout and reads back the JSON report.
Tools stay usable without Blender: `available()` is False and callers report it.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

SCRIPT = Path(__file__).with_name("blender_script.py")

# (argv, timeout_s) -> (returncode, combined output). Injectable for tests.
Runner = Callable[[list[str], float], Awaitable[tuple[int, str]]]


async def _subprocess_runner(argv: list[str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"blender timed out after {timeout}s"
    return proc.returncode or 0, out.decode(errors="replace")[-4000:]


class BlenderUnavailable(RuntimeError):
    pass


class Blender:
    def __init__(self, path: str | None = None, timeout: float = 900,
                 runner: Runner | None = None):
        if path and Path(path).is_file():
            self.path: str | None = path
        else:
            self.path = shutil.which(path or "blender")
        self.timeout = timeout
        self.runner = runner or _subprocess_runner

    def available(self) -> bool:
        return bool(self.path)

    async def version(self) -> str | None:
        if not self.available():
            return None
        code, out = await self.runner([self.path, "-b", "--factory-startup", "--version"], 60)
        return out.strip().splitlines()[0] if code == 0 and out.strip() else None

    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        if not self.available():
            raise BlenderUnavailable("blender binary not found (install Blender or set blender_path)")
        out_dir = Path(job["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        report_path = out_dir / "blender_report.json"
        report_path.unlink(missing_ok=True)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(job, f)
            job_file = f.name
        try:
            argv = [self.path, "-b", "--factory-startup", "--python", str(SCRIPT), "--", job_file]
            code, log = await self.runner(argv, self.timeout)
        finally:
            Path(job_file).unlink(missing_ok=True)
        if report_path.exists():
            report = json.loads(report_path.read_text())
            report_path.unlink()
        else:
            report = {"ok": False, "error": f"blender exited {code} without a report"}
        if not report.get("ok"):
            report["log_tail"] = log[-1500:]
        return report

    async def process(self, src: str | Path, out_dir: str | Path, formats: list[str],
                      basename: str = "model", cleanup: bool = True,
                      decimate_ratio: float | None = None, target_faces: int | None = None,
                      recenter: bool = True, target_size: float | None = None) -> dict[str, Any]:
        return await self.run({"op": "process", "input": str(src), "out_dir": str(out_dir),
                               "basename": basename, "cleanup": cleanup,
                               "decimate_ratio": decimate_ratio, "target_faces": target_faces,
                               "recenter": recenter, "target_size": target_size,
                               "formats": formats})

    async def render(self, src: str | Path, out_dir: str | Path, frames: int = 8,
                     size: int = 768, engine: str = "BLENDER_EEVEE_NEXT") -> dict[str, Any]:
        return await self.run({"op": "render", "input": str(src), "out_dir": str(out_dir),
                               "frames": frames, "size": size, "engine": engine})

    async def run_script(self, script: str | Path, out_dir: str | Path) -> tuple[int, str]:
        """Run a user/Claude-written build script headless: `blender -b --factory-startup
        --python <script> -- <out_dir>`. The script writes its results into out_dir (its
        last argv item). Returns (exit code, log tail)."""
        if not self.available():
            raise BlenderUnavailable("blender binary not found (install Blender or set blender_path)")
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        argv = [self.path, "-b", "--factory-startup", "--python", str(script), "--", str(out_dir)]
        return await self.runner(argv, self.timeout)
