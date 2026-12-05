"""GitHub issue bounties (official GitHub REST API).

Finds issues via the search API (by default Algora's "💎 Bounty" label and generic `bounty`
labels). Algora (algora.io) bounties live on GitHub issues: its bot comments "💎 $X bounty" and
contributors announce work with an `/attempt #N` comment and claim with `/claim #N` in the PR.
Algora's old public JSON API (console.algora.io tRPC `bounty.list`) now returns nothing, so
GitHub search is the reliable way to list them; the amount is read from labels/title/body and,
on demand, from the Algora bot comment.

Optional token `SERVICES_GITHUB_TOKEN` raises rate limits (search: 10 -> 30 req/min) and is
required to post comments.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from earncore import Money
from earnmod_services.sources.base import SourceAdapter, SourceError, SubmitResult, check
from earnmod_services.task import Task, parse_amount, parse_dt

API = "https://api.github.com"
ALGORA_LABEL = "💎 Bounty"
ALGORA_BOTS = {"algora-pbc[bot]", "algora-pbc"}
DEFAULT_QUERIES = [
    f'label:"{ALGORA_LABEL}" state:open is:issue',
    'label:bounty state:open is:issue no:assignee',
]
_BOUNTY_LINE = re.compile(r"(?i)bounty|reward|prize|payout")


def split_native(native_id: str) -> tuple[str, int]:
    repo, _, num = native_id.rpartition("#")
    if not repo or not num.isdigit():
        raise SourceError(f"not a GitHub issue id: {native_id!r}")
    return repo, int(num)


def bounty_amount(labels: list[str], title: str, body: str) -> tuple[Money | None, str]:
    """Bounty amount and where it was found. Label descriptions are ignored (often a pool)."""
    for name in labels:
        m = parse_amount(name)
        if m:
            return m, "label"
    m = parse_amount(title)
    if m:
        return m, "title"
    for line in (body or "")[:4000].splitlines():
        if _BOUNTY_LINE.search(line):
            m = parse_amount(line)
            if m:
                return m, "body"
    return None, ""


class GitHubAPI:
    """Thin GitHub REST client used by the adapter and the work helpers."""

    def __init__(self, secret, gap_s: float = 0.0):
        self._secret = secret
        self.gap_s = gap_s

    @property
    def has_token(self) -> bool:
        return bool(self._secret("SERVICES_GITHUB_TOKEN"))

    def headers(self) -> dict[str, str]:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        tok = self._secret("SERVICES_GITHUB_TOKEN")
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        return h

    async def get(self, http: httpx.AsyncClient, path: str, **params: Any) -> Any:
        r = await http.get(API + path, params=params or None, headers=self.headers())
        check(r, "github")
        return r.json()

    async def search_issues(self, http: httpx.AsyncClient, q: str, per_page: int) -> list[dict]:
        data = await self.get(http, "/search/issues", q=q, per_page=per_page,
                              sort="created", order="desc")
        return data.get("items", [])

    async def repo(self, http: httpx.AsyncClient, repo: str) -> dict[str, Any]:
        r = await self.get(http, f"/repos/{repo}")
        return {
            "full_name": r.get("full_name"), "description": r.get("description"),
            "language": r.get("language"), "stars": r.get("stargazers_count"),
            "open_issues": r.get("open_issues_count"), "default_branch": r.get("default_branch"),
            "license": (r.get("license") or {}).get("spdx_id"), "archived": r.get("archived"),
            "pushed_at": r.get("pushed_at"), "topics": r.get("topics", []),
            "html_url": r.get("html_url"), "clone_url": r.get("clone_url"),
            "ssh_url": r.get("ssh_url"),
            "contributing_url": f"{r.get('html_url')}/blob/{r.get('default_branch')}/CONTRIBUTING.md",
        }

    async def issue(self, http: httpx.AsyncClient, repo: str, num: int) -> dict[str, Any]:
        return await self.get(http, f"/repos/{repo}/issues/{num}")

    async def comments(self, http: httpx.AsyncClient, repo: str, num: int,
                       limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.get(http, f"/repos/{repo}/issues/{num}/comments", per_page=min(limit, 100))
        return [{"id": c.get("id"), "user": (c.get("user") or {}).get("login"),
                 "created_at": c.get("created_at"), "body": c.get("body") or "",
                 "url": c.get("html_url")} for c in rows[:limit]]

    async def linked_prs(self, http: httpx.AsyncClient, repo: str, num: int) -> list[dict[str, Any]]:
        """Pull requests that reference the issue (timeline cross-references)."""
        events = await self.get(http, f"/repos/{repo}/issues/{num}/timeline", per_page=100)
        out, seen = [], set()
        for e in events:
            if e.get("event") != "cross-referenced":
                continue
            src = (e.get("source") or {}).get("issue") or {}
            if "pull_request" not in src or src.get("html_url") in seen:
                continue
            seen.add(src.get("html_url"))
            out.append({"number": src.get("number"), "title": src.get("title"),
                        "state": src.get("state"), "user": (src.get("user") or {}).get("login"),
                        "merged_at": (src.get("pull_request") or {}).get("merged_at"),
                        "url": src.get("html_url"),
                        "repo": (src.get("repository") or {}).get("full_name")})
        return out

    async def post_comment(self, http: httpx.AsyncClient, repo: str, num: int,
                           body: str) -> dict[str, Any]:
        if not self.has_token:
            raise SourceError("github: SERVICES_GITHUB_TOKEN is not set")
        r = await http.post(f"{API}/repos/{repo}/issues/{num}/comments", json={"body": body},
                            headers=self.headers())
        check(r, "github")
        return r.json()


def algora_amount(comments: list[dict[str, Any]]) -> Money | None:
    """Amount from Algora's bot comment ("## 💎 $250 bounty • org")."""
    for c in comments:
        if c.get("user") in ALGORA_BOTS or "algora" in (c.get("body") or "").lower():
            for line in (c.get("body") or "").splitlines():
                if "bounty" in line.lower():
                    m = parse_amount(line)
                    if m:
                        return m
    return None


class GitHubBountySource(SourceAdapter):
    name = "github"
    official = True
    kind = "api"
    rules = (
        "GitHub Acceptable Use: no spam or bulk/inauthentic comments. Read the repo's CONTRIBUTING.md "
        "and bounty rules first; many projects reject AI-generated drive-by PRs or require "
        "disclosure. On Algora bounties post `/attempt #N` only if you will really do the work "
        "now, and claim with `/claim #N` in the PR body. One attempt per issue, never comment "
        "just to reserve. Payout via Algora/Stripe or the maintainer.")

    def __init__(self, cfg: dict[str, Any], secret):
        super().__init__(cfg, secret)
        self.api = GitHubAPI(secret, float(cfg.get("request_gap_s", 2.0)))

    async def fetch(self, http: httpx.AsyncClient) -> list[Task]:
        queries = self.cfg.get("queries") or DEFAULT_QUERIES
        per_page = int(self.cfg.get("per_page", 50))
        exclude = {r.lower() for r in self.cfg.get("exclude_repos", [])}
        out: dict[str, Task] = {}
        for i, q in enumerate(queries):
            if i and self.api.gap_s:
                await asyncio.sleep(self.api.gap_s)
            for it in await self.api.search_issues(http, q, per_page):
                if "pull_request" in it or it.get("state", "open") != "open":
                    continue
                repo = it["repository_url"].split("/repos/", 1)[1]
                if repo.lower() in exclude:
                    continue
                t = self._task(it, repo)
                out.setdefault(t.id, t)
        return list(out.values())

    def _task(self, it: dict[str, Any], repo: str) -> Task:
        labels = [lb["name"] for lb in it.get("labels", [])]
        body = it.get("body") or ""
        amount, where = bounty_amount(labels, it.get("title", ""), body)
        assignees = [a.get("login") for a in it.get("assignees") or []]
        return Task(
            source=self.name, native_id=f"{repo}#{it['number']}", title=it.get("title", ""),
            description=body, budget=amount, budget_type="fixed" if amount else "unknown",
            url=it.get("html_url", ""),
            skills=[lb for lb in labels if "bounty" not in lb.lower() and not parse_amount(lb)],
            client={"repo": repo, "author": (it.get("user") or {}).get("login"),
                    "author_association": it.get("author_association")},
            posted_at=parse_dt(it.get("created_at")),
            competition=int(it.get("comments") or 0) + (10 * len(assignees)),
            extra={"repo": repo, "number": it["number"], "labels": labels,
                   "algora": ALGORA_LABEL in labels, "amount_from": where,
                   "assignees": assignees, "comments": it.get("comments", 0),
                   "updated_at": it.get("updated_at")})

    # ---- submission -------------------------------------------------------------------
    def can_submit(self, task: dict[str, Any]) -> bool:
        return bool(self.cfg.get("post_comments", True)) and self.api.has_token

    def prepare_text(self, task: dict[str, Any], text: str) -> str:
        num = task["extra"].get("number")
        if (task["extra"].get("algora") and self.cfg.get("algora_attempt", True)
                and "/attempt" not in text):
            text = f"/attempt #{num}\n\n{text}"
        return text

    async def submit(self, http: httpx.AsyncClient, task: dict[str, Any], text: str,
                     proposal: dict[str, Any]) -> SubmitResult:
        repo, num = split_native(task["native_id"])
        c = await self.api.post_comment(http, repo, num, text)
        return SubmitResult("github_comment", ref=str(c.get("id")), url=c.get("html_url"))
