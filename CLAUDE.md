# EarnMcp — rules for every agent working here

EarnMcp is one MCP server through which Claude makes money in many places. It is a
**platform**: `core/` (money guard, ledger, approvals, storage, scheduler, MCP server) and
independent **modules** in `modules/<name>/`, one per direction. Several agents develop
different modules in parallel.

## Boundaries (most important)
- Work only inside **your** `modules/<name>/`. Do not edit other modules.
- `core/` is shared. Change it only when your module truly needs it: a small, separate commit
  with tests, backward compatible, described in the commit message. Never weaken the guard.
- Module dependencies go in your module's `pyproject.toml`, never in the root one.
- Your tools are named `<module>_<tool>`. Your tables via `ctx.store` (`{t:name}`), your files in `ctx.data_dir`.

## Money rules (enforced by tests and review)
- Anything that spends, moves, lists for sale or otherwise commits money is a
  `@ctx.money_action` handler and is only invoked through `ctx.run_money_action(...)`.
- Never call a paying API / sign a transaction anywhere else. Never import `earncore.guard`,
  `earncore.ledger`, `earncore.storage`, `earncore.runtime` from a module (`test_modules_respect_contract`).
- Handlers return `ActionResult` with real `LedgerEntry`s (negative = spent, positive = earned, fees separately).
- Provide a `simulate=` handler for dry runs when you can; the real handler never runs in dry_run.
- Secrets only via `ctx.secret("<MODULE>_...")` from `.env`. Never return or log them.
- No market manipulation (wash trading, fake volume, pumping), no spam, no fake reviews/accounts,
  respect platform rate limits. Unofficial APIs go behind an adapter so breakage stays local.

## Commands
- `uv sync --all-packages` — install core + all modules
- `uv run --all-packages pytest -q` — all tests (must pass before you commit)
- `uv run --all-packages earnmcp doctor|status|pending|approve <id>|pnl|call <tool> k=v` — CLI (`core/src/earncore/cli.py`)
- A new module must also be added to the root `pyproject.toml` dependencies + `[tool.uv.sources]`, its secrets to `core/src/earncore/templates/env.example` (group `# --- <module>: ...`) its config block to `templates/config.example.toml` and a line to `MODULES` in `cli.py` — one small core commit, so `uv tool install` and `earnmcp init` pick it up.
- `uv run python scripts/new_module.py <name>` — new module from the template
- Read `docs/MODULE_GUIDE.md` before writing a module; your direction's brief is in `docs/DIRECTIONS.md`.
