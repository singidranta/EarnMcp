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

## What to set up (once)
| module | needs | gives |
|---|---|---|
| services | nothing (optional `SERVICES_GITHUB_TOKEN`, `SERVICES_FREELANCER_TOKEN`) | paid tasks from GitHub bounties, Freelancer.com, FL.ru |
| markets | nothing for analysis/paper trading; exchange keys **without withdrawal** for real orders | crypto data, arbitrage, backtests, alerts, orders |
| telegram_nft | `TELEGRAM_NFT_API_ID/HASH` (my.telegram.org), then login via Claude; Stars/TON on the account; optional TON mnemonic + Getgems key | Telegram Gifts / Portals / Getgems: deals, buy, resell |
| creative | `CREATIVE_MESHY_KEY` or `CREATIVE_TRIPO_KEY`, `CREATIVE_OPENAI_KEY`, `CREATIVE_GUMROAD_TOKEN`; optional Blender | AI 3D models, images, sticker packs, selling on Gumroad |

Then in `config.toml` set `[money] dry_run = false` when you want real money to move,
and loosen a module from `manual` to `limits` once you trust it.

## You stay in control
- Starts in `dry_run = true`: nothing real happens until you switch it off in `config.toml`.
- Approvals: Telegram bot buttons (`[notify.telegram_bot]`) or `uv run --all-packages earnmcp approve <id>`.
- Kill-switch: bot `/stop`, `earnmcp stop`, or create `data/STOP`. Resume: bot `/resume` or `earnmcp resume`.
- Claude can only make modes stricter at runtime; loosening is done by you in `config.toml`.

## Layout
`core/` platform · `modules/<name>/` one direction each · `modules/_template` starting point ·
`docs/MODULE_GUIDE.md` how to write a module · `CLAUDE.md` rules for agents.
