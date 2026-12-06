from decimal import Decimal

import pytest

from earncore import ActionResult, LedgerEntry, Module, Money
from earncore.models import ActionKind, Mode
from earncore.testing import ctx_tool, make_runtime_for_test, sent_messages


class Shop(Module):
    name = "shop"

    def __init__(self):
        self.real_calls = 0

    def setup(self, ctx):
        @ctx.money_action("buy")
        async def buy(params):
            self.real_calls += 1
            return ActionResult(data={"ok": params["x"]})

        @ctx.money_action("send", kind=ActionKind.TRANSFER)
        async def send(params):
            self.real_calls += 1
            return ActionResult(ledger=[LedgerEntry(amount=Decimal("-1"), currency="TON")])

        @ctx.money_action("boom")
        async def boom(params):
            raise RuntimeError("api down")

        @ctx.tool()
        async def buy_for(price: str, cur: str = "TON"):
            return await ctx.run_money_action("buy", {"x": price}, Money(amount=price, currency=cur))


def ton(x):
    return Money(amount=Decimal(str(x)), currency="TON")


async def test_manual_needs_approval_then_executes(tmp_path):
    shop = Shop()
    rt, ctx = make_runtime_for_test(shop, tmp_path, mode="manual", dry_run=False)
    d = await rt.guard.request("shop", "buy", {"x": 1}, ton(2))
    assert d.status == "pending" and shop.real_calls == 0
    assert sent_messages(rt)[-1][1] == d.approval_id
    d2 = await rt.guard.approve(d.approval_id)
    assert d2.status == "executed" and shop.real_calls == 1
    assert rt.ledger.pnl()["total"]["TON"]["spent"] == "2"
    assert (await rt.guard.approve(d.approval_id)).status == "denied"  # no double execution


async def test_dry_run_never_calls_real_handler(tmp_path):
    shop = Shop()
    rt, ctx = make_runtime_for_test(shop, tmp_path, mode="auto", dry_run=True)
    d = await rt.guard.request("shop", "buy", {"x": 1}, ton(3))
    assert d.status == "simulated" and shop.real_calls == 0
    assert rt.ledger.pnl(simulated=True)["total"]["TON"]["spent"] == "3"
    assert rt.ledger.pnl()["total"] == {}


async def test_limits_mode(tmp_path):
    shop = Shop()
    rt, _ = make_runtime_for_test(shop, tmp_path, mode="limits", dry_run=False,
                                  limits={"per_action": {"TON": 5}, "daily": {"TON": 8}})
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(4))).status == "executed"
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(6))).status == "pending"  # per-action
    d = await rt.guard.request("shop", "buy", {"x": 1}, ton(5))  # 4+5 > daily 8
    assert d.status == "pending" and "daily" in d.reason
    # unknown currency without limits -> ask
    assert (await rt.guard.request("shop", "buy", {"x": 1},
                                   Money(amount=1, currency="USDT"))).status == "pending"


async def test_bankroll_denies_even_in_auto(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="auto", dry_run=False,
                                  limits={"bankroll": {"TON": 5}})
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(4))).status == "executed"
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(2))).status == "denied"


async def test_kill_switch_blocks_execution_and_approvals(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="manual", dry_run=False)
    d = await rt.guard.request("shop", "buy", {"x": 1}, ton(1))
    rt.guard.stop()
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(1))).status == "denied"
    assert (await rt.guard.approve(d.approval_id)).status == "denied"
    rt.guard.resume()


async def test_stop_file(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="auto", dry_run=False)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "STOP").touch()
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(1))).status == "denied"


async def test_transfer_whitelist(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="auto", dry_run=False, whitelist=["EQgood"])
    assert (await rt.guard.request("shop", "send", {}, ton(1), counterparty="EQbad")).status == "denied"
    assert (await rt.guard.request("shop", "send", {}, ton(1), counterparty="EQgood")).status == "executed"


async def test_handler_failure_books_nothing(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="auto", dry_run=False)
    d = await rt.guard.request("shop", "boom", {}, ton(1))
    assert d.status == "failed" and "api down" in d.as_dict()["error"]
    assert rt.ledger.pnl()["total"] == {}


async def test_modes_only_tighten_at_runtime(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="limits")
    rt.guard.tighten("shop", Mode.AUTO)
    assert rt.guard.mode("shop") == Mode.LIMITS  # looser override is ignored
    rt.guard.tighten("shop", Mode.MANUAL)
    assert rt.guard.mode("shop") == Mode.MANUAL


async def test_module_mode_override(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="manual", dry_run=False,
                                  modules={"shop": {"mode": "auto"}})
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(1))).status == "executed"


async def test_tool_goes_through_guard(tmp_path):
    shop = Shop()
    rt, ctx = make_runtime_for_test(shop, tmp_path, mode="manual", dry_run=False)
    res = await ctx_tool(ctx, "buy_for")(price="1")
    assert res["status"] == "pending" and shop.real_calls == 0


async def test_unknown_action_denied(tmp_path):
    rt, _ = make_runtime_for_test(Shop(), tmp_path, mode="auto")
    assert (await rt.guard.request("shop", "nope", {}, ton(1))).status == "denied"


async def test_require_approval_and_on_resolved(tmp_path):
    seen = []

    class Commit(Module):
        name = "commit"

        def setup(self, ctx):
            async def resolved(params, status):
                seen.append((params["t"], status))

            @ctx.money_action("submit", kind=ActionKind.OTHER, require_approval=True,
                              on_resolved=resolved)
            async def submit(params):
                return ActionResult()

    rt, ctx = make_runtime_for_test(Commit(), tmp_path, mode="auto", dry_run=False)
    d = await rt.guard.request("commit", "submit", {"t": 1})
    assert d.status == "pending"
    assert ctx.approval_status(d.approval_id) == "pending"
    await rt.guard.reject(d.approval_id)
    assert seen == [(1, "rejected")] and ctx.approval_status(d.approval_id) == "rejected"

    d2 = await rt.guard.request("commit", "submit", {"t": 2})
    rt.storage.execute("UPDATE approvals SET ts='2000-01-01T00:00:00.000Z' WHERE id=?", (d2.approval_id,))
    assert await rt.guard.expire_stale() == 1
    assert seen[-1] == (2, "expired")


async def test_bookkeeping_runs_without_approval_and_takes_no_cost(tmp_path):
    class Book(Module):
        name = "book"

        def setup(self, ctx):
            @ctx.money_action("sale", kind=ActionKind.OTHER, bookkeeping=True)
            async def sale(params):
                return ActionResult(ledger=[LedgerEntry(amount=Decimal("5"), currency="USD")])

            @ctx.money_action("rest")
            async def rest(params):
                return ActionResult(book_cost=False)

    rt, _ = make_runtime_for_test(Book(), tmp_path, mode="manual", dry_run=False)
    assert (await rt.guard.request("book", "sale", {})).status == "executed"
    assert (await rt.guard.request("book", "sale", {}, Money(amount=1, currency="USD"))).status == "denied"
    rt.guard.stop()
    assert (await rt.guard.request("book", "sale", {})).status == "denied"
    rt.guard.resume()
    d = await rt.guard.request("book", "rest", {}, Money(amount=3, currency="USD"))
    await rt.guard.approve(d.approval_id)
    assert rt.ledger.pnl()["total"]["USD"] == {"income": "5", "spent": "0", "net": "5"}


async def test_no_loss_sales(tmp_path):
    class Seller(Module):
        name = "seller"

        def setup(self, ctx):
            @ctx.money_action("sell", kind=ActionKind.SALE)
            async def sell(params):
                return ActionResult()

    def usd(x):
        return Money(amount=Decimal(str(x)), currency="USD")

    rt, ctx = make_runtime_for_test(Seller(), tmp_path, mode="auto", dry_run=False)
    rt.config.raw["money"].update(min_profit_pct=10, loss_sales="approve")
    ok = await rt.guard.request("seller", "sell", {}, cost_basis=usd(100), proceeds=usd(111))
    assert ok.status == "executed"
    loss = await rt.guard.request("seller", "sell", {}, cost_basis=usd(100), proceeds=usd(105))
    assert loss.status == "pending" and "break-even" in loss.reason  # auto mode still asks
    assert (await rt.guard.request("seller", "sell", {}, cost_basis=usd(100))).status == "pending"
    rt.config.raw["money"]["loss_sales"] = "deny"
    assert (await rt.guard.request("seller", "sell", {}, cost_basis=usd(100),
                                   proceeds=usd(50))).status == "denied"
    assert (await rt.guard.request("seller", "sell", {}, cost_basis=usd(100),
                                   proceeds=Money(amount=500, currency="TON"))).status == "denied"
    rt.config.raw["modules"] = {"seller": {"min_profit_pct": 0}}
    assert (await rt.guard.request("seller", "sell", {}, cost_basis=usd(100),
                                   proceeds=usd(100))).status == "executed"


async def test_breakeven_after_holding(tmp_path):
    from datetime import datetime, timedelta, timezone

    class Seller(Module):
        name = "seller"

        def setup(self, ctx):
            @ctx.money_action("sell", kind=ActionKind.SALE)
            async def sell(params):
                return ActionResult()

    def usd(x):
        return Money(amount=Decimal(str(x)), currency="USD")

    rt, _ = make_runtime_for_test(Seller(), tmp_path, mode="auto", dry_run=False)
    rt.config.raw["money"].update(min_profit_pct=5, breakeven_after_days=30, loss_sales="deny")
    now = datetime.now(timezone.utc)
    fresh, old = now - timedelta(days=3), now - timedelta(days=31)
    req = rt.guard.request
    assert (await req("seller", "sell", {}, cost_basis=usd(100), proceeds=usd(100), held_since=fresh)).status == "denied"
    assert (await req("seller", "sell", {}, cost_basis=usd(100), proceeds=usd(100), held_since=old)).status == "executed"
    assert (await req("seller", "sell", {}, cost_basis=usd(100), proceeds=usd(99), held_since=old)).status == "denied"


async def test_loss_sales_default_is_deny(tmp_path):
    class Seller(Module):
        name = "seller"

        def setup(self, ctx):
            @ctx.money_action("sell", kind=ActionKind.SALE)
            async def sell(params):
                return ActionResult()

    rt, ctx = make_runtime_for_test(Seller(), tmp_path, mode="auto", dry_run=False)
    assert rt.guard.loss_policy() == "deny" and ctx.breakeven_after_days() == 30
    d = await rt.guard.request("seller", "sell", {}, cost_basis=Money(amount=10, currency="USD"),
                               proceeds=Money(amount=9, currency="USD"))
    assert d.status == "denied"


async def test_spend_room_mirrors_limits_read_only(tmp_path):
    rt, ctx = make_runtime_for_test(
        Shop(), tmp_path, mode="limits", dry_run=False,
        limits={"per_action": {"TON": 5}, "daily": {"TON": 8}, "bankroll": {"TON": 100}},
        modules={"shop": {"limits": {"per_action": {"TON": 4}}}})
    assert ctx.spend_room("ton") == Decimal(4)  # module per_action is the tightest
    assert ctx.spend_room("STARS") is None  # no limits for that currency
    rt.ledger.record("shop", "buy", LedgerEntry(amount=Decimal("-6"), currency="TON"), False)
    assert ctx.spend_room("TON") == Decimal(2)  # daily 8 - spent 6
    # a cost within the room runs on its own, one above it waits for the user
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(2))).status == "executed"
    assert (await rt.guard.request("shop", "buy", {"x": 1}, ton(3))).status == "pending"
    rt.ledger.record("shop", "buy", LedgerEntry(amount=Decimal("-2"), currency="TON"), False)
    assert ctx.spend_room("TON") == Decimal(0)  # never negative


async def test_spend_room_in_auto_mode_is_bankroll_left(tmp_path):
    rt, ctx = make_runtime_for_test(Shop(), tmp_path, mode="auto", dry_run=False,
                                    limits={"per_action": {"TON": 5}, "bankroll": {"TON": 50}})
    rt.ledger.record("shop", "buy", LedgerEntry(amount=Decimal("-60"), currency="TON"), False)
    rt.ledger.record("shop", "sell", LedgerEntry(amount=Decimal("30"), currency="TON"), False)
    assert ctx.spend_room("TON") == Decimal(20)  # per_action does not apply in auto
