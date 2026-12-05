"""SQLite storage. Core tables + a namespaced area per module.

Modules get a `ModuleStore` (ctx.store): tables are auto-prefixed `m_<module>_<name>`,
key-value pairs live under the module's namespace. Modules must not touch core tables.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    module TEXT NOT NULL,
    action TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    category TEXT NOT NULL,
    ref TEXT,
    note TEXT,
    simulated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ledger_module_ts ON ledger(module, ts);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    module TEXT NOT NULL,
    action TEXT NOT NULL,
    params TEXT NOT NULL,
    amount TEXT,
    currency TEXT,
    kind TEXT NOT NULL,
    counterparty TEXT,
    summary TEXT NOT NULL,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    decided_ts TEXT,
    result TEXT
);
CREATE TABLE IF NOT EXISTS actions_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    module TEXT NOT NULL,
    action TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    params TEXT,
    result TEXT
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    module TEXT,
    note TEXT NOT NULL,
    follow_up TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (namespace, key)
);
"""

_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")


class Storage:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.RLock()
        self._conn.executescript(CORE_SCHEMA)

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def executescript(self, sql: str) -> None:
        with self._lock:
            self._conn.executescript(sql)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # key-value ------------------------------------------------------------
    def kv_get(self, namespace: str, key: str, default: Any = None) -> Any:
        rows = self.query("SELECT value FROM kv WHERE namespace=? AND key=?", (namespace, key))
        return json.loads(rows[0]["value"]) if rows else default

    def kv_set(self, namespace: str, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO kv(namespace,key,value) VALUES(?,?,?) "
            "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
            (namespace, key, json.dumps(value, default=str)),
        )

    def kv_delete(self, namespace: str, key: str) -> None:
        self.execute("DELETE FROM kv WHERE namespace=? AND key=?", (namespace, key))

    def for_module(self, module: str) -> "ModuleStore":
        return ModuleStore(self, module)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class ModuleStore:
    """A module's private corner of the database."""

    def __init__(self, storage: Storage, module: str):
        if not _IDENT.match(module):
            raise ValueError(f"bad module name {module!r}")
        self._s = storage
        self.module = module

    def table(self, name: str) -> str:
        """Real table name for the module's logical table `name`. Use it in SQL."""
        if not _IDENT.match(name):
            raise ValueError(f"bad table name {name!r}")
        return f"m_{self.module}_{name}"

    def migrate(self, sql: str) -> None:
        """Run CREATE TABLE/INDEX statements. Write `{t:name}` for module tables."""
        self._s.executescript(self._expand(sql))

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        return self._s.execute(self._expand(sql), params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        return self._s.query(self._expand(sql), params)

    def get(self, key: str, default: Any = None) -> Any:
        return self._s.kv_get(f"m:{self.module}", key, default)

    def set(self, key: str, value: Any) -> None:
        self._s.kv_set(f"m:{self.module}", key, value)

    def delete(self, key: str) -> None:
        self._s.kv_delete(f"m:{self.module}", key)

    def _expand(self, sql: str) -> str:
        return re.sub(r"\{t:([a-z][a-z0-9_]*)\}", lambda m: self.table(m.group(1)), sql)
