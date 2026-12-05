from earncore.testing import ctx_tool, make_runtime_for_test
from earnmod_template.module import TemplateModule


async def test_buy_auto_executes_and_books_ledger(tmp_path):
    rt, ctx = make_runtime_for_test(TemplateModule(), tmp_path, mode="auto", dry_run=False)
    res = await ctx_tool(ctx, "buy_item")(item_id="item-1")
    assert res["status"] == "executed"
    assert rt.ledger.pnl()["total"]["TON"]["spent"] == "3.5"


async def test_opportunities_found(tmp_path):
    rt, ctx = make_runtime_for_test(TemplateModule(), tmp_path)
    ops = await ctx.module.opportunities(ctx)
    assert [o.id for o in ops] == ["item-1"]
