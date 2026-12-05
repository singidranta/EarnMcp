"""Catalogue: briefs, assets, generation jobs, listings, sales, market research (ctx.store)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:briefs} (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, niche TEXT NOT NULL, brief TEXT NOT NULL,
    kind TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 1, style TEXT, target_price TEXT,
    currency TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS {t:assets} (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, brief_id TEXT,
    kind TEXT NOT NULL, status TEXT NOT NULL, title TEXT, description TEXT,
    tags TEXT NOT NULL DEFAULT '[]', files TEXT NOT NULL DEFAULT '[]',
    previews TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL DEFAULT '{}',
    cost_spent TEXT NOT NULL DEFAULT '0', price TEXT, currency TEXT NOT NULL,
    ai_generated INTEGER NOT NULL DEFAULT 1, simulated INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS {t:jobs} (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    asset_id TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL, request TEXT NOT NULL,
    status TEXT NOT NULL, task_id TEXT, progress INTEGER NOT NULL DEFAULT 0, error TEXT,
    est_cost TEXT, currency TEXT, approval_id TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS {t:jobs}_status ON {t:jobs}(status);
CREATE TABLE IF NOT EXISTS {t:listings} (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, asset_id TEXT NOT NULL,
    marketplace TEXT NOT NULL, external_id TEXT, url TEXT, price TEXT, currency TEXT,
    status TEXT NOT NULL, note TEXT, simulated INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS {t:sales} (
    id TEXT PRIMARY KEY, ts TEXT NOT NULL, asset_id TEXT, listing_id TEXT,
    marketplace TEXT NOT NULL, ref TEXT NOT NULL, gross TEXT NOT NULL, fee TEXT NOT NULL,
    currency TEXT NOT NULL, note TEXT, simulated INTEGER NOT NULL DEFAULT 0,
    UNIQUE(marketplace, ref, simulated));
CREATE TABLE IF NOT EXISTS {t:research} (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, marketplace TEXT NOT NULL,
    query TEXT NOT NULL, paid_listings INTEGER, currency TEXT, p25 TEXT, p50 TEXT, p75 TEXT,
    examples TEXT);
"""

JSON_COLS = {"tags", "files", "previews", "source", "request", "result", "examples"}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    for k in JSON_COLS & row.keys():
        if isinstance(row[k], str):
            row[k] = json.loads(row[k])
    return row


class Catalog:
    def __init__(self, store: Any, data_dir: Path, currency: str = "USD"):
        self.store = store
        self.data_dir = data_dir
        self.currency = currency.upper()
        store.migrate(SCHEMA)

    # paths -----------------------------------------------------------------
    def asset_dir(self, asset_id: str) -> Path:
        d = self.data_dir / "assets" / asset_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def rel(self, asset_id: str, path: Path) -> str:
        return str(Path(path).resolve().relative_to(self.asset_dir(asset_id).resolve()))

    def abs(self, asset_id: str, rel: str) -> Path:
        p = (self.asset_dir(asset_id) / rel).resolve()
        if not p.is_relative_to(self.asset_dir(asset_id).resolve()):
            raise ValueError("path escapes the asset folder")
        return p

    # briefs ----------------------------------------------------------------
    def create_brief(self, niche: str, brief: str, kind: str, count: int, style: str,
                     target_price: str | None, notes: str) -> dict[str, Any]:
        bid = new_id("br")
        self.store.execute(
            "INSERT INTO {t:briefs}(id,created_at,niche,brief,kind,count,style,target_price,currency,notes)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (bid, now(), niche, brief, kind, count, style, target_price, self.currency, notes))
        return self.get_brief(bid)  # type: ignore[return-value]

    def get_brief(self, bid: str) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM {t:briefs} WHERE id=?", (bid,))
        return rows[0] if rows else None

    def list_briefs(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM {t:briefs} ORDER BY created_at DESC LIMIT ?", (limit,))

    # assets ----------------------------------------------------------------
    def create_asset(self, kind: str, title: str = "", brief_id: str | None = None,
                     source: dict[str, Any] | None = None, status: str = "draft",
                     ai_generated: bool = True) -> dict[str, Any]:
        aid = new_id("as")
        t = now()
        self.store.execute(
            "INSERT INTO {t:assets}(id,created_at,updated_at,brief_id,kind,status,title,source,currency,ai_generated)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, t, t, brief_id, kind, status, title, json.dumps(source or {}), self.currency,
             int(ai_generated)))
        self.asset_dir(aid)
        return self.get_asset(aid)  # type: ignore[return-value]

    def get_asset(self, aid: str) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM {t:assets} WHERE id=?", (aid,))
        return _decode(rows[0]) if rows else None

    def update_asset(self, aid: str, **fields: Any) -> None:
        if not fields:
            return
        for k in JSON_COLS & fields.keys():
            fields[k] = json.dumps(fields[k])
        fields["updated_at"] = now()
        cols = ",".join(f"{k}=?" for k in fields)
        self.store.execute(f"UPDATE {{t:assets}} SET {cols} WHERE id=?", (*fields.values(), aid))

    def add_files(self, aid: str, files: list[Path] = (), previews: list[Path] = ()) -> None:
        a = self.get_asset(aid)
        if a is None:
            raise KeyError(aid)
        fl, pv = list(a["files"]), list(a["previews"])
        for p in files:
            r = self.rel(aid, p)
            if r not in fl:
                fl.append(r)
        for p in previews:
            r = self.rel(aid, p)
            if r not in pv:
                pv.append(r)
        self.update_asset(aid, files=fl, previews=pv)

    def add_cost(self, aid: str, amount: Decimal) -> None:
        a = self.get_asset(aid)
        if a is not None:
            self.update_asset(aid, cost_spent=str(Decimal(a["cost_spent"]) + amount))

    def list_assets(self, kind: str = "", status: str = "", brief_id: str = "",
                    limit: int = 50) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:assets} WHERE 1=1", []
        for col, val in (("kind", kind), ("status", status), ("brief_id", brief_id)):
            if val:
                sql += f" AND {col}=?"
                args.append(val)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [_decode(r) for r in self.store.query(sql, tuple(args))]

    # jobs ------------------------------------------------------------------
    def create_job(self, asset_id: str, provider: str, kind: str, request: dict[str, Any],
                   est_cost: Decimal, currency: str) -> dict[str, Any]:
        jid = new_id("job")
        t = now()
        self.store.execute(
            "INSERT INTO {t:jobs}(id,created_at,updated_at,asset_id,provider,kind,request,status,est_cost,currency)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (jid, t, t, asset_id, provider, kind, json.dumps(request), "requested", str(est_cost),
             currency))
        return self.get_job(jid)  # type: ignore[return-value]

    def get_job(self, jid: str) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM {t:jobs} WHERE id=?", (jid,))
        return _decode(rows[0]) if rows else None

    def update_job(self, jid: str, **fields: Any) -> None:
        for k in JSON_COLS & fields.keys():
            fields[k] = json.dumps(fields[k])
        fields["updated_at"] = now()
        cols = ",".join(f"{k}=?" for k in fields)
        self.store.execute(f"UPDATE {{t:jobs}} SET {cols} WHERE id=?", (*fields.values(), jid))

    def list_jobs(self, statuses: tuple[str, ...] = (), asset_id: str = "",
                  limit: int = 100) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:jobs} WHERE 1=1", []
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += list(statuses)
        if asset_id:
            sql += " AND asset_id=?"
            args.append(asset_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [_decode(r) for r in self.store.query(sql, tuple(args))]

    # listings --------------------------------------------------------------
    def add_listing(self, asset_id: str, marketplace: str, external_id: str | None,
                    url: str | None, price: str | None, currency: str, status: str,
                    note: str = "", simulated: bool = False) -> dict[str, Any]:
        lid = new_id("ls")
        self.store.execute(
            "INSERT INTO {t:listings}(id,created_at,asset_id,marketplace,external_id,url,price,currency,status,note,simulated)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (lid, now(), asset_id, marketplace, external_id, url, price, currency, status, note,
             int(simulated)))
        return self.get_listing(lid)  # type: ignore[return-value]

    def get_listing(self, lid: str) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM {t:listings} WHERE id=?", (lid,))
        return rows[0] if rows else None

    def update_listing(self, lid: str, **fields: Any) -> None:
        cols = ",".join(f"{k}=?" for k in fields)
        self.store.execute(f"UPDATE {{t:listings}} SET {cols} WHERE id=?", (*fields.values(), lid))

    def listings(self, asset_id: str = "", marketplace: str = "") -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:listings} WHERE 1=1", []
        if asset_id:
            sql += " AND asset_id=?"
            args.append(asset_id)
        if marketplace:
            sql += " AND marketplace=?"
            args.append(marketplace)
        return self.store.query(sql + " ORDER BY created_at", tuple(args))

    def listing_by_external(self, marketplace: str, external_id: str) -> dict[str, Any] | None:
        rows = self.store.query(
            "SELECT * FROM {t:listings} WHERE marketplace=? AND external_id=? ORDER BY simulated LIMIT 1",
            (marketplace, external_id))
        return rows[0] if rows else None

    # sales -----------------------------------------------------------------
    def sale_exists(self, marketplace: str, ref: str, simulated: bool) -> bool:
        return bool(self.store.query(
            "SELECT 1 FROM {t:sales} WHERE marketplace=? AND ref=? AND simulated=?",
            (marketplace, ref, int(simulated))))

    def add_sale(self, asset_id: str | None, listing_id: str | None, marketplace: str, ref: str,
                 gross: Decimal, fee: Decimal, currency: str, ts: str | None, note: str,
                 simulated: bool) -> str | None:
        if self.sale_exists(marketplace, ref, simulated):
            return None
        sid = new_id("sale")
        self.store.execute(
            "INSERT INTO {t:sales}(id,ts,asset_id,listing_id,marketplace,ref,gross,fee,currency,note,simulated)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (sid, ts or now(), asset_id, listing_id, marketplace, ref, str(gross), str(fee),
             currency, note, int(simulated)))
        return sid

    def sales(self, asset_id: str = "") -> list[dict[str, Any]]:
        if asset_id:
            return self.store.query("SELECT * FROM {t:sales} WHERE asset_id=? ORDER BY ts", (asset_id,))
        return self.store.query("SELECT * FROM {t:sales} ORDER BY ts")

    def asset_pnl(self, asset: dict[str, Any]) -> dict[str, Any]:
        sales = self.sales(asset["id"])
        income: dict[str, Decimal] = {}
        for s in sales:
            income[s["currency"]] = income.get(s["currency"], Decimal(0)) + Decimal(s["gross"]) - Decimal(s["fee"])
        cost = Decimal(asset["cost_spent"])
        net_same = income.get(asset["currency"], Decimal(0)) - cost
        return {"asset_id": asset["id"], "title": asset["title"], "kind": asset["kind"],
                "cost_spent": f"{cost:f}", "currency": asset["currency"], "sales_count": len(sales),
                "net_income": {k: f"{v:f}" for k, v in income.items()},
                "profit": f"{net_same:f}", "simulated": bool(asset["simulated"])}

    # research --------------------------------------------------------------
    def add_research(self, r: dict[str, Any]) -> None:
        p = r.get("price") or {}
        self.store.execute(
            "INSERT INTO {t:research}(ts,marketplace,query,paid_listings,currency,p25,p50,p75,examples)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (now(), r["marketplace"], r["query"], r.get("paid_listings"), r.get("currency"),
             p.get("p25"), p.get("p50"), p.get("p75"), json.dumps(r.get("examples") or [])))

    def latest_research(self, since: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT r.* FROM {t:research} r JOIN (SELECT marketplace, query, MAX(id) id FROM "
               "{t:research} GROUP BY marketplace, query) m ON r.id = m.id")
        args: tuple = ()
        if since:
            sql += " WHERE r.ts >= ?"
            args = (since,)
        return [_decode(r) for r in self.store.query(sql, args)]
