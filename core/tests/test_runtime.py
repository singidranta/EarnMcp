import ast
from pathlib import Path

from earncore import Module
from earncore.testing import make_runtime_for_test

ROOT = Path(__file__).resolve().parents[2]


class Broken(Module):
    name = "broken"

    def setup(self, ctx):
        @ctx.money_action("buy")
        async def buy(params): ...

        @ctx.background(interval=10)
        async def job(): ...

        raise RuntimeError("bad config")


class BadToolName(Module):
    name = "bad"

    def setup(self, ctx):
        from earncore.module import ToolSpec
        ctx.tools.append(ToolSpec("other_tool", lambda: 1, ""))


def test_failed_module_is_isolated(tmp_path):
    rt, _ = make_runtime_for_test(None, tmp_path)
    assert rt.add_module(Broken()) is None
    assert "broken" in rt.errors and "broken" not in rt.modules
    assert not rt.guard.actions and not rt.scheduler.jobs
    assert rt.add_module(BadToolName()) is None and "bad" in rt.errors


async def test_status_and_module_store(tmp_path):
    from earnmod_template.module import TemplateModule

    rt, ctx = make_runtime_for_test(TemplateModule(), tmp_path)
    st = await rt.status()
    assert st["modules"]["template"]["tools"] == ["template_list_items", "template_buy_item"]
    assert st["modules"]["template"]["wallets"][0]["balances"] == ["100 TON"]
    ctx.store.set("k", {"a": 1})
    assert ctx.store.get("k") == {"a": 1}
    assert ctx.store.table("prices") == "m_template_prices"


def test_server_builds(tmp_path):
    import asyncio

    from earnmod_template.module import TemplateModule
    from earncore.server import build_server

    rt, _ = make_runtime_for_test(TemplateModule(), tmp_path)
    names = {t.name for t in asyncio.run(build_server(rt).list_tools())}
    assert {"earn_status", "earn_pnl", "template_buy_item"} <= names
    assert "earn_approve" not in names  # off unless money.allow_tool_approval


# --- contract linter: modules never write money records or core tables directly ----------
FORBIDDEN_IMPORTS = {"earncore.ledger", "earncore.storage", "earncore.guard", "earncore.runtime"}
FORBIDDEN_ATTRS = {"_rt"}  # the runtime handle: modules must use ctx methods only


def test_modules_respect_contract():
    problems = []
    for py in (ROOT / "modules").rglob("*.py"):
        if "tests" in py.parts:
            continue
        tree = ast.parse(py.read_text(), str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in FORBIDDEN_IMPORTS:
                problems.append(f"{py}: imports {node.module}")
            if isinstance(node, ast.Import):
                problems += [f"{py}: imports {a.name}" for a in node.names if a.name in FORBIDDEN_IMPORTS]
            if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
                problems.append(f"{py}:{node.lineno}: uses .{node.attr}")
    assert not problems, "\n".join(problems)


def test_earn_prompt_and_journal(tmp_path):
    import asyncio

    from earncore.server import build_server

    rt, _ = make_runtime_for_test(None, tmp_path)
    srv = build_server(rt)

    async def go():
        prompts = {p.name for p in await srv.list_prompts()}
        assert "earn" in prompts
        await srv.call_tool("earn_journal_add", {"note": "tried X", "follow_up": "check Y"})
        res = await srv.call_tool("earn_journal", {})
        return res

    res = asyncio.run(go())
    assert "tried X" in str(res)


def test_opportunities_rank_across_currencies():
    from decimal import Decimal

    from earncore import Money, Opportunity
    from earncore.models import rank_value

    inr = Opportunity(id="a", title="a", expected_profit=Money(amount=135000, currency="INR"),
                      expected_profit_usd=Decimal("1600"))
    usd = Opportunity(id="b", title="b", expected_profit=Money(amount=2000, currency="USDT"))
    ton = Opportunity(id="c", title="c", expected_profit=Money(amount=99999, currency="TON"))
    assert [o.id for o in sorted([inr, ton, usd], key=rank_value, reverse=True)] == ["b", "a", "c"]


async def test_module_tool_errors_reach_the_model(tmp_path):
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    from earncore.server import readable_errors

    async def ticker(symbol: str) -> dict:
        raise ConnectionError(f"api.example.com refused for {symbol}")

    wrapped = readable_errors(ticker, "m_ticker")
    with pytest.raises(ToolError, match="ConnectionError: api.example.com refused for BTC"):
        await wrapped(symbol="BTC")
    import inspect
    assert list(inspect.signature(wrapped).parameters) == ["symbol"]  # schema unchanged


def test_server_tool_error_text_is_visible(tmp_path):
    import asyncio

    from earnmod_template.module import TemplateModule
    from earncore.server import build_server
    from earncore.module import ToolSpec

    rt, ctx = make_runtime_for_test(TemplateModule(), tmp_path)

    async def boom(x: int = 1) -> dict:
        raise ValueError("exchange host blocked by proxy")

    ctx.tools.append(ToolSpec("template_boom", boom, "fails"))
    server = build_server(rt)
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="ValueError: exchange host blocked by proxy"):
        asyncio.run(server.call_tool("template_boom", {"x": 2}))


async def test_compact_status_drops_tool_lists(tmp_path):
    from earnmod_template.module import TemplateModule
    from earncore.server import compact_status

    rt, _ = make_runtime_for_test(TemplateModule(), tmp_path)
    st = compact_status(await rt.status())
    assert st["modules"]["template"]["tools"] == 2
    assert "money_actions" not in st["modules"]["template"]
    assert set(st["jobs"]) == {"count", "failing"}
