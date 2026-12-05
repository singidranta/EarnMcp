"""FL.ru (Russian freelance board) public RSS feed of new projects.

There is no public API; this reads the site's RSS (https://www.fl.ru/rss/all.xml). Feed-based,
unofficial for automation purposes: proposals are always submitted manually on the site.
"""

from __future__ import annotations

import re
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from defusedxml.ElementTree import fromstring

from earncore import Money
from earnmod_services.sources.base import SourceAdapter, SourceError, check
from earnmod_services.task import Task, parse_dt, strip_html, to_decimal

URL = "https://www.fl.ru/rss/all.xml"
_BUDGET = re.compile(r"\s*\((?:Бюджет:\s*(?P<num>[\d\s ]+)\s*(?P<cur>&#8381;|₽|руб\.?|\$|€|&euro;))?"
                     r"[^)]*\)\s*$")
_CUR = {"&#8381;": "RUB", "₽": "RUB", "руб": "RUB", "руб.": "RUB", "$": "USD", "€": "EUR",
        "&euro;": "EUR"}
_ID = re.compile(r"/projects/(\d+)/")


def parse_title(raw: str) -> tuple[str, Money | None, bool]:
    """'Сделать X (Бюджет: 1 000 &#8381;, для всех)' -> ('Сделать X', 1000 RUB, True)."""
    m = _BUDGET.search(raw)
    if not m or ("Бюджет" not in m.group(0) and "для всех" not in m.group(0)):
        return raw.strip(), None, False
    title = raw[:m.start()].strip()
    money = None
    if m.group("num"):
        amt = to_decimal(re.sub(r"\D", "", m.group("num")))
        if amt:
            money = Money(amount=amt, currency=_CUR.get(m.group("cur"), "RUB"))
    return title, money, "для всех" in m.group(0)


class FLruSource(SourceAdapter):
    name = "flru"
    official = False  # RSS feed, no API; submitting is manual only
    kind = "rss"
    rules = ("FL.ru: no public API, respond on the site yourself (many projects are PRO-only). "
             "No automated responses, no off-platform payment if 'Безопасная сделка' is used. "
             "Refuse fake reviews/'отзывы'/mystery-shopper tasks.")

    async def fetch(self, http: httpx.AsyncClient) -> list[Task]:
        r = await http.get(self.cfg.get("url", URL), headers={"Accept": "application/rss+xml"})
        check(r, "flru")
        try:
            root = fromstring(r.content)
        except Exception as e:  # noqa: BLE001 - defusedxml/expat errors
            raise SourceError(f"flru: bad RSS: {type(e).__name__}") from None
        out = []
        for it in root.iter("item"):
            link = (it.findtext("link") or "").strip()
            m = _ID.search(link)
            if not m:
                continue
            title, budget, for_all = parse_title(it.findtext("title") or "")
            cats = [c.text.strip() for c in it.findall("category") if c.text]
            out.append(Task(
                source=self.name, native_id=m.group(1), title=title,
                description=strip_html(it.findtext("description") or ""),
                budget=budget, budget_type="fixed" if budget else "unknown", url=link,
                skills=[s.strip() for c in cats for s in c.split("/") if s.strip()],
                client={}, posted_at=parse_dt_rfc822(it.findtext("pubDate")),
                extra={"for_all": for_all, "categories": cats}))
        return out


def parse_dt_rfc822(v: Any):
    if not v:
        return None
    try:
        return parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return parse_dt(v)
