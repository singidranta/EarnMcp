# Writing an EarnMcp module

## 1. Create it
```
uv run python scripts/new_module.py <name>
uv sync --all-packages
```
Add `<name>` to `[modules].enabled` in `config.toml` and a `[modules.<name>]` section for its settings.
To ship it to users, see the "new module" line in `CLAUDE.md` (root dependency, env template, config template, `MODULES` in `cli.py`).
Develop on your own branch / git worktree (`git worktree add ../EarnMcp-<name> -b mod/<name>`).

## 2. The contract (`earncore.module.Module`)
| member | purpose |
|---|---|
| `name`, `description` | module id (= tool prefix) and one line about what it earns on |
| `setup(ctx)` | register tools, money actions, background jobs, wallets. **No network I/O.** |
| `start(ctx)` / `stop(ctx)` | connect / disconnect clients (Telegram session, websockets...) |
| `health(ctx)` | `{"ok": bool, ...}` shown in `earn_status` — login state, API reachable, etc. |
| `opportunities(ctx)` | list of `Opportunity` (expected profit, cost, risk, the money action + params that takes it). Fill `expected_profit_usd` for non-USD currencies so `earn_opportunities` can rank across modules |

`ModuleContext` gives you:
- `@ctx.tool(name=None)` → MCP tool `<module>_<name>`. Docstring = description Claude sees: write it well (args, units, currency).
- `@ctx.money_action(name, kind=ActionKind.PURCHASE|SALE|TRANSFER|FEE|OTHER, simulate=..., require_approval=False, on_resolved=None)` → handler `async (params: dict) -> ActionResult`.
  `require_approval=True` asks the user in every mode — use it for commitments without a cost (bids, accepting work, irreversible steps).
  `on_resolved=async (params, status)` is called when a pending request is rejected / expires / is denied, to roll module state back.
  `bookkeeping=True` (cost must be None) only books what already happened — fills of approved orders, received sales, refunds, corrections of an estimated cost to the real bill — and runs without approval. Never put spending inside one.
  `ActionResult(book_cost=False)` with an empty ledger means nothing was spent (otherwise −cost is booked).
  `ctx.approval_status(id)` reads the state of your own approvals.
- `await ctx.run_money_action(name, params, cost=Money(...), counterparty=None, summary="...")` → dict with `status` = `executed | simulated | pending (+approval_id) | denied | failed`. Return it from your tool as is.
- `@ctx.background(interval=seconds)` → periodic job (collectors, scanners). Failures back off automatically.
- `ctx.store` → `migrate("CREATE TABLE IF NOT EXISTS {t:prices} (...)")`, `execute`, `query`, `get/set` key-value.
- `ctx.secret("MYMOD_API_KEY")`, `ctx.config` (your `[modules.<name>]` table), `ctx.data_dir`, `ctx.log`, `await ctx.notify(text)`.
- `ctx.add_wallet(w)` → object with `name` and `async balances() -> list[Money]`, shown in `earn_status`.
- `ctx.dry_run`, `ctx.mode`, `ctx.pnl()`, `ctx.spent_today("TON")`, `ctx.spend_room("TON")` (largest cost the limits let through now; None = no limit) — read-only.

## 3. How the guard decides
kill-switch → transfers only to `money.whitelist` → bankroll (global and module) → mode:
`manual` always asks; `limits` runs within `per_action`/`daily` (global AND module) and asks above or
when no limit exists for the currency; `auto` runs. Approval comes from the user (Telegram bot buttons
or `earnmcp approve <id>`). In dry_run the real handler never runs; the cost is booked to the simulated ledger.

`cost` = the most money this action can spend (price + fees). Sales usually have `cost=None` but in
`manual` mode still need approval — selling below value loses money too.

## 4. Checklist before merging
- [ ] all side effects with money are money actions; tools only read or call `run_money_action`
- [ ] `simulate=` handlers for dry run where possible
- [ ] commitments with no cost use `require_approval=True`
- [ ] background jobs tested with `earncore.testing.run_job(rt, "<module>.<job>")`
- [ ] `health()` tells whether the module can work (logged in? key valid?)
- [ ] `opportunities()` returns real, deduplicated items with honest expected profit after fees
- [ ] rate limits / retries for external APIs; unofficial APIs behind an adapter class
- [ ] tests in `modules/<name>/tests/` on recorded fixtures (no network in tests), use `earncore.testing`
- [ ] `modules/<name>/README.md`: tools, config keys, secrets, risks
- [ ] `uv run --all-packages pytest -q` green
