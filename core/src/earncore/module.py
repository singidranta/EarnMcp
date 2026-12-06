"""The module contract. Every money-making direction is a `Module` subclass.

    class MyModule(Module):
        name = "mymod"
        description = "what it earns on"

        def setup(self, ctx: ModuleContext) -> None:
            @ctx.tool()                         # exposed as `mymod_quote`
            async def quote(symbol: str) -> dict: ...

            @ctx.money_action("buy", kind=ActionKind.PURCHASE)
            async def buy(params: dict) -> ActionResult: ...   # real side effect

            @ctx.tool()
            async def buy_item(item_id: str, price: str) -> dict:
                return await ctx.run_money_action("buy", {"item_id": item_id},
                                                  cost=Money(amount=price, currency="TON"))

            @ctx.background(interval=300)
            async def collect() -> None: ...
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from earncore.guard import Handler, MoneyAction, ResolvedHook
from earncore.models import ActionKind, Mode, Money, Opportunity
from earncore.secrets import get_secret
from earncore.wallets import Wallet

if TYPE_CHECKING:
    from earncore.runtime import Runtime


class Module:
    name: str = ""
    description: str = ""

    def setup(self, ctx: "ModuleContext") -> None:
        """Register tools, money actions and background jobs. No network I/O here."""
        raise NotImplementedError

    async def start(self, ctx: "ModuleContext") -> None:
        """Connect clients etc. Called once when the server starts."""

    async def stop(self, ctx: "ModuleContext") -> None:
        """Disconnect / flush. Called on shutdown."""

    async def health(self, ctx: "ModuleContext") -> dict[str, Any]:
        return {"ok": True}

    async def opportunities(self, ctx: "ModuleContext") -> list[Opportunity]:
        """Current ways to make money this module sees. Aggregated by earn_opportunities."""
        return []


@dataclass
class ToolSpec:
    name: str
    fn: Callable[..., Any]
    description: str | None


class ModuleContext:
    def __init__(self, runtime: "Runtime", module: Module):
        self._rt = runtime
        self.module = module
        self.name = module.name
        self.config: dict[str, Any] = runtime.config.module_raw(module.name)
        self.data_dir: Path = runtime.config.data_dir / module.name
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = runtime.storage.for_module(module.name)
        self.log = logging.getLogger(f"earnmcp.mod.{module.name}")
        self.tools: list[ToolSpec] = []
        self.wallets: list[Wallet] = []

    # info ------------------------------------------------------------------
    @property
    def dry_run(self) -> bool:
        return self._rt.config.module_dry_run(self.name)

    @property
    def mode(self) -> Mode:
        return self._rt.guard.mode(self.name)

    def secret(self, key: str, required: bool = True, default: str | None = None) -> str | None:
        """Read a secret from the environment. Convention: prefix with the module name."""
        return get_secret(key, required, default)

    # registration ----------------------------------------------------------
    def tool(self, name: str | None = None, description: str | None = None):
        """Expose an MCP tool named `<module>_<name>` (name defaults to the function name)."""
        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            short = name or fn.__name__
            self.tools.append(ToolSpec(f"{self.name}_{short}", fn, description or fn.__doc__))
            return fn
        return deco

    def money_action(self, name: str, kind: ActionKind = ActionKind.PURCHASE,
                     description: str = "", simulate: Handler | None = None,
                     require_approval: bool = False, on_resolved: ResolvedHook | None = None,
                     bookkeeping: bool = False):
        """Declare a handler that moves money. It only ever runs via `run_money_action`.

        require_approval: ask the user in every mode (use for commitments with no cost).
        on_resolved: `async (params, status)` called when a pending request is rejected,
        expires or is denied at approval time, so the module can roll its own state back.
        bookkeeping: only books what already happened (fills, received sales, refunds, cost
        corrections) and spends nothing, so it runs without approval; cost must be None."""
        def deco(fn: Handler) -> Handler:
            self._rt.guard.register(MoneyAction(self.name, name, fn, kind, description, simulate=simulate,
                                                require_approval=require_approval, on_resolved=on_resolved,
                                                bookkeeping=bookkeeping))
            return fn
        return deco

    def background(self, interval: float, name: str | None = None, run_at_start: bool = True):
        """Run `fn()` every `interval` seconds while the server is up."""
        def deco(fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
            self._rt.scheduler.add(f"{self.name}.{name or fn.__name__}", fn, interval, run_at_start)
            return fn
        return deco

    def add_wallet(self, wallet: Wallet) -> None:
        self.wallets.append(wallet)

    # actions ---------------------------------------------------------------
    async def run_money_action(self, action: str, params: dict[str, Any],
                               cost: Money | None = None, counterparty: str | None = None,
                               summary: str = "", cost_basis: Money | None = None,
                               proceeds: Money | None = None,
                               held_since: datetime | None = None) -> dict[str, Any]:
        """Ask the guard to run a money action. Returns a dict ready to return from a tool:
        status = executed | simulated | pending (approval_id) | denied | failed.

        For SALE actions pass `cost_basis` (what the item cost incl. fees/production) and
        `proceeds` (expected to receive, net of all fees): a sale below break-even never runs
        on its own: it waits for the user (or is denied with money.loss_sales = "deny").
        Pass `held_since` (when the item was bought/made): after money.breakeven_after_days the
        required margin drops to 0, so the item may be sold at break-even, never below."""
        dec = await self._rt.guard.request(self.name, action, params, cost, counterparty, summary,
                                           cost_basis=cost_basis, proceeds=proceeds,
                                           held_since=held_since)
        return dec.as_dict()

    def approval_status(self, approval_id: str) -> str | None:
        """pending | approved | executed | simulated | failed | rejected | expired | denied (own module only)."""
        return self._rt.guard.approval_status(approval_id, self.name)

    def breakeven_after_days(self) -> float | None:
        """Days of holding after which the guard allows a break-even sale (None = never)."""
        return self._rt.guard.breakeven_after_days(self.name)

    def min_profit_pct(self) -> Decimal:
        """Minimum margin over cost basis a sale must clear to run without the user."""
        return self._rt.guard.min_profit_pct(self.name)

    async def notify(self, text: str) -> None:
        await self._rt.notifier.send(f"[{self.name}] {text}")

    # read-only money views -------------------------------------------------
    def pnl(self, since: str | None = None) -> dict[str, Any]:
        return self._rt.ledger.pnl(self.name, since, simulated=self.dry_run)

    def spent_today(self, currency: str) -> str:
        return f"{self._rt.ledger.spent_today(currency, self.name, simulated=self.dry_run):f}"

    def spend_room(self, currency: str) -> Decimal | None:
        """Largest single cost in `currency` that would currently pass the guard's limits
        (per_action, daily left, bankroll left; global and module scope). None = unlimited.
        Use it to hide offers the user cannot take; the guard still checks every request."""
        return self._rt.guard.spend_room(self.name, currency)
