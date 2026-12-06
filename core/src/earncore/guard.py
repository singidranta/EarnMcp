"""The money guard: the ONLY path through which modules move money.

Modules declare money actions (`ctx.money_action`). A call goes through `Guard.request`:

    kill-switch -> whitelist (transfers) -> bankroll -> mode/limits
      -> allowed:  dry_run ? simulate : run handler   -> ledger
      -> pending:  stored, user notified, run later by `approve`
      -> denied

In dry_run the real handler is NEVER called; the optional `simulate` handler is, and
the cost is booked to the simulated ledger so limits and P&L behave realistically.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from earncore.config import Config, Limits
from earncore.ledger import Ledger
from earncore.models import ActionKind, ActionResult, LedgerEntry, Mode, Money
from earncore.notify import Notifier
from earncore.storage import Storage

log = logging.getLogger("earnmcp.guard")

Handler = Callable[[dict[str, Any]], Awaitable[ActionResult]]
# called when a pending approval ends without running: (params, "rejected" | "expired" | "denied")
ResolvedHook = Callable[[dict[str, Any], str], Awaitable[None]]
STOP_NS, STOP_KEY = "core", "stopped"


@dataclass
class MoneyAction:
    module: str
    name: str
    handler: Handler
    kind: ActionKind = ActionKind.PURCHASE
    description: str = ""
    simulate: Handler | None = None
    require_approval: bool = False  # ask the user in every mode (commitments, irreversible steps)
    # books what already happened (fills of approved orders, received sales, refunds, cost
    # corrections); spends nothing itself, so it never waits for approval. cost must be None.
    bookkeeping: bool = False
    on_resolved: ResolvedHook | None = None

    @property
    def key(self) -> str:
        return f"{self.module}.{self.name}"


@dataclass
class Decision:
    status: str  # executed | simulated | pending | denied | failed
    reason: str = ""
    approval_id: str | None = None
    result: ActionResult | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"status": self.status}
        if self.reason:
            d["reason"] = self.reason
        if self.approval_id:
            d["approval_id"] = self.approval_id
        if self.result is not None:
            d["ok"] = self.result.ok
            d["data"] = self.result.data
            if self.result.error:
                d["error"] = self.result.error
        d.update(self.extra)
        return d


class Guard:
    def __init__(self, config: Config, storage: Storage, ledger: Ledger, notifier: Notifier):
        self.config = config
        self.storage = storage
        self.ledger = ledger
        self.notifier = notifier
        self.actions: dict[str, MoneyAction] = {}
        self._lock = asyncio.Lock()
        self.approval_ttl = timedelta(
            minutes=int(config.raw.get("money", {}).get("approval_ttl_minutes", 60)))

    # registry ---------------------------------------------------------------
    def register(self, action: MoneyAction) -> None:
        if action.bookkeeping and action.require_approval:
            raise ValueError(f"{action.key}: bookkeeping and require_approval exclude each other")
        if action.key in self.actions:
            raise ValueError(f"money action {action.key} already registered")
        self.actions[action.key] = action

    def unregister_module(self, module: str) -> None:
        for k in [k for k, a in self.actions.items() if a.module == module]:
            del self.actions[k]

    # modes ------------------------------------------------------------------
    STRICTNESS = {Mode.AUTO: 0, Mode.LIMITS: 1, Mode.MANUAL: 2}

    def mode(self, module: str) -> Mode:
        """Effective mode: the stricter of config and a runtime tightening override."""
        cfg = self.config.module_mode(module)
        ov = self.storage.kv_get(STOP_NS, f"mode:{module}")
        if ov and self.STRICTNESS[Mode(ov)] > self.STRICTNESS[cfg]:
            return Mode(ov)
        return cfg

    def tighten(self, module: str, mode: Mode) -> None:
        """Make a module stricter at runtime. Loosening is only possible in config.toml."""
        self.storage.kv_set(STOP_NS, f"mode:{module}", mode.value)
        self._log(module, "set_mode", mode.value, "runtime override")

    def clear_override(self, module: str) -> None:
        self.storage.kv_delete(STOP_NS, f"mode:{module}")
        self._log(module, "set_mode", "cleared", "runtime override")

    # no-loss rule -------------------------------------------------------------
    def loss_policy(self) -> str:
        """deny (default): a sale below break-even is refused and the item is held;
        approve: it waits for the user's approval in every mode."""
        return str(self.config.raw.get("money", {}).get("loss_sales", "deny"))

    def min_profit_pct(self, module: str) -> Decimal:
        mod = self.config.module_raw(module).get("min_profit_pct")
        val = mod if mod is not None else self.config.raw.get("money", {}).get("min_profit_pct", 0)
        return Decimal(str(val))

    def breakeven_after_days(self, module: str) -> float | None:
        mod = self.config.module_raw(module).get("breakeven_after_days")
        val = mod if mod is not None else self.config.raw.get("money", {}).get("breakeven_after_days", 30)
        return None if val is None else float(val)

    # read-only view of the limits -----------------------------------------------
    def spend_room(self, module: str, currency: str) -> Decimal | None:
        """Largest single cost in `currency` the module can spend right now without the guard
        asking for approval or denying it for limits: the min over global + module scope of
        bankroll left and, unless mode=auto, per_action and daily left. None = no such limit.
        Read-only: it changes nothing and the guard still checks every request itself."""
        cur = currency.upper()
        dry = self.config.module_dry_run(module)
        auto = self.mode(module) == Mode.AUTO
        room: list[Decimal] = []
        for lim, scope in ((self.config.limits, None), (self.config.module_limits(module), module)):
            cap = lim.bankroll.get(cur)
            if cap is not None:
                room.append(cap + self.ledger.net(cur, scope, simulated=dry))
            if auto:
                continue
            per = lim.per_action.get(cur)
            if per is not None:
                room.append(per)
            day = lim.daily.get(cur)
            if day is not None:
                room.append(day - self.ledger.spent_today(cur, scope, simulated=dry))
        return max(min(room), Decimal(0)) if room else None

    def loss_check(self, ma: MoneyAction, cost_basis: Money | None, proceeds: Money | None,
                   held_since: datetime | None = None) -> str:
        """Non-empty reason when a sale would not clear break-even (+ min_profit_pct).

        `proceeds` is what the module expects to receive net of all fees; `cost_basis` is what the
        item cost (purchase price + fees + production cost). Sales must pass both when known.
        After `breakeven_after_days` of holding (`held_since`), selling at exactly break-even is
        allowed; below break-even never is."""
        if ma.kind != ActionKind.SALE or cost_basis is None:
            return ""
        if proceeds is None:
            return f"sale without expected proceeds (cost basis {cost_basis}): cannot verify break-even"
        if proceeds.currency != cost_basis.currency:
            return (f"cannot compare proceeds {proceeds} with cost basis {cost_basis}: "
                    "convert to one currency")
        margin = self.min_profit_pct(ma.module)
        days = self.breakeven_after_days(ma.module)
        if held_since is not None and days is not None:
            if held_since.tzinfo is None:
                held_since = held_since.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - held_since >= timedelta(days=days):
                margin = Decimal(0)  # held long enough: getting the money back is fine
        need = cost_basis.amount * (1 + margin / 100)
        if proceeds.amount < need:
            return (f"would sell below break-even + min profit: proceeds {proceeds} < required "
                    f"{need.normalize():f} {cost_basis.currency} (cost basis {cost_basis}, "
                    f"min profit {margin}%)")
        return ""

    # kill-switch ------------------------------------------------------------
    def is_stopped(self) -> bool:
        return bool(self.storage.kv_get(STOP_NS, STOP_KEY, False)) or \
            (self.config.data_dir / "STOP").exists()

    def stop(self, reason: str = "") -> None:
        self.storage.kv_set(STOP_NS, STOP_KEY, True)
        self._log("core", "kill_switch", "stopped", reason)

    def resume(self) -> None:
        self.storage.kv_set(STOP_NS, STOP_KEY, False)
        self._log("core", "kill_switch", "resumed", "")

    # main entry -------------------------------------------------------------
    async def request(self, module: str, action: str, params: dict[str, Any],
                      cost: Money | None = None, counterparty: str | None = None,
                      summary: str = "", cost_basis: Money | None = None,
                      proceeds: Money | None = None, held_since: datetime | None = None) -> Decision:
        ma = self.actions.get(f"{module}.{action}")
        if ma is None:
            return Decision("denied", f"unknown money action {module}.{action}")
        summary = summary or f"{module}.{action}" + (f" for {cost}" if cost else "")
        async with self._lock:
            denied = self._hard_checks(ma, cost, counterparty)
            if denied:
                self._log(module, action, "denied", denied, params)
                return Decision("denied", denied)
            loss = self.loss_check(ma, cost_basis, proceeds, held_since)
            if loss:
                if self.loss_policy() == "deny":
                    self._log(module, action, "denied", loss, params)
                    return Decision("denied", loss + " (money.loss_sales = deny: hold and wait)")
                return await self._make_pending(ma, params, cost, counterparty,
                                                f"⚠️ LOSS SALE: {summary}", loss)
            need, why = self._needs_approval(ma, cost)
            if need:
                return await self._make_pending(ma, params, cost, counterparty, summary, why)
            return await self._execute(ma, params, cost)

    async def approve(self, approval_id: str) -> Decision:
        async with self._lock:
            row = self._approval(approval_id)
            if row is None:
                return Decision("denied", "no such approval")
            if row["status"] != "pending":
                return Decision("denied", f"approval already {row['status']}")
            ts = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
            if datetime.now(timezone.utc) - ts > self.approval_ttl:
                self._set_approval(approval_id, "expired")
                await self._resolved(row, "expired")
                return Decision("denied", "approval expired")
            ma = self.actions.get(f"{row['module']}.{row['action']}")
            if ma is None:
                self._set_approval(approval_id, "failed", {"error": "action no longer registered"})
                return Decision("denied", "action no longer registered")
            cost = Money(amount=Decimal(row["amount"]), currency=row["currency"]) if row["amount"] else None
            denied = self._hard_checks(ma, cost, row["counterparty"])  # limits waived, hard rules not
            if denied:
                self._set_approval(approval_id, "denied", {"reason": denied})
                await self._resolved(row, "denied")
                return Decision("denied", denied, approval_id)
            self._set_approval(approval_id, "approved")
            dec = await self._execute(ma, json.loads(row["params"]), cost)
            dec.approval_id = approval_id
            self._set_approval(approval_id, dec.status, dec.as_dict())
            return dec

    async def reject(self, approval_id: str) -> Decision:
        row = self._approval(approval_id)
        if row is None or row["status"] != "pending":
            return Decision("denied", "no pending approval with that id")
        self._set_approval(approval_id, "rejected")
        self._log(row["module"], row["action"], "rejected", "by user")
        await self._resolved(row, "rejected")
        return Decision("rejected", "", approval_id)

    async def expire_stale(self) -> int:
        """Mark approvals older than the TTL as expired and tell their modules."""
        n = 0
        now = datetime.now(timezone.utc)
        for row in self.storage.query("SELECT * FROM approvals WHERE status='pending'"):
            ts = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
            if now - ts > self.approval_ttl:
                self._set_approval(row["id"], "expired")
                await self._resolved(row, "expired")
                n += 1
        return n

    def approval_status(self, approval_id: str, module: str | None = None) -> str | None:
        row = self._approval(approval_id)
        if row is None or (module and row["module"] != module):
            return None
        return row["status"]

    async def _resolved(self, row: dict[str, Any], status: str) -> None:
        ma = self.actions.get(f"{row['module']}.{row['action']}")
        if ma is None or ma.on_resolved is None:
            return
        try:
            await ma.on_resolved(json.loads(row["params"]), status)
        except Exception:  # noqa: BLE001
            log.exception("on_resolved hook of %s failed", ma.key)

    def pending(self) -> list[dict[str, Any]]:
        rows = self.storage.query(
            "SELECT id,ts,module,action,amount,currency,kind,counterparty,summary,reason,params"
            " FROM approvals WHERE status='pending' ORDER BY ts")
        for r in rows:
            r["params"] = json.loads(r["params"])
        return rows

    # internals --------------------------------------------------------------
    def _hard_checks(self, ma: MoneyAction, cost: Money | None, counterparty: str | None) -> str:
        if self.is_stopped():
            return "kill-switch is on (earn_resume to continue)"
        if ma.bookkeeping and cost is not None:
            return "bookkeeping actions cannot carry a cost"
        if ma.kind == ActionKind.TRANSFER:
            if not counterparty or counterparty not in self.config.whitelist:
                return "transfer destination is not in money.whitelist"
        if cost is not None:
            if cost.amount < 0:
                return "cost must be >= 0"
            dry = self.config.module_dry_run(ma.module)
            for lim, scope in ((self.config.limits, None), (self.config.module_limits(ma.module), ma.module)):
                cap = lim.bankroll.get(cost.currency)
                if cap is not None:
                    used = -self.ledger.net(cost.currency, scope, simulated=dry)
                    if used + cost.amount > cap:
                        return f"bankroll {cap} {cost.currency} ({scope or 'global'}) would be exceeded"
        return ""

    def _needs_approval(self, ma: MoneyAction, cost: Money | None) -> tuple[bool, str]:
        if ma.bookkeeping:
            return False, ""
        mode = self.mode(ma.module)
        if mode == Mode.MANUAL:
            return True, "mode=manual"
        if ma.require_approval:
            return True, "this action always needs approval"
        if mode == Mode.AUTO or cost is None or cost.amount == 0:
            return False, ""
        dry = self.config.module_dry_run(ma.module)
        for lim, scope in ((self.config.limits, None), (self.config.module_limits(ma.module), ma.module)):
            why = self._over_limits(lim, scope, cost, dry)
            if why:
                return True, why
        if not self._has_any_limit(cost.currency, ma.module):
            return True, f"no limits configured for {cost.currency}"
        return False, ""

    def _has_any_limit(self, cur: str, module: str) -> bool:
        ls = (self.config.limits, self.config.module_limits(module))
        return any(cur in l.per_action or cur in l.daily for l in ls)

    def _over_limits(self, lim: Limits, scope: str | None, cost: Money, dry: bool) -> str:
        per = lim.per_action.get(cost.currency)
        if per is not None and cost.amount > per:
            return f"over per-action limit {per} {cost.currency} ({scope or 'global'})"
        day = lim.daily.get(cost.currency)
        if day is not None:
            spent = self.ledger.spent_today(cost.currency, scope, simulated=dry)
            if spent + cost.amount > day:
                return f"over daily limit {day} {cost.currency} ({scope or 'global'}), spent {spent}"
        return ""

    async def _make_pending(self, ma: MoneyAction, params: dict, cost: Money | None,
                            counterparty: str | None, summary: str, why: str) -> Decision:
        aid = uuid.uuid4().hex[:10]
        self.storage.execute(
            "INSERT INTO approvals(id,module,action,params,amount,currency,kind,counterparty,summary,reason)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, ma.module, ma.name, json.dumps(params, default=str),
             str(cost.amount) if cost else None, cost.currency if cost else None,
             ma.kind.value, counterparty, summary, why))
        self._log(ma.module, ma.name, "pending", why, params)
        dry = " [DRY RUN]" if self.config.module_dry_run(ma.module) else ""
        await self.notifier.send(f"🔔 Approval needed{dry}: {summary}\nReason: {why}\nId: {aid}", aid)
        return Decision("pending", why, aid)

    async def _execute(self, ma: MoneyAction, params: dict, cost: Money | None) -> Decision:
        dry = self.config.module_dry_run(ma.module)
        handler = ma.simulate if dry else ma.handler
        if handler is None:  # dry run without a simulator
            result = ActionResult(ok=True, data={"note": "dry run: real handler not called"})
        else:
            try:
                result = await handler(params)
            except Exception as e:  # noqa: BLE001
                log.exception("money action %s failed", ma.key)
                result = ActionResult(ok=False, error=f"{type(e).__name__}: {e}")
        if result.ok and result.book_cost and not result.ledger and cost is not None and cost.amount > 0:
            result.ledger = [LedgerEntry(amount=-cost.amount, currency=cost.currency,
                                         category="trade", note=ma.name)]
        for entry in result.ledger:
            self.ledger.record(ma.module, ma.name, entry, simulated=dry)
        status = ("simulated" if dry else "executed") if result.ok else "failed"
        self._log(ma.module, ma.name, status, result.error or "", params, result.model_dump(mode="json"))
        return Decision(status, result=result)

    def _approval(self, aid: str) -> dict[str, Any] | None:
        rows = self.storage.query("SELECT * FROM approvals WHERE id=?", (aid,))
        return rows[0] if rows else None

    def _set_approval(self, aid: str, status: str, result: dict | None = None) -> None:
        self.storage.execute(
            "UPDATE approvals SET status=?, decided_ts=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
            " result=COALESCE(?, result) WHERE id=?",
            (status, json.dumps(result, default=str) if result else None, aid))

    def _log(self, module: str, action: str, decision: str, reason: str,
             params: dict | None = None, result: dict | None = None) -> None:
        self.storage.execute(
            "INSERT INTO actions_log(module,action,decision,reason,params,result) VALUES(?,?,?,?,?,?)",
            (module, action, decision, reason,
             json.dumps(params, default=str) if params is not None else None,
             json.dumps(result, default=str) if result is not None else None))
