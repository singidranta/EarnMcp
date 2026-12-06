"""Deterministic task scoring (0..100). It is only a pre-filter: Claude reads the full
description of the top tasks and judges fit itself.

Components (max points): budget 35, skills 35, competition 15, freshness 10, deadline 5.
Tasks that hit a `block_keywords` entry (fake reviews, spam, ...) are blocked with score 0,
and so are bot traps: "bounties" set up to catch AI agents (labels like "Bot-Score",
"Sybil", repos named *bot-trap*) or descriptions with hidden text aimed at the model.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from earnmod_services.task import Task, utcnow

# Approximate, only for comparing budgets across currencies. Override in config `fx_to_usd`.
DEFAULT_FX = {"USD": 1, "EUR": 1.08, "GBP": 1.27, "RUB": 0.011, "INR": 0.012, "AUD": 0.66,
              "CAD": 0.73, "NZD": 0.6, "SGD": 0.74, "HKD": 0.13, "PHP": 0.017, "PKR": 0.0036,
              "UAH": 0.024, "KZT": 0.002}
DEFAULT_SKILLS = ["python", "typescript", "javascript", "node.js", "rest api", "bug", "script",
                  "web scraping", "scraper", "parser", "automation", "sql", "csv", "excel",
                  "pandas", "data entry", "data analysis", "data processing", "data cleaning",
                  "translation", "translate", "proofreading", "copywriting", "technical writing",
                  "documentation", "article", "blog post", "telegram bot", "rust", "golang",
                  "react", "fastapi", "django", "unit test", "cli", "regex", "json"]
DEFAULT_AVOID = ["logo", "video editing", "voice over", "phone call", "on-site", "full-time",
                 "3d model", "photoshop", "illustration", "lawyer", "attorney", "legal opinion",
                 "монтаж", "звонок", "юрист"]
# Ethically off-limits: fake reviews/engagement, impersonation, academic cheating, spam.
DEFAULT_BLOCK = ["fake review", "write reviews", "positive reviews", "отзыв", "тайный покупатель",
                 "накрутк", "upvote", "buy followers", "likes and followers", "take my exam",
                 "take my online class", "do my homework", "captcha solving",
                 "account verification"]

# Bounties that exist to catch/benchmark AI agents. Matched on the raw title, description,
# labels and repo; never worth working on (micro "prizes", PRs closed, account flagged).
TRAP_PATTERNS = [r"bot[\s_-]?trap", r"bot[\s_-]?score", r"bot[\s_-]?tier", r"sybil",
                 r"confirmed[\s_-]?ai", r"ai\s+benchmark\s+arena", r"honey[\s_-]?pot",
                 r"agent[\s_-]?trap", r"mandatory\s+comprehension\s+check"]
# CSS that hides text from people but not from a model reading the raw markdown/HTML.
HIDDEN_STYLE = (r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|\"|')|font-size\s*:\s*[01](?:\.\d+)?px|"
                r"display\s*:\s*none|visibility\s*:\s*hidden|left\s*:\s*-\d{3,}px|"
                r"color\s*:\s*(?:white|#fff(?:fff)?|transparent)\b")
_HIDDEN_EL = re.compile(r"<(\w+)[^>]*style\s*=\s*[\"'][^\"']*(?:" + HIDDEN_STYLE + r")[^>]*>.*?</\1\s*>",
                        re.I | re.S)
_COMMENT = re.compile(r"<!--.*?(?:-->|$)", re.S)


def trap_reason(task: Task) -> str | None:
    """Why this task looks like a trap for AI agents (None if it does not)."""
    raw = " ".join([task.title, task.description, " ".join(task.skills),
                    str((task.extra or {}).get("repo", "")),
                    " ".join(str(x) for x in (task.extra or {}).get("labels", []) or [])]).lower()
    for pat in TRAP_PATTERNS:
        m = re.search(pat, raw)
        if m:
            return f"bot trap: '{m.group(0)}'"
    if re.search(HIDDEN_STYLE, task.description, re.I):
        return "hidden text in the description (aimed at AI agents)"
    return None


def clean_description(text: str) -> str:
    """The description as a person sees it: hidden elements and HTML comments removed,
    so text aimed only at the model never reaches it."""
    text = _HIDDEN_EL.sub("", text)
    text = _COMMENT.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


@dataclass
class ScoringConfig:
    skills: list[str] = field(default_factory=lambda: list(DEFAULT_SKILLS))
    avoid: list[str] = field(default_factory=lambda: list(DEFAULT_AVOID))
    block: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCK))
    fx_to_usd: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_FX))
    min_budget_usd: float = 20.0
    target_budget_usd: float = 500.0
    hourly_hours: float = 10.0  # hours assumed for an hourly job
    max_competitors: int = 30
    stale_days: float = 30.0
    min_hours_left: float = 24.0

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "ScoringConfig":
        s = cfg.get("scoring") or {}
        out = cls()
        for k in ("skills", "avoid", "block"):
            key = {"skills": "skills", "avoid": "avoid_keywords", "block": "block_keywords"}[k]
            if key in cfg:
                setattr(out, k, [str(x).lower() for x in cfg[key]])
        if "extra_block_keywords" in cfg:
            out.block += [str(x).lower() for x in cfg["extra_block_keywords"]]
        out.fx_to_usd.update({k.upper(): float(v) for k, v in (cfg.get("fx_to_usd") or {}).items()})
        for k in ("min_budget_usd", "target_budget_usd", "hourly_hours", "max_competitors",
                  "stale_days", "min_hours_left"):
            if k in s:
                setattr(out, k, type(getattr(out, k))(s[k]))
        return out


def to_usd(amount: Decimal, currency: str, fx: dict[str, float]) -> float | None:
    rate = fx.get(currency.upper())
    return float(amount) * rate if rate is not None else None


def _kw_hits(keywords: list[str], text: str) -> list[str]:
    hits = []
    for kw in keywords:
        kw = kw.lower().strip()
        if not kw:
            continue
        # whole words ("go" is not "google", "excel" is not "excellent") with simple English
        # endings; non-Latin keywords match as prefixes ("отзыв" -> "отзывы")
        end = r"(?:s|es|ed|ing)?(?![\w])" if kw.isascii() else ""
        pat = r"(?<![\w])" + re.escape(kw) + end
        if re.search(pat, text):
            hits.append(kw)
    return hits


def budget_usd(task: Task, cfg: ScoringConfig) -> float | None:
    if task.budget is None:
        return None
    usd = to_usd(task.budget.amount, task.budget.currency, cfg.fx_to_usd)
    if usd is None:
        return None
    if task.budget_type == "hourly":
        usd *= cfg.hourly_hours
    elif task.budget_type == "salary_yearly":
        usd /= 12  # a month of work
    return usd


def score_task(task: Task, cfg: ScoringConfig, now: datetime | None = None) -> dict[str, Any]:
    """{"score": float, "blocked": str|None, "parts": {...}, "budget_usd": float|None, ...}"""
    now = now or utcnow()
    text = " ".join([task.title, task.description, " ".join(task.skills)]).lower()
    parts: dict[str, float] = {}
    notes: list[str] = []

    blocked_hits = _kw_hits(cfg.block, text)
    blocked = f"blocked keywords: {', '.join(blocked_hits)}" if blocked_hits else None
    blocked = blocked or trap_reason(task)

    usd = budget_usd(task, cfg)
    if task.budget is None:
        parts["budget"] = 5.0
        notes.append("no budget stated")
    elif usd is None:
        parts["budget"] = 10.0
        notes.append(f"no FX rate for {task.budget.currency}")
    elif usd < cfg.min_budget_usd:
        parts["budget"] = 0.0
        notes.append(f"budget ~${usd:.0f} below min ${cfg.min_budget_usd:.0f}")
    else:
        span = math.log10(cfg.target_budget_usd / cfg.min_budget_usd) or 1.0
        parts["budget"] = round(35 * min(1.0, 0.2 + 0.8 * math.log10(usd / cfg.min_budget_usd) / span), 1)

    # a keyword in the title or the task's skill tags counts fully, in the body only half
    head = " ".join([task.title, " ".join(task.skills)]).lower()
    skill_hits = _kw_hits(cfg.skills, text)
    strong = set(_kw_hits(skill_hits, head))
    points = sum(1.0 if k in strong else 0.5 for k in skill_hits)
    avoid_hits = _kw_hits(cfg.avoid, text)
    parts["skills"] = max(0.0, round(35 * min(1.0, points / 3) - 12 * len(avoid_hits), 1))

    if task.competition is None:
        parts["competition"] = 8.0
    else:
        # goes negative (down to -20) when far more people compete than max_competitors
        parts["competition"] = round(max(-20.0, 15 * (1 - task.competition / cfg.max_competitors)), 1)

    if task.posted_at is None:
        parts["freshness"] = 5.0
    else:
        age_days = max(0.0, (now - task.posted_at).total_seconds() / 86400)
        parts["freshness"] = round(10 * max(0.0, 1 - age_days / cfg.stale_days), 1)

    hours_left = None
    if task.deadline is None:
        parts["deadline"] = 3.0
    else:
        hours_left = (task.deadline - now).total_seconds() / 3600
        if hours_left <= 0:
            parts["deadline"] = 0.0
            blocked = blocked or ("bidding closed" if task.deadline_kind == "bidding_closes"
                                  else "deadline passed")
        elif hours_left < cfg.min_hours_left:
            parts["deadline"] = 0.0
            notes.append(f"only {hours_left:.0f}h left")
        else:
            parts["deadline"] = 5.0

    total = 0.0 if blocked else round(sum(parts.values()), 1)
    return {"score": total, "blocked": blocked, "parts": parts, "budget_usd": usd,
            "below_min_budget": usd is not None and usd < cfg.min_budget_usd,
            "skills_matched": skill_hits, "avoid_matched": avoid_hits,
            "hours_left": round(hours_left, 1) if hours_left is not None else None, "notes": notes}


def risk_of(task: Task, sc: dict[str, Any]) -> str:
    comp = task.competition or 0
    hl = sc.get("hours_left")
    if task.budget is None or comp > 15 or (hl is not None and hl < 48):
        return "high"
    if comp <= 3 and sc["parts"]["skills"] >= 20:
        return "low"
    return "medium"
