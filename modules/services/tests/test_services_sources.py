from decimal import Decimal

import httpx
import pytest

from earncore.testing import ctx_tool
from earnmod_services.scoring import ScoringConfig, score_task
from earnmod_services.sources import build_sources
from earnmod_services.sources.base import SourceError
from earnmod_services.sources.flru import parse_title
from earnmod_services.sources.github import bounty_amount
from earnmod_services.task import Task, parse_amount


def test_parse_amount():
    assert str(parse_amount("💎 Bounty $50: fix it")) == "50 USD"
    assert str(parse_amount("$1.5k bounty")) == "1500 USD"
    assert str(parse_amount("reward 200 USDC")) == "200 USD"
    assert str(parse_amount("€1,200")) == "1200 EUR"
    assert parse_amount("no money here 2024") is None


def test_bounty_amount_ignores_label_descriptions_but_reads_labels_title_body():
    assert bounty_amount(["💎 Bounty", "$100"], "x", "")[1] == "label"
    assert bounty_amount(["bug"], "Fix [$25]", "")[0].amount == Decimal("25")
    m, where = bounty_amount([], "Fix it", "Some text $5000 budget elsewhere\nBounty: $75")
    assert (str(m), where) == ("75 USD", "body")


def test_flru_title_parsing():
    t, m, all_ = parse_title("Тест игры (Бюджет: 1 000  &#8381;, для всех)")
    assert (t, str(m), all_) == ("Тест игры", "1000 RUB", True)
    assert parse_title("Лендинг (под ключ)") == ("Лендинг (под ключ)", None, False)
    assert parse_title("Уровни игры (для всех)")[0] == "Уровни игры"


async def _fetch(web, name: str, cfg: dict | None = None):
    src = build_sources({name: {"request_gap_s": 0, **(cfg or {})}}, lambda k: None)[name]
    async with httpx.AsyncClient(transport=httpx.MockTransport(web)) as http:
        return await src.fetch(http)


async def test_github_adapter_normalizes_and_skips_prs(web):
    tasks = await _fetch(web, "github", {"queries": ["q1"]})
    ids = [t.id for t in tasks]
    assert "github:madin-ll/bounty-pipeline-e2e-verify#1" in ids
    assert not any(t.url.endswith("/pull/2") for t in tasks)
    t = next(t for t in tasks if t.native_id.endswith("#1"))
    assert str(t.budget) == "50 USD" and t.extra["algora"] and t.competition == 22
    # Go-Hybrid's "$500 pool" lives in the label *description*: not a per-issue amount
    hybrid = next(t for t in tasks if "Go-Hybrid" in t.id)
    assert hybrid.budget is None and "wildcard" in hybrid.skills


async def test_github_exclude_repos(web):
    tasks = await _fetch(web, "github", {"queries": ["q1"], "exclude_repos": ["limitlessprojects/Go-Hybrid"]})
    assert [t.native_id for t in tasks] == ["madin-ll/bounty-pipeline-e2e-verify#1"]


async def test_freelancer_adapter(web):
    tasks = await _fetch(web, "freelancer", {"queries": ["python"]})
    assert len(tasks) == 2
    t = tasks[0]
    assert t.id == "freelancer:40851900" and str(t.budget) == "1500 USD"
    assert t.budget_max == Decimal("3000") and t.competition == 26
    assert t.deadline_kind == "bidding_closes" and t.deadline > t.posted_at
    assert "Python" in t.skills and t.url.startswith("https://www.freelancer.com/projects/")
    assert tasks[1].budget.currency == "INR"


async def test_flru_and_remoteok_adapters(web):
    fl = await _fetch(web, "flru")
    assert len(fl) == 9 and fl[0].id == "flru:5531509" and str(fl[0].budget) == "1000 RUB"
    assert "(Бюджет" not in fl[0].title and fl[0].posted_at is not None
    rok = await _fetch(web, "remoteok", {"enabled": True})
    assert len(rok) == 3 and all(t.client["attribution"] == "Remote OK" for t in rok)
    assert "<p>" not in rok[0].description


async def test_http_errors_become_clean_source_errors():
    src = build_sources({}, lambda k: None)["github"]
    tr = httpx.MockTransport(lambda r: httpx.Response(403, headers={"x-ratelimit-remaining": "0"},
                                                      json={"message": "API rate limit exceeded"}))
    async with httpx.AsyncClient(transport=tr) as http:
        with pytest.raises(SourceError, match="rate limited"):
            await src.fetch(http)


def test_scoring_blocks_unethical_and_prefers_fit():
    cfg = ScoringConfig()
    review = Task(source="flru", native_id="1", title="Написать отзыв", description="5 отзывов")
    assert score_task(review, cfg)["blocked"]
    from earncore import Money
    good = Task(source="x", native_id="2", title="Fix Python API bug",
                description="Our FastAPI script fails on CSV import", competition=1,
                budget=Money(amount=Decimal("300"), currency="USD"))
    bad = Task(source="x", native_id="3", title="Logo design", description="need a logo",
               competition=40, budget=Money(amount=Decimal("10"), currency="USD"))
    g, b = score_task(good, cfg), score_task(bad, cfg)
    assert g["score"] > 60 > b["score"]
    assert "python" in g["skills_matched"] and "logo" in b["avoid_matched"]
    # "go" must not match inside "google"
    assert "go" not in score_task(Task(source="x", native_id="4", title="google sheets"),
                                  cfg)["skills_matched"]
    hits = score_task(Task(source="x", native_id="5", title="excellent bugs, scripting"),
                      cfg)["skills_matched"]
    assert "excel" not in hits and {"bug", "script"} <= set(hits)
    # a crowd of bidders pushes the score down hard
    crowded = good.model_copy(update={"competition": 500})
    assert score_task(crowded, cfg)["parts"]["competition"] == -20


async def test_fetch_dedupes_and_isolates_failures(make, web):
    rt, ctx = make()
    web.overrides["www.fl.ru"] = lambda r: httpx.Response(500, text="down")
    rep = await ctx_tool(ctx, "fetch_now")()
    assert rep["github"]["new"] == 3 and rep["freelancer"]["new"] == 2
    assert rep["flru"]["ok"] is False and "HTTP 500" in rep["flru"]["error"]
    rep2 = await ctx_tool(ctx, "fetch_now")()
    assert rep2["github"]["new"] == 0 and rep2["github"]["fetched"] == 3
    h = await ctx.module.health(ctx)
    assert h["ok"] and h["sources_failing"] == ["flru"] and h["github_token"] is False
    srcs = {s["name"]: s for s in await ctx_tool(ctx, "sources")()}
    assert srcs["flru"]["official"] is False and srcs["flru"]["last_fetch"]["ok"] is False


async def test_search_top_and_ignore(make):
    rt, ctx = make()
    await ctx_tool(ctx, "fetch_now")()
    found = await ctx_tool(ctx, "search_tasks")(query="parse_duration")
    assert [t["id"] for t in found] == ["github:madin-ll/bounty-pipeline-e2e-verify#1"]
    # the fake-review task is blocked: hidden by default, visible on request
    all_fl = await ctx_tool(ctx, "search_tasks")(source="flru", limit=50)
    assert "flru:5599001" not in [t["id"] for t in all_fl]
    blk = await ctx_tool(ctx, "search_tasks")(source="flru", include_blocked=True, limit=50)
    assert any(t["id"] == "flru:5599001" and t["blocked"] for t in blk)
    top = await ctx_tool(ctx, "top_tasks")(limit=3)
    assert len(top) == 3 and all("description" in t and "platform_rules" in t for t in top)
    assert top[0]["score"] >= top[1]["score"] >= top[2]["score"]
    tid = top[0]["id"]
    assert (await ctx_tool(ctx, "ignore_task")(tid, "not a fit"))["state"] == "ignored"
    assert tid not in [t["id"] for t in await ctx_tool(ctx, "top_tasks")(limit=20)]
    assert (await ctx_tool(ctx, "move_task")(tid, "found"))["state"] == "found"
