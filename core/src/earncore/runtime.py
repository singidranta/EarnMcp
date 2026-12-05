"""Runtime: wires config, storage, ledger, guard, notifier, scheduler and modules."""

from __future__ import annotations

import logging
import traceback
from importlib.metadata import entry_points
from typing import Any

from earncore.config import Config
from earncore.guard import Guard
from earncore.ledger import Ledger
from earncore.module import Module, ModuleContext
from earncore.notify import Channel, LogChannel, Notifier, TelegramBotChannel
from earncore.scheduler import Scheduler
from earncore.secrets import get_secret, mask
from earncore.storage import Storage

log = logging.getLogger("earnmcp.runtime")
ENTRY_GROUP = "earnmcp.modules"


def discover_modules() -> dict[str, type[Module]]:
    """Installed modules, by entry point name."""
    found: dict[str, type[Module]] = {}
    for ep in entry_points(group=ENTRY_GROUP):
        try:
            found[ep.name] = ep.load()
        except Exception:  # noqa: BLE001
            log.exception("cannot import module %s", ep.name)
    return found


def build_channels(config: Config) -> list[Channel]:
    channels: list[Channel] = [LogChannel()]
    bot = config.raw.get("notify", {}).get("telegram_bot", {})
    if bot.get("enabled"):
        token = get_secret(bot.get("token_env", "EARN_BOT_TOKEN"), required=False)
        chat = get_secret(bot.get("chat_id_env", "EARN_BOT_CHAT_ID"), required=False)
        if token and chat:
            channels.append(TelegramBotChannel(token, chat))
        else:
            log.warning("telegram bot enabled but token/chat id env vars are missing")
    return channels


class Runtime:
    def __init__(self, config: Config, storage: Storage | None = None,
                 channels: list[Channel] | None = None):
        self.config = config
        self.storage = storage or Storage(config.data_dir / "earnmcp.sqlite3")
        self.ledger = Ledger(self.storage)
        self.notifier = Notifier(channels if channels is not None else build_channels(config))
        self.guard = Guard(config, self.storage, self.ledger, self.notifier)
        self.scheduler = Scheduler()
        self.modules: dict[str, ModuleContext] = {}
        self.errors: dict[str, str] = {}

    def load(self, classes: dict[str, type[Module]] | None = None) -> None:
        classes = discover_modules() if classes is None else classes
        for ep_name, cls in sorted(classes.items()):
            name = getattr(cls, "name", "") or ep_name
            if not self.config.is_enabled(name):
                continue
            self.add_module(cls())

    def add_module(self, module: Module) -> ModuleContext | None:
        """Set a module up in isolation: if setup fails, nothing of it stays registered."""
        if not module.name:
            module.name = type(module).__name__.lower()
        if module.name in self.modules:
            raise ValueError(f"module {module.name} loaded twice")
        ctx = ModuleContext(self, module)
        try:
            module.setup(ctx)
            for t in ctx.tools:
                if not t.name.startswith(f"{module.name}_"):
                    raise ValueError(f"tool {t.name} must start with {module.name}_")
        except Exception as e:  # noqa: BLE001
            self.guard.unregister_module(module.name)
            self.scheduler.remove_prefix(f"{module.name}.")
            self.errors[module.name] = mask(f"setup: {type(e).__name__}: {e}")
            log.error("module %s failed setup:\n%s", module.name, mask(traceback.format_exc()))
            return None
        self.modules[module.name] = ctx
        return ctx

    async def start(self, background: bool = True) -> None:
        """Start modules; background=False (CLI one-shots) skips jobs and the bot poller."""
        for name, ctx in list(self.modules.items()):
            try:
                await ctx.module.start(ctx)
            except Exception as e:  # noqa: BLE001
                self.errors[name] = mask(f"start: {type(e).__name__}: {e}")
                log.error("module %s failed start:\n%s", name, mask(traceback.format_exc()))
        if not background:
            return
        if "core.expire_approvals" not in self.scheduler.jobs:
            self.scheduler.add("core.expire_approvals", self._expire, 60)
        self.scheduler.start()
        bot = self.notifier.bot()
        if bot is not None:
            from earncore.botcommands import BotCommands
            cmds = BotCommands(self)
            self.scheduler.spawn("telegram_bot_poll", bot.poll(cmds.on_decision, cmds.on_command))

    async def _expire(self) -> None:
        await self.guard.expire_stale()

    async def stop(self) -> None:
        await self.scheduler.stop()
        for ctx in self.modules.values():
            try:
                await ctx.module.stop(ctx)
            except Exception:  # noqa: BLE001
                log.exception("module %s failed stop", ctx.name)

    async def status(self) -> dict[str, Any]:
        mods: dict[str, Any] = {}
        for name, ctx in self.modules.items():
            try:
                health = await ctx.module.health(ctx)
            except Exception as e:  # noqa: BLE001
                health = {"ok": False, "error": mask(f"{type(e).__name__}: {e}")}
            balances = []
            for w in ctx.wallets:
                try:
                    balances.append({"wallet": w.name, "balances": [str(m) for m in await w.balances()]})
                except Exception as e:  # noqa: BLE001
                    balances.append({"wallet": w.name, "error": mask(type(e).__name__)})
            mods[name] = {
                "description": ctx.module.description,
                "mode": self.guard.mode(name).value,
                "dry_run": self.config.module_dry_run(name),
                "tools": [t.name for t in ctx.tools],
                "money_actions": [a.name for a in self.guard.actions.values() if a.module == name],
                "health": health,
                "wallets": balances,
            }
        return {
            "kill_switch": self.guard.is_stopped(),
            "global": {"mode": self.config.mode.value, "dry_run": self.config.dry_run,
                       "limits": _limits(self.config.limits)},
            "modules": mods,
            "failed_modules": self.errors,
            "jobs": self.scheduler.status(),
            "pending_approvals": len(self.guard.pending()),
        }


def _limits(l: Any) -> dict[str, Any]:
    return {k: {c: f"{v:f}" for c, v in getattr(l, k).items()} for k in ("per_action", "daily", "bankroll")}
