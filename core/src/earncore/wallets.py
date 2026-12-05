"""Wallet / payment account interface. Implementations live in modules.

A wallet reports balances for `earn_status`. Spending from it is NOT done through
this interface: it happens inside money action handlers, behind the guard.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from earncore.models import Money


@runtime_checkable
class Wallet(Protocol):
    name: str  # e.g. "ton:main", "binance:spot", "telegram:stars"

    async def balances(self) -> list[Money]: ...
