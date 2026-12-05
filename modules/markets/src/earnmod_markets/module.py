"""markets: crypto market data, analytics, alerts, paper trading and guarded real orders.

Data comes from public ccxt endpoints (no keys) and read-only TON APIs. Orders are money
actions: in dry_run they fill against the live order book into a paper portfolio; with
dry_run off they go to the exchange with API keys (which must NOT allow withdrawals).
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any, Callable

import httpx

from earncore import ActionResult, Module, ModuleContext, Money, Opportunity
from earncore.models import ActionKind

from earnmod_markets import backtest as bt
from earnmod_markets import book as bk
from earnmod_markets import indicators as ind
from earnmod_markets import ton
from earnmod_markets.data import MarketData
from earnmod_markets.exchanges import ClientFactory, ExchangeHub, split_symbol
from earnmod_markets.trading import D, Trader, fmt

DEFAULT_EXCHANGES = ["binance", "bybit", "okx"]
DEFAULT_UNIVERSE = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT", "DOGE/USDT",
                    "ADA/USDT", "TON/USDT"]
ALERT_KINDS = {
    "price": "last price (quote currency)",
    "change_24h_pct": "24h change, %",
    "rsi": "RSI(period) on `timeframe` candles, 0..100",
    "price_vs_sma_pct": "(price / SMA(period) - 1) * 100; 0 = price on the SMA",
    "price_vs_ema_pct": "(price / EMA(period) - 1) * 100",
    "volatility_pct": "annualized realized volatility over `period` bars, %",
    "funding_rate_pct": "perp funding rate per interval, %",
}
ALERT_SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:alerts} (
    id INTEGER PRIMARY KEY AUTOINCREMENT, exchange TEXT NOT NULL, symbol TEXT NOT NULL,
    kind TEXT NOT NULL, op TEXT NOT NULL, threshold REAL NOT NULL, timeframe TEXT NOT NULL,
    period INTEGER NOT NULL, once INTEGER NOT NULL DEFAULT 1, note TEXT, active INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    last_value REAL, last_state INTEGER, last_checked TEXT, triggered_at TEXT,
    trigger_count INTEGER NOT NULL DEFAULT 0, last_error TEXT);
"""


class ExchangeWallet:
    """Live exchange balances (only registered for exchanges whose keys are set)."""

    def __init__(self, hub: ExchangeHub, exchange: str):
        self.hub, self.exchange = hub, exchange
        self.name = f"markets:{exchange}"

    async def balances(self) -> list[Money]:
        bal = await self.hub.call(self.exchange, "fetch_balance", private=True)
        out = []
        for asset, total in (bal.get("total") or {}).items():
            if total:
                out.append(Money(amount=D(total), currency=asset))
        return out


class PaperWallet:
    def __init__(self, trader: Trader, exchange: str):
        self.trader, self.exchange = trader, exchange
        self.name = f"markets:paper:{exchange}"

    async def balances(self) -> list[Money]:
        return [Money(amount=b["free"] + b["locked"], currency=a)
                for a, b in self.trader.paper_balances(self.exchange).items() if b["free"] + b["locked"] != 0]


class MarketsModule(Module):
    name = "markets"
    description = ("Crypto markets: prices, order books, funding, indicators, spreads, backtests, alerts, "
                   "paper trading and guarded spot orders (ccxt), TON jetton/DEX data")

    def __init__(self, exchange_factory: ClientFactory | None = None,
                 http_client: httpx.AsyncClient | None = None):
        self._factory = exchange_factory
        self._http_client = http_client
        self._opp_cache: tuple[float, list[Opportunity]] | None = None

    # ---------------------------------------------------------------------------------------
    def setup(self, ctx: ModuleContext) -> None:
        cfg = ctx.config
        exchanges = [e.lower() for e in cfg.get("exchanges", DEFAULT_EXCHANGES)]
        self.default_ex = (cfg.get("default_exchange") or exchanges[0]).lower()
        if self.default_ex not in exchanges:
            raise ValueError(f"default_exchange {self.default_ex} is not in exchanges")
        self.universe = list(cfg.get("universe", DEFAULT_UNIVERSE))
        self.hub = hub = ExchangeHub(exchanges, factory=self._factory,
                                     secret=lambda k: ctx.secret(k, required=False),
                                     fees=cfg.get("fees"), sandbox=cfg.get("sandbox"))
        self.data = data = MarketData(hub, ctx.store, cfg)
        self.trader = trader = Trader(ctx.store, hub, cfg)
        ctx.store.migrate(ALERT_SCHEMA)
        http = ton.Http(self._http_client)
        self._http = http
        self.tonapi = ton.TonApi(http, cfg.get("tonapi_base", "https://tonapi.io"),
                                 ctx.secret("MARKETS_TONAPI_KEY", required=False))
        self.stonfi = ton.StonFi(http, cfg.get("stonfi_base", "https://api.ston.fi"))
        self.dedust = ton.DeDust(http, cfg.get("dedust_base", "https://api.dedust.io"))
        ton_tokens = {k.upper(): v for k, v in {"USDT": ton.USDT_TON, **cfg.get("ton_tokens", {})}.items()}
        max_slip = float(cfg.get("max_slippage_pct", 0.5)) / 100

        for ex in exchanges:
            ctx.add_wallet(PaperWallet(trader, ex))
            if hub.has_keys(ex):
                ctx.add_wallet(ExchangeWallet(hub, ex))

        def exn(exchange: str | None) -> str:
            return hub.check(exchange or self.default_ex)

        def book_name(book: str | None) -> str:
            b = book or ("paper" if ctx.dry_run else "live")
            if b not in ("paper", "live"):
                raise ValueError("book must be 'paper' or 'live'")
            return b

        def resolve_token(token: str) -> str:
            return ton_tokens.get(token.upper(), token) if not ton.is_ton(token) else ton.TON

        # ================================ market data ================================
        @ctx.tool()
        async def ticker(symbol: str, exchange: str | None = None) -> dict[str, Any]:
            """Ticker for a spot pair like 'BTC/USDT': last, bid, ask, 24h change % and volumes.
            exchange defaults to the configured default (public data, no keys)."""
            ex = exn(exchange)
            t = await hub.call(ex, "fetch_ticker", symbol)
            keep = ("symbol", "timestamp", "last", "bid", "ask", "bidVolume", "askVolume", "high", "low",
                    "open", "percentage", "baseVolume", "quoteVolume", "vwap")
            return {"exchange": ex, **{k: t.get(k) for k in keep}}

        @ctx.tool()
        async def ohlcv(symbol: str, timeframe: str = "1h", limit: int = 200,
                        exchange: str | None = None) -> dict[str, Any]:
            """OHLCV candles [ts_ms, open, high, low, close, volume], oldest first. Cached locally
            (also used by indicators/backtest). timeframe: 1m..1w. limit up to 5000 (at most the last 500
            are returned in the response; all are stored)."""
            ex = exn(exchange)
            cs = await data.ohlcv(ex, symbol, timeframe, limit)
            return {"exchange": ex, "symbol": symbol, "timeframe": timeframe, "count": len(cs),
                    "candles": cs[-500:], "note": "last candle may still be forming"}

        @ctx.tool()
        async def order_book(symbol: str, exchange: str | None = None, depth_pct: float = 1.0,
                             levels: int = 100) -> dict[str, Any]:
            """Order book summary: best bid/ask, spread (bps), depth in base and quote within
            +-depth_pct % of mid, and bid/ask imbalance (-1..1)."""
            ex = exn(exchange)
            ob = await hub.call(ex, "fetch_order_book", symbol, levels)
            return {"exchange": ex, "symbol": symbol, **bk.summary(ob, depth_pct)}

        @ctx.tool()
        async def funding_rates(symbols: list[str] | None = None,
                                exchanges: list[str] | None = None) -> dict[str, Any]:
            """Perpetual funding rates (linear USDT perps) for spot-style symbols ('BTC/USDT'),
            with interval, APR and next funding time. Positive = longs pay shorts."""
            exs = [exn(e) for e in (exchanges or hub.exchanges)]
            rows, errs = await data.funding_table(symbols or self.universe[:5], exs)
            rows.sort(key=lambda r: abs(r["apr_pct"] or 0), reverse=True)
            return {"rates": rows, "errors": errs}

        @ctx.tool()
        async def top_movers(exchange: str | None = None, limit: int = 10,
                             symbols: list[str] | None = None) -> dict[str, Any]:
            """Top gainers, losers (24h %) and volume leaders across the configured symbol universe
            (or the given symbols) on one exchange."""
            return await data.movers(exn(exchange), symbols or self.universe, limit)

        # ================================ TON ================================
        @ctx.tool()
        async def ton_jetton(token: str) -> dict[str, Any]:
            """TON jetton info and price from several sources (TonAPI rates, STON.fi DEX price),
            read-only. token = jetton master address, 'TON', or a symbol from config ton_tokens."""
            addr = resolve_token(token)
            out: dict[str, Any] = {"token": token, "address": addr, "sources": {}, "errors": {}}
            try:
                out["sources"]["tonapi"] = (await self.tonapi.rates([addr])).get(addr)
            except Exception as e:  # noqa: BLE001
                out["errors"]["tonapi"] = f"{type(e).__name__}: {str(e)[:150]}"
            if addr != ton.TON:
                try:
                    out["info"] = await self.tonapi.jetton(addr)
                except Exception as e:  # noqa: BLE001
                    out["errors"]["tonapi_jetton"] = f"{type(e).__name__}: {str(e)[:150]}"
            try:
                a = await self.stonfi.asset(addr)
                out["sources"]["stonfi"] = {"symbol": a.get("symbol"),
                                            "usd_price": _f(a.get("dex_usd_price") or a.get("dex_price_usd")),
                                            "third_party_usd_price": _f(a.get("third_party_usd_price")),
                                            "tags": a.get("tags"), "blacklisted": a.get("blacklisted")}
            except Exception as e:  # noqa: BLE001
                out["errors"]["stonfi"] = f"{type(e).__name__}: {str(e)[:150]}"
            usd = [p for p in (((out["sources"].get("tonapi") or {}).get("prices") or {}).get("USD"),
                               (out["sources"].get("stonfi") or {}).get("usd_price")) if p]
            if len(usd) == 2:
                out["usd_price_divergence_pct"] = round((max(usd) / min(usd) - 1) * 100, 4)
            return out

        @ctx.tool()
        async def ton_pools(token: str, quote: str = "TON", trade_amount: float | None = None,
                            include_dedust: bool = True) -> dict[str, Any]:
            """DEX pools for a TON pair on STON.fi and DeDust: reserves, price of `token` in `quote`,
            fee. With trade_amount (in `token` units) estimates the output and price impact of selling
            that amount into each constant-product pool. Read-only."""
            a, b = resolve_token(token), resolve_token(quote)
            pools, errors = [], {}
            sources: list[tuple[str, Any]] = [("stonfi", self.stonfi)]
            if include_dedust:
                sources.append(("dedust", self.dedust))
            for name, src in sources:
                try:
                    pools += await src.pools(a, b)
                except Exception as e:  # noqa: BLE001
                    errors[name] = f"{type(e).__name__}: {str(e)[:150]}"
            for p in pools:
                if trade_amount and p.get("type", "volatile") == "volatile":
                    p["quote_for_trade"] = ton.cp_quote(p["reserve_a"], p["reserve_b"], trade_amount,
                                                        p["fee_pct"] / 100)
            pools.sort(key=lambda p: p["reserve_b"], reverse=True)
            prices = [p["price_a_in_b"] for p in pools[:2] if p.get("price_a_in_b")]
            res = {"token": a, "quote": b, "pools": pools, "errors": errors}
            if len(prices) == 2 and pools[0]["dex"] != pools[1]["dex"]:
                res["top_pools_price_gap_pct"] = round((max(prices) / min(prices) - 1) * 100, 4)
            return res

        # ================================ analytics ================================
        @ctx.tool()
        async def indicators(symbol: str, timeframe: str = "1h", exchange: str | None = None,
                             limit: int = 300) -> dict[str, Any]:
            """Indicator snapshot computed locally from cached OHLCV: SMA 20/50/200, EMA 12/26, MACD line,
            RSI14, ATR14 (abs and % of price), Bollinger(20,2) with %b, annualized realized volatility."""
            return await data.indicator_snapshot(exn(exchange), symbol, timeframe, limit)

        @ctx.tool()
        async def cross_exchange_spread(symbol: str, notional: float | None = None,
                                        exchanges: list[str] | None = None) -> dict[str, Any]:
            """Buy-here/sell-there spread for `symbol` across exchanges, NET of taker fees on both legs.
            notional (quote currency) walks the books for that size; without it uses top-of-book size.
            Does not include transfer costs: real execution needs inventory on both exchanges."""
            return await data.cross_exchange_spread(symbol, exchanges, notional)

        @ctx.tool()
        async def funding_arbitrage(symbols: list[str] | None = None, exchanges: list[str] | None = None,
                                    notional: float | None = None,
                                    hold_intervals: int | None = None) -> dict[str, Any]:
            """Cash-and-carry candidates: collect perp funding while hedged with spot. Net % = |funding| x
            hold_intervals - 4 taker fees (open/close spot and perp). notional in quote currency."""
            exs = [exn(e) for e in (exchanges or hub.exchanges)]
            return await data.funding_arbitrage(symbols or self.universe, exs,
                                                float(notional or cfg.get("opp_notional", 1000)),
                                                int(hold_intervals or cfg.get("funding_hold_intervals", 9)))

        @ctx.tool()
        async def strategies() -> dict[str, Any]:
            """Built-in backtest strategies with their default params."""
            return {k: {"params": v[1], "description": v[2]} for k, v in bt.STRATEGIES.items()}

        @ctx.tool()
        async def backtest(symbol: str, strategy: str, timeframe: str = "1h", params: dict | None = None,
                           exchange: str | None = None, limit: int = 1000, fee_pct: float | None = None,
                           slippage_pct: float = 0.05, refresh: bool = True) -> dict[str, Any]:
            """Backtest a built-in long-only strategy (sma_cross, rsi_reversion, breakout) on stored OHLCV
            (fetched/topped up first unless refresh=false). Fills at next bar open with slippage_pct and
            fee_pct (default: exchange taker fee). Returns total return, buy&hold, max drawdown, Sharpe,
            trades, win rate, fees. In-sample only: not a forecast."""
            ex = exn(exchange)
            cs = await data.ohlcv(ex, symbol, timeframe, limit, refresh=refresh)
            tf_ms = ind.timeframe_seconds(timeframe) * 1000
            now_ms = time.time() * 1000
            cs = [c for c in cs if c[0] + tf_ms <= now_ms]  # closed candles only
            fee = fee_pct / 100 if fee_pct is not None else await hub.fee(ex, symbol, "taker")
            try:
                res = bt.run_backtest(cs, strategy, params, timeframe, fee, slippage_pct / 100)
            except ValueError as e:
                return {"error": str(e)}
            return {"exchange": ex, "symbol": symbol, **res}

        # ================================ alerts ================================
        @ctx.tool()
        async def alert_add(symbol: str, kind: str, op: str, threshold: float, exchange: str | None = None,
                            timeframe: str = "1h", period: int = 14, once: bool = True,
                            note: str = "") -> dict[str, Any]:
            """Add an alert, checked in the background; you are notified when the condition becomes true.
            kind: price | change_24h_pct | rsi | price_vs_sma_pct | price_vs_ema_pct | volatility_pct |
            funding_rate_pct. op: above | below. once=false re-arms after the condition turns false."""
            if kind not in ALERT_KINDS:
                return {"error": f"kind must be one of {list(ALERT_KINDS)}"}
            if op not in ("above", "below"):
                return {"error": "op must be 'above' or 'below'"}
            ind.timeframe_seconds(timeframe)
            ex = exn(exchange)
            cur = ctx.store.execute(
                "INSERT INTO {t:alerts}(exchange,symbol,kind,op,threshold,timeframe,period,once,note)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (ex, symbol, kind, op, float(threshold), timeframe, int(period), int(once), note))
            return {"id": cur.lastrowid, "exchange": ex, "symbol": symbol, "kind": kind, "op": op,
                    "threshold": threshold, "meaning": ALERT_KINDS[kind]}

        @ctx.tool()
        async def alerts_list(include_inactive: bool = False) -> list[dict[str, Any]]:
            """Alerts with their last checked value and trigger history."""
            sql = "SELECT * FROM {t:alerts}" + ("" if include_inactive else " WHERE active=1") + " ORDER BY id"
            return ctx.store.query(sql)

        @ctx.tool()
        async def alert_remove(alert_id: int) -> dict[str, Any]:
            """Delete an alert by id."""
            n = ctx.store.execute("DELETE FROM {t:alerts} WHERE id=?", (int(alert_id),)).rowcount
            return {"removed": n}

        async def check_alerts() -> list[dict[str, Any]]:
            fired = []
            for a in ctx.store.query("SELECT * FROM {t:alerts} WHERE active=1"):
                try:
                    v = await data.metric(a["kind"], a["exchange"], a["symbol"], a["timeframe"], a["period"])
                except Exception as e:  # noqa: BLE001
                    ctx.store.execute("UPDATE {t:alerts} SET last_error=?, last_checked=? WHERE id=?",
                                      (f"{type(e).__name__}: {str(e)[:150]}", _now(), a["id"]))
                    continue
                if v is None:
                    continue
                state = v > a["threshold"] if a["op"] == "above" else v < a["threshold"]
                was = a["last_state"]
                trig = state and not was
                ctx.store.execute(
                    "UPDATE {t:alerts} SET last_value=?, last_state=?, last_checked=?, last_error=NULL,"
                    " triggered_at=CASE WHEN ? THEN ? ELSE triggered_at END,"
                    " trigger_count=trigger_count+?, active=CASE WHEN ? AND once=1 THEN 0 ELSE active END"
                    " WHERE id=?",
                    (float(v), int(state), _now(), int(trig), _now(), int(trig), int(trig), a["id"]))
                if trig:
                    msg = (f"alert #{a['id']}: {a['symbol']} on {a['exchange']} {a['kind']} = {v:.6g} "
                           f"is {a['op']} {a['threshold']:g}" + (f" ({a['note']})" if a["note"] else ""))
                    await ctx.notify(msg)
                    fired.append({"id": a["id"], "value": v, "message": msg})
            return fired

        @ctx.tool()
        async def alerts_check() -> dict[str, Any]:
            """Check all active alerts now (the background job does this periodically)."""
            return {"fired": await check_alerts()}

        @ctx.background(interval=int(cfg.get("alert_check_every_s", 60)))
        async def alerts_job() -> None:
            await check_alerts()

        # ================================ trading: money actions ================================
        def routed(is_sim: bool, paper_fn: Callable, live_fn: Callable) -> Callable:
            """Order-id actions: paper orders use paper_fn, live orders live_fn. A dry run never
            touches a live order; a paper order handled with dry_run off stays out of the real ledger."""
            async def h(params: dict[str, Any]) -> ActionResult:
                o = trader.get_order(params["order_id"])
                if o is None:
                    return ActionResult(ok=False, error="no such order")
                if o["book"] == "paper":
                    r = await paper_fn(params)
                    if not is_sim:
                        r.ledger = []
                        r.data["note"] = "paper order: not booked to the real ledger"
                    return r
                if is_sim:
                    return ActionResult(ok=False, error="dry run: live orders are not touched")
                return await live_fn(params)
            return h

        async def sim_place(params: dict[str, Any]) -> ActionResult:
            return await trader.paper_place(params)

        async def real_place(params: dict[str, Any]) -> ActionResult:
            return await trader.live_place(params)

        ctx.money_action("buy", kind=ActionKind.PURCHASE, simulate=sim_place,
                         description="spot buy order; cost = notional at price cap + taker fee")(real_place)
        ctx.money_action("sell", kind=ActionKind.SALE, simulate=sim_place,
                         description="spot sell of an asset already held")(real_place)

        async def paper_settle(params: dict[str, Any]) -> ActionResult:
            return trader.settle_from_row(params["order_id"])

        ctx.money_action("cancel_order", kind=ActionKind.OTHER,
                         simulate=routed(True, trader.paper_cancel, trader.live_cancel),
                         description="cancel an open order and book the refund of its reservation")(
            routed(False, trader.paper_cancel, trader.live_cancel))
        ctx.money_action("settle_order", kind=ActionKind.OTHER, bookkeeping=True,
                         simulate=routed(True, paper_settle, trader.live_settle),
                         description="book fills / refunds of a resting order into the ledger")(
            routed(False, paper_settle, trader.live_settle))

        # ================================ trading: tools ================================
        @ctx.tool()
        async def place_order(symbol: str, side: str, amount: float, order_type: str = "market",
                              limit_price: float | None = None, time_in_force: str | None = None,
                              exchange: str | None = None) -> dict[str, Any]:
            """Place a spot order through the money guard. side: buy | sell; amount in BASE units.
            order_type=market is sent as a protected limit IOC at the current book price +-max_slippage_pct, so
            the cost cap holds. order_type=limit needs limit_price; time_in_force GTC (default for limit, rests on
            the book) or IOC. Buys are purchases (cost = notional at the cap + taker fee, in quote currency);
            sells only of assets you hold. dry_run => paper portfolio filled against the live order book."""
            side, type = side.lower(), order_type.lower()
            ex = exn(exchange)
            if side not in ("buy", "sell"):
                return {"error": "side must be buy or sell"}
            if type not in ("market", "limit"):
                return {"error": "order_type must be market or limit"}
            if amount <= 0:
                return {"error": "amount must be > 0"}
            allowed = cfg.get("trade_symbols")
            if allowed and symbol not in allowed:
                return {"error": f"{symbol} is not in trade_symbols {allowed}"}
            if not ctx.dry_run and not hub.has_keys(ex):
                k, s, _ = hub.key_names(ex)
                return {"error": f"live trading on {ex} needs {k} and {s} in .env (no withdrawal permission)"}
            base, quote = split_symbol(symbol)
            if side == "sell":  # only assets already held may be sold
                held = (trader.paper_balances(ex).get(base, {}).get("free", D(0)) if ctx.dry_run else
                        D(((await hub.call(ex, "fetch_balance", private=True)).get(base) or {}).get("free")))
                if held < D(amount):
                    return {"error": f"cannot sell {amount:g} {base}: free balance is {fmt(held)} "
                                     f"({'paper' if ctx.dry_run else 'exchange'})"}
            taker = await hub.fee(ex, symbol, "taker")
            if type == "market":
                ob = await hub.call(ex, "fetch_order_book", symbol, 100)
                w = bk.walk(ob["asks"] if side == "buy" else ob["bids"], amount=amount, side=side)
                if not w.complete:
                    return {"error": f"order book too thin for {amount} {base} (only {w.filled} in view)"}
                cap = w.worst_price * (1 + max_slip) if side == "buy" else w.worst_price * (1 - max_slip)
                tif = "IOC"
                est = w.avg_price
            else:
                if limit_price is None or limit_price <= 0:
                    return {"error": "limit orders need limit_price > 0"}
                cap, est = float(limit_price), float(limit_price)
                tif = (time_in_force or "GTC").upper()
                if tif not in ("GTC", "IOC"):
                    return {"error": "time_in_force must be GTC or IOC"}
            try:
                m = await hub.market(ex, symbol)
                min_cost = ((m.get("limits") or {}).get("cost") or {}).get("min")
                if min_cost and amount * est < float(min_cost):
                    return {"error": f"order value {amount * est:.4f} {quote} is below the exchange minimum {min_cost}"}
            except ValueError as e:
                return {"error": str(e)}
            cap_d = D(f"{cap:.12g}")
            params = {"exchange": ex, "symbol": symbol, "side": side, "amount": fmt(D(amount)),
                      "type": type, "tif": tif, "limit_price": fmt(cap_d)}
            if side == "buy":
                cost = D(amount) * cap_d * (1 + D(taker))
                return await ctx.run_money_action(
                    "buy", params, cost=Money(amount=cost.quantize(Decimal("1e-8")), currency=quote),
                    counterparty=ex,
                    summary=f"BUY {amount:g} {base} on {ex} ({type}, price cap {cap:.8g} {quote}), "
                            f"max {cost:.4f} {quote} incl. fee; est. price {est:.8g}")
            return await ctx.run_money_action(
                "sell", params, counterparty=ex,
                summary=f"SELL {amount:g} {base} on {ex} ({type}, floor {cap:.8g} {quote}), "
                        f"est. proceeds {amount * est * (1 - taker):.4f} {quote} after fee")

        @ctx.tool()
        async def cancel_order(order_id: str) -> dict[str, Any]:
            """Cancel an open order (paper or live) by its id from markets_orders. Goes through the guard;
            the unused reservation of a resting buy is refunded in the ledger."""
            o = trader.get_order(order_id)
            if o is None:
                return {"error": "no such order"}
            if o["status"] != "open":
                return {"error": f"order is already {o['status']}"}
            return await ctx.run_money_action(
                "cancel_order", {"order_id": order_id}, counterparty=o["exchange"],
                summary=f"cancel {o['side']} {fmt(o['amount'])} {o['symbol']} @ {fmt(o['price'])} "
                        f"on {o['exchange']} ({o['book']})")

        @ctx.tool()
        async def orders(status: str | None = "open", book: str | None = None,
                         exchange: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
            """Orders placed through this module. status: open | closed | canceled | None (all).
            book: paper | live (default: paper in dry run, else live)."""
            return [Trader.public(o) for o in trader.orders(book_name(book), status, exchange, limit)]

        async def sync() -> dict[str, Any]:
            settled = []
            ids = []
            if trader.orders("paper", "open", limit=1):
                ids += await trader.paper_match()
            if trader.orders("live", "open", limit=1):
                ids += await trader.live_sync()
            for oid in ids:
                o = trader.get_order(oid)
                if o is None or (o["book"] == "paper") != ctx.dry_run:
                    continue
                sig = f"{o['status']}:{fmt(o['filled'])}:{fmt(o['cost'])}"
                if trader.mark_settle_requested(oid, sig):
                    r = await ctx.run_money_action("settle_order", {"order_id": oid}, counterparty=o["exchange"],
                                                   summary=f"book fills of {o['side']} {o['symbol']} order {oid}")
                    settled.append({"order_id": oid, **r})
            return {"checked": True, "settlements": settled}

        @ctx.tool()
        async def sync_orders() -> dict[str, Any]:
            """Refresh open orders now: fill resting paper orders the market has reached, fetch live order
            status, and book new fills/refunds via the settle_order money action."""
            return await sync()

        @ctx.background(interval=int(cfg.get("order_sync_every_s", 30)))
        async def orders_job() -> None:
            await sync()

        async def priced(ex: str, assets: dict[str, Decimal], quote: str) -> dict[str, float | None]:
            syms = [f"{a}/{quote}" for a in assets if a != quote]
            prices: dict[str, float | None] = {quote: 1.0}
            if not syms:
                return prices
            try:
                tks = await hub.call(ex, "fetch_tickers", syms)
            except Exception:  # noqa: BLE001
                tks = {}
            for a in assets:
                if a != quote:
                    t = tks.get(f"{a}/{quote}") or {}
                    prices[a] = t.get("bid") or t.get("last")
            return prices

        async def holdings(book: str, ex: str) -> dict[str, Decimal]:
            if book == "paper":
                return {a: b["free"] + b["locked"] for a, b in trader.paper_balances(ex).items()
                        if b["free"] + b["locked"] != 0}
            bal = await hub.call(ex, "fetch_balance", private=True)
            return {a: D(v) for a, v in (bal.get("total") or {}).items() if v}

        @ctx.tool()
        async def positions(book: str | None = None, exchange: str | None = None) -> dict[str, Any]:
            """Holdings per exchange valued in the quote currency (config `quote`, default USDT) at the
            current bid, with average cost and unrealized/realized P&L from fills made through this module."""
            b = book_name(book)
            quote = cfg.get("quote", "USDT").upper()
            exs = [exn(exchange)] if exchange else [e for e in hub.exchanges
                                                    if b == "paper" or hub.has_keys(e)]
            out = []
            for ex in exs:
                if b == "paper" and not trader.store.query(
                        "SELECT 1 FROM {t:paper_balances} WHERE account=? LIMIT 1", (ex,)) and exchange is None:
                    continue
                h = await holdings(b, ex)
                px = await priced(ex, h, quote)
                basis = {(r["asset"], r["quote"]): r for r in trader.cost_basis(b, ex)}
                for a, qty in sorted(h.items()):
                    p = px.get(a)
                    row: dict[str, Any] = {"exchange": ex, "asset": a, "amount": fmt(qty), "price": p,
                                           "value": round(float(qty) * p, 4) if p is not None else None}
                    cb = basis.get((a, quote))
                    if cb and D(cb["qty"]) > 0 and a != quote:
                        avg = D(cb["cost"]) / D(cb["qty"])
                        row["avg_cost"] = float(avg)
                        row["unrealized_pnl"] = round((p - float(avg)) * float(min(qty, D(cb["qty"]))), 4) \
                            if p is not None else None
                    if cb:
                        row["realized_pnl"] = float(D(cb["realized"]))
                    out.append(row)
            return {"book": b, "quote": quote, "positions": out}

        @ctx.tool()
        async def exposure(book: str | None = None) -> dict[str, Any]:
            """Portfolio exposure: total value, share per asset, value locked in open orders, and the
            largest single-asset concentration."""
            pos = await positions(book)
            total = sum(p["value"] or 0 for p in pos["positions"])
            by: dict[str, float] = {}
            for p in pos["positions"]:
                by[p["asset"]] = by.get(p["asset"], 0) + (p["value"] or 0)
            shares = {a: round(v / total * 100, 2) for a, v in sorted(by.items(), key=lambda x: -x[1])} if total else {}
            q = pos["quote"]
            risk = {a: s for a, s in shares.items() if a != q}
            unpriced = [p["asset"] for p in pos["positions"] if p["value"] is None]
            open_os = trader.orders(pos["book"], "open", limit=500)
            return {"book": pos["book"], "quote": q, "total_value": round(total, 4), "share_pct": shares,
                    "non_quote_exposure_pct": round(sum(risk.values()), 2),
                    "largest_risk_asset": max(risk, key=risk.get) if risk else None,
                    "open_orders": len(open_os),
                    "open_buy_commitment": fmt(sum((o["amount"] - o["filled"]) * o["price"]
                                                   for o in open_os if o["side"] == "buy") or D(0)),
                    "unpriced_assets": unpriced}

        @ctx.tool()
        async def balances(exchange: str | None = None) -> dict[str, Any]:
            """Live exchange balances (free/used/total) for an exchange whose API keys are configured."""
            ex = exn(exchange)
            if not hub.has_keys(ex):
                k, s, _ = hub.key_names(ex)
                return {"error": f"no keys for {ex}; set {k} and {s} in .env"}
            bal = await hub.call(ex, "fetch_balance", private=True)
            rows = {a: {"free": (bal.get("free") or {}).get(a), "used": (bal.get("used") or {}).get(a),
                        "total": t} for a, t in (bal.get("total") or {}).items() if t}
            return {"exchange": ex, "balances": rows}

        @ctx.tool()
        async def paper_reset(exchange: str, confirm: bool = False) -> dict[str, Any]:
            """Reset the paper account of an exchange to config paper_balances (open paper orders are
            cancelled, paper cost basis cleared). Needs confirm=true. Does not touch any ledger."""
            ex = exn(exchange)
            if not confirm:
                return {"error": "pass confirm=true to reset the paper account"}
            trader.paper_reset(ex)
            return {"exchange": ex, "balances": {a: fmt(b["free"]) for a, b in trader.paper_balances(ex).items()}}

        @ctx.tool()
        async def opportunities(refresh: bool = False) -> list[dict[str, Any]]:
            """Current spread / funding edges above the configured thresholds, net of fees, with
            expected profit, risk and caveats. Same items as earn_opportunities for this module."""
            if refresh:
                self._opp_cache = None
            return [o.model_dump(mode="json") for o in await self.opportunities(ctx)]

    # ---------------------------------------------------------------------------------------
    async def stop(self, ctx: ModuleContext) -> None:
        await self.hub.close()
        await self._http.close()

    async def health(self, ctx: ModuleContext) -> dict[str, Any]:
        import ccxt
        bad = [e for e in self.hub.exchanges if e not in ccxt.exchanges]
        return {
            "ok": not bad,
            "ccxt": ccxt.__version__,
            "exchanges": self.hub.exchanges, "unknown_exchanges": bad,
            "default_exchange": self.default_ex,
            "book": "paper" if ctx.dry_run else "live",
            "keys_configured": {e: self.hub.has_keys(e) for e in self.hub.exchanges},
            "last_ok": {e: _iso(t) for e, t in self.hub.last_ok.items()},
            "last_error": self.hub.last_error,
            "open_orders": len(self.trader.orders(None, "open", limit=1000)),
        }

    async def opportunities(self, ctx: ModuleContext) -> list[Opportunity]:
        ttl = float(ctx.config.get("opp_cache_s", 60))
        if self._opp_cache and time.time() - self._opp_cache[0] < ttl:
            return self._opp_cache[1]
        cfg = ctx.config
        notional = float(cfg.get("opp_notional", 1000))
        min_spread = float(cfg.get("min_spread_pct", 0.15))
        min_apr = float(cfg.get("min_funding_apr_pct", 15))
        hold = int(cfg.get("funding_hold_intervals", 9))
        quote = cfg.get("quote", "USDT").upper()
        symbols = list(cfg.get("opp_symbols", self.universe))
        out: list[Opportunity] = []
        if len(self.hub.exchanges) > 1:
            for s in symbols:
                try:
                    r = await self.data.cross_exchange_spread(s, None, notional)
                except Exception:  # noqa: BLE001
                    continue
                b = r.get("best")
                if not b or b["net_pct"] < min_spread or not b["depth_ok"]:
                    continue
                out.append(Opportunity(
                    id=f"spread:{s}:{b['buy_on']}>{b['sell_on']}",
                    title=f"{s}: buy on {b['buy_on']} @ {b['buy_avg_price']:.8g}, sell on {b['sell_on']} "
                          f"@ {b['sell_avg_price']:.8g}, net {b['net_pct']:.3f}% after taker fees",
                    expected_profit=Money(amount=D(round(b["net_profit_quote"], 6)), currency=quote),
                    cost=Money(amount=D(round(b["buy_avg_price"] * b["amount"], 6)), currency=quote),
                    risk="medium" if b["net_pct"] > 2 * min_spread else "high",
                    action=None,
                    params={"buy": {"exchange": b["buy_on"], "symbol": s, "side": "buy", "amount": b["amount"]},
                            "sell": {"exchange": b["sell_on"], "symbol": s, "side": "sell",
                                     "amount": b["amount"]}},
                    details={"route": b, "caveats": r["caveats"],
                             "how": "two markets_place_order calls; requires base already held on the sell "
                                    "exchange (sells of non-held assets are refused)"}))
        try:
            fa = await self.data.funding_arbitrage(symbols, self.hub.exchanges, notional, hold)
        except Exception:  # noqa: BLE001
            fa = {"candidates": []}
        for c in fa["candidates"]:
            if c["net_pct"] <= 0 or abs(c["apr_pct"] or 0) < min_apr:
                continue
            out.append(Opportunity(
                id=f"funding:{c['exchange']}:{c['symbol']}",
                title=f"{c['symbol']} on {c['exchange']}: funding {c['funding_rate_pct']:.4f}%/{c['interval_hours']:g}h "
                      f"(APR {c['apr_pct']:.1f}%), net {c['net_pct']:.3f}% over {c['hold_hours']:g}h after fees",
                expected_profit=Money(amount=D(c["expected_profit_quote"]), currency=quote),
                cost=Money(amount=D(notional), currency=quote),
                risk="medium" if c["spot_only_feasible"] else "high",
                action=None, params={"exchange": c["exchange"], "symbol": c["symbol"], "direction": c["direction"]},
                details={**c, "caveats": fa.get("caveats", []),
                         "how": "perp leg is not tradable through this module (spot only): manual execution"}))
        # dedupe by id, best first
        uniq = {o.id: o for o in sorted(out, key=lambda o: o.expected_profit.amount if o.expected_profit else 0)}
        res = sorted(uniq.values(), key=lambda o: o.expected_profit.amount if o.expected_profit else 0, reverse=True)
        self._opp_cache = (time.time(), res)
        return res


def _f(x: Any) -> float | None:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))

