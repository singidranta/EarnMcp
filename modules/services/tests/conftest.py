"""Fake HTTP for the services module: httpx.MockTransport routing to recorded fixtures.

Fixtures were recorded from the real APIs (trimmed). Timestamps are shifted to "now" on load so
freshness/deadline scoring does not depend on the day the tests run.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from earncore.testing import make_runtime_for_test
from earnmod_services.module import ServicesModule

FIX = Path(__file__).parent / "fixtures"
TOKEN = "ghp_TESTTOKEN_do_not_leak_123456"
FL_TOKEN = "fl_TESTTOKEN_do_not_leak_654321"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def github_search() -> dict[str, Any]:
    d = json.loads((FIX / "github_search.json").read_text())
    now = datetime.now(timezone.utc)
    for i, it in enumerate(d["items"]):
        it["created_at"] = _iso(now - timedelta(hours=2 + i * 24))
    return d


def freelancer_active() -> dict[str, Any]:
    d = json.loads((FIX / "freelancer_active.json").read_text())
    for p in d["result"]["projects"]:
        p["time_submitted"] = p["submitdate"] = int(time.time()) - 3600
    return d


REPO_INFO = {"full_name": "madin-ll/bounty-pipeline-e2e-verify", "description": "demo",
             "language": "Python", "stargazers_count": 3, "open_issues_count": 1,
             "default_branch": "main", "license": {"spdx_id": "MIT"}, "archived": False,
             "pushed_at": "2026-11-24T13:30:46Z", "topics": [],
             "html_url": "https://github.com/madin-ll/bounty-pipeline-e2e-verify",
             "clone_url": "https://github.com/madin-ll/bounty-pipeline-e2e-verify.git",
             "ssh_url": "git@github.com:madin-ll/bounty-pipeline-e2e-verify.git"}
COMMENTS = [
    {"id": 11, "user": {"login": "algora-pbc[bot]"}, "created_at": "2026-11-24T13:31:00Z",
     "body": "## 💎 $50 bounty [• madin-ll](https://algora.io/madin-ll)\n### Steps to solve:\n...",
     "html_url": "https://github.com/x#c11"},
    {"id": 12, "user": {"login": "someone"}, "created_at": "2026-11-24T14:00:00Z",
     "body": "/attempt #1", "html_url": "https://github.com/x#c12"},
]
TIMELINE = [
    {"event": "labeled"},
    {"event": "cross-referenced", "source": {"issue": {
        "number": 2, "title": "fix parse_duration", "state": "open", "user": {"login": "someone"},
        "html_url": "https://github.com/madin-ll/bounty-pipeline-e2e-verify/pull/2",
        "pull_request": {"merged_at": None},
        "repository": {"full_name": "madin-ll/bounty-pipeline-e2e-verify"}}}},
    {"event": "cross-referenced", "source": {"issue": {
        "number": 9, "title": "unrelated issue", "state": "open",
        "html_url": "https://github.com/a/b/issues/9"}}},
]


class FakeWeb:
    """Routes requests to fixtures; records every request; individual routes can be overridden."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.overrides: dict[str, Callable[[httpx.Request], httpx.Response]] = {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        host, path = req.url.host, req.url.path
        for key, fn in self.overrides.items():
            if key in f"{host}{path}":
                return fn(req)
        if host == "api.github.com":
            if path == "/search/issues":
                return httpx.Response(200, json=github_search())
            if path == "/repos/madin-ll/bounty-pipeline-e2e-verify":
                return httpx.Response(200, json=REPO_INFO)
            if path.endswith("/issues/1/comments") and req.method == "GET":
                return httpx.Response(200, json=COMMENTS)
            if path.endswith("/issues/1/comments") and req.method == "POST":
                if req.headers.get("authorization") != f"Bearer {TOKEN}":
                    return httpx.Response(401, json={"message": "Requires authentication"})
                body = json.loads(req.content)["body"]
                return httpx.Response(201, json={"id": 777, "body": body,
                                                 "html_url": "https://github.com/x#issuecomment-777"})
            if path.endswith("/issues/1/timeline"):
                return httpx.Response(200, json=TIMELINE)
            if path.endswith("/issues/1"):
                return httpx.Response(200, json={"number": 1, "state": "open", "title": "t",
                                                 "body": "b", "assignees": [], "labels": [],
                                                 "html_url": "https://github.com/x/1"})
        if host == "www.freelancer.com":
            if path == "/api/projects/0.1/projects/active/":
                return httpx.Response(200, json=freelancer_active())
            if path == "/api/users/0.1/self/":
                if req.headers.get("freelancer-oauth-v1") != FL_TOKEN:
                    return httpx.Response(401, json={"status": "error"})
                return httpx.Response(200, json={"status": "success", "result": {"id": 4242}})
            if path == "/api/projects/0.1/bids/" and req.method == "POST":
                b = json.loads(req.content)
                return httpx.Response(200, json={"status": "success", "result": {
                    "id": 99, "amount": b["amount"], "period": b["period"]}})
        if host == "www.fl.ru":
            return httpx.Response(200, content=(FIX / "flru.xml").read_bytes(),
                                  headers={"content-type": "application/rss+xml"})
        if host == "remoteok.com":
            return httpx.Response(200, content=(FIX / "remoteok.json").read_bytes())
        return httpx.Response(404, text=f"no fixture for {req.method} {req.url}")

    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]


BASE_CFG: dict[str, Any] = {
    "github": {"request_gap_s": 0},
    "freelancer": {"request_gap_s": 0, "queries": ["python"]},
    "remoteok": {"enabled": True},
    "min_minutes_between_submissions": 0,
    "notify_min_score": None,
}


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


@pytest.fixture
def make(tmp_path, web, monkeypatch):
    monkeypatch.delenv("SERVICES_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SERVICES_FREELANCER_TOKEN", raising=False)

    def _make(mode: str = "manual", dry_run: bool = False, **cfg: Any):
        conf = {**BASE_CFG, **cfg}
        rt, ctx = make_runtime_for_test(ServicesModule(transport=httpx.MockTransport(web)),
                                        tmp_path, mode=mode, dry_run=dry_run,
                                        modules={"services": conf})
        return rt, ctx
    return _make
