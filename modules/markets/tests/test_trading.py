from decimal import Decimal

import pytest

from earncore.testing import ctx_tool, make_runtime_for_test
from earnmod_markets.module import MarketsModule

CFG = {"exchanges": ["binance", "okx"], "default_exchange": "binance", "universe": ["BTC/USDT"],
       "paper_balances": {"USDT": 1000}, "max_slippage_pct": 0.5,
       "take_profit_auto": False}  # order mechanics only; take-profit is tested in test_noloss.py
KEY, SECRET = "bn-key-0123456789", "bn-secret-9876543210"


def rt_for(tmp_path, factory, **kw):
    kw.setdefault("mode", "auto")
    kw.setdefault("dry_run", True)
    return make_runtime_for_test(MarketsModule(exchange_factory=factory), tmp_path,
                                 modules={"markets": dict(CFG)}, **kw)


def ledger(rt, simulated):
    return rt.storage.query("SELECT amount, currency, category FROM ledger WHERE simulated=? ORDER BY id",
                            (int(simulated),))


def net(rt, simulated, ccy="USDT"):
    return sum(Decimal(r["amount"]) for r in ledger(rt, simulated) if r["currency"] == ccy)


# ------------------------------------------------------------------- paper ----------
async def test_paper_market_buy_then_sell(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    place = ctx_tool(ctx, "place_order")
    r = await place("BTC/USDT", "buy", 1.5)
    assert r["status"] == "simulated", r
    o = r["data"]["order"]
    # walks asks: 1 @ 100.1 + 0.5 @ 100.6
    assert Decimal(o["cost"]) == Decimal("150.4") and o["status"] == "closed"
    fee = Decimal("150.4") * Decimal("0.001")
    assert net(rt, True) == -(Decimal("150.4") + fee)
    assert ledger(rt, False) == []  # nothing real
    bals = await ctx.wallets[0].balances()
    assert {m.currency: m.amount for m in bals} == {"USDT": Decimal(1000) - Decimal("150.4") - fee,
                                                    "BTC": Decimal("1.5")}

    pos = await ctx_tool(ctx, "positions")()
    btc = next(p for p in pos["positions"] if p["asset"] == "BTC")
    assert btc["avg_cost"] == pytest.approx(float((Decimal("150.4") + fee) / Decimal("1.5")))

    assert "error" in await place("BTC/USDT", "sell", 2)  # cannot sell more than held
    r = await place("BTC/USDT", "sell", 1)  # bid 100 < avg cost ~100.37: below break-even
    assert r["status"] in ("pending", "denied") and "break-even" in r["reason"]  # held, not sold
    assert net(rt, True) == -(Decimal("150.4") + fee)
    worlds["binance"].set_market("BTC/USDT", 110.0, 110.1)
    r = await place("BTC/USDT", "sell", 1)
    assert r["status"] == "simulated" and r["data"]["order"]["cost"] == "110"
    assert net(rt, True) == -(Decimal("150.4") + fee) + Decimal(110) - Decimal("0.11")
    ex = await ctx_tool(ctx, "exposure")()
    assert ex["largest_risk_asset"] == "BTC" and 0 < ex["non_quote_exposure_pct"] < 100


async def test_paper_insufficient_funds_and_min_cost(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    place = ctx_tool(ctx, "place_order")
    r = await place("BTC/USDT", "buy", 15, force=True)  # past the entry check: test the funds check
    assert r["status"] == "failed" and "insufficient paper USDT" in r["error"]
    assert ledger(rt, True) == []
    assert "below the exchange minimum" in (await place("BTC/USDT", "buy", 0.01))["error"]
    assert "error" in await place("BTC/USDT", "buy", 1, order_type="limit")  # no price


async def test_paper_gtc_limit_rests_fills_and_refunds(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 2, order_type="limit", limit_price=99)
    assert r["status"] == "simulated"
    oid = r["data"]["order"]["id"]
    assert r["data"]["order"]["status"] == "open"
    reserved = Decimal(198) * Decimal("1.001")
    assert net(rt, True) == -reserved  # whole commitment booked at placement
    assert [o["id"] for o in await ctx_tool(ctx, "orders")()] == [oid]
    worlds["binance"].set_market("BTC/USDT", 98.5, 98.9)
    s = await ctx_tool(ctx, "sync_orders")()
    assert s["settlements"][0]["status"] == "simulated"
    # filled at the limit with maker fee 0.08%: refund of the fee difference
    assert net(rt, True) == -(Decimal(198) + Decimal(198) * Decimal("0.0008"))
    assert (await ctx_tool(ctx, "orders")(status="closed"))[0]["filled"] == "2"
    s = await ctx_tool(ctx, "sync_orders")()
    assert s["settlements"] == []  # nothing new to book


async def test_paper_cancel_refunds(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1, order_type="limit", limit_price=90)
    oid = r["data"]["order"]["id"]
    c = await ctx_tool(ctx, "cancel_order")(oid)
    assert c["status"] == "simulated" and c["data"]["order"]["status"] == "canceled"
    assert net(rt, True) == 0
    bals = {m.currency: m.amount for m in await ctx.wallets[0].balances()}
    assert bals == {"USDT": Decimal(1000)}
    assert "error" in await ctx_tool(ctx, "cancel_order")(oid)


async def test_manual_mode_goes_pending_with_capped_cost(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, mode="manual")
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1)
    assert r["status"] == "pending"
    p = rt.guard.pending()[0]
    # cost cap: worst level 100.1 * (1 + 0.5% slippage) * (1 + 0.1% taker)
    assert Decimal(p["amount"]) == (Decimal("100.1") * Decimal("1.005") * Decimal("1.001")).quantize(Decimal("1e-8"))
    assert p["currency"] == "USDT" and p["kind"] == "purchase"
    d = await rt.guard.approve(r["approval_id"])
    assert d.status == "simulated"


async def test_limits_respected(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, mode="limits", limits={"per_action": {"USDT": 50}})
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1)
    assert r["status"] == "pending" and "per-action" in r["reason"]
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 0.2)
    assert r["status"] == "simulated"


# ------------------------------------------------------------------- live ----------
async def test_live_needs_keys(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1)
    assert "MARKETS_BINANCE_KEY" in r["error"]


async def test_live_market_buy_is_protected_ioc(tmp_path, factory, worlds, monkeypatch):
    monkeypatch.setenv("MARKETS_BINANCE_KEY", KEY)
    monkeypatch.setenv("MARKETS_BINANCE_SECRET", SECRET)
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1)
    assert r["status"] == "executed", r
    sym, typ, side, amt, price, params = worlds["binance"].created[0]
    assert (typ, side, amt, params) == ("limit", "buy", 1.0, {"timeInForce": "IOC"})
    assert price == pytest.approx(100.1 * 1.005, abs=0.01)
    assert net(rt, False) == -(Decimal("100.1") + Decimal("0.1001"))
    assert ledger(rt, True) == []
    # keys went into the private client only, never into results
    assert any(c.get("apiKey") == KEY for c in worlds["binance"].configs)
    assert all("apiKey" not in c for c in worlds["okx"].configs)
    assert SECRET not in repr(r) and KEY not in repr(r)
    bal = await ctx_tool(ctx, "balances")()
    assert bal["balances"]["USDT"]["total"] == 5000.0


async def test_live_sell_requires_holding(tmp_path, factory, worlds, monkeypatch):
    monkeypatch.setenv("MARKETS_BINANCE_KEY", KEY)
    monkeypatch.setenv("MARKETS_BINANCE_SECRET", SECRET)
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    assert "cannot sell" in (await ctx_tool(ctx, "place_order")("BTC/USDT", "sell", 1))["error"]
    # 0.5 BTC were bought outside the module: unknown cost basis -> never sold blindly
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "sell", 0.5)
    assert "position_import" in r["error"] and worlds["binance"].created == []
    imp = await ctx_tool(ctx, "position_import")("BTC/USDT", 0.5, 90, held_since="2026-01-01")
    assert imp["status"] == "pending"  # the user's figures need the user's approval
    assert (await rt.guard.approve(imp["approval_id"])).status == "executed"
    assert "not tracked" in (await ctx_tool(ctx, "position_import")("BTC/USDT", 0.1, 90))["error"]
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "sell", 0.5)
    assert r["status"] == "executed", r
    assert net(rt, False) == Decimal("50") - Decimal("0.05")


async def test_live_gtc_then_exchange_fill_is_settled(tmp_path, factory, worlds, monkeypatch):
    monkeypatch.setenv("MARKETS_BINANCE_KEY", KEY)
    monkeypatch.setenv("MARKETS_BINANCE_SECRET", SECRET)
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1, order_type="limit", limit_price=99)
    assert r["status"] == "executed" and r["data"]["order"]["status"] == "open"
    assert net(rt, False) == -(Decimal(99) * Decimal("1.001"))
    eo = worlds["binance"].orders["ex1"]
    eo.update(status="closed", filled=1.0, cost=98.0, average=98.0, fee={"cost": 0.0784, "currency": "USDT"})
    s = await ctx_tool(ctx, "sync_orders")()
    assert s["settlements"][0]["status"] == "executed"
    assert net(rt, False) == -(Decimal("98") + Decimal("0.0784"))
    pos = await ctx_tool(ctx, "positions")()
    assert pos["book"] == "live"


async def test_live_cancel(tmp_path, factory, worlds, monkeypatch):
    monkeypatch.setenv("MARKETS_BINANCE_KEY", KEY)
    monkeypatch.setenv("MARKETS_BINANCE_SECRET", SECRET)
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1, order_type="limit", limit_price=99)
    c = await ctx_tool(ctx, "cancel_order")(r["data"]["order"]["id"])
    assert c["status"] == "executed" and worlds["binance"].orders["ex1"]["status"] == "canceled"
    assert net(rt, False) == 0


async def test_dry_run_never_touches_live_orders(tmp_path, factory, worlds, monkeypatch):
    monkeypatch.setenv("MARKETS_BINANCE_KEY", KEY)
    monkeypatch.setenv("MARKETS_BINANCE_SECRET", SECRET)
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1, order_type="limit", limit_price=99)
    oid = r["data"]["order"]["id"]
    rt.config.dry_run = True  # user flips to dry run
    c = await ctx_tool(ctx, "cancel_order")(oid)
    assert c["status"] == "failed" and "dry run" in c["error"]
    assert worlds["binance"].orders["ex1"]["status"] == "open"
    assert "cancel_order" not in worlds["binance"].calls
