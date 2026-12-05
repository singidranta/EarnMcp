from decimal import Decimal

import pytest

from earncore.testing import ctx_tool, make_runtime_for_test, sent_messages
from earnmod_markets.module import MarketsModule

CFG = {"exchanges": ["binance", "okx"], "default_exchange": "binance",
       "universe": ["BTC/USDT", "ETH/USDT", "SOL/USDT"], "paper_balances": {"USDT": 1000},
       "min_spread_pct": 0.1, "min_funding_apr_pct": 10, "opp_notional": 100,
       "max_slippage_pct": 0.5}


def rt_for(tmp_path, factory, ton_http=None, cfg=None, **kw):
    kw.setdefault("mode", "auto")
    kw.setdefault("dry_run", True)
    mod = MarketsModule(exchange_factory=factory, http_client=ton_http)
    return make_runtime_for_test(mod, tmp_path, modules={"markets": {**CFG, **(cfg or {})}}, **kw)


# ---------------------------------------------------------------- data ---------------
async def test_ticker_orderbook_movers_funding(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    t = await ctx_tool(ctx, "ticker")("BTC/USDT")
    assert t["exchange"] == "binance" and t["bid"] == 100.0
    ob = await ctx_tool(ctx, "order_book")("BTC/USDT", depth_pct=1.0)
    assert ob["best_ask"] == 100.1 and ob["spread_bps"] == pytest.approx(9.995, abs=0.01)
    mv = await ctx_tool(ctx, "top_movers")()
    assert mv["gainers"][0]["symbol"] == "SOL/USDT" and mv["losers"][0]["symbol"] == "ETH/USDT"
    fr = await ctx_tool(ctx, "funding_rates")(["BTC/USDT"])
    assert fr["rates"][0]["exchange"] == "binance"
    assert fr["rates"][0]["apr_pct"] == pytest.approx(0.05 * 3 * 365, rel=1e-6)
    with pytest.raises(ValueError):
        await ctx_tool(ctx, "ticker")("BTC/USDT", exchange="kraken")


async def test_ohlcv_cached_in_store(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    r = await ctx_tool(ctx, "ohlcv")("BTC/USDT", "1h", 200)
    assert r["count"] == 200
    n = worlds["binance"].calls.count("fetch_ohlcv")
    r2 = await ctx_tool(ctx, "ohlcv")("BTC/USDT", "1h", 200)
    assert r2["candles"] == r["candles"]
    assert worlds["binance"].calls.count("fetch_ohlcv") == n  # served from cache
    stored = ctx.store.query("SELECT COUNT(*) AS n FROM {t:ohlcv}")[0]["n"]
    assert stored >= 200


async def test_indicators_and_backtest_tool(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    snap = await ctx_tool(ctx, "indicators")("BTC/USDT")
    assert 0 <= snap["rsi14"] <= 100 and snap["sma"]["20"] and snap["atr14_pct"] > 0
    res = await ctx_tool(ctx, "backtest")("BTC/USDT", "sma_cross", params={"fast": 5, "slow": 20}, limit=300)
    assert res["bars"] == 299  # the still-forming last candle is excluded
    assert res["fee_pct"] == pytest.approx(0.1)
    assert {"total_return_pct", "max_drawdown_pct", "sharpe", "trades"} <= set(res)
    bad = await ctx_tool(ctx, "backtest")("BTC/USDT", "magic")
    assert "error" in bad


async def test_cross_exchange_spread_net_of_fees(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    r = await ctx_tool(ctx, "cross_exchange_spread")("BTC/USDT")
    b = r["best"]
    assert (b["buy_on"], b["sell_on"]) == ("binance", "okx")
    # 1 BTC: buy 100.1 * 1.001, sell 101.0 * 0.999
    assert b["net_profit_quote"] == pytest.approx(101.0 * 0.999 - 100.1 * 1.001, abs=1e-6)
    assert b["taker_fees_pct"] == pytest.approx(0.2)


async def test_opportunities_spread_and_funding(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    ops = await ctx.module.opportunities(ctx)
    ids = [o.id for o in ops]
    assert "spread:BTC/USDT:binance>okx" in ids
    # binance funding 0.05%/8h = 54.75% APR; 9 intervals = 0.45% gross - 0.4% fees > 0
    assert "funding:binance:BTC/USDT:USDT" in ids
    assert "funding:okx:BTC/USDT:USDT" not in ids  # 0.01%/8h x9 = 0.09% < 0.4% fees
    f = next(o for o in ops if o.id.startswith("funding:binance"))
    assert f.expected_profit.amount == Decimal(str(round((0.0005 * 9 - 0.004) * 100, 4)))
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------- alerts ---------------
async def test_alerts_fire_once_and_notify(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    a = await ctx_tool(ctx, "alert_add")("BTC/USDT", "price", "above", 105)
    await ctx_tool(ctx, "alert_add")("BTC/USDT", "rsi", "below", 101, once=False)
    assert (await ctx_tool(ctx, "alert_add")("BTC/USDT", "nonsense", "above", 1))["error"]
    r = await ctx_tool(ctx, "alerts_check")()
    assert [f["id"] for f in r["fired"]] == [a["id"] + 1]  # RSI always < 101; price not yet above
    worlds["binance"].set_market("BTC/USDT", 110, 110.2)
    r = await ctx_tool(ctx, "alerts_check")()
    assert [f["id"] for f in r["fired"]] == [a["id"]]  # rsi alert already true: no re-fire
    assert any("alert #" in m for m, _ in sent_messages(rt))
    active = await ctx_tool(ctx, "alerts_list")()
    assert [x["id"] for x in active] == [a["id"] + 1]  # once-alert deactivated
    assert (await ctx_tool(ctx, "alert_remove")(a["id"] + 1))["removed"] == 1


# ---------------------------------------------------------------- TON ---------------
async def test_ton_tools(tmp_path, factory, ton_http):
    rt, ctx = rt_for(tmp_path, factory, ton_http)
    j = await ctx_tool(ctx, "ton_jetton")("USDT")
    assert j["sources"]["tonapi"]["prices"]["USD"] == pytest.approx(1, abs=0.01)
    assert j["sources"]["stonfi"]["usd_price"] == pytest.approx(1, abs=0.01)
    assert j["info"]["decimals"] == 6 and not j["errors"]
    t = await ctx_tool(ctx, "ton_jetton")("TON")
    assert t["sources"]["stonfi"]["usd_price"] > 0
    p = await ctx_tool(ctx, "ton_pools")("TON", "USDT", trade_amount=1000)
    dexes = {x["dex"] for x in p["pools"]}
    assert dexes == {"stonfi", "dedust"} and not p["errors"]
    ston = next(x for x in p["pools"] if x["dex"] == "stonfi")
    # TON reserve 2.61M, USDT 1.886M -> TON ~0.72 USDT
    assert ston["price_a_in_b"] == pytest.approx(1886246.827289 / 2610215.994785099, rel=1e-6)
    q = ston["quote_for_trade"]
    assert 0 < q["price_impact_pct"] < 1 and q["amount_out"] < 1000 * ston["price_a_in_b"]


# ---------------------------------------------------------------- status ---------------
async def test_health_and_wallets(tmp_path, factory, monkeypatch):
    monkeypatch.setenv("MARKETS_OKX_KEY", "okx-key-123456")
    monkeypatch.setenv("MARKETS_OKX_SECRET", "okx-secret-abcdef")
    rt, ctx = rt_for(tmp_path, factory)
    h = await ctx.module.health(ctx)
    assert h["ok"] and h["keys_configured"] == {"binance": False, "okx": True} and h["book"] == "paper"
    st = await rt.status()
    names = [w["wallet"] for w in st["modules"]["markets"]["wallets"]]
    assert names == ["markets:paper:binance", "markets:paper:okx", "markets:okx"]
    assert "okx-secret-abcdef" not in repr(st)
