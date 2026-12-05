"""MCP server entry point + a small CLI for the human side (approvals, kill-switch).

    earnmcp                 run the MCP server over stdio (what Claude Code launches)
    earnmcp status|pnl|pending
    earnmcp approve <id> | reject <id> | stop | resume
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer

from earncore.config import Config, load_config
from earncore.models import Mode
from earncore.runtime import Runtime
from earncore.secrets import install_log_masking

INSTRUCTIONS = """EarnMcp: tools for making money across several modules (tools are prefixed by module).
Every action that spends or moves money goes through a guard: it may run, be simulated (dry run),
wait for the user's approval (status=pending, approval_id) or be denied. Never try to get around it.
Start with earn_status, look for earn_opportunities, and report profit honestly with earn_pnl.
Approvals are given by the user (Telegram bot or `earnmcp approve <id>`), not by you."""


def build_server(rt: Runtime) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        await rt.start()
        try:
            yield {}
        finally:
            await rt.stop()

    server = MCPServer("earnmcp", instructions=INSTRUCTIONS, lifespan=lifespan)
    register_core_tools(server, rt)
    for ctx in rt.modules.values():
        for t in ctx.tools:
            server.add_tool(t.fn, name=t.name, description=t.description)
    return server


def register_core_tools(server: MCPServer, rt: Runtime) -> None:
    g = rt.guard
    allow_tool_approval = bool(rt.config.raw.get("money", {}).get("allow_tool_approval", False))

    @server.tool()
    async def earn_status() -> dict[str, Any]:
        """Modules, their mode/dry-run/limits/health/wallet balances, kill-switch, jobs, failures."""
        return await rt.status()

    @server.tool()
    async def earn_opportunities(module: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Ways to make money that modules currently see, best expected profit first."""
        out = []
        for name, ctx in rt.modules.items():
            if module and name != module:
                continue
            try:
                for o in await ctx.module.opportunities(ctx):
                    o.module = name
                    out.append(o.model_dump(mode="json"))
            except Exception as e:  # noqa: BLE001
                out.append({"module": name, "error": f"{type(e).__name__}: {e}"})
        out.sort(key=lambda o: float((o.get("expected_profit") or {}).get("amount") or 0), reverse=True)
        return out[:limit]

    @server.tool()
    async def earn_pnl(module: str | None = None, since: str | None = None,
                       simulated: bool = False) -> dict[str, Any]:
        """Profit and loss by module and currency. since = ISO date. simulated=true shows dry-run P&L."""
        return rt.ledger.pnl(module, since, simulated)

    @server.tool()
    async def earn_ledger(limit: int = 50, module: str | None = None) -> list[dict[str, Any]]:
        """Latest money movements (real and simulated, see the `simulated` flag)."""
        return rt.ledger.recent(limit, module)

    @server.tool()
    async def earn_pending() -> list[dict[str, Any]]:
        """Money actions waiting for the user's approval."""
        return g.pending()

    @server.tool()
    async def earn_stop(reason: str = "") -> dict[str, Any]:
        """Kill-switch: block all money actions immediately. Only the user can resume."""
        g.stop(reason or "earn_stop tool")
        await rt.notifier.send(f"🛑 Kill-switch ON by Claude: {reason}")
        return {"kill_switch": True}

    @server.tool()
    async def earn_set_mode(module: str, mode: str) -> dict[str, Any]:
        """Make a module STRICTER at runtime (auto -> limits -> manual). Loosening is up to the user."""
        if module not in rt.modules:
            return {"error": f"unknown module {module}"}
        new = Mode(mode)
        cur = g.mode(module)
        if g.STRICTNESS[new] < g.STRICTNESS[cur]:
            return {"error": f"{module} is {cur.value}; only the user can loosen it (config.toml or bot /mode)"}
        g.tighten(module, new)
        return {"module": module, "mode": g.mode(module).value}

    if allow_tool_approval:
        @server.tool()
        async def earn_approve(approval_id: str) -> dict[str, Any]:
            """Approve a pending money action. Call ONLY when the user explicitly told you to."""
            return (await g.approve(approval_id)).as_dict()

    @server.tool()
    async def earn_reject(approval_id: str) -> dict[str, Any]:
        """Withdraw a pending money action (e.g. the opportunity is gone)."""
        return g.reject(approval_id).as_dict()


def make_runtime(config: Config | None = None) -> Runtime:
    rt = Runtime(config or load_config())
    rt.load()
    return rt


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


async def _cli(args: argparse.Namespace) -> int:
    rt = make_runtime()
    g = rt.guard
    if args.cmd == "status":
        _print(await rt.status())
    elif args.cmd == "pnl":
        _print(rt.ledger.pnl(simulated=args.simulated))
    elif args.cmd == "pending":
        _print(g.pending())
    elif args.cmd == "approve":
        await rt.start()  # modules may need live clients to execute
        try:
            _print((await g.approve(args.id)).as_dict())
        finally:
            await rt.stop()
    elif args.cmd == "reject":
        _print(g.reject(args.id).as_dict())
    elif args.cmd == "stop":
        g.stop("cli")
        print("kill-switch ON")
    elif args.cmd == "resume":
        g.resume()
        print("kill-switch OFF")
    return 0


def main(argv: list[str] | None = None) -> None:
    # stdout belongs to the MCP protocol: logs go to stderr
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_masking()
    p = argparse.ArgumentParser(prog="earnmcp")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve")
    sub.add_parser("status")
    pp = sub.add_parser("pnl")
    pp.add_argument("--simulated", action="store_true")
    sub.add_parser("pending")
    for c in ("approve", "reject"):
        sub.add_parser(c).add_argument("id")
    sub.add_parser("stop")
    sub.add_parser("resume")
    args = p.parse_args(argv)
    if args.cmd in (None, "serve"):
        build_server(make_runtime()).run("stdio")
    else:
        raise SystemExit(asyncio.run(_cli(args)))


if __name__ == "__main__":
    main()
