# Starting directions (one agent each)

Every direction is a module. Start with read-only tools and analytics, then money actions in
dry_run, then small real trades in `manual` mode. Report results through `earn_pnl`.

## 1. `telegram_nft` — Telegram account + NFT/gift reselling
- Telegram userbot login (Telethon): `login_start(phone)` → `login_code(code)` → `login_password(pw)`,
  session in `ctx.data_dir` (chmod 600). Tools: chats, read/send messages, search, join channels.
  Respect flood-wait; consider a separate account.
- Telegram Gifts: own inventory, resale market (native MTProto methods), external markets
  (Portals, Tonnel, MRKT via WebApp initData) — one adapter per market, common interface.
- TON wallet (W5 from mnemonic, `tonutils`/`pytoniq`), Getgems (GraphQL): listings, buy, list for sale.
- Analytics: floor by collection/model/backdrop/symbol, price history (background collector),
  cross-market spread, `scan_deals`; opportunities = underpriced lots after fees.
- Secrets: `TELEGRAM_NFT_API_ID`, `TELEGRAM_NFT_API_HASH`, `TELEGRAM_NFT_TON_MNEMONIC`.

## 2. `markets` — market analysis and semi-automated trading
- Crypto CEX/DEX data (`ccxt`, TonAPI / DEX aggregators): prices, OHLCV, order books, funding.
- Indicators, cross-exchange spreads, alerts (`ctx.notify`), backtesting on stored history.
- Paper trading first (simulate handlers), then real orders via money actions with exchange API
  keys that have **no withdrawal permission**.

## 3. `creative` — making and selling digital goods
- 3D modelling in local Blender via its Python API (Claude writes the build script; no paid 3D
  API), cleanup/export (.glb/.fbx/.obj), quality gate, previews — one `produce` call.
- Images / stickers / short video generation; batch production from a brief.
- Publishing to 3D/digital-goods marketplaces and stocks; generation API spend = `FEE` money actions.
- Opportunities: trending niches/queries with low supply.

## 4. `services` — earning on tasks
- Monitor freelance boards and bounties (GitHub bounties/issue rewards, freelance platforms with
  APIs/RSS), score tasks by fit for Claude, price and deadline.
- Draft proposals; sending a proposal or accepting a job is a money/commitment action → approval.
- Track accepted work, deliveries and incoming payments (positive ledger entries).
- Follow each platform's rules on automation and AI disclosure.
