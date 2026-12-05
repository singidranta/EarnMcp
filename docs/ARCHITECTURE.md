# Architecture

EarnMcp is a single stdio MCP server (`earnmcp`, built on the `mcp` 2.x `MCPServer`) that loads
money-making **modules** as plugins. A uv workspace holds `core/` and `modules/*`; modules register
through the `earnmcp.modules` entry-point group and are enabled in `config.toml`.

```
Claude ──MCP──▶ earncore.server ── core tools (earn_*) + module tools (<module>_*)
                     │
                 Runtime ── Config (config.toml + .env)
                     ├── Storage (SQLite: ledger, approvals, actions_log, journal, kv, m_<module>_* tables)
                     ├── Ledger (money movements, real vs simulated, P&L)
                     ├── Guard (the only path for money actions)
                     ├── Notifier (log + Telegram approvals bot)
                     ├── Scheduler (module background jobs, approval expiry)
                     └── ModuleContext per module (tools, money actions, store, secrets, wallets)
```

## Money flow

A module declares handlers with `@ctx.money_action(name, kind, simulate=..., require_approval=...,
bookkeeping=..., on_resolved=...)` and calls them only via `ctx.run_money_action(name, params, cost=Money)`.

`Guard.request`:
1. kill-switch (kv flag or `data/STOP`) → denied
2. `TRANSFER` to a counterparty outside `money.whitelist` → denied
3. global and module `bankroll` would be exceeded → denied
4. `bookkeeping` actions run directly; `require_approval` and `manual` mode → pending;
   `limits` → pending above `per_action`/`daily` (global and module) or when the currency has no limit; `auto` → run
5. run: in dry run only `simulate` runs (never the real handler) and the ledger entries are marked simulated;
   `ActionResult.ledger` is booked, or `-cost` when the handler returned none (unless `book_cost=False`)

Pending requests are stored in `approvals`, sent to the user, and executed by `Guard.approve`
(Telegram bot button or `earnmcp approve`). Hard checks are repeated at approval time; limits are waived
because the user decided. Requests expire after `approval_ttl_minutes`; `on_resolved` hooks let modules
roll back state on reject/expire/deny. Claude's tools can only tighten modes and pull the kill-switch;
`earn_approve` exists only with `money.allow_tool_approval = true`.

## Module isolation

- `setup()` failures unregister the module's money actions and jobs; the server keeps running.
- Tools must be prefixed `<module>_`; tables live under `m_<module>_`; files under `data/<module>/`.
- `core/tests/test_runtime.py::test_modules_respect_contract` fails if module code imports
  `earncore.guard/ledger/storage/runtime` or touches the runtime handle.

## Session loop

The `earn` MCP prompt / `earn_playbook` tool describe the loop Claude follows when asked to earn:
`earn_status` → `earn_journal` → `earn_opportunities` + module analysis → act through the guard →
follow-ups → `earn_journal_add` → report with `earn_pnl`. Opportunities are ranked by
`expected_profit_usd` (or the amount for USD-like currencies).

## Adding a module

`uv run python scripts/new_module.py <name>`, then follow [MODULE_GUIDE.md](MODULE_GUIDE.md).
Development rules for agents: [../CLAUDE.md](../CLAUDE.md).
