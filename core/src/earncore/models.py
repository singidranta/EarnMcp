"""Shared types every module speaks."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Mode(StrEnum):
    """How much freedom a module has with money."""

    MANUAL = "manual"  # every money action waits for the user's approval
    LIMITS = "limits"  # auto within per-action / daily limits, approval above
    AUTO = "auto"  # auto within bankroll; only kill-switch and bankroll stop it


class ActionKind(StrEnum):
    PURCHASE = "purchase"  # buying an asset/service on a market
    SALE = "sale"  # listing/selling (usually no outflow, may have fees)
    TRANSFER = "transfer"  # sending funds to an address/account: whitelist only
    FEE = "fee"  # paying for an API, generation, listing fee...
    OTHER = "other"


class Money(BaseModel):
    amount: Decimal
    currency: str  # "TON", "USDT", "STARS", "USD", ...

    @field_validator("currency")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()

    def __str__(self) -> str:
        return f"{self.amount.normalize():f} {self.currency}"


class LedgerEntry(BaseModel):
    """One money movement. amount > 0 = income, < 0 = spending."""

    amount: Decimal
    currency: str
    category: str = "trade"  # trade, fee, income, refund, ...
    ref: str | None = None  # external id: tx hash, order id, item id
    note: str = ""

    @field_validator("currency")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()


class ActionResult(BaseModel):
    """What a money action handler returns. Ledger entries are recorded by the guard."""

    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)
    ledger: list[LedgerEntry] = Field(default_factory=list)
    error: str | None = None
    # False: an empty `ledger` means nothing was spent (e.g. an order that rests unfilled);
    # True (default): an empty `ledger` books -cost automatically
    book_cost: bool = True


class Opportunity(BaseModel):
    """A way to make money a module found. Aggregated by `earn_opportunities`."""

    module: str = ""
    id: str
    title: str
    expected_profit: Money | None = None
    # rough USD value of expected_profit, used only to rank opportunities across currencies
    expected_profit_usd: Decimal | None = None
    cost: Money | None = None
    risk: str = "medium"  # low / medium / high
    expires_at: datetime | None = None
    action: str | None = None  # money action name that would take it
    params: dict[str, Any] = Field(default_factory=dict)
    details: dict[str, Any] = Field(default_factory=dict)
    found_at: datetime = Field(default_factory=utcnow)


USD_LIKE = {"USD", "USDT", "USDC"}


def rank_value(o: "Opportunity") -> float:
    """USD-ish value for sorting; unknown currencies without expected_profit_usd rank last."""
    if o.expected_profit_usd is not None:
        return float(o.expected_profit_usd)
    if o.expected_profit is not None and o.expected_profit.currency in USD_LIKE:
        return float(o.expected_profit.amount)
    return float("-inf")
