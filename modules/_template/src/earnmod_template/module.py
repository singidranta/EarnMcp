"""Template module: a fake market that shows every part of the module contract.

Copy this folder to start a new direction (see docs/MODULE_GUIDE.md).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from earncore import ActionResult, LedgerEntry, Module, ModuleContext, Money, Opportunity
from earncore.models import ActionKind

# stand-in for a real market API client
FAKE_LISTINGS = [
    {"id": "item-1", "name": "Blue Cat #1", "price": "3.5", "fair": "5"},
    {"id": "item-2", "name": "Red Dog #7", "price": "8", "fair": "7.5"},
]
CURRENCY = "TON"


class FakeWallet:
    name = "template:fake"

    async def balances(self) -> list[Money]:
        return [Money(amount=Decimal("100"), currency=CURRENCY)]


class TemplateModule(Module):
    name = "template"
    description = "Example module (fake market). Copy it to build a real one."

    def setup(self, ctx: ModuleContext) -> None:
        ctx.store.migrate("""
            CREATE TABLE IF NOT EXISTS {t:prices} (
                ts TEXT DEFAULT CURRENT_TIMESTAMP, item_id TEXT, price TEXT);
        """)
        ctx.add_wallet(FakeWallet())

        def find(item_id: str) -> dict[str, Any] | None:
            return next((i for i in FAKE_LISTINGS if i["id"] == item_id), None)

        # ---- read-only tools: free to call -----------------------------------
        @ctx.tool()
        async def list_items() -> list[dict[str, Any]]:
            """Listings on the (fake) market with an estimated fair price."""
            return FAKE_LISTINGS

        # ---- money action: the ONLY place real money moves --------------------
        async def simulate_buy(params: dict[str, Any]) -> ActionResult:
            return ActionResult(data={"would_buy": params["item_id"]})

        @ctx.money_action("buy", kind=ActionKind.PURCHASE, simulate=simulate_buy,
                          description="buy a listing")
        async def buy(params: dict[str, Any]) -> ActionResult:
            item = find(params["item_id"])
            if item is None:
                return ActionResult(ok=False, error="listing is gone")
            # real API call would happen here
            return ActionResult(
                data={"bought": item["id"]},
                ledger=[LedgerEntry(amount=-Decimal(item["price"]), currency=CURRENCY,
                                    ref=item["id"], note=f"buy {item['name']}")],
            )

        # ---- tool that asks the guard to run the money action -------------------
        @ctx.tool()
        async def buy_item(item_id: str) -> dict[str, Any]:
            """Buy a listing. Goes through the money guard (may be simulated or need approval)."""
            item = find(item_id)
            if item is None:
                return {"error": "no such listing"}
            return await ctx.run_money_action(
                "buy", {"item_id": item_id},
                cost=Money(amount=Decimal(item["price"]), currency=CURRENCY),
                summary=f"buy {item['name']} for {item['price']} {CURRENCY}",
            )

        # ---- background collector ------------------------------------------------
        @ctx.background(interval=int(ctx.config.get("collect_every_s", 600)))
        async def collect_prices() -> None:
            for i in FAKE_LISTINGS:
                ctx.store.execute("INSERT INTO {t:prices}(item_id, price) VALUES(?,?)",
                                  (i["id"], i["price"]))

    async def opportunities(self, ctx: ModuleContext) -> list[Opportunity]:
        out = []
        for i in FAKE_LISTINGS:
            edge = Decimal(i["fair"]) - Decimal(i["price"])
            if edge > 0:
                out.append(Opportunity(
                    id=i["id"], title=f"{i['name']} listed below fair price",
                    expected_profit=Money(amount=edge, currency=CURRENCY),
                    cost=Money(amount=Decimal(i["price"]), currency=CURRENCY),
                    risk="low", action="buy", params={"item_id": i["id"]}))
        return out
