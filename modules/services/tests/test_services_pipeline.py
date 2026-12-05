import json
import logging

from earncore.testing import ctx_tool, sent_messages

GH = "github:madin-ll/bounty-pipeline-e2e-verify#1"
FL = "freelancer:40851900"
TEXT = ("I can fix parse_duration so that the `d` unit is handled: add it to the unit table, "
        "cover 1d/2d3h cases with tests, and keep the existing behaviour unchanged.")


async def _ready(ctx, task_id=GH, **kw):
    await ctx_tool(ctx, "fetch_now")()
    return await ctx_tool(ctx, "save_proposal")(task_id, TEXT, **kw)


async def _submit(rt, ctx, task_id):
    """submit_proposal always needs approval: approve it as the user would."""
    res = await ctx_tool(ctx, "submit_proposal")(task_id)
    if res.get("status") == "pending":
        return (await rt.guard.approve(res["approval_id"])).as_dict()
    return res


async def test_submit_always_needs_approval_and_rejection_rolls_back(make, web):
    rt, ctx = make(mode="auto")
    await _ready(ctx)
    res = await ctx_tool(ctx, "submit_proposal")(GH)
    assert res["status"] == "pending"
    await rt.guard.reject(res["approval_id"])
    assert (await ctx_tool(ctx, "task")(GH))["state"] == "drafted"
    assert not web.posts()


async def test_manual_mode_github_submit_needs_approval_then_posts(make, web, monkeypatch):
    monkeypatch.setenv("SERVICES_GITHUB_TOKEN", "ghp_TESTTOKEN_do_not_leak_123456")
    rt, ctx = make(mode="manual")
    d = await _ready(ctx)
    assert d["will_submit_via"] == "api" and d["final_text"].startswith("/attempt #1")
    assert "Disclosure:" in d["final_text"]

    res = await ctx_tool(ctx, "submit_proposal")(GH)
    assert res["status"] == "pending"
    assert (await ctx_tool(ctx, "task")(GH))["state"] == "approval_pending"
    assert not web.posts()  # nothing sent before approval
    assert "submit proposal (API)" in sent_messages(rt)[-1][0]
    # a second request while pending is refused
    assert "error" in await ctx_tool(ctx, "submit_proposal")(GH)

    dec = await rt.guard.approve(res["approval_id"])
    assert dec.status == "executed", dec.as_dict()
    assert dec.result.data["method"] == "github_comment" and dec.result.data["ref"] == "777"
    (post,) = web.posts()
    body = json.loads(post.content)["body"]
    assert body.startswith("/attempt #1") and TEXT in body and "Disclosure:" in body
    t = await ctx_tool(ctx, "task")(GH)
    assert t["state"] == "submitted" and t["submission"]["method"] == "github_comment"

    # never twice: tool refuses, and the handler refuses even if forced
    assert "error" in await ctx_tool(ctx, "submit_proposal")(GH)
    forced = await rt.guard.request("services", "submit_proposal",
                                    {"task_id": GH, "proposal_id": d["proposal_id"]})
    assert forced.status == "pending"
    again = await rt.guard.approve(forced.approval_id)
    assert again.status == "failed" and "already submitted" in again.result.error
    assert len(web.posts()) == 1
    assert rt.ledger.pnl()["total"] == {}  # commitments book no money


async def test_without_token_returns_ready_to_paste_text(make, web):
    rt, ctx = make(mode="auto")
    d = await _ready(ctx)
    assert d["will_submit_via"].startswith("manual")
    res = await _submit(rt, ctx, GH)
    assert res["status"] == "executed" and res["data"]["needs_manual_submit"]
    assert res["data"]["url"].endswith("/issues/1") and "Disclosure:" in res["data"]["text"]
    assert not web.posts()
    assert (await ctx_tool(ctx, "task")(GH))["state"] == "needs_manual_submit"
    assert "error" in await _submit(rt, ctx, GH)
    assert (await ctx_tool(ctx, "move_task")(GH, "submitted", "pasted"))["state"] == "submitted"


async def test_dry_run_simulates_and_sends_nothing(make, web, monkeypatch):
    monkeypatch.setenv("SERVICES_GITHUB_TOKEN", "ghp_TESTTOKEN_do_not_leak_123456")
    rt, ctx = make(mode="auto", dry_run=True)
    await _ready(ctx)
    res = await _submit(rt, ctx, GH)
    assert res["status"] == "simulated" and res["data"]["would_submit_via"] == "api"
    assert not web.posts()
    t = await ctx_tool(ctx, "task")(GH)
    assert t["state"] == "drafted" and t["submission"] is None


async def test_rate_limit_blocks_spam(make, web):
    rt, ctx = make(mode="auto", max_submissions_per_day=1)
    await _ready(ctx)
    assert (await _submit(rt, ctx, GH))["status"] == "executed"
    await ctx_tool(ctx, "save_proposal")(FL, TEXT)
    res = await _submit(rt, ctx, FL)
    assert "daily submission limit" in res["error"]
    assert (await ctx_tool(ctx, "task")(FL))["state"] == "drafted"


async def test_min_gap_between_submissions(make, web):
    rt, ctx = make(mode="auto", min_minutes_between_submissions=30)
    await _ready(ctx)
    await _submit(rt, ctx, GH)
    await ctx_tool(ctx, "save_proposal")(FL, TEXT)
    assert "wait" in (await _submit(rt, ctx, FL))["error"]


async def test_freelancer_bid_via_api(make, web, monkeypatch, caplog):
    tok = "fl_TESTTOKEN_do_not_leak_654321"
    monkeypatch.setenv("SERVICES_FREELANCER_TOKEN", tok)
    rt, ctx = make(mode="auto")
    await ctx_tool(ctx, "fetch_now")()
    # without bid amount/period the API bid fails cleanly and the task goes back to drafted
    await ctx_tool(ctx, "save_proposal")(FL, TEXT)
    caplog.set_level(logging.DEBUG)
    bad = await _submit(rt, ctx, FL)
    assert bad["status"] == "failed" and "bid_amount" in bad["error"]
    assert (await ctx_tool(ctx, "task")(FL))["state"] == "drafted"

    d = await ctx_tool(ctx, "save_proposal")(FL, TEXT, bid_amount="1600", period_days=10)
    assert d["will_submit_via"] == "api"
    res = await _submit(rt, ctx, FL)
    assert res["status"] == "executed" and res["data"]["ref"] == "99"
    (post,) = web.posts()
    b = json.loads(post.content)
    assert (b["project_id"], b["bidder_id"], b["amount"], b["period"]) == (40851900, 4242, 1600.0, 10)
    assert "Disclosure:" in b["description"]
    # secrets never appear in tool output or logs
    everything = json.dumps([res, bad, d, await ctx_tool(ctx, "task")(FL),
                             await ctx.module.health(ctx), await ctx_tool(ctx, "sources")()],
                            default=str)
    assert tok not in everything and tok not in caplog.text


async def test_accept_deliver_pay_books_income_and_fee(make, web):
    rt, ctx = make(mode="manual")
    await _ready(ctx, FL)
    r = await ctx_tool(ctx, "submit_proposal")(FL)
    await rt.guard.approve(r["approval_id"])
    assert (await ctx_tool(ctx, "move_task")(FL, "submitted"))["state"] == "submitted"
    # moving to accepted/paid by hand is not allowed: those are money actions
    assert "error" in await ctx_tool(ctx, "move_task")(FL, "accepted")
    acc = await ctx_tool(ctx, "accept_job")(FL, "client awarded")
    assert acc["status"] == "pending"
    assert (await rt.guard.approve(acc["approval_id"])).status == "executed"
    assert (await ctx_tool(ctx, "move_task")(FL, "delivered", "sent files"))["state"] == "delivered"
    await ctx_tool(ctx, "add_note")(FL, "client happy")

    pay = await ctx_tool(ctx, "record_payment")(FL, "1500", "usd")  # default fee 10%
    assert pay["status"] == "pending"
    dec = await rt.guard.approve(pay["approval_id"])
    assert dec.status == "executed" and dec.result.data["net"] == "1350.00"
    pnl = rt.ledger.pnl()["by_module"]["services"]["USD"]
    assert (pnl["income"], pnl["spent"], pnl["net"]) == ("1500", "150.00", "1350.00")
    t = await ctx_tool(ctx, "task")(FL)
    assert t["state"] == "paid"
    kinds = [h["kind"] for h in t["history"]]
    assert kinds[:2] == ["found", "draft"] and "note" in kinds and kinds[-1] == "payment"
    p = await ctx_tool(ctx, "pipeline")()
    assert p["counts"]["paid"] == 1


async def test_record_payment_validation_and_dry_run(make):
    rt, ctx = make(mode="auto", dry_run=True)
    await ctx_tool(ctx, "fetch_now")()
    assert "error" in await ctx_tool(ctx, "record_payment")(GH, "50", "USD")  # not submitted
    rt2_task = GH
    await ctx_tool(ctx, "save_proposal")(rt2_task, TEXT)
    # can't get to submitted in dry run via submit (simulated); use the manual path instead
    rt.config.dry_run = False
    await _submit(rt, ctx, GH)
    await ctx_tool(ctx, "move_task")(GH, "submitted")
    rt.config.dry_run = True
    assert "error" in await ctx_tool(ctx, "record_payment")(GH, "abc", "USD")
    assert "error" in await ctx_tool(ctx, "record_payment")(GH, "50", "USD", fee="60")
    res = await ctx_tool(ctx, "record_payment")(GH, "50", "USD", fee="0")
    assert res["status"] == "simulated"
    assert rt.ledger.pnl(simulated=True)["total"]["USD"]["income"] == "50"
    assert rt.ledger.pnl()["total"] == {}
    assert (await ctx_tool(ctx, "task")(GH))["state"] == "submitted"


async def test_opportunities_net_of_fees(make):
    rt, ctx = make()
    await ctx_tool(ctx, "fetch_now")()
    ops = await ctx.module.opportunities(ctx)
    by = {o.id: o for o in ops}
    assert FL in by and str(by[FL].expected_profit) == "1350 USD"
    assert by[FL].action == "submit_proposal" and by[FL].params == {"task_id": FL}
    assert by[FL].risk == "high"  # 26 bids
    assert all(o.expected_profit is not None for o in ops)
    assert "flru:5599001" not in by  # blocked
    assert not any(i.startswith("remoteok:") for i in by)  # salaries are not tasks


async def test_github_context_helpers(make, web):
    rt, ctx = make()
    await ctx_tool(ctx, "fetch_now")()
    c = await ctx_tool(ctx, "github_context")(GH)
    assert c["repo"]["clone_url"].endswith(".git") and c["repo"]["license"] == "MIT"
    assert c["attempted_by"] == ["someone"] and c["bounty_amount"] == "50 USD"
    assert [p["number"] for p in c["linked_prs"]] == [2]
    assert str(ctx.data_dir) in c["checkout"]["path"]


async def test_github_context_fills_missing_budget_from_algora_comment(make, web):
    import httpx

    def search(req):
        it = {"number": 1, "title": "parse_duration drops the days unit", "state": "open",
              "html_url": "https://github.com/madin-ll/bounty-pipeline-e2e-verify/issues/1",
              "repository_url": "https://api.github.com/repos/madin-ll/bounty-pipeline-e2e-verify",
              "labels": [{"name": "💎 Bounty"}], "comments": 2, "body": "fix it",
              "created_at": "2026-11-24T13:30:46Z", "user": {"login": "madin-ll"}, "assignees": []}
        return httpx.Response(200, json={"items": [it]})
    web.overrides["api.github.com/search/issues"] = search
    rt, ctx = make()
    await ctx_tool(ctx, "fetch_now")(["github"])
    assert (await ctx_tool(ctx, "task")(GH))["budget"] is None
    await ctx_tool(ctx, "github_context")(GH)
    t = await ctx_tool(ctx, "task")(GH)
    assert t["budget"] == "50 USD" and t["extra"]["amount_from"] == "algora_comment"
    assert t["state"] == "found"


async def test_notify_on_new_good_tasks(make):
    rt, ctx = make(notify_min_score=30)
    await ctx_tool(ctx, "fetch_now")()
    msgs = [m for m, _ in sent_messages(rt) if "New well-scored tasks" in m]
    assert len(msgs) == 1
    await ctx_tool(ctx, "fetch_now")()  # nothing new -> no second notification
    assert len([m for m, _ in sent_messages(rt) if "New well-scored tasks" in m]) == 1
