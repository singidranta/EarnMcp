# markets — crypto market analysis and guarded spot trading

Research crypto markets, find edges, paper-trade them, and (once you allow it) place real
spot orders through the EarnMcp money guard. Data: public [ccxt](https://github.com/ccxt/ccxt)
endpoints (binance, bybit, okx by default, no keys needed) and read-only TON APIs
(TonAPI, STON.fi, DeDust).

The module never manipulates markets: no spoofing, wash trading, layering or pump coordination.
Orders are plain spot orders that are meant to be filled.

## Tools (`markets_*`)

| tool | what it does |
|---|---|
| `ticker(symbol, exchange)` | last / bid / ask / 24h change and volume |
| `ohlcv(symbol, timeframe, limit, exchange)` | candles, cached in the module DB (used by indicators, backtests, alerts) |
| `order_book(symbol, exchange, depth_pct, levels)` | spread in bps, depth within ±x % of mid, imbalance |
| `funding_rates(symbols, exchanges)` | perp funding per interval, APR, next funding time |
| `top_movers(exchange, limit, symbols)` | gainers / losers / volume leaders across the `universe` |
| `ton_jetton(token)` | jetton info + USD price from TonAPI and STON.fi, with the gap between them |
| `ton_pools(token, quote, trade_amount)` | STON.fi + DeDust pools: reserves, price, fee, constant-product price impact for a size |
| `indicators(symbol, timeframe)` | SMA 20/50/200, EMA 12/26, MACD line, RSI14, ATR14, Bollinger(20,2) %b, realized volatility |
| `cross_exchange_spread(symbol, notional)` | buy-here/sell-there for every exchange pair, net of both taker fees, walking the books for `notional` |
| `funding_arbitrage(symbols, notional, hold_intervals)` | cash-and-carry candidates: \|funding\| × intervals − 4 taker fees |
| `strategies()` / `backtest(symbol, strategy, ...)` | sma_cross, rsi_reversion, breakout on stored OHLCV: return, buy & hold, max drawdown, Sharpe, trades, win rate, fees |
| `alert_add` / `alerts_list` / `alert_remove` / `alerts_check` | price, 24h change, RSI, price vs SMA/EMA, volatility, funding alerts; delivered with `ctx.notify` |
| `place_order(symbol, side, amount, order_type, limit_price, time_in_force, exchange)` | spot order via the guard |
| `cancel_order(order_id)` | cancel via the guard; refunds the unused reservation in the ledger |
| `orders(status, book)` / `sync_orders()` | orders placed by this module; refresh fills now |
| `positions(book)` / `exposure(book)` | holdings valued at the bid, average cost, realized / unrealized P&L, concentration |
| `balances(exchange)` | live exchange balances (needs keys) |
| `paper_reset(exchange, confirm)` | reset a paper account to `paper_balances` |
| `opportunities(refresh)` | same items as `earn_opportunities` for this module |

`book` is `paper` or `live`; by default `paper` while dry_run is on and `live` otherwise.

## Money actions

| action | kind | cost given to the guard |
|---|---|---|
| `buy` | PURCHASE | `amount × price cap × (1 + taker fee)` in the quote currency (e.g. USDT) |
| `sell` | SALE | none. Only assets already held can be sold (checked in paper and on the exchange) |
| `cancel_order` | OTHER | none |
| `settle_order` | OTHER | none. Books fills or refunds of resting orders found by the sync job |

- **Market orders are protected.** They go out as limit IOC orders at the current book price
  ± `max_slippage_pct`, so the guard's cost cap really is the most that can be spent.
- **Dry run / simulate:** the order fills against the *current live order book* (walking levels)
  into a paper portfolio stored in the module DB. Resting paper limit orders fill when the market
  reaches the limit: the whole remaining size at the limit price, with the maker fee. Queue
  position is ignored, so paper results are a little optimistic for limit orders.
- **Real:** ccxt with your API keys. Fees reported by the exchange are used; if it reports none,
  the taker fee is estimated (and flagged in the order note).
- **Ledger:** an immediate buy books −cost (trade) and −fee (fee). A resting (GTC) buy books its whole
  commitment when it is placed (−amount × limit and the estimated taker fee). The refund of the unused
  part is booked when the order closes or is cancelled. Sells book +proceeds and −fee for each newly
  filled part. Fill tracking runs every `order_sync_every_s`. In `manual` mode every settlement and
  cancel needs your approval, so prefer IOC/market orders there.
- Switching dry_run while paper orders are open: their simulated bookings are not mirrored into
  the real ledger, and dry runs never touch live orders.

## Secrets (`.env`)

| name | purpose |
|---|---|
| `MARKETS_<EXCHANGE>_KEY`, `MARKETS_<EXCHANGE>_SECRET` | trading/balance keys, e.g. `MARKETS_BINANCE_KEY` |
| `MARKETS_<EXCHANGE>_PASSWORD` | API passphrase (okx and some others) |
| `MARKETS_TONAPI_KEY` | optional TonAPI bearer key (higher rate limits) |

**Create exchange API keys WITHOUT withdrawal permission**: enable only reading and spot trading,
and restrict them to your IP if the exchange allows it. A leaked trading-only key can still cause
losses through bad trades, but it cannot move funds off the exchange. Keys are read only when a
keyed client is first needed, go straight into the ccxt client, and are never returned or logged.
Public data needs no keys.

## Config (`[modules.markets]`)

| key | default | meaning |
|---|---|---|
| `exchanges` | `["binance","bybit","okx"]` | ccxt exchange ids |
| `default_exchange` | first of `exchanges` | used when a tool gets no `exchange` |
| `universe` | 8 large USDT pairs | symbols for movers, funding and opportunities |
| `opp_symbols` | `universe` | symbols scanned by `opportunities()` |
| `quote` | `"USDT"` | valuation currency for positions and opportunities |
| `paper_balances` | `{USDT = 10000}` | starting paper balance per exchange |
| `max_slippage_pct` | `0.5` | protection band for market orders |
| `trade_symbols` | none (all) | optional allow-list for `place_order` |
| `fees.<exchange>.taker/maker` | from ccxt markets, else 0.1 % | fee overrides (fraction, e.g. 0.00075) |
| `sandbox` | `[]` | exchanges to run in ccxt sandbox/testnet mode |
| `min_spread_pct` | `0.15` | min net cross-exchange edge to report |
| `min_funding_apr_pct` | `15` | min funding APR to report |
| `funding_hold_intervals` | `9` | assumed hold (in funding intervals) for funding edges |
| `opp_notional` | `1000` | trade size (quote) for opportunity math |
| `opp_cache_s` | `60` | opportunities cache |
| `alert_check_every_s` | `60` | alert job interval |
| `order_sync_every_s` | `30` | resting-order fill/settlement job interval |
| `ton_tokens` | `{USDT = <USDT jetton>}` | symbol → jetton master address shortcuts |
| `tonapi_base`, `stonfi_base`, `dedust_base` | public endpoints | API bases |

## Risks and honesty notes

- Trading loses money more often than not. Backtests are in-sample, long-only, all-in, with fills at
  the next bar's open plus slippage and fees. Treat them as a sanity check, not a forecast.
  Fewer than 10 trades is flagged as meaningless.
- **Cross-exchange spreads** need inventory already on both exchanges. Transfer and withdrawal fees,
  transfer time and price moves during execution are not included. Edges after taker fees are rare
  and short-lived on liquid pairs. Opportunities carry `action: null` and list both legs: they are
  two separate orders, and the sell leg is refused unless you hold the asset there.
- **Funding arbitrage** assumes the current rate persists for the whole hold. The perp leg needs a
  derivatives account, which this module does not trade (spot only). There is liquidation risk if
  the hedge is not maintained, and borrow costs for short spot are not included.
- **TON DEX data** is read-only. DeDust's public `/v2/pools` list is about 25 MB (cached for 15 min)
  and its reserves can lag the chain, so compare sources (`ton_pools` reports the price gap between
  the top pools) before acting. Stable-swap pools get no constant-product impact estimate.
- Exchange rate limits: ccxt `enableRateLimit` is on. Each tool call is a handful of requests.
