"""Watch-list and scheduling logic of the background price collector.

The MCP server usually lives only while a Claude Code session is open (stdio), so the collector
ticks often and decides itself whether a snapshot is due, from the time of the last full
collection stored in the module's key-value store. A restart therefore never re-collects while
the last snapshot is still fresher than `collect_every_s`, and a short session still collects.

Auto watch-list (`watch_auto = true`): Telegram gift collections whose current floor fits the
per-trade budget and that have many listings on resale (liquid), cached in the store and
refreshed rarely (`watch_auto_refresh_s`, default daily). Merged with explicit `watch_collections`.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

from earnmod_telegram_nft.markets.base import norm_name
from earnmod_telegram_nft.util import dec, fmt, median

LAST_KEY = "collector_last"   # {"ts", "rows", "errors", "collections"} of the last full collection
AUTO_KEY = "watch_auto"       # {"ts", "budget", "rate", "items", "explicit_notes"}


def per_trade_budget(cfg: dict[str, Any],
                     room: dict[str, Decimal] | None = None) -> dict[str, Decimal]:
    """Most one trade may cost, per currency: the minimum of `max_price`, this module's
    `limits.per_action`, `watch_auto_budget` and `room` (what the money guard's global +
    module limits allow for one action, from ctx.spend_room) - whichever are set."""
    caps: dict[str, Decimal] = {}
    sources = (cfg.get("max_price") or {}, (cfg.get("limits") or {}).get("per_action") or {},
               cfg.get("watch_auto_budget") or {}, room or {})
    for src in sources:
        for cur, v in src.items():
            cur, v = cur.upper(), dec(v)
            caps[cur] = min(caps[cur], v) if cur in caps else v
    return caps


def stars_per_ton(prices: Any, cfg: dict[str, Any]) -> Decimal | None:
    """Stars per 1 TON: median over recent Telegram listings priced in both currencies,
    else the configured `stars_per_ton`, else None (TON budget then cannot judge Stars floors)."""
    rows = prices.s.query(
        "SELECT a.price AS s, b.price AS t FROM {t:listings} a JOIN {t:listings} b "
        "ON a.item_key = b.item_key AND a.ts = b.ts AND a.market = b.market "
        "WHERE a.market = 'telegram' AND a.currency = 'STARS' AND b.currency = 'TON' "
        "ORDER BY a.ts DESC LIMIT 200")
    ratios = [dec(r["s"]) / dec(r["t"]) for r in rows if dec(r["t"]) > 0]
    m = median(ratios)
    if m:
        return m
    return dec(cfg["stars_per_ton"]) if cfg.get("stars_per_ton") else None


def affordable(floor_stars: Decimal | None, budget: dict[str, Decimal],
               rate: Decimal | None) -> tuple[bool, str]:
    """Is the cheapest item buyable within the per-trade budget in at least one currency?"""
    if floor_stars is None:
        return False, "no floor known"
    if "STARS" in budget and floor_stars <= budget["STARS"]:
        return True, f"floor {fmt(floor_stars)} STARS <= budget {fmt(budget['STARS'])} STARS"
    if "TON" in budget and rate:
        ton = floor_stars / rate
        if ton <= budget["TON"]:
            return True, f"floor ~{fmt(ton.quantize(Decimal('0.01')))} TON <= budget {fmt(budget['TON'])} TON"
    if not budget:
        return False, "no per-trade budget configured (max_price / limits.per_action)"
    parts = [f"{fmt(floor_stars)} STARS"]
    if rate:
        parts.append(f"~{fmt((floor_stars / rate).quantize(Decimal('0.01')))} TON")
    return False, f"floor {' / '.join(parts)} above budget " + \
        ", ".join(f"{fmt(v)} {k}" for k, v in sorted(budget.items()))


def pick_auto(collections: list[dict[str, Any]], budget: dict[str, Decimal], rate: Decimal | None,
              min_listings: int, max_n: int, exclude: set[str]) -> list[dict[str, Any]]:
    """Affordable and liquid collections, most listings first, at most max_n."""
    out = []
    for c in sorted(collections, key=lambda c: -(c.get("on_resale") or 0)):
        name = c.get("collection")
        if not name or norm_name(name) in exclude:
            continue
        n = int(c.get("on_resale") or 0)
        if n < min_listings:
            continue
        floor = dec(c["floor_stars"]) if c.get("floor_stars") is not None else None
        ok, why = affordable(floor, budget, rate)
        if not ok:
            continue
        out.append({"collection": name, "floor_stars": fmt(floor), "on_resale": n,
                    "why": f"{why}; {n} listings on resale"})
        if len(out) >= max_n:
            break
    return out


class WatchList:
    """Explicit + auto watch-list and the persisted collection schedule."""

    def __init__(self, store: Any, prices: Any, gifts: Any, logged_in: Any,
                 spend_room: Any = None):
        self.spend_room = spend_room  # (currency) -> Decimal | None, read-only guard view
        self.store = store
        self.prices = prices
        self.gifts = gifts
        self.logged_in = logged_in  # () -> bool

    # schedule ---------------------------------------------------------------
    def last(self) -> dict[str, Any]:
        return self.store.get(LAST_KEY) or {}

    def last_ts(self) -> int | None:
        ts = self.last().get("ts")
        if ts:
            return int(ts)
        # older installs: no stored time yet, fall back to the newest snapshot in the DB
        rows = self.store.query("SELECT MAX(ts) AS ts FROM {t:listings}")
        return int(rows[0]["ts"]) if rows and rows[0]["ts"] else None

    def due(self, interval_s: int, now: float | None = None) -> tuple[bool, int | None]:
        """(due, age of the last full collection in seconds). 5 % slack so a tick that lands
        a few seconds early does not wait a whole extra tick."""
        last = self.last_ts()
        if last is None:
            return True, None
        age = int((now or time.time()) - last)
        return age >= interval_s * 0.95, age

    def mark(self, state: dict[str, Any]) -> None:
        self.store.set(LAST_KEY, state)

    # watch-list ---------------------------------------------------------------
    async def resolve(self, cfg: dict[str, Any], refresh: bool = False,
                      cached_only: bool = False) -> dict[str, Any]:
        """{"collections": merged list, "explicit": [...], "auto": [{collection, why, ...}], ...}
        cached_only: never call Telegram (for health), use the stored auto-list as is."""
        explicit = [str(c) for c in (cfg.get("watch_collections") or [])]
        out: dict[str, Any] = {"explicit": explicit, "auto_enabled": bool(cfg.get("watch_auto", False))}
        auto: list[dict[str, Any]] = []
        if out["auto_enabled"]:
            cached = (self.store.get(AUTO_KEY) or {}) if cached_only \
                else await self._auto(cfg, explicit, refresh)
            auto = cached.get("items") or []
            out.update(auto_refreshed_at=cached.get("ts"), budget=cached.get("budget"),
                       stars_per_ton=cached.get("rate"))
            if cached.get("explicit_notes"):
                out["explicit_notes"] = cached["explicit_notes"]
            if cached.get("note"):
                out["auto_note"] = cached["note"]
        out["auto"] = auto
        seen: set[str] = set()
        merged = []
        for name in explicit + [a["collection"] for a in auto]:
            k = norm_name(name)
            if k and k not in seen:
                seen.add(k)
                merged.append(name)
        out["collections"] = merged
        return out

    async def _auto(self, cfg: dict[str, Any], explicit: list[str], refresh: bool) -> dict[str, Any]:
        room = {}
        if self.spend_room is not None:
            for cur in ("TON", "STARS"):
                v = self.spend_room(cur)
                if v is not None:
                    room[cur] = v
        budget = per_trade_budget(cfg, room)
        budget_s = {k: fmt(v) for k, v in budget.items()}
        cached = self.store.get(AUTO_KEY) or {}
        max_age = int(cfg.get("watch_auto_refresh_s", 86400))
        fresh = cached.get("ts") and time.time() - int(cached["ts"]) < max_age \
            and cached.get("budget") == budget_s and cached.get("max") == int(cfg.get("watch_auto_max", 8))
        if fresh and not refresh:
            return cached
        if not self.logged_in():
            # cannot read the Telegram catalogue: keep whatever we chose before
            return {**cached, "note": "Telegram not logged in: auto watch-list not refreshed"} if cached \
                else {"note": "Telegram not logged in: auto watch-list unavailable"}
        cols = await self.gifts.collections(only_resale=True)
        rate = stars_per_ton(self.prices, cfg)
        exclude = {norm_name(e) for e in explicit}
        items = pick_auto(cols, budget, rate, int(cfg.get("watch_auto_min_listings", 20)),
                          int(cfg.get("watch_auto_max", 8)), exclude)
        notes = {}
        by_key = {norm_name(c.get("collection") or ""): c for c in cols}
        for e in explicit:
            c = by_key.get(norm_name(e))
            if c is not None:
                ok, why = affordable(dec(c["floor_stars"]) if c.get("floor_stars") is not None else None,
                                     budget, rate)
                if not ok:
                    notes[e] = why
        res = {"ts": int(time.time()), "budget": budget_s, "max": int(cfg.get("watch_auto_max", 8)),
               "rate": fmt(rate.quantize(Decimal("0.01"))) if rate else None, "items": items,
               "explicit_notes": notes}
        self.store.set(AUTO_KEY, res)
        return res
