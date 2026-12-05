# EarnMcp

MCP server through which Claude makes money: a core platform with a money guard
(modes manual / limits / auto, dry run, limits, bankroll, kill-switch, approvals) and
pluggable modules for different directions (see `docs/DIRECTIONS.md`).

## Quick start
```
uv sync --all-packages
cp config.example.toml config.toml   # edit limits, modes, enabled modules
cp .env.example .env                 # secrets
uv run --all-packages pytest -q
claude mcp add earnmcp -- uv run --all-packages --directory "$PWD" earnmcp
```
In Claude Code just say **«зарабатывай»** (or run `/mcp__earnmcp__earn [focus]`): Claude reads the
playbook, checks modules, finds opportunities, acts within your limits, keeps a journal and reports P&L.

## You stay in control
- Starts in `dry_run = true`: nothing real happens until you switch it off in `config.toml`.
- Approvals: Telegram bot buttons (`[notify.telegram_bot]`) or `uv run --all-packages earnmcp approve <id>`.
- Kill-switch: bot `/stop`, `earnmcp stop`, or create `data/STOP`. Resume: bot `/resume` or `earnmcp resume`.
- Claude can only make modes stricter at runtime; loosening is done by you in `config.toml`.

## Layout
`core/` platform · `modules/<name>/` one direction each · `modules/_template` starting point ·
`docs/MODULE_GUIDE.md` how to write a module · `CLAUDE.md` rules for agents.
