"""Persistence of tasks, proposals, pipeline events and submissions in the module's tables."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from earncore import Money
from earnmod_services.task import FOUND, IGNORED, Task, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:tasks} (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    native_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    budget_amount TEXT, budget_currency TEXT, budget_max TEXT,
    budget_type TEXT NOT NULL DEFAULT 'fixed',
    deadline TEXT, deadline_kind TEXT,
    url TEXT NOT NULL DEFAULT '',
    skills TEXT NOT NULL DEFAULT '[]',
    client TEXT NOT NULL DEFAULT '{}',
    posted_at TEXT,
    competition INTEGER,
    extra TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'found',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS {t:tasks}_state ON {t:tasks}(state);
CREATE TABLE IF NOT EXISTS {t:proposals} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    text TEXT NOT NULL,
    bid_amount TEXT, bid_currency TEXT, period_days INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS {t:events} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_state TEXT, to_state TEXT,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS {t:submissions} (
    task_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    source TEXT NOT NULL,
    method TEXT NOT NULL,
    ref TEXT, url TEXT,
    text TEXT NOT NULL
);
"""


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class Repo:
    def __init__(self, store):
        self.s = store
        store.migrate(SCHEMA)

    # ---- tasks ----------------------------------------------------------------------
    def upsert(self, t: Task) -> bool:
        """Insert or refresh a task (state/first_seen kept). True if it is new."""
        now = utcnow().isoformat()
        row = (t.title, t.description,
               f"{t.budget.amount:f}" if t.budget else None, t.budget.currency if t.budget else None,
               f"{t.budget_max:f}" if t.budget_max is not None else None, t.budget_type,
               _iso(t.deadline), t.deadline_kind, t.url, json.dumps(t.skills, ensure_ascii=False),
               json.dumps(t.client, default=str, ensure_ascii=False), _iso(t.posted_at),
               t.competition, json.dumps(t.extra, default=str, ensure_ascii=False))
        exists = self.s.query("SELECT 1 FROM {t:tasks} WHERE id=?", (t.id,))
        if exists:
            self.s.execute(
                "UPDATE {t:tasks} SET title=?,description=?,budget_amount=?,budget_currency=?,"
                "budget_max=?,budget_type=?,deadline=?,deadline_kind=?,url=?,skills=?,client=?,"
                "posted_at=?,competition=?,extra=?,last_seen=? WHERE id=?", (*row, now, t.id))
            return False
        self.s.execute(
            "INSERT INTO {t:tasks}(title,description,budget_amount,budget_currency,budget_max,"
            "budget_type,deadline,deadline_kind,url,skills,client,posted_at,competition,extra,"
            "id,source,native_id,state,first_seen,last_seen,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*row, t.id, t.source, t.native_id, FOUND, now, now, now))
        self.event(t.id, "found", None, FOUND, "")
        return True

    def get(self, task_id: str) -> dict[str, Any] | None:
        rows = self.s.query("SELECT * FROM {t:tasks} WHERE id=?", (task_id,))
        return self._decode(rows[0]) if rows else None

    def list(self, states: tuple[str, ...] | None = None, source: str | None = None,
             text: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:tasks} WHERE 1=1", []
        if states:
            sql += f" AND state IN ({','.join('?' * len(states))})"
            args += list(states)
        if source:
            sql += " AND source=?"
            args.append(source)
        if text:
            sql += " AND (lower(title) LIKE ? OR lower(description) LIKE ? OR lower(skills) LIKE ?)"
            args += [f"%{text.lower()}%"] * 3
        sql += " ORDER BY first_seen DESC LIMIT ?"
        args.append(limit)
        return [self._decode(r) for r in self.s.query(sql, tuple(args))]

    def set_state(self, task_id: str, state: str, note: str = "", kind: str = "move") -> None:
        cur = self.get(task_id)
        self.s.execute("UPDATE {t:tasks} SET state=?, updated_at=? WHERE id=?",
                       (state, utcnow().isoformat(), task_id))
        self.event(task_id, kind, cur["state"] if cur else None, state, note)

    def counts(self) -> dict[str, int]:
        return {r["state"]: r["n"] for r in
                self.s.query("SELECT state, count(*) AS n FROM {t:tasks} GROUP BY state")}

    def prune(self, days: float) -> int:
        """Forget untouched found/ignored tasks not seen for `days`."""
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        cur = self.s.execute(
            "DELETE FROM {t:tasks} WHERE state IN (?,?) AND last_seen < ? AND id NOT IN "
            "(SELECT task_id FROM {t:proposals})", (FOUND, IGNORED, cutoff))
        return cur.rowcount or 0

    @staticmethod
    def _decode(r: dict[str, Any]) -> dict[str, Any]:
        r = dict(r)
        for k, default in (("skills", "[]"), ("client", "{}"), ("extra", "{}")):
            r[k] = json.loads(r.get(k) or default)
        return r

    @staticmethod
    def to_task(r: dict[str, Any]) -> Task:
        budget = (Money(amount=Decimal(r["budget_amount"]), currency=r["budget_currency"])
                  if r.get("budget_amount") else None)
        return Task(source=r["source"], native_id=r["native_id"], title=r["title"],
                    description=r["description"], budget=budget,
                    budget_max=Decimal(r["budget_max"]) if r.get("budget_max") else None,
                    budget_type=r["budget_type"], deadline=_dt(r.get("deadline")),
                    deadline_kind=r.get("deadline_kind"), url=r["url"], skills=r["skills"],
                    client=r["client"], posted_at=_dt(r.get("posted_at")),
                    competition=r.get("competition"), extra=r["extra"])

    # ---- events / notes ----------------------------------------------------------------
    def event(self, task_id: str, kind: str, frm: str | None, to: str | None, note: str) -> None:
        self.s.execute("INSERT INTO {t:events}(task_id,ts,kind,from_state,to_state,note)"
                       " VALUES(?,?,?,?,?,?)", (task_id, utcnow().isoformat(), kind, frm, to, note))

    def events(self, task_id: str) -> list[dict[str, Any]]:
        return self.s.query("SELECT ts,kind,from_state,to_state,note FROM {t:events}"
                            " WHERE task_id=? ORDER BY id", (task_id,))

    # ---- proposals ---------------------------------------------------------------------
    def save_proposal(self, task_id: str, text: str, bid: Money | None,
                      period_days: int | None) -> int:
        cur = self.s.execute(
            "INSERT INTO {t:proposals}(task_id,text,bid_amount,bid_currency,period_days,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (task_id, text, str(bid.amount) if bid else None, bid.currency if bid else None,
             period_days, utcnow().isoformat()))
        return int(cur.lastrowid)

    def proposal_by_id(self, pid: int) -> dict[str, Any] | None:
        rows = self.s.query("SELECT * FROM {t:proposals} WHERE id=?", (pid,))
        return rows[0] if rows else None

    def proposal(self, task_id: str) -> dict[str, Any] | None:
        rows = self.s.query("SELECT * FROM {t:proposals} WHERE task_id=? ORDER BY id DESC LIMIT 1",
                            (task_id,))
        return rows[0] if rows else None

    # ---- submissions (one per task, ever) ----------------------------------------------
    def submission(self, task_id: str) -> dict[str, Any] | None:
        rows = self.s.query("SELECT * FROM {t:submissions} WHERE task_id=?", (task_id,))
        return rows[0] if rows else None

    def record_submission(self, task_id: str, source: str, method: str, ref: str | None,
                          url: str | None, text: str) -> None:
        self.s.execute("INSERT INTO {t:submissions}(task_id,ts,source,method,ref,url,text)"
                       " VALUES(?,?,?,?,?,?,?)",
                       (task_id, utcnow().isoformat(), source, method, ref, url, text))

    def submissions_since(self, since: datetime, source: str | None = None,
                          api_only: bool = False) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:submissions} WHERE ts >= ?", [since.isoformat()]
        if source:
            sql += " AND source=?"
            args.append(source)
        if api_only:
            sql += " AND method != 'manual'"
        return self.s.query(sql + " ORDER BY ts", tuple(args))
