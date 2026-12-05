"""Remote OK (public JSON feed https://remoteok.com/api).

These are remote *jobs* (contracts / employment), not one-off tasks, so the source is off by
default. Terms of the feed: mention Remote OK as the source and link back to the job URL.
"""

from __future__ import annotations

from typing import Any

import httpx

from earncore import Money
from earnmod_services.sources.base import SourceAdapter, check
from earnmod_services.task import Task, parse_dt, strip_html, to_decimal

URL = "https://remoteok.com/api"


class RemoteOKSource(SourceAdapter):
    name = "remoteok"
    official = True
    kind = "api"
    rules = ("Remote OK API terms: credit 'Remote OK' and link back to the job URL. Apply on the "
             "employer's page yourself; applications are personal, no automated applying.")

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", False))

    async def fetch(self, http: httpx.AsyncClient) -> list[Task]:
        r = await http.get(URL, headers={"Accept": "application/json"})
        check(r, "remoteok")
        want = {t.lower() for t in self.cfg.get("tags", [])}
        out = []
        for j in r.json():
            if not isinstance(j, dict) or "id" not in j or "position" not in j:
                continue  # first element is the legal notice
            tags = [str(t) for t in j.get("tags") or []] if isinstance(j.get("tags"), list) else []
            if want and not want & {t.lower() for t in tags}:
                continue
            lo, hi = to_decimal(j.get("salary_min")), to_decimal(j.get("salary_max"))
            out.append(Task(
                source=self.name, native_id=str(j["id"]), title=j.get("position", ""),
                description=strip_html(j.get("description", "")),
                budget=Money(amount=lo, currency="USD") if lo else None,
                budget_max=hi or None, budget_type="salary_yearly" if lo else "unknown",
                url=j.get("url") or j.get("apply_url") or "", skills=tags,
                client={"company": j.get("company"), "location": j.get("location"),
                        "attribution": "Remote OK"},
                posted_at=parse_dt(j.get("epoch") or j.get("date")),
                extra={"apply_url": j.get("apply_url")}))
        return out
