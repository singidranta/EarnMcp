"""config.toml + .env loading.

Resolution for a module setting: [modules.<name>] -> [money] (global) -> default.
"""

from __future__ import annotations

import os
import tomllib
from importlib import resources
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from earncore.models import Mode

DEFAULT_HOME = Path("~/.earnmcp").expanduser()


def template_text(name: str) -> str:
    """Packaged templates: config.example.toml, env.example."""
    return (resources.files("earncore") / "templates" / name).read_text()


def find_home() -> Path:
    """Where config.toml, .env and data/ live.

    EARNMCP_HOME, else the nearest directory up from cwd with a config.toml (a repo checkout),
    else ~/.earnmcp (what `earnmcp init` creates)."""
    env = os.environ.get("EARNMCP_HOME")
    if env:
        return Path(env).expanduser().resolve()
    here = Path.cwd()
    for p in (here, *here.parents):
        if (p / "config.toml").exists():
            return p
    return DEFAULT_HOME


def load_dotenv(path: Path) -> None:
    """Minimal .env loader; never overrides variables already set."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


@dataclass
class Limits:
    per_action: dict[str, Decimal] = field(default_factory=dict)  # currency -> max per action
    daily: dict[str, Decimal] = field(default_factory=dict)  # currency -> max spend per UTC day
    bankroll: dict[str, Decimal] = field(default_factory=dict)  # currency -> max total net spend

    @staticmethod
    def parse(raw: dict[str, Any] | None) -> "Limits":
        raw = raw or {}

        def conv(d: dict[str, Any] | None) -> dict[str, Decimal]:
            return {k.upper(): Decimal(str(v)) for k, v in (d or {}).items()}

        return Limits(conv(raw.get("per_action")), conv(raw.get("daily")), conv(raw.get("bankroll")))


@dataclass
class Config:
    root: Path
    data_dir: Path
    raw: dict[str, Any]
    enabled: list[str] | None  # None = all discovered
    mode: Mode
    dry_run: bool
    limits: Limits
    whitelist: list[str]

    def module_raw(self, name: str) -> dict[str, Any]:
        return dict(self.raw.get("modules", {}).get(name, {}))

    def module_mode(self, name: str) -> Mode:
        m = self.module_raw(name).get("mode")
        return Mode(m) if m else self.mode

    def module_dry_run(self, name: str) -> bool:
        if self.dry_run:  # global dry_run always wins
            return True
        return bool(self.module_raw(name).get("dry_run", False))

    def module_limits(self, name: str) -> Limits:
        return Limits.parse(self.module_raw(name).get("limits"))

    def is_enabled(self, name: str) -> bool:
        if self.module_raw(name).get("enabled") is False:
            return False
        return self.enabled is None or name in self.enabled


def load_config(path: str | Path | None = None) -> Config:
    if path is None:
        env = os.environ.get("EARNMCP_CONFIG")
        path = Path(env) if env else find_home() / "config.toml"
    path = Path(path).expanduser().resolve()
    root = path.parent
    load_dotenv(root / ".env")
    # no config yet (before `earnmcp init`): run on the packaged defaults (dry run, manual)
    text = path.read_text() if path.exists() else template_text("config.example.toml")
    raw: dict[str, Any] = tomllib.loads(text)

    core = raw.get("core", {})
    money = raw.get("money", {})
    data_dir = Path(os.environ.get("EARNMCP_DATA", core.get("data_dir", "data")))
    if not data_dir.is_absolute():
        data_dir = root / data_dir
    enabled = raw.get("modules", {}).get("enabled")
    if enabled == "*" or enabled == ["*"]:
        enabled = None
    return Config(
        root=root,
        data_dir=data_dir,
        raw=raw,
        enabled=enabled,
        mode=Mode(money.get("mode", Mode.MANUAL)),
        dry_run=bool(money.get("dry_run", True)),
        limits=Limits.parse(money.get("limits")),
        whitelist=[str(a) for a in money.get("whitelist", [])],
    )
