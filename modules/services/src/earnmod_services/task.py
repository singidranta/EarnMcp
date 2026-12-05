"""The normalized task every source adapter produces, plus pipeline states and small parsers."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, Field

from earncore import Money

# ---- pipeline ---------------------------------------------------------------------------
FOUND, IGNORED, DRAFTED = "found", "ignored", "drafted"
APPROVAL_PENDING, NEEDS_MANUAL_SUBMIT, SUBMITTED = "approval_pending", "needs_manual_submit", "submitted"
ACCEPTED, DELIVERED, PAID, LOST = "accepted", "delivered", "paid", "lost"

STATES = [FOUND, IGNORED, DRAFTED, APPROVAL_PENDING, NEEDS_MANUAL_SUBMIT, SUBMITTED,
          ACCEPTED, DELIVERED, PAID, LOST]
OPEN_STATES = (FOUND, DRAFTED)  # not yet committed to anything
ACTIVE_STATES = (APPROVAL_PENDING, NEEDS_MANUAL_SUBMIT, SUBMITTED, ACCEPTED, DELIVERED)

# Transitions allowed through the plain `move_task` tool. Commitments (submit, accept) and
# payments only happen through money actions, so they are not reachable from here.
MANUAL_MOVES: dict[str, set[str]] = {
    FOUND: {IGNORED, LOST},
    IGNORED: {FOUND},
    DRAFTED: {FOUND, IGNORED, LOST},
    # the approval was rejected/expired -> back to the draft
    APPROVAL_PENDING: {DRAFTED, LOST},
    # the user pasted the ready text on the platform by hand
    NEEDS_MANUAL_SUBMIT: {SUBMITTED, DRAFTED, LOST},
    SUBMITTED: {LOST},
    ACCEPTED: {DELIVERED, LOST},
    DELIVERED: {ACCEPTED, LOST},  # client asked for changes
    PAID: set(),
    LOST: {FOUND},
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Task(BaseModel):
    """One paid task from any source."""

    source: str
    native_id: str
    title: str
    description: str = ""
    budget: Money | None = None  # conservative: the minimum of a range
    budget_max: Decimal | None = None
    budget_type: str = "fixed"  # fixed | hourly | salary_yearly | unknown
    deadline: datetime | None = None
    deadline_kind: str | None = None  # "delivery" | "bidding_closes"
    url: str = ""
    skills: list[str] = Field(default_factory=list)
    client: dict[str, Any] = Field(default_factory=dict)
    posted_at: datetime | None = None
    competition: int | None = None  # bids / comments / applicants so far
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"{self.source}:{self.native_id}"


# ---- parsers ------------------------------------------------------------------------------
_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₽": "RUB", "&#8381;": "RUB", "руб": "RUB"}
_AMOUNT = re.compile(
    r"(?P<sym>[$€£])\s?(?P<num>\d[\d,]*(?:\.\d+)?)\s?(?P<k>[kK])?(?![\w])"
    r"|(?P<num2>\d[\d,]*(?:\.\d+)?)\s?(?P<code>USD|EUR|USDC|USDT|GBP)\b")


def parse_amount(text: str) -> Money | None:
    """First money amount in `text` like "$50", "$1.5k", "200 USD". None if there is none."""
    m = _AMOUNT.search(text or "")
    if not m:
        return None
    try:
        if m.group("sym"):
            amt = Decimal(m.group("num").replace(",", ""))
            if m.group("k"):
                amt *= 1000
            cur = _SYMBOLS[m.group("sym")]
        else:
            amt = Decimal(m.group("num2").replace(",", ""))
            cur = m.group("code")
            cur = "USD" if cur in ("USDC", "USDT") else cur
    except InvalidOperation:
        return None
    if amt <= 0:
        return None
    return Money(amount=amt, currency=cur)


def to_decimal(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    return Decimal(format(d.normalize(), "f"))  # 75000, not 7.5E+4


_TAG = re.compile(r"<[^>]+>")


def strip_html(text: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", text or "")
    text = html.unescape(_TAG.sub("", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_dt(v: Any) -> datetime | None:
    if v in (None, "", 0):
        return None
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
            return datetime.fromtimestamp(int(v), tz=timezone.utc)
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None
