"""Work done OUTSIDE this module's own API clients, e.g. through the official Gumroad
connector inside the Claude client (create_draft_product, add_file, add_cover,
publish_product, search_products, list_sales).

An MCP server cannot call another MCP server, so Claude does the remote step with the
connector and then tells this module what happened, so the catalogue, ledger and P&L stay
complete. Pure helpers here; the tools are registered from module.py.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from earnmod_creative.marketplaces import Sale, from_minor

GUMROAD_HINT = (
    "No CREATIVE_GUMROAD_TOKEN. If a Gumroad connector is available in this Claude client, "
    "use it: creative_export_zip -> create_draft_product + add_file + add_cover -> confirm "
    "with the user -> publish_product -> creative_register_listing; research via "
    "search_products -> creative_record_research; sales via list_sales -> "
    "creative_record_sales. Otherwise set the token in ~/.earnmcp/.env (picked up live, no restart "
    "needed).")

LISTING_STATUSES = ("draft", "live")


def _num(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, str):
        v = v.strip().lstrip("$€£").replace(",", "")
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def percentile(sorted_vals: list[Decimal], q: float) -> Decimal:
    """Linear-interpolated percentile (same as numpy's default) of an ascending list."""
    if not sorted_vals:
        raise ValueError("empty")
    pos = (len(sorted_vals) - 1) * Decimal(str(q))
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def research_from_listings(query: str, marketplace: str, listings: list[dict[str, Any]],
                           currency: str, total_results: int | None = None) -> dict[str, Any]:
    """Build the same research record market_research stores (supply, p25/p50/p75,
    examples) from listings found elsewhere. Only paid listings in `currency` are counted;
    others are reported as skipped."""
    cur = currency.upper()
    paid: list[tuple[Decimal, dict[str, Any]]] = []
    skipped = {"free": 0, "other_currency": 0, "no_price": 0}
    for it in listings:
        price = _num(it.get("price"))
        if price is None:
            skipped["no_price"] += 1
            continue
        if (str(it.get("currency") or cur)).upper() != cur:
            skipped["other_currency"] += 1
            continue
        if price <= 0:
            skipped["free"] += 1
            continue
        paid.append((price, it))
    prices = sorted(p for p, _ in paid)
    pct = ({k: f"{percentile(prices, q).quantize(Decimal('0.01')).normalize():f}"
            for k, q in (("p25", 0.25), ("p50", 0.5), ("p75", 0.75))} if prices else {})

    def score(x: tuple[Decimal, dict[str, Any]]) -> tuple[Decimal, Decimal]:
        p, it = x
        n = _num(it.get("sales")) or _num(it.get("ratings")) or Decimal(0)
        return (p * n, n)

    examples = [{"name": it.get("title") or it.get("name") or "", "price": f"{p:f}",
                 "url": it.get("url"),
                 **{k: it[k] for k in ("sales", "ratings", "rating") if it.get(k) is not None}}
                for p, it in sorted(paid, key=score, reverse=True)[:5]]
    supply = int(total_results) if total_results is not None else len(paid)
    out: dict[str, Any] = {"marketplace": marketplace, "query": query, "paid_listings": supply,
                           "currency": cur, "price": pct, "examples": examples,
                           "source": "provided listings", "sample_size": len(paid),
                           "skipped": skipped}
    if total_results is None:
        out["warning"] = ("supply = paid listings you passed; if search_products returned only "
                          "a page of results, pass total_results for an honest supply count")
    if not prices:
        out["warning"] = f"no paid {cur} listings in the input: nothing to compute percentiles from"
    return out


def sale_from_dict(s: dict[str, Any], default_currency: str) -> Sale | None:
    """Normalise a sale reported by a connector (e.g. Gumroad list_sales).
    Amounts: `amount`/`fee` in major units, or `amount_cents`/`fee_cents` in minor units.
    Returns None for refunded/chargebacked/zero sales."""
    if s.get("refunded") or s.get("chargebacked"):
        return None
    cur = str(s.get("currency") or default_currency).upper()
    ref = s.get("ref") or s.get("id") or s.get("sale_id")
    if not ref:
        raise ValueError("every sale needs `ref` (the marketplace sale/order id)")
    if s.get("amount_cents") is not None:
        gross = from_minor(s["amount_cents"], cur)
    else:
        gross = _num(s.get("amount"))
    if s.get("fee_cents") is not None:
        fee = from_minor(s["fee_cents"], cur)
    else:
        fee = _num(s.get("fee")) or Decimal(0)
    if gross is None:
        raise ValueError(f"sale {ref}: `amount` (major units) or `amount_cents` required")
    if gross <= 0:
        return None
    if fee < 0:
        raise ValueError(f"sale {ref}: fee must be >= 0")
    return Sale(ref=str(ref), external_product_id=str(s.get("product_id") or ""), gross=gross,
                fee=fee, currency=cur, ts=str(s.get("ts") or s.get("created_at") or ""),
                product_name=str(s.get("product_name") or ""))
