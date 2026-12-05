"""Commands the USER sends to the approvals bot. These are human-only controls:
approving, resuming after a kill-switch and changing modes never go through Claude's tools
(unless money.allow_tool_approval is set)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from earncore.models import Mode

if TYPE_CHECKING:
    from earncore.runtime import Runtime

HELP = ("/pending – waiting approvals\n/status – modules & limits\n/pnl – profit and loss\n"
        "/stop – kill-switch on\n/resume – kill-switch off\n"
        "/mode <module> <manual|limits|auto|reset> – runtime mode (cannot be looser than config)")


class BotCommands:
    def __init__(self, rt: "Runtime"):
        self.rt = rt

    async def on_decision(self, approval_id: str, approve: bool) -> str:
        if approve:
            d = await self.rt.guard.approve(approval_id)
        else:
            d = await self.rt.guard.reject(approval_id)
        return f"{approval_id}: {d.status}" + (f" ({d.reason})" if d.reason else "")

    async def on_command(self, text: str) -> str:
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        g = self.rt.guard
        if cmd == "/pending":
            rows = g.pending()
            return "\n".join(f"{r['id']}: {r['summary']} ({r['reason']})" for r in rows) or "nothing pending"
        if cmd == "/stop":
            g.stop("telegram bot")
            return "🛑 kill-switch ON"
        if cmd == "/resume":
            g.resume()
            return "▶️ kill-switch OFF"
        if cmd == "/pnl":
            return json.dumps(self.rt.ledger.pnl(), indent=1)[:3900]
        if cmd == "/status":
            st = await self.rt.status()
            short = {n: {"mode": m["mode"], "dry_run": m["dry_run"], "ok": m["health"].get("ok")}
                     for n, m in st["modules"].items()}
            return json.dumps({"kill_switch": st["kill_switch"], "modules": short,
                               "failed": st["failed_modules"]}, indent=1)[:3900]
        if cmd == "/mode" and len(parts) == 3:
            mod, m = parts[1], parts[2].lower()
            if mod not in self.rt.modules:
                return f"unknown module {mod}"
            if m == "reset":
                g.clear_override(mod)
            else:
                try:
                    g.tighten(mod, Mode(m))
                except ValueError:
                    return "mode must be manual, limits, auto or reset"
            return f"{mod}: effective mode {g.mode(mod).value} (config: {self.rt.config.module_mode(mod).value})"
        return HELP
