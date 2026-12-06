"""No-loss selling math: floors, take-profit targets and the repricing decision.

All prices are per unit of the base asset in the quote currency. `avg_cost` already contains the
buy fees. A sale of `qty` at price P with sell fee f yields `qty * P * (1 - f)`; it is allowed when
that is >= qty * avg_cost * (1 + margin). So

    price(margin) = avg_cost * (1 + margin/100) / (1 - f)

floor  = price(guard margin)   - below it the guard refuses the sale (margin 0 after N days)
target = price(take-profit %)  - where the resting take-profit order sits (>= floor, always)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any

ZERO = Decimal(0)

TP_SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:take_profit} (
    book TEXT NOT NULL, exchange TEXT NOT NULL, symbol TEXT NOT NULL,
    pct TEXT, trail_pct TEXT, order_id TEXT, approval_id TEXT, target TEXT, high TEXT,
    be_blocked_until TEXT, last_action TEXT, last_reason TEXT, updated TEXT,
    PRIMARY KEY (book, exchange, symbol));
"""


def ceil_sig(x: Decimal, digits: int = 10) -> Decimal:
    """Round up to `digits` significant digits (prices are never rounded down)."""
    if x <= 0:
        return x
    exp = x.adjusted() - digits + 1
    return x.quantize(Decimal(1).scaleb(exp), rounding=ROUND_CEILING)


def price_for_margin(avg_cost: Decimal, margin_pct: Decimal, sell_fee: Decimal) -> Decimal:
    if sell_fee >= 1:
        raise ValueError("sell fee must be < 100%")
    return ceil_sig(avg_cost * (1 + margin_pct / 100) / (1 - sell_fee))


def days_between(since: datetime | None, now: datetime | None = None) -> float:
    if since is None:
        return 0.0
    now = now or datetime.now(timezone.utc)
    return (now - since).total_seconds() / 86400


@dataclass
class Plan:
    """What the manager wants for one position."""

    symbol: str
    exchange: str
    qty: Decimal
    avg_cost: Decimal
    floor: Decimal            # lowest price the guard allows right now
    target: Decimal           # base take-profit target (break-even after N days if lowered)
    desired: Decimal | None   # price for the resting order (None: no resting order)
    action: str               # keep | place | replace | exit_now | wait | none
    reason: str = ""
    breakeven: bool = False
    trailing: bool = False
    high: Decimal | None = None
    current: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        f = lambda x: None if x is None else f"{x.normalize():f}"  # noqa: E731
        return {"symbol": self.symbol, "exchange": self.exchange, "qty": f(self.qty),
                "avg_cost": f(self.avg_cost), "floor": f(self.floor), "target": f(self.target),
                "desired_price": f(self.desired), "action": self.action, "reason": self.reason,
                "breakeven_mode": self.breakeven, "trailing": self.trailing, "high": f(self.high),
                "current_order": self.current, "notes": self.notes}


def decide(*, symbol: str, exchange: str, qty: Decimal, avg_cost: Decimal, sell_fee: Decimal,
           tp_pct: Decimal, guard_min_pct: Decimal, days_held: float, breakeven_days: float | None,
           breakeven_allowed: bool, bid: Decimal | None, trail_pct: Decimal, high: Decimal | None,
           current_price: Decimal | None, current_qty: Decimal | None,
           reprice_min_pct: Decimal) -> Plan:
    """Pure decision for one position. Never returns a price below the floor."""
    aged = breakeven_days is not None and days_held >= breakeven_days
    floor_margin = ZERO if aged else guard_min_pct
    floor = price_for_margin(avg_cost, floor_margin, sell_fee)
    be = aged and breakeven_allowed
    margin = ZERO if be else max(tp_pct, guard_min_pct)
    target = max(price_for_margin(avg_cost, margin, sell_fee), floor)
    plan = Plan(symbol, exchange, qty, avg_cost, floor, target, target, "place", breakeven=be,
                trailing=trail_pct > 0)
    if be:
        plan.notes.append(f"held {days_held:.1f} days >= {breakeven_days:g}: target lowered to break-even")
    if tp_pct < guard_min_pct and not be:
        plan.notes.append(f"take-profit {tp_pct}% raised to the guard's min_profit_pct {guard_min_pct}%")

    if trail_pct > 0 and bid is not None:
        hi = max(high or ZERO, bid)
        plan.high = hi
        if hi >= target:  # trailing is active: let profit run, exit on a pull-back
            stop = max(target, hi * (1 - trail_pct / 100))
            if target <= bid <= stop:
                plan.desired, plan.action = max(ceil_sig(bid), floor), "exit_now"
                plan.reason = f"pulled back {trail_pct}% from high {hi:f}: sell now above the target"
                return plan
            if bid > stop:
                plan.desired = max(ceil_sig(hi * (1 + trail_pct / 100)), target)
                plan.reason = f"trailing: price above target, order raised over the high {hi:f}"
            else:
                plan.high = None  # fell back under the target: start over at the plain target
    if plan.desired is not None and plan.desired < floor:  # belt and braces
        plan.desired = floor
    if current_price is not None:
        same_qty = current_qty is not None and abs(current_qty - qty) <= qty * Decimal("1e-6")
        drift = abs(current_price / plan.desired - 1) * 100 if plan.desired else Decimal(100)
        if current_price < floor:
            plan.action, plan.reason = "replace", "resting order is below the floor (cost basis changed)"
        elif not same_qty:
            plan.action, plan.reason = "replace", "position size changed"
        elif drift < reprice_min_pct:
            plan.action, plan.reason = "keep", plan.reason or "order is where it should be"
        else:
            plan.action = "replace"
            plan.reason = plan.reason or ("lower to break-even" if plan.desired < current_price
                                          else "raise target")
    return plan
