"""Pure order-book math: walking levels, depth, spread."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class Walk:
    filled: float        # base amount filled
    cost: float          # quote amount (sum price*size), before fees
    avg_price: float | None
    worst_price: float | None
    complete: bool       # True if the requested size was fully available

    def as_dict(self) -> dict[str, Any]:
        return {"filled": self.filled, "quote": self.cost, "avg_price": self.avg_price,
                "worst_price": self.worst_price, "complete": self.complete}


def walk(levels: list[list[float]], amount: float | None = None, notional: float | None = None,
         limit_price: float | None = None, side: str = "buy") -> Walk:
    """Consume `levels` ([[price, size], ...], best first) until `amount` base or `notional`
    quote is reached, never crossing `limit_price` (buy: price <= limit; sell: price >= limit)."""
    if (amount is None) == (notional is None):
        raise ValueError("give exactly one of amount / notional")
    filled = cost = 0.0
    worst = None
    for lvl in levels:
        px, sz = float(lvl[0]), float(lvl[1])
        if limit_price is not None and ((side == "buy" and px > limit_price) or
                                        (side == "sell" and px < limit_price)):
            break
        if amount is not None:
            take = min(sz, amount - filled)
        else:
            take = min(sz, (notional - cost) / px)
        if take <= 0:
            break
        filled += take
        cost += take * px
        worst = px
        if amount is not None and filled >= amount - 1e-15:
            break
        if notional is not None and cost >= notional * (1 - 1e-12):
            break
    target_done = (filled >= amount - 1e-12) if amount is not None else (cost >= notional * (1 - 1e-9))
    return Walk(filled, cost, cost / filled if filled else None, worst, bool(target_done))


def summary(book: dict[str, Any], depth_pct: float = 1.0) -> dict[str, Any]:
    """Spread and depth within +-depth_pct % of mid."""
    bids, asks = book.get("bids") or [], book.get("asks") or []
    if not bids or not asks:
        return {"error": "empty order book side", "bids": len(bids), "asks": len(asks)}
    bb, ba = float(bids[0][0]), float(asks[0][0])
    mid = (bb + ba) / 2
    lo, hi = mid * (1 - depth_pct / 100), mid * (1 + depth_pct / 100)
    bid_base = sum(float(s) for p, s, *_ in bids if float(p) >= lo)
    bid_quote = sum(float(p) * float(s) for p, s, *_ in bids if float(p) >= lo)
    ask_base = sum(float(s) for p, s, *_ in asks if float(p) <= hi)
    ask_quote = sum(float(p) * float(s) for p, s, *_ in asks if float(p) <= hi)
    tot = bid_quote + ask_quote
    return {
        "best_bid": bb, "best_ask": ba, "mid": mid,
        "spread": ba - bb, "spread_bps": round((ba - bb) / mid * 1e4, 3),
        "depth_pct": depth_pct,
        "bid_depth_base": bid_base, "bid_depth_quote": round(bid_quote, 2),
        "ask_depth_base": ask_base, "ask_depth_quote": round(ask_quote, 2),
        "imbalance": round((bid_quote - ask_quote) / tot, 4) if tot else None,
        "levels_seen": {"bids": len(bids), "asks": len(asks)},
        "depth_truncated": (float(bids[-1][0]) >= lo) or (float(asks[-1][0]) <= hi),
    }
