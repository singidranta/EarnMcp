"""No-loss selling, take-profit manager, entry discipline (fake exchanges, no network)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from earncore.testing import ctx_tool, make_runtime_for_test, run_job
from earnmod_markets import takeprofit as tp
from earnmod_markets.module import MarketsModule

CFG = {"exchanges": ["binance", "okx"], "default_exchange": "binance", "universe": ["BTC/USDT"],
       "paper_balances": {"USDT": 1000}, "max_slippage_pct": 0.5,
       "min_profit_pct": 2, "breakeven_after_days": 30, "take_profit_pct": 3}
KEY, SECRET = "bn-key-0123456789", "bn-secret-9876543210"
FEE = Decimal("0.001")                       # fake taker; maker 0.0008 -> sell fee = max = 0.001
AVG1 = Decimal("100.1") * (1 + FEE)          # 1 BTC bought at the 100.1 ask, fee in USDT


def rt_for(tmp_path, factory, cfg=None, loss_sales="deny", **kw):
    kw.setdefault("mode", "auto")
    kw.setdefault("dry_run", True)
    rt, ctx = make_runtime_for_test(MarketsModule(exchange_factory=factory), tmp_path,
                                    modules={"markets": {**CFG, **(cfg or {})}}, **kw)
    rt.config.raw["money"]["loss_sales"] = loss_sales
    return rt, ctx


def target(avg, pct=3):
    return tp.price_for_margin(avg, Decimal(pct), FEE)


def age_lots(ctx, days, where="1=1"):
    ts = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ctx.store.execute("UPDATE {t:lots} SET ts=? WHERE " + where, (ts,))


def open_sells(ctx, book="paper"):
    return [o for o in ctx.module.trader.orders(book, "open") if o["side"] == "sell"]


def live_env(monkeypatch):
    monkeypatch.setenv("MARKETS_BINANCE_KEY", KEY)
    monkeypatch.setenv("MARKETS_BINANCE_SECRET", SECRET)


# ------------------------------------------------------------------ math ----------
def test_price_for_margin_never_rounds_down():
    p = tp.price_for_margin(Decimal("100.2001"), Decimal(3), FEE)
    assert p * (1 - FEE) >= Decimal("100.2001") * Decimal("1.03")
    assert tp.ceil_sig(Decimal("1.23456789012345")) == Decimal("1.234567891")
    plan = tp.decide(symbol="X/USDT", exchange="e", qty=Decimal(1), avg_cost=Decimal(100), sell_fee=FEE,
                     tp_pct=Decimal(1), guard_min_pct=Decimal(2), days_held=1, breakeven_days=30,
                     breakeven_allowed=True, bid=Decimal(50), trail_pct=Decimal(0), high=None,
                     current_price=Decimal(99), current_qty=Decimal(1), reprice_min_pct=Decimal("0.2"))
    # a take-profit below the guard minimum is raised; an order under the floor is always replaced
    assert plan.desired == plan.floor == tp.price_for_margin(Decimal(100), Decimal(2), FEE)
    assert plan.action == "replace" and plan.notes


# ------------------------------------------------------------------ never below ----------
async def test_never_sells_below_cost_basis(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory, cfg={"take_profit_auto": False})
    place = ctx_tool(ctx, "place_order")
    assert (await place("BTC/USDT", "buy", 1))["status"] == "simulated"
    # market sell at bid 100 (cap 99.5) < avg 100.2001: refused, nothing sold
    r = await place("BTC/USDT", "sell", 1)
    assert r["status"] == "denied" and "break-even" in r["reason"]
    assert Decimal(r["no_loss"]["cost_basis"]) == AVG1
    # limit just under the 2% floor: refused; at the floor: allowed (rests on the book)
    floor = tp.price_for_margin(AVG1, Decimal(2), FEE)
    r = await place("BTC/USDT", "sell", 1, order_type="limit", limit_price=float(floor) - 0.01)
    assert r["status"] == "denied"
    r = await place("BTC/USDT", "sell", 1, order_type="limit", limit_price=float(floor) + 1e-9)
    assert r["status"] == "simulated" and r["data"]["order"]["status"] == "open"
    # even a price jump does not make the guard skip the check on the next sale
    worlds["binance"].set_market("BTC/USDT", 90, 90.1)
    pos = await ctx_tool(ctx, "positions")()
    btc = next(p for p in pos["positions"] if p["asset"] == "BTC")
    assert btc["allowed_min_sell_price"] == pytest.approx(float(floor))
    assert btc["unrealized_pnl"] < 0 and btc["breakeven_allowed"] is False


async def test_loss_sale_waits_for_user_with_approve_policy(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, cfg={"take_profit_auto": False}, loss_sales="approve")
    await ctx_tool(ctx, "place_order")("BTC/USDT", "buy", 1)
    r = await ctx_tool(ctx, "place_order")("BTC/USDT", "sell", 1)
    assert r["status"] == "pending" and "LOSS SALE" in rt.guard.pending()[0]["summary"]


# ------------------------------------------------------------------ break-even ----------
async def test_breakeven_after_n_days_never_below(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, cfg={"take_profit_auto": False})
    place = ctx_tool(ctx, "place_order")
    await place("BTC/USDT", "buy", 1)
    be = tp.price_for_margin(AVG1, Decimal(0), FEE)
    r = await place("BTC/USDT", "sell", 1, order_type="limit", limit_price=float(be))
    assert r["status"] == "denied"  # 2% margin still required before 30 days
    age_lots(ctx, 31)
    below = await place("BTC/USDT", "sell", 1, order_type="limit", limit_price=float(be) - 0.01)
    assert below["status"] == "denied"  # never below break-even
    r = await place("BTC/USDT", "sell", 1, order_type="limit", limit_price=float(be))
    assert r["status"] == "simulated", r
    pos = await ctx_tool(ctx, "positions")()
    btc = next(p for p in pos["positions"] if p["asset"] == "BTC")
    assert btc["breakeven_allowed"] and btc["days_held"] >= 31
    assert btc["allowed_min_sell_price"] == pytest.approx(float(be))


# ------------------------------------------------------------------ take-profit ----------
async def test_take_profit_placed_after_buy_and_fills_in_profit(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    assert r["status"] == "simulated" and r["entry_check"]["ok"]
    assert r["take_profit"]["action"] == "place" and r["take_profit"]["order"]["status"] == "simulated"
    [o] = open_sells(ctx)
    assert o["price"] == target(AVG1) and o["amount"] == 1
    assert o["price"] * (1 - FEE) >= AVG1 * Decimal("1.03")
    pos = await ctx_tool(ctx, "positions")()
    btc = next(p for p in pos["positions"] if p["asset"] == "BTC")
    assert btc["take_profit"]["order"]["id"] == o["id"] and btc["cost_basis"] == pytest.approx(float(AVG1))
    # unchanged market: the manager keeps the order (no churn)
    plan = await ctx_tool(ctx, "manage_positions")(dry=False)
    assert plan["positions"][0]["action"] == "keep" and len(open_sells(ctx)) == 1
    # market reaches the target: fills at the limit, profit booked
    worlds["binance"].set_market("BTC/USDT", 104, 104.1)
    s = await ctx_tool(ctx, "sync_orders")()
    assert s["settlements"][0]["status"] == "simulated"
    p = ctx.module.trader.position("paper", "binance", "BTC/USDT")
    assert p["qty"] == 0 and p["realized"] > 0
    assert p["realized"] == o["price"] * (1 - Decimal("0.0008")) - AVG1


async def test_take_profit_reprices_on_new_lot_and_breakeven_never_below(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    age_lots(ctx, 31)
    dry = await ctx_tool(ctx, "manage_positions")(dry=True)
    p = dry["positions"][0]
    assert p["action"] == "replace" and p["breakeven_mode"]
    assert Decimal(p["desired_price"]) == tp.price_for_margin(AVG1, Decimal(0), FEE)
    assert open_sells(ctx)[0]["price"] == target(AVG1)  # dry run changed nothing
    await ctx_tool(ctx, "manage_positions")(dry=False)
    [o] = open_sells(ctx)
    assert o["price"] == tp.price_for_margin(AVG1, Decimal(0), FEE)
    assert o["price"] * (1 - FEE) >= AVG1  # exactly break-even or above, never below
    # a second, more expensive lot: the average rises and the fresh lot does not inherit the old lot's
    # age, so the order for 2 BTC goes back to the 3 % target on the new average
    worlds["binance"].set_market("BTC/USDT", 102, 102.1)
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    assert r["take_profit"]["action"] == "replace" and not r["take_profit"]["breakeven_mode"]
    avg2 = (AVG1 + Decimal("102.1") * (1 + FEE)) / 2
    [o] = open_sells(ctx)
    assert o["amount"] == 2 and o["price"] == target(avg2)
    assert len(ctx.module.trader.orders("paper", "canceled")) == 2
    # both lots aged: break-even on the new average is allowed, nothing lower
    worlds["binance"].set_market("BTC/USDT", 100, 100.1)
    age_lots(ctx, 31)
    await ctx_tool(ctx, "manage_positions")(dry=False)
    [o] = open_sells(ctx)
    assert o["price"] == tp.price_for_margin(avg2, Decimal(0), FEE) and o["amount"] == 2
    assert o["price"] * (1 - FEE) * 2 >= avg2 * 2


async def test_trailing_raises_and_exits_above_target(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory)
    await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    r = await ctx_tool(ctx, "take_profit_set")("BTC/USDT", 3, trail_pct=1)
    assert r["result"]["action"] == "keep"
    worlds["binance"].set_market("BTC/USDT", 110, 110.1)
    r = await ctx_tool(ctx, "manage_positions")(dry=False)
    assert r["positions"][0]["action"] == "replace" and r["positions"][0]["trailing"]
    [o] = open_sells(ctx)
    assert o["price"] == Decimal("111.1")  # raised above the high, not filled
    worlds["binance"].set_market("BTC/USDT", 108.5, 108.6)  # 1.4 % pull-back from 110
    r = await ctx_tool(ctx, "manage_positions")(dry=False)
    assert r["positions"][0]["action"] == "exit_now"
    assert r["positions"][0]["order"]["data"]["order"]["cost"] == "108.5"
    assert ctx.module.trader.position("paper", "binance", "BTC/USDT")["qty"] == 0


async def test_take_profit_set_below_guard_minimum_is_raised(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory)
    await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    r = await ctx_tool(ctx, "take_profit_set")("BTC/USDT", 0.5)
    assert r["take_profit_pct"] == 2 and "raised" in r["note"]
    assert open_sells(ctx)[0]["price"] == target(AVG1, 2)
    assert "error" in await ctx_tool(ctx, "take_profit_set")("BTC/USDT", -1)


async def test_manual_mode_take_profit_waits_for_approval(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, mode="manual")
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    assert r["status"] == "pending"
    await rt.guard.approve(r["approval_id"])
    await run_job(rt, "markets.take_profit_job")
    [pend] = [p for p in rt.guard.pending() if p["action"] == "sell"]
    again = await ctx_tool(ctx, "manage_positions")(dry=False)
    assert again["positions"][0]["action"] == "wait"
    d = await rt.guard.approve(pend["id"])
    assert d.status == "simulated"
    [o] = open_sells(ctx)
    assert o["price"] == target(AVG1)
    assert (await ctx_tool(ctx, "manage_positions")(dry=False))["positions"][0]["action"] == "keep"


# ------------------------------------------------------------------ cost basis ----------
async def test_cost_basis_multiple_lots_fifo_age(tmp_path, factory, worlds):
    rt, ctx = rt_for(tmp_path, factory, cfg={"take_profit_auto": False})
    place = ctx_tool(ctx, "place_order")
    await place("BTC/USDT", "buy", 1)
    age_lots(ctx, 40)
    worlds["binance"].set_market("BTC/USDT", 90, 90.1)
    await place("BTC/USDT", "buy", 1, force=True)
    tr = ctx.module.trader
    p = tr.position("paper", "binance", "BTC/USDT")
    avg = (AVG1 + Decimal("90.1") * (1 + FEE)) / 2
    assert p["qty"] == 2 and p["avg"] == avg
    assert (datetime.now(timezone.utc) - p["opened"]).days == 40  # oldest lot
    assert (datetime.now(timezone.utc) - tr.held_since("paper", "binance", "BTC/USDT", Decimal(1))).days == 40
    assert (datetime.now(timezone.utc) - tr.held_since("paper", "binance", "BTC/USDT", Decimal(2))).days == 0
    worlds["binance"].set_market("BTC/USDT", 120, 120.1, size=5)
    r = await place("BTC/USDT", "sell", 1.5)
    assert r["status"] == "simulated"
    assert Decimal(r["no_loss"]["cost_basis"]) == avg * Decimal("1.5")
    p = tr.position("paper", "binance", "BTC/USDT")
    assert p["qty"] == Decimal("0.5") and p["avg"] == avg
    assert (datetime.now(timezone.utc) - p["opened"]).days == 0  # FIFO: the old lot is gone
    assert p["realized"] == Decimal("1.5") * 120 * (1 - FEE) - avg * Decimal("1.5")


async def test_live_partial_fills_and_third_currency_fee(tmp_path, factory, worlds, monkeypatch):
    live_env(monkeypatch)
    rt, ctx = rt_for(tmp_path, factory, dry_run=False)
    w = worlds["binance"]
    w.balance["BTC"] = {"free": 0.0, "used": 0.0, "total": 0.0}
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1, order_type="limit", limit_price=99)
    assert r["status"] == "executed" and r["data"]["order"]["status"] == "open"
    w.orders["ex1"].update(filled=0.4, cost=39.6, fee={"cost": 0.0396, "currency": "USDT"})
    w.balance["BTC"].update(free=0.4, total=0.4)
    await ctx_tool(ctx, "sync_orders")()
    tr = ctx.module.trader
    p = tr.position("live", "binance", "BTC/USDT")
    assert p["qty"] == Decimal("0.4") and p["avg"] == Decimal("99") * (1 + FEE)
    res = await ctx_tool(ctx, "manage_positions")(dry=False)
    assert res["positions"][0]["order"]["status"] == "executed"
    sym, typ, side, amt, price, params = w.created[-1]
    assert (side, amt, params) == ("sell", 0.4, {"timeInForce": "GTC"})
    assert Decimal(str(price)) >= target(p["avg"])  # rounded UP to the exchange tick
    # the rest fills; fee charged in BNB is counted conservatively at the taker rate
    w.orders["ex1"].update(filled=1.0, cost=99.0, status="closed", fee={"cost": 0.0001, "currency": "BNB"})
    w.balance["BTC"].update(free=1.0, total=1.0)  # the fake does not lock/unlock for open orders
    await ctx_tool(ctx, "sync_orders")()
    p = tr.position("live", "binance", "BTC/USDT")
    assert p["qty"] == 1
    assert p["cost"] == Decimal("39.6") + Decimal("0.0396") + Decimal("59.4") * (1 + FEE)
    tpo = [o for o in tr.orders("live", "open") if o["side"] == "sell"]
    assert len(tpo) == 1 and tpo[0]["amount"] == 1 and tpo[0]["price"] >= target(p["avg"])


# ------------------------------------------------------------------ parity ----------
@pytest.mark.parametrize("dry", [True, False])
async def test_paper_live_parity(tmp_path, factory, worlds, monkeypatch, dry):
    live_env(monkeypatch)
    w = worlds["binance"]
    w.track_balances = True
    w.balance["BTC"] = {"free": 0.0, "used": 0.0, "total": 0.0}
    rt, ctx = rt_for(tmp_path, factory, dry_run=dry)
    book = "paper" if dry else "live"
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    assert r["status"] == ("simulated" if dry else "executed")
    p = ctx.module.trader.position(book, "binance", "BTC/USDT")
    assert p["avg"] == AVG1 and p["qty"] == 1
    [o] = [o for o in ctx.module.trader.orders(book, "open") if o["side"] == "sell"]
    t = target(AVG1)
    assert t <= o["price"] < t + Decimal("0.01")  # live: same target rounded up to the 0.01 tick
    r = await ctx_tool(ctx, "cancel_order")(o["id"])
    assert r["status"] in ("simulated", "executed")
    if not dry:
        w.balance["BTC"].update(free=1.0)
    s = await ctx_tool(ctx, "place_order")("BTC/USDT", "sell", 1)
    assert s["status"] == "denied" and Decimal(s["no_loss"]["cost_basis"]) == AVG1
    assert ledger_sells(rt, book) == []


def ledger_sells(rt, book):
    return rt.storage.query("SELECT * FROM ledger WHERE simulated=? AND category='trade' AND amount > 0",
                            (int(book == "paper"),))


# ------------------------------------------------------------------ entry ----------
async def test_entry_discipline_refuses_unreachable_target(tmp_path, factory, worlds, daily):
    worlds["binance"].candles[("BTC/USDT", "1d")] = daily(range_pct=1.0)  # ATR ~1 < the 3.3 move needed
    rt, ctx = rt_for(tmp_path, factory)
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    assert "entry refused" in r["error"] and r["entry_check"]["ok"] is False
    assert r["entry_check"]["atr_daily"] == pytest.approx(1.0)
    assert r["entry_check"]["expected_profit_quote"] > 0
    assert ctx.module.trader.orders("paper", None) == []
    r = await ctx_tool(ctx, "buy")("BTC/USDT", 1, force=True)  # the user insisted
    assert r["status"] == "simulated" and r["entry_check"]["ok"] is False
    logged = rt.storage.query("SELECT params FROM actions_log WHERE action='buy'")
    assert logged
    # no daily candles at all: refuse rather than guess
    r = await ctx_tool(ctx, "place_order")("ETH/USDT", "buy", 1)
    assert "cannot judge" in r["error"]


async def test_opportunities_have_usd_profit(tmp_path, factory):
    rt, ctx = rt_for(tmp_path, factory, cfg={"universe": ["BTC/USDT"], "min_spread_pct": 0.1,
                                             "min_funding_apr_pct": 10, "opp_notional": 100})
    ops = await ctx.module.opportunities(ctx)
    assert ops and all(o.expected_profit_usd == o.expected_profit.amount for o in ops)


async def test_breakeven_denied_by_guard_falls_back_to_target(tmp_path, factory):
    # module has no breakeven_after_days -> it assumes 30, but the guard has none: break-even is
    # never allowed. The manager must not leave the position without a take-profit order.
    rt, ctx = rt_for(tmp_path, factory)
    del rt.config.raw["modules"]["markets"]["breakeven_after_days"]
    ctx.config.pop("breakeven_after_days", None)
    rt.config.raw["money"]["breakeven_after_days"] = None  # guard: break-even never allowed
    await ctx_tool(ctx, "buy")("BTC/USDT", 1)
    age_lots(ctx, 31)
    r = await ctx_tool(ctx, "manage_positions")(dry=False)
    assert r["positions"][0].get("breakeven_denied") is None or \
        "break-even" in r["positions"][0]["breakeven_denied"]
    [o] = open_sells(ctx)
    assert o["price"] == target(AVG1)
    again = await ctx_tool(ctx, "manage_positions")(dry=False)  # blocked for a day: no churn
    assert again["positions"][0]["action"] == "keep"
