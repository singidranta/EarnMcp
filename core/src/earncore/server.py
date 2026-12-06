"""The MCP server: core `earn_*` tools, module tools and the `earn` prompt. CLI is in cli.py."""

from __future__ import annotations

import functools
import inspect
import logging
from contextlib import asynccontextmanager
from typing import Any, Callable

from mcp.server.mcpserver.exceptions import ToolError

from mcp.server.mcpserver import MCPServer

from earncore.config import Config, load_config
from earncore.models import Mode, Opportunity, rank_value
from earncore.runtime import Runtime
from earncore.secrets import mask

log = logging.getLogger("earnmcp.server")

INSTRUCTIONS = """EarnMcp: tools for making money across several modules (tools are prefixed by module).
Every action that spends or moves money goes through a guard: it may run, be simulated (dry run),
wait for the user's approval (status=pending, approval_id) or be denied. Never try to get around it.
When the user asks you to earn money ("earn", "зарабатывай"), call earn_playbook first and follow it.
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
            server.add_tool(readable_errors(t.fn, t.name), name=t.name, description=t.description)
    return server


def compact_status(st: dict[str, Any]) -> dict[str, Any]:
    """earn_status without what Claude already has (tool lists) or does not need (healthy
    jobs, empty wallets): the full status is ~5 KB of tokens on every session start."""
    out = dict(st)
    mods = {}
    for name, m in (st.get("modules") or {}).items():
        m = dict(m)
        m["tools"] = len(m.get("tools") or [])
        m.pop("money_actions", None)
        m["wallets"] = [w for w in m.get("wallets") or [] if w.get("balances")]
        mods[name] = m
    out["modules"] = mods
    jobs = st.get("jobs") or []
    out["jobs"] = {"count": len(jobs),
                   "failing": [{"name": j["name"], "last_error": j["last_error"]}
                               for j in jobs if j.get("last_error")]}
    return out


def readable_errors(fn: Callable[..., Any], name: str) -> Callable[..., Any]:
    """Let Claude see WHY a module tool failed.

    The MCP SDK hides the text of any exception that is not a ToolError: the model only
    gets "Error executing tool <name>" and cannot tell a blocked host from a missing key
    or a bug, so it guesses or retries. Re-raise as ToolError with the exception type and
    message, secrets masked. The tool's signature (and so its schema) is unchanged."""
    if not inspect.iscoroutinefunction(fn):
        return fn

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001 - reported to the model, logged here
            log.warning("tool %s failed: %s", name, mask(f"{type(e).__name__}: {e}"))
            msg = mask(str(e).strip())[:800] or "(no message)"
            raise ToolError(f"{type(e).__name__}: {msg}") from e

    return wrapper


EARN_PROMPT = """You are running EarnMcp: your job in this session is to make real, net-positive money
for the user with the tools of this server, safely and honestly.

Loop until the user stops you or there is nothing sensible left to do:
1. earn_status: which modules are up, their mode, dry_run, limits, balances, failed modules.
   If a module needs setup (login, API key), tell the user exactly what to do, then continue with the rest.
2. earn_journal: read your previous notes (strategies tried, what worked, open positions, follow-ups).
3. earn_opportunities + each module's own analysis tools: find concrete opportunities. Verify each one
   yourself (fresh prices, fees, liquidity, platform rules) instead of trusting a single number.
4. Act only where expected profit after all fees is clearly positive and the risk fits the bankroll.
   Prefer many small, liquid, reversible bets over one big one. Never exceed limits, never try to get
   around the guard. status=pending means the user must approve: tell them what and why, in one line.
5. Follow up on earlier actions: list bought items for sale, deliver accepted work, record payments.

Rules that always apply:
- Profit only. Never sell below cost basis + fees + the configured margin; if a sale would lose
  money, hold the item and wait (re-check prices later). After the configured holding period an
  item may be sold at break-even, never below. Pass cost_basis/proceeds/held_since on every sale.
- Buy only what you can resell at a profit after ALL fees, with real liquidity; value collectibles
  by their attributes (e.g. gift model, backdrop, symbol, rarity, serial number), not just the floor.
- Make digital products with quality: write a Blender (bpy) build script and call
  creative_produce: it builds, cleans up, checks quality, renders previews and zips in ONE call.
  Look at previews_sheet, fix the script and call again until quality.passes, then price above
  cost and publish on every platform that fits. Bundles of themed models sell better.
- Save tokens: prefer the one-call tools (creative_produce, earn_opportunities, scan_deals,
  top_tasks) over chains of small calls; don't re-read what a result already told you.
- Do the work you take on (services) to a standard you'd be proud of.
6. earn_journal_add: write down what you did, why, and what to check next time.
7. Finish with a short report: actions taken, money in/out (earn_pnl; mention when it is simulated),
   pending approvals, and the next best steps.
{focus}"""


def register_core_tools(server: MCPServer, rt: Runtime) -> None:
    g = rt.guard
    allow_tool_approval = bool(rt.config.raw.get("money", {}).get("allow_tool_approval", False))

    @server.tool()
    async def earn_status(verbose: bool = False) -> dict[str, Any]:
        """Modules, their mode/dry-run/limits/health/wallet balances, kill-switch, failures.
        Compact by default (tool names are already in your tool list; healthy background
        jobs are counted, failing ones shown). verbose=true adds every tool name and job."""
        st = await rt.status()
        return st if verbose else compact_status(st)

    @server.tool()
    async def earn_opportunities(module: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Ways to make money that modules currently see, highest expected profit (USD-equivalent) first."""
        found: list[Opportunity] = []
        errors: list[dict[str, Any]] = []
        for name, ctx in rt.modules.items():
            if module and name != module:
                continue
            try:
                for o in await ctx.module.opportunities(ctx):
                    o.module = name
                    found.append(o)
            except Exception as e:  # noqa: BLE001
                errors.append({"module": name, "error": f"{type(e).__name__}: {e}"})
        found.sort(key=rank_value, reverse=True)
        return errors + [o.model_dump(mode="json") for o in found[:limit]]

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

    @server.prompt(name="earn", description="Start an autonomous money-making session across all modules")
    def earn(focus: str = "") -> str:
        return EARN_PROMPT.format(focus=f"\nUser focus for this session: {focus}" if focus else "")

    @server.tool()
    async def earn_playbook() -> str:
        """How to run a money-making session with this server. Read it when the user says 'earn'/'зарабатывай'."""
        return EARN_PROMPT.format(focus="")

    @server.tool()
    async def earn_journal(limit: int = 30, module: str | None = None) -> list[dict[str, Any]]:
        """Your notes from earlier sessions (newest first): strategies, positions, follow-ups."""
        if module:
            return rt.storage.query("SELECT * FROM journal WHERE module=? ORDER BY id DESC LIMIT ?",
                                    (module, limit))
        return rt.storage.query("SELECT * FROM journal ORDER BY id DESC LIMIT ?", (limit,))

    @server.tool()
    async def earn_journal_add(note: str, module: str | None = None,
                               follow_up: str | None = None) -> dict[str, Any]:
        """Save a note for future sessions: what you did and why, and what to check next (follow_up)."""
        cur = rt.storage.execute("INSERT INTO journal(module,note,follow_up) VALUES(?,?,?)",
                                 (module, note, follow_up))
        return {"id": cur.lastrowid}

    @server.tool()
    async def earn_reject(approval_id: str) -> dict[str, Any]:
        """Withdraw a pending money action (e.g. the opportunity is gone)."""
        return (await g.reject(approval_id)).as_dict()


def make_runtime(config: Config | None = None) -> Runtime:
    rt = Runtime(config or load_config())
    rt.load()
    return rt


def serve() -> None:
    build_server(make_runtime()).run("stdio")
