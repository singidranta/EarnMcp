"""Price snapshots, floors, history, cross-market spread and deal scanning.

Fair price of a listing = the conservative (lower) of
  - the cheapest OTHER listing right now with the same collection + model on the same market
    (what you could realistically sell at by undercutting it slightly), and
  - the median over the lookback window of per-snapshot floors of the same model, excluding
    the item itself (so a long-standing cheap listing cannot define its own "fair" price).
With no comparable at all an item is skipped: no estimate, no deal.

One snapshot is not evidence: a cheap listing next to the next-cheapest one in a thin book can be
a stale listing or a cheap variant. So every deal carries a `confidence`:
  - medium: both estimates exist, >= min_comparables listings of the model now and the model floor
    was seen in >= min_snapshots distinct snapshots over lookback_hours;
  - high:   medium with twice the snapshots, one more comparable and a stable floor
    (historical floors and next-cheapest-now agree within 25 %);
  - low:    anything less (a single snapshot, only history, few comparables) or a floor that
    jumps around by more than 50 %. Low deals are hidden unless allow_low_confidence=True.

Expected profit = fair * (1 - sell_fee% - royalty%) - price * (1 + buy_fee%).
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any, Callable

from earnmod_telegram_nft.markets.base import Listing, norm_name
from earnmod_telegram_nft.util import dec, fmt, median

SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:listings} (
    ts INTEGER NOT NULL, market TEXT NOT NULL, collection TEXT NOT NULL, coll_key TEXT NOT NULL,
    item_key TEXT NOT NULL, item_id TEXT NOT NULL, num INTEGER, model TEXT, backdrop TEXT,
    symbol TEXT, price TEXT NOT NULL, currency TEXT NOT NULL, seller TEXT);
CREATE INDEX IF NOT EXISTS {t:listings}_coll_ts ON {t:listings}(coll_key, ts);
CREATE INDEX IF NOT EXISTS {t:listings}_ts ON {t:listings}(ts);
CREATE TABLE IF NOT EXISTS {t:positions} (
    item_key TEXT NOT NULL, market TEXT NOT NULL, item_id TEXT NOT NULL, collection TEXT,
    model TEXT, cost TEXT NOT NULL, currency TEXT NOT NULL, ts INTEGER NOT NULL,
    simulated INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'held',
    list_price TEXT, list_market TEXT,
    PRIMARY KEY (item_key, simulated));
"""

DEFAULT_FEES: dict[str, dict[str, Decimal]] = {
    # percent; sell_pct = what the market keeps from the seller, royalty_pct = creator royalty
    "telegram": {"buy_pct": Decimal(0), "sell_pct": Decimal(20), "royalty_pct": Decimal(0)},
    "portals": {"buy_pct": Decimal(0), "sell_pct": Decimal(5), "royalty_pct": Decimal(0)},
    "getgems": {"buy_pct": Decimal(0), "sell_pct": Decimal(5), "royalty_pct": Decimal(5)},
    "tonnel": {"buy_pct": Decimal(0), "sell_pct": Decimal(6), "royalty_pct": Decimal(0)},
    "mrkt": {"buy_pct": Decimal(0), "sell_pct": Decimal(5), "royalty_pct": Decimal(0)},
}


@dataclass
class Fees:
    table: dict[str, dict[str, Decimal]]

    @staticmethod
    def from_config(raw: dict[str, Any] | None) -> "Fees":
        t = {m: dict(v) for m, v in DEFAULT_FEES.items()}
        for market, vals in (raw or {}).items():
            t.setdefault(market, {"buy_pct": Decimal(0), "sell_pct": Decimal(5), "royalty_pct": Decimal(0)})
            for k, v in (vals or {}).items():
                t[market][k] = dec(v)
        return Fees(t)

    def get(self, market: str) -> dict[str, Decimal]:
        return self.table.get(market) or {"buy_pct": Decimal(0), "sell_pct": Decimal(5),
                                          "royalty_pct": Decimal(0)}

    def net_sell(self, market: str, price: Decimal) -> Decimal:
        f = self.get(market)
        return price * (1 - (f["sell_pct"] + f["royalty_pct"]) / 100)

    def gross_buy(self, market: str, price: Decimal) -> Decimal:
        return price * (1 + self.get(market)["buy_pct"] / 100)

    def as_dict(self) -> dict[str, dict[str, str]]:
        return {m: {k: fmt(v) or "0" for k, v in f.items()} for m, f in self.table.items()}


def q(d: Decimal, cur: str) -> Decimal:
    return d.quantize(Decimal(1) if cur == "STARS" else Decimal("0.0001"), rounding=ROUND_DOWN)


class PriceStore:
    def __init__(self, store: Any):
        self.s = store
        self.s.migrate(SCHEMA)

    # snapshots ----------------------------------------------------------------
    def record(self, listings: list[Listing], ts: int | None = None) -> int:
        """Store one snapshot. Telegram listings that also carry a TON price get a TON row too,
        so they compare with TON markets."""
        ts = int(ts if ts is not None else time.time())
        rows = []
        for lst in listings:
            prices = [(lst.price, lst.currency)]
            p_ton = lst.extra.get("price_ton")
            if lst.currency != "TON" and p_ton:
                prices.append((dec(p_ton), "TON"))
            for price, cur in prices:
                rows.append((ts, lst.market, lst.collection, norm_name(lst.collection), lst.key,
                             lst.item_id, lst.num, lst.model, lst.backdrop, lst.symbol,
                             str(price), cur, lst.seller))
        for r in rows:
            self.s.execute(
                "INSERT INTO {t:listings}(ts,market,collection,coll_key,item_key,item_id,num,model,"
                "backdrop,symbol,price,currency,seller) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
        return len(rows)

    def prune(self, keep_days: int) -> None:
        self.s.execute("DELETE FROM {t:listings} WHERE ts < ?", (int(time.time()) - keep_days * 86400,))

    def latest(self, max_age_s: int, market: str | None = None,
               collection: str | None = None) -> list[dict[str, Any]]:
        """Rows of the most recent snapshot per (market, collection, currency) not older than max_age_s."""
        since = int(time.time()) - max_age_s
        where, args = ["ts >= ?"], [since]
        if market:
            where.append("market = ?")
            args.append(market)
        if collection:
            where.append("coll_key = ?")
            args.append(norm_name(collection))
        w = " AND ".join(where)
        return self.s.query(
            f"SELECT l.* FROM {{t:listings}} l JOIN (SELECT market m, coll_key c, currency cu, "
            f"MAX(ts) mts FROM {{t:listings}} WHERE {w} GROUP BY market, coll_key, currency) x "
            f"ON l.market = x.m AND l.coll_key = x.c AND l.currency = x.cu AND l.ts = x.mts",
            tuple(args))

    def window(self, collection: str, since_ts: int, market: str | None = None,
               currency: str | None = None) -> list[dict[str, Any]]:
        where, args = ["coll_key = ?", "ts >= ?"], [norm_name(collection), since_ts]
        if market:
            where.append("market = ?")
            args.append(market)
        if currency:
            where.append("currency = ?")
            args.append(currency.upper())
        return self.s.query(f"SELECT * FROM {{t:listings}} WHERE {' AND '.join(where)} ORDER BY ts",
                            tuple(args))

    def history(self, collection: str, hours: float, market: str | None = None,
                currency: str | None = None, model: str | None = None, backdrop: str | None = None,
                symbol: str | None = None) -> list[dict[str, Any]]:
        rows = self.window(collection, int(time.time() - hours * 3600), market, currency)
        groups: dict[tuple[int, str, str], list[Decimal]] = defaultdict(list)
        for r in rows:
            if model and norm_name(r["model"] or "") != norm_name(model):
                continue
            if backdrop and norm_name(r["backdrop"] or "") != norm_name(backdrop):
                continue
            if symbol and norm_name(r["symbol"] or "") != norm_name(symbol):
                continue
            groups[(r["ts"], r["market"], r["currency"])].append(dec(r["price"]))
        out = []
        for (ts, mk, cur), prices in sorted(groups.items()):
            out.append({"ts": ts, "market": mk, "currency": cur, "floor": fmt(min(prices)),
                        "median_listed": fmt(median(prices)), "listings_seen": len(prices)})
        return out

    # positions -------------------------------------------------------------------
    def add_position(self, lst: dict[str, Any], cost: Decimal, currency: str, simulated: bool) -> None:
        self.s.execute(
            "INSERT INTO {t:positions}(item_key,market,item_id,collection,model,cost,currency,ts,simulated)"
            " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(item_key, simulated) DO UPDATE SET"
            " market=excluded.market, item_id=excluded.item_id, cost=excluded.cost,"
            " currency=excluded.currency, ts=excluded.ts, status='held', list_price=NULL",
            (lst["key"], lst["market"], lst["item_id"], lst.get("collection"), lst.get("model"),
             str(cost), currency, int(time.time()), int(simulated)))

    def mark_position(self, item_key: str, simulated: bool, status: str,
                      list_price: Decimal | None = None, market: str | None = None) -> None:
        self.s.execute("UPDATE {t:positions} SET status=?, list_price=?, list_market=? "
                       "WHERE item_key=? AND simulated=?",
                       (status, str(list_price) if list_price is not None else None, market,
                        item_key, int(simulated)))

    def positions(self, simulated: bool) -> list[dict[str, Any]]:
        return self.s.query("SELECT * FROM {t:positions} WHERE simulated=? ORDER BY ts DESC",
                            (int(simulated),))


def row_listing(r: dict[str, Any]) -> Listing:
    return Listing(market=r["market"], item_id=r["item_id"], collection=r["collection"],
                   price=dec(r["price"]), currency=r["currency"], num=r["num"], model=r["model"],
                   backdrop=r["backdrop"], symbol=r["symbol"], seller=r["seller"],
                   slug=r["item_key"] if "-" in r["item_key"] and ":" not in r["item_key"] else None)


def _pct(a: Decimal, b: Decimal) -> Decimal:
    return (abs(a - b) / b * 100) if b > 0 else Decimal(0)


def _confidence(others: list[Decimal], per_snap: dict[int, Decimal], hist_floor: Decimal | None,
                min_comparables: int, min_snapshots: int) -> tuple[str, str]:
    """How much the fair price can be trusted, and a one-line reason the LLM can repeat."""
    n_snap, n_cmp = len(per_snap), len(others)
    floors = list(per_snap.values())
    # how much the model floor moved over the window, and how far "now" is from "usually"
    floor_range = _pct(max(floors), min(floors)) if floors else Decimal(0)
    disagree = _pct(others[0], hist_floor) if others and hist_floor else Decimal(0)
    parts = [f"{n_snap} snapshot(s) of the model floor (need {min_snapshots})",
             f"{n_cmp} other listing(s) now (need {min_comparables})"]
    if floors:
        parts.append(f"floor range {floor_range.quantize(Decimal(1))}%")
    if others and hist_floor:
        parts.append(f"next-cheapest vs median floor {disagree.quantize(Decimal(1))}% apart")
    if hist_floor is None or not others or n_snap < max(min_snapshots, 2) or n_cmp < min_comparables:
        level = "low"
    elif n_snap >= 2 * max(min_snapshots, 2) and n_cmp > min_comparables \
            and floor_range <= 25 and disagree <= 25:
        level = "high"
    else:
        level = "medium"
    if level != "low" and (floor_range > 50 or disagree > 50):
        level = "low" if level == "medium" else "medium"
        parts.append("volatile floor: downgraded")
    return level, "; ".join(parts)


def scan(store: PriceStore, fees: Fees, *, max_age_s: int, lookback_hours: float,
         max_price: Decimal | None = None, min_discount_pct: Decimal = Decimal(10),
         currency: str | None = None, market: str | None = None, collection: str | None = None,
         min_comparables: int = 2, min_snapshots: int = 3, allow_low_confidence: bool = False,
         exclude_sellers: set[str] | None = None,
         exclude_keys: set[str] | None = None,
         prefer: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
    """Underpriced listings with honest expected profit after fees, best first.
    `prefer` (e.g. "fits the spending cap"): when the same item is listed on several markets /
    currencies, a listing it accepts wins over a better-ROI one it rejects."""
    rows = store.latest(max_age_s, market, collection)
    if currency:
        rows = [r for r in rows if r["currency"] == currency.upper()]
    by_group: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_group[(r["market"], r["coll_key"], r["currency"], norm_name(r["model"] or ""))].append(r)

    since = int(time.time() - lookback_hours * 3600)
    hist_cache: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    deals = []
    for (mk, coll_key, cur, model_key), group in by_group.items():
        if not model_key:
            continue
        hk = (mk, coll_key, cur)
        if hk not in hist_cache:
            hist_cache[hk] = [h for h in store.window(group[0]["collection"], since, mk, cur)]
        hist = [h for h in hist_cache[hk] if norm_name(h["model"] or "") == model_key]
        for r in group:
            price = dec(r["price"])
            if max_price is not None and price > max_price:
                continue
            if exclude_sellers and r["seller"] and r["seller"] in exclude_sellers:
                continue
            if exclude_keys and r["item_key"] in exclude_keys:
                continue
            others = sorted(dec(o["price"]) for o in group if o["item_key"] != r["item_key"])
            per_snap: dict[int, Decimal] = {}
            for h in hist:
                if h["item_key"] == r["item_key"]:
                    continue
                p = dec(h["price"])
                per_snap[h["ts"]] = min(p, per_snap.get(h["ts"], p))
            hist_floor = median(list(per_snap.values())) if len(per_snap) >= 2 else None
            if len(others) < min_comparables and hist_floor is None:
                continue
            candidates = [c for c in (others[0] if others else None, hist_floor) if c is not None]
            fair = min(candidates)
            if fair <= 0 or price >= fair:
                continue
            confidence, why = _confidence(others, per_snap, hist_floor, min_comparables, min_snapshots)
            if confidence == "low" and not allow_low_confidence:
                continue
            discount = (fair - price) / fair * 100
            if discount < min_discount_pct:
                continue
            cost = fees.gross_buy(mk, price)
            proceeds = fees.net_sell(mk, fair)
            profit = proceeds - cost
            if profit <= 0:
                continue
            lst = row_listing(r)
            deals.append({
                "market": mk, "item_id": r["item_id"], "key": r["item_key"],
                "collection": r["collection"], "num": r["num"], "model": r["model"],
                "backdrop": r["backdrop"], "symbol": r["symbol"], "currency": cur,
                "price": fmt(price), "fair_price": fmt(q(fair, cur)),
                "fair_basis": {"next_cheapest_same_model": fmt(others[0]) if others else None,
                               "median_floor_lookback": fmt(q(hist_floor, cur)) if hist_floor else None,
                               "comparables_now": len(others), "snapshots": len(per_snap)},
                "confidence": confidence, "why": why,
                "discount_pct": fmt(discount.quantize(Decimal("0.1"))),
                "expected_profit": fmt(q(profit, cur)),
                "roi_pct": fmt((profit / cost * 100).quantize(Decimal("0.1"))),
                "fees_assumed": {k: fmt(v) for k, v in fees.get(mk).items()},
                "seen_at": r["ts"], "_listing": lst,
            })
    deals.sort(key=lambda d: dec(d["roi_pct"]), reverse=True)
    # one entry per item (same gift on several markets / currencies -> keep the best)
    if prefer is not None:
        deals.sort(key=lambda d: not prefer(d))  # stable: ROI order kept within each group
    seen, out = set(), []
    for d in deals:
        if d["key"] in seen:
            continue
        seen.add(d["key"])
        out.append(d)
    return out
