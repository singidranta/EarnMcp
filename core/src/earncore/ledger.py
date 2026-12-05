"""Money accounting. Written only by the guard; read by everyone."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from earncore.models import LedgerEntry
from earncore.storage import Storage


class Ledger:
    def __init__(self, storage: Storage):
        self._s = storage

    def record(self, module: str, action: str, entry: LedgerEntry, simulated: bool) -> None:
        self._s.execute(
            "INSERT INTO ledger(module,action,amount,currency,category,ref,note,simulated)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (module, action, str(entry.amount), entry.currency, entry.category, entry.ref,
             entry.note, int(simulated)),
        )

    def _rows(self, module: str | None, since: str | None, simulated: bool) -> list[dict[str, Any]]:
        sql = "SELECT * FROM ledger WHERE simulated=?"
        params: list[Any] = [int(simulated)]
        if module:
            sql += " AND module=?"
            params.append(module)
        if since:
            sql += " AND ts>=?"
            params.append(since)
        return self._s.query(sql + " ORDER BY id", tuple(params))

    def spent(self, currency: str, module: str | None = None, since: str | None = None,
              simulated: bool = False) -> Decimal:
        """Total outflow (positive number) in `currency`."""
        total = Decimal(0)
        for r in self._rows(module, since, simulated):
            a = Decimal(r["amount"])
            if r["currency"] == currency.upper() and a < 0:
                total += -a
        return total

    def net(self, currency: str, module: str | None = None, simulated: bool = False) -> Decimal:
        return sum((Decimal(r["amount"]) for r in self._rows(module, None, simulated)
                    if r["currency"] == currency.upper()), Decimal(0))

    def spent_today(self, currency: str, module: str | None = None, simulated: bool = False) -> Decimal:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00")
        return self.spent(currency, module, day, simulated)

    def pnl(self, module: str | None = None, since: str | None = None,
            simulated: bool = False) -> dict[str, Any]:
        """{module: {currency: {income, spent, net}}} plus a total per currency."""
        by: dict[str, dict[str, dict[str, Decimal]]] = defaultdict(
            lambda: defaultdict(lambda: {"income": Decimal(0), "spent": Decimal(0), "net": Decimal(0)}))
        total: dict[str, dict[str, Decimal]] = defaultdict(
            lambda: {"income": Decimal(0), "spent": Decimal(0), "net": Decimal(0)})
        for r in self._rows(module, since, simulated):
            a = Decimal(r["amount"])
            for bucket in (by[r["module"]][r["currency"]], total[r["currency"]]):
                bucket["income" if a > 0 else "spent"] += abs(a)
                bucket["net"] += a
        fmt = lambda d: {k: f"{v:f}" for k, v in d.items()}  # noqa: E731
        return {
            "simulated": simulated,
            "by_module": {m: {c: fmt(v) for c, v in cur.items()} for m, cur in by.items()},
            "total": {c: fmt(v) for c, v in total.items()},
        }

    def recent(self, limit: int = 50, module: str | None = None) -> list[dict[str, Any]]:
        if module:
            return self._s.query("SELECT * FROM ledger WHERE module=? ORDER BY id DESC LIMIT ?",
                                 (module, limit))
        return self._s.query("SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (limit,))
