"""Freelancer.com (official REST API, https://developers.freelancer.com).

Listing active projects is public (no token). Placing a bid needs an OAuth token with the
`basic` + `advanced` scopes in `SERVICES_FREELANCER_TOKEN` (header `freelancer-oauth-v1`).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx

from earncore import Money
from earnmod_services.sources.base import SourceAdapter, SourceError, SubmitResult, check
from earnmod_services.task import Task, parse_dt, to_decimal

API = "https://www.freelancer.com/api"
SITE = "https://www.freelancer.com/projects/"


class FreelancerSource(SourceAdapter):
    name = "freelancer"
    official = True
    kind = "api"
    rules = (
        "Freelancer.com: one genuine, project-specific bid per project from your own verified "
        "account; no copy-paste spam, no off-site contact/payment before award, bids count against "
        "your membership quota. API use is allowed under the Freelancer developer terms. Disclose AI "
        "assistance honestly if asked; you are responsible for the delivered work. Fees: 10% or "
        "$5 (whichever is greater) on fixed projects.")

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        tok = self._secret("SERVICES_FREELANCER_TOKEN")
        if tok:
            h["freelancer-oauth-v1"] = tok
        return h

    async def fetch(self, http: httpx.AsyncClient) -> list[Task]:
        queries = self.cfg.get("queries") or ["python", "data", "translation", "writing"]
        types = self.cfg.get("project_types", ["fixed"])
        gap = float(self.cfg.get("request_gap_s", 1.0))
        out: dict[str, Task] = {}
        for i, q in enumerate(queries):
            if i and gap:
                await asyncio.sleep(gap)
            params: list[tuple[str, Any]] = [
                ("query", q), ("limit", int(self.cfg.get("limit", 50))), ("job_details", "true"),
                ("full_description", "true"), ("compact", "true")]
            params += [("project_types[]", t) for t in types]
            r = await http.get(f"{API}/projects/0.1/projects/active/", params=params,
                               headers={"Accept": "application/json"})
            check(r, "freelancer")
            data = r.json()
            if data.get("status") != "success":
                raise SourceError(f"freelancer: {data.get('message') or data.get('status')}")
            for p in data.get("result", {}).get("projects", []):
                if p.get("nonpublic") or p.get("deleted") or p.get("frontend_project_status", "open") != "open":
                    continue
                t = self._task(p)
                out.setdefault(t.id, t)
        return list(out.values())

    def _task(self, p: dict[str, Any]) -> Task:
        cur = (p.get("currency") or {}).get("code") or "USD"
        b = p.get("budget") or {}
        lo, hi = to_decimal(b.get("minimum")), to_decimal(b.get("maximum"))
        budget = Money(amount=lo, currency=cur) if lo else (Money(amount=hi, currency=cur) if hi else None)
        posted = parse_dt(p.get("time_submitted") or p.get("submitdate"))
        closes = posted + timedelta(days=int(p["bidperiod"])) if posted and p.get("bidperiod") else None
        stats = p.get("bid_stats") or {}
        upgrades = p.get("upgrades") or {}
        country = ((p.get("location") or {}).get("country") or {}).get("name")
        return Task(
            source=self.name, native_id=str(p["id"]), title=p.get("title", ""),
            description=p.get("description") or p.get("preview_description") or "",
            budget=budget, budget_max=hi, budget_type=p.get("type") or "fixed",
            deadline=closes, deadline_kind="bidding_closes" if closes else None,
            url=SITE + p["seo_url"] if p.get("seo_url") else f"{SITE}{p['id']}",
            skills=[j.get("name") for j in p.get("jobs") or [] if j.get("name")],
            client={"owner_id": p.get("owner_id"), "country": country,
                    "language": p.get("language")},
            posted_at=posted, competition=int(stats.get("bid_count") or 0),
            extra={"project_id": p["id"], "bid_avg": stats.get("bid_avg"),
                   "urgent": bool(p.get("urgent") or upgrades.get("urgent")),
                   "featured": bool(p.get("featured")), "nda": bool(upgrades.get("NDA")),
                   "currency_id": (p.get("currency") or {}).get("id")})

    # ---- submission -------------------------------------------------------------------
    def can_submit(self, task: dict[str, Any]) -> bool:
        return bool(self.cfg.get("api_bids", True)) and bool(self._secret("SERVICES_FREELANCER_TOKEN"))

    async def submit(self, http: httpx.AsyncClient, task: dict[str, Any], text: str,
                     proposal: dict[str, Any]) -> SubmitResult:
        if proposal.get("bid_amount") is None or not proposal.get("period_days"):
            raise SourceError("freelancer: the proposal needs bid_amount and period_days")
        r = await http.get(f"{API}/users/0.1/self/", headers=self._headers())
        check(r, "freelancer")
        bidder = r.json().get("result", {}).get("id")
        if not bidder:
            raise SourceError("freelancer: could not resolve own user id (token scope?)")
        body = {"project_id": int(task["native_id"]), "bidder_id": int(bidder),
                "amount": float(proposal["bid_amount"]), "period": int(proposal["period_days"]),
                "milestone_percentage": int(self.cfg.get("milestone_percentage", 100)),
                "description": text}
        r = await http.post(f"{API}/projects/0.1/bids/", json=body, headers=self._headers())
        check(r, "freelancer")
        res = r.json()
        if res.get("status") != "success":
            raise SourceError(f"freelancer: bid rejected: {res.get('message')}")
        bid = res.get("result", {})
        return SubmitResult("freelancer_bid", ref=str(bid.get("id")), url=task["url"],
                            data={"amount": bid.get("amount"), "period": bid.get("period")})
