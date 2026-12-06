# telegram_nft: Telegram account + Telegram Gifts / TON NFT reselling

This module lets Claude log into **your Telegram account** and use it as a userbot (Telethon). It
reads the Telegram Gift resale market, Portals and Getgems. It records price snapshots, finds
listings priced below comparable items, and can buy or list items for you.

Every action that moves money (buy, list, unlist, transfer, signing a TON transaction) is a
money action. It runs through the EarnMcp guard, so the kill-switch, whitelist, bankroll, mode,
limits and dry run all apply to it.

## Setup

1. **Get a Telegram API id and hash.** Log in at <https://my.telegram.org>, open
   *API development tools* and create an app (any title and short name). Copy the `api_id` and
   `api_hash`.
2. Put the secrets in `.env` at the repo root. Never put them in `config.toml`.
   ```
   TELEGRAM_NFT_API_ID=1234567
   TELEGRAM_NFT_API_HASH=0123456789abcdef0123456789abcdef
   # optional: TON wallet for Getgems trades (24 words, W5 / v5r1 wallet by default)
   TELEGRAM_NFT_TON_MNEMONIC="word1 word2 ... word24"
   # optional: Getgems public API key (https://getgems.io/public-api, paid monthly, login with TON Connect)
   TELEGRAM_NFT_GETGEMS_API_KEY=...
   # optional: Toncenter API key (higher rate limits for the TON wallet)
   TELEGRAM_NFT_TONCENTER_API_KEY=...
   ```
3. Add `telegram_nft` to `[modules].enabled` in `config.toml`, and add a `[modules.telegram_nft]`
   section (example below).
4. `uv sync --all-packages`, then start the server.
5. Log in from Claude:
   1. `telegram_nft_login_start(phone="+49...")`
   2. `telegram_nft_login_code(code="12345")` with the code from the Telegram app
   3. `telegram_nft_login_password(password=...)`, only if two-step verification is on

   The session is saved as a Telethon StringSession in `data/telegram_nft/telegram.session`
   with mode `600`. The server reconnects with it on its next start. `telegram_nft_logout`
   ends the session and deletes the file.

**Use a separate Telegram account if you can.** A userbot has full access to the account. Mass
messaging or aggressive automation can get an account limited. Tools sleep through short flood
waits of up to `flood_sleep_max_s`. For longer waits they return
`{"error": "flood_wait", "retry_after_s": N}`.

## Tools (`telegram_nft_*`)

| group | tools |
|---|---|
| login | `login_start(phone)`, `login_code(code)`, `login_password(password)`, `logout`, `me` |
| account | `dialogs(limit)`, `read_messages(chat, limit, search, offset_id)`, `send_message(chat, text, reply_to)`, `search_messages(query)`, `search_channels(query)`, `join_channel(target)` (also takes `t.me/+invite` links), `resolve(target)` |
| gifts (read) | `gift_collections()` (with Telegram floor in Stars), `gift_attributes(collection)`, `resale_listings(collection, model, backdrop, symbol, limit, sort, stars_only)`, `gift_info(slug)`, `my_gifts(limit, unique_only)`, `stars_balance()` |
| gifts (money) | `buy_gift(slug, currency=STARS\|TON, max_price)` PURCHASE · `list_gift(slug, price, currency)` SALE · `unlist_gift(slug)` SALE · `transfer_gift(slug, to)` TRANSFER |
| markets | `markets()` (status, implemented operations, fee assumptions), `market_listings(market, collection, ...)`, `market_buy(market, item_id, max_price)` PURCHASE, `market_list(market, item_id, price)` SALE, `market_cancel(market, item_id)` SALE |
| TON / Getgems | `ton_wallet()`, `getgems_collection(collection)` (stats + attribute floors), `getgems_nft(address)`, `getgems_gift_collections()` |
| analytics | `floor(collection, model, backdrop, symbol, markets)`, `price_history(collection, ..., hours)`, `spread(collection, ...)`, `scan_deals(max_price, min_discount_pct, currency, market, collection, refresh)`, `collect_now(collections)`, `positions()` |

Not logged in? Every Telegram tool answers *"not logged in to Telegram, call
telegram_nft_login_start(phone) ..."*.

`earn_status` shows three wallets: `telegram:balance` (Stars and Telegram's in-app TON balance),
`ton:wallet` (on-chain TON) and `portals:balance` (TON deposited on Portals).

### How deals are found

The background collector takes a snapshot every `collect_every_s` (starting right after the
server starts, once Telegram is logged in; the last collection time is persisted, so restarts
do not re-collect while it is fresh) for the watch-list: `watch_collections` plus, with
`watch_auto = true`, up to `watch_auto_max` liquid collections whose floor fits the per-trade
budget (`health()` / `collect_now` show what is watched and why). It stores the cheapest `scan_limit`
listings per market as a snapshot. Telegram listings that also have a TON price get an extra
TON row so they compare with TON markets.

For each listing, the fair price is the **lower** of these two:

- the cheapest *other* listing of the same collection and model on the same market right now;
- the median, over `lookback_hours`, of the same model's floor in each snapshot, leaving out
  the item itself. This stops a stale cheap listing from setting its own "fair" price.

Profit is estimated as `fair × (1 − sell_pct − royalty_pct) − price × (1 + buy_pct)`, with fees
from config. Items are skipped when:

- there is nothing to compare them with;
- the evidence is thin (`confidence: low`): fewer than `min_snapshots` snapshots of the model
  floor, fewer than `min_comparables` other listings now, or a floor that moves more than 50 %.
  `scan_deals(allow_low_confidence=True)` shows them anyway, marked low. Every deal has
  `confidence` (high/medium/low) and a short `why`;
- the account or TON wallet is the seller;
- the item is already in your positions.

`opportunities()` returns the best results (filtered by `max_price` per currency). Each result
carries the money action and params that take it (`buy_gift` or `market_buy`).

## Config (`[modules.telegram_nft]`)

| key | default | meaning |
|---|---|---|
| `mode`, `dry_run`, `limits` | from `[money]` | standard per-module guard settings (STARS and TON) |
| `watch_collections` | `[]` | collection names the collector snapshots (e.g. `["Plush Pepe", "Durov's Cap"]`) |
| `collector_enabled` | `true` | turn the background collector off |
| `collect_every_s` | `900` | snapshot interval (min 60). The last collection time is stored, so a restart does not re-collect while the last snapshot is fresher than this |
| `collector_tick_s` | `60` | how often the collector checks whether a snapshot is due; first check right at server start, collects only when logged in |
| `watch_auto` | `false` | also watch Telegram gift collections whose floor fits the per-trade budget and that are liquid |
| `watch_auto_max` | `8` | most auto-picked collections (merged with `watch_collections`) |
| `watch_auto_min_listings` | `20` | minimum gifts on resale for a collection to count as liquid |
| `watch_auto_refresh_s` | `86400` | how long the auto-picked list is cached in the store |
| `watch_auto_budget` | — | per-currency per-trade budget for auto-picking; the minimum of this, `max_price` and `limits.per_action` is used |
| `stars_per_ton` | — | fallback Stars/TON rate to compare Stars floors with a TON budget (normally learnt from Telegram listings priced in both) |
| `scan_limit` | `50` | listings per market and collection per snapshot |
| `keep_days` | `30` | snapshot retention |
| `snapshot_max_age_s` | `3600` | snapshots older than this are not "current" for scans |
| `lookback_hours` | `48` | history window for the median floor |
| `min_comparables` | `2` | other current listings needed when there is no history |
| `min_snapshots` | `3` | distinct snapshots of a model's floor before a deal counts (fewer = `confidence: low`, hidden unless `allow_low_confidence`) |
| `min_discount_pct` | `15` | minimum discount for `opportunities()` |
| `max_price` | `{}` | per-currency cap for `opportunities()`, e.g. `{ STARS = 3000, TON = 20 }` |
| `max_opportunities` | `20` | |
| `markets` | `["telegram", "portals", "getgems"]` | enabled markets (`tonnel` and `mrkt` are stubs) |
| `fees.<market>` | see below | `buy_pct`, `sell_pct`, `royalty_pct` (percent) |
| `fees_from_app_config` | `true` | after login, read Telegram's resale commission from `help.getAppConfig` (keeps the higher of the Stars and TON commissions) |
| `flood_sleep_max_s` | `30` | sleep through flood waits up to this many seconds, otherwise return the wait |
| `getgems_collections` | `{}` | name → collection address, so Getgems can be used by name |
| `getgems_gas_ton` | `0.25` | most TON a Getgems transaction may send beyond the price (gas, excess refunded); also the guard `cost` of list/cancel |
| `getgems_max_pages` | `3` | on-sale pages (100 each) scanned per Getgems listing query |
| `ton_testnet` | `false` | TON testnet wallet and Getgems testnet API |
| `ton_wallet_version` | `v5r1` | `v5r1` or `v4r2` |
| `portals_min_interval_s` / `getgems_min_interval_s` | `1.0` / `0.8` | client-side rate limit |

Default fees (percent; please check them, they change):

| market | buy | sell (kept by market) | royalty |
|---|---|---|---|
| telegram | 0 | 20 (updated from app config) | 0 |
| portals | 0 | 5 | 0 |
| getgems | 0 | 5 | 5 |

**Gift transfers** need the recipient in `[money].whitelist` as `tg:<username lowercase>` or
`tg:<numeric id>`.

## What works, and what is unsupported

- **Telegram resale market**: fully implemented with official MTProto through Telethon 1.46
  (layer 233): `payments.getStarGifts`, `getResaleStarGifts` (attribute filters, sort by price),
  `getUniqueStarGift`, `getSavedStarGifts` / `getSavedStarGift`, `getStarsStatus` (Stars and TON),
  `getPaymentForm` + `sendStarsForm` with `inputInvoiceStarGiftResale` (buy),
  `updateStarGiftPrice` (list / change price / unlist with 0), and `transferStarGift` or
  `inputInvoiceStarGiftTransfer` (paid transfer).
  - Before paying, the payment form's total is checked against `max_price`.
  - Buying your own listing is refused.
  - For TON payments, the form amount is treated as nanoTON.
- **Portals** (unofficial, reverse-engineered from the open-source `portalsmp` / `aportalsmp`
  clients): search, floors, buy (from your Portals balance), list or re-price, and balance work.
  - Auth is the Mini App `initData`, requested by your own account through
    `messages.requestAppWebView` (`@portals`, app `market`). It is cached for 30 minutes and
    refreshed on a 401.
  - **Unlisting is unsupported** because no verified endpoint exists. Unlist in the Mini App.
  - Buying sends the exact listed price, so use the price from `market_listings` or `scan_deals`.
  - Portals is behind Cloudflare. If it blocks the client, calls fail with a clear error and the
    other markets keep working.
- **Getgems**: uses the official public REST API (the old GraphQL is internal and undocumented)
  and needs an API key.
  - Reads: collection stats and floor, attribute floors, on-sale listings, NFT info, and gift
    collections.
  - Money: Getgems *prepares* the buy / put-on-sale / cancel transaction. The module checks the
    sender, the number of messages and the total TON (price + `getgems_gas_ton`), then signs
    locally with the W5 wallet (`tonutils`).
  - Only TON fixed-price sales are handled. Auctions and offers are not.
- **Tonnel, MRKT**: stubs listed in `markets()`. Tonnel's buy needs an undocumented encrypted
  token. MRKT's API shapes could not be verified from a stable public source.
- **Not implemented**: gift upgrades, crafting, auctions, offers, exporting gifts on-chain or
  withdrawing them from Portals.
  - Moving an item between markets is manual, so `spread()` only shows the price difference.

## Risks

- **Account risk**: a userbot is against the spirit of Telegram's ToS for automation. Flood
  limits are respected, and there is no spam or mass messaging. Use a secondary account where
  possible.
- **Market risk**: the "fair price" is an estimate from current and recent listings, not sales.
  Thin collections are volatile. Resale may be locked for some days after you buy (see
  `can_resell_at`). Telegram takes a large commission (about 20%). Start in `dry_run`, then use
  `manual` mode with small limits.
- **Unofficial APIs** (Portals) can change or break at any time. Your Portals balance is held by
  Portals.
- **Keys**: the session file and the mnemonic give full control over the account and the wallet.
  `.env` and `data/` must stay private. Secrets are never returned by tools, and log output masks
  them.
- **No manipulation**: the module never buys from itself, never posts fake volume, and does not
  coordinate prices.
