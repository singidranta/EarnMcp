"""Helpers for module tests: an isolated runtime with in-memory storage.

    from earncore.testing import make_runtime_for_test

    async def test_buy(tmp_path):
        rt, ctx = make_runtime_for_test(MyModule(), tmp_path, mode="auto", dry_run=False,
                                        limits={"per_action": {"TON": 10}})
        tool = ctx_tool(ctx, "buy_item")
        res = await tool(item_id="x", price="1")
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from earncore.config import Config, Limits
from earncore.models import Mode
from earncore.module import Module, ModuleContext
from earncore.runtime import Runtime
from earncore.storage import Storage


class RecordingChannel:
    name = "recording"

    def __init__(self) -> None:
        self.messages: list[tuple[str, str | None]] = []

    async def send(self, text: str, approval_id: str | None = None) -> None:
        self.messages.append((text, approval_id))


def make_config(tmp_path: Path, mode: str = "manual", dry_run: bool = True,
                limits: dict[str, Any] | None = None, whitelist: list[str] | None = None,
                modules: dict[str, Any] | None = None) -> Config:
    raw = {"money": {"mode": mode, "dry_run": dry_run, "limits": limits or {},
                     "whitelist": whitelist or []},
           "modules": modules or {}}
    return Config(root=tmp_path, data_dir=tmp_path / "data", raw=raw, enabled=None,
                  mode=Mode(mode), dry_run=dry_run, limits=Limits.parse(limits),
                  whitelist=whitelist or [])


def make_runtime_for_test(module: Module | None, tmp_path: Path, **cfg: Any
                          ) -> tuple[Runtime, ModuleContext | None]:
    rt = Runtime(make_config(tmp_path, **cfg), storage=Storage(":memory:"),
                 channels=[RecordingChannel()])
    ctx = rt.add_module(module) if module is not None else None
    if module is not None and ctx is None:
        raise AssertionError(f"module setup failed: {rt.errors}")
    return rt, ctx


def ctx_tool(ctx: ModuleContext, short_name: str) -> Callable[..., Any]:
    full = f"{ctx.name}_{short_name}"
    for t in ctx.tools:
        if t.name == full:
            return t.fn
    raise KeyError(full)


def sent_messages(rt: Runtime) -> list[tuple[str, str | None]]:
    ch = rt.notifier.channels[0]
    return getattr(ch, "messages", [])


async def run_job(rt: Runtime, name: str) -> None:
    """Run a registered background job once, e.g. run_job(rt, "mymod.collect")."""
    await rt.scheduler.jobs[name].fn()


def set_dry_run(rt: Runtime, value: bool) -> None:
    """Flip the global dry-run switch in a test runtime."""
    rt.config.dry_run = value
