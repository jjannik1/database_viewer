"""SQLite-backed workspace store: recents, saved layouts, query history,
saved queries and connection profiles.

Security: passwords are NEVER written to the workspace DB by default. A
profile stores only non-secret fields; enable the OS keyring (optional
`keyring` package) in the connection dialog to persist a password.
"""
from __future__ import annotations
import json
import sqlite3
import threading
import time
from pathlib import Path

_SECRET_MARKERS = ("password", "passwd", "pwd", "token", "secret", "credential", "api_key", "auth")


def scrub_secrets(obj):
    """Recursively drop dict entries whose key looks like a credential.

    Applied before anything is written to the workspace DB (defence in
    depth: connection passwords are never persisted in plain text — the
    OS keyring is the only store, see ui/connection_dialog.py)."""
    if isinstance(obj, dict):
        return {k: scrub_secrets(v) for k, v in obj.items()
                if not any(m in str(k).lower() for m in _SECRET_MARKERS)}
    if isinstance(obj, (list, tuple)):
        return [scrub_secrets(v) for v in obj]
    return obj


def default_workspace_path() -> Path:
    base = Path.home() / ".local" / "share" / "dbuniverse"
    # Windows-friendly fallback is still valid there; keep one code path.
    base.mkdir(parents=True, exist_ok=True)
    return base / "workspace.db"


class WorkspaceStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_workspace_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Background workers (schema cache on open, profiling) share this
        # connection; an RLock serialises access across threads (§11).
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self):
        c = self._conn
        c.executescript("""
        CREATE TABLE IF NOT EXISTS recent(
          path TEXT PRIMARY KEY, adapter_id TEXT, opened_at REAL);
        CREATE TABLE IF NOT EXISTS layouts(
          name TEXT PRIMARY KEY, schema_key TEXT, positions_json TEXT, updated_at REAL);
        CREATE TABLE IF NOT EXISTS history(
          id INTEGER PRIMARY KEY AUTOINCREMENT, sql TEXT, dialect TEXT,
          executed_at REAL, ok INTEGER, elapsed_ms INTEGER, note TEXT);
        CREATE TABLE IF NOT EXISTS saved_queries(
          name TEXT PRIMARY KEY, sql TEXT, dialect TEXT, updated_at REAL);
        CREATE TABLE IF NOT EXISTS profiles(
          name TEXT PRIMARY KEY, adapter_id TEXT, kind TEXT, host TEXT, port INTEGER,
          database TEXT, username TEXT, extra_json TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS virtual_rels(
          schema_key TEXT PRIMARY KEY, rels_json TEXT, updated_at REAL);
        CREATE TABLE IF NOT EXISTS schema_cache(
          cache_key TEXT PRIMARY KEY, schema_json TEXT, fingerprint TEXT, cached_at REAL);
        CREATE TABLE IF NOT EXISTS workspaces(
          name TEXT PRIMARY KEY, data_json TEXT, updated_at REAL);
        """)
        c.commit()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    # recents
    def add_recent(self, path: str, adapter_id: str):
        self._conn.execute("INSERT OR REPLACE INTO recent VALUES (?,?,?)",
                           (path, adapter_id, time.time()))
        self._conn.commit()

    def recents(self) -> list[dict]:
        rows = self._conn.execute("SELECT * FROM recent ORDER BY opened_at DESC LIMIT 20").fetchall()
        return [dict(r) for r in rows]

    # layouts
    def save_layout(self, name: str, schema_key: str, positions: dict):
        self._conn.execute("INSERT OR REPLACE INTO layouts VALUES (?,?,?,?)",
                           (name, schema_key, json.dumps({k: list(v) for k, v in positions.items()}), time.time()))
        self._conn.commit()

    def load_layout(self, name: str) -> dict | None:
        r = self._conn.execute("SELECT positions_json FROM layouts WHERE name=?", (name,)).fetchone()
        if not r:
            return None
        return {k: tuple(v) for k, v in json.loads(r[0]).items()}

    def layout_names(self) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT name FROM layouts ORDER BY updated_at DESC")]

    # history
    def add_history(self, sql: str, dialect: str, ok: bool, elapsed_ms: int = 0, note: str = ""):
        self._conn.execute("INSERT INTO history(sql,dialect,executed_at,ok,elapsed_ms,note) VALUES (?,?,?,?,?,?)",
                           (sql, dialect, time.time(), 1 if ok else 0, elapsed_ms, note))
        self._conn.commit()

    def history(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM history ORDER BY executed_at DESC LIMIT ?", (limit,))]

    # saved queries
    def save_query(self, name: str, sql: str, dialect: str):
        self._conn.execute("INSERT OR REPLACE INTO saved_queries VALUES (?,?,?,?)",
                           (name, sql, dialect, time.time()))
        self._conn.commit()

    def saved_queries(self) -> list[dict]:
        return [dict(r) for r in self._conn.execute("SELECT * FROM saved_queries ORDER BY updated_at DESC")]

    # profiles (no passwords persisted here)
    def save_profile(self, name: str, profile: dict):
        self._conn.execute(
            "INSERT OR REPLACE INTO profiles VALUES (?,?,?,?,?,?,?,?)",
            (name, profile.get("adapter_id", ""), profile.get("kind", "remote"),
             profile.get("host", ""), int(profile.get("port") or 0), profile.get("database", ""),
             profile.get("username", ""), json.dumps(scrub_secrets(profile.get("extra", {})))))
        self._conn.commit()

    def profiles(self) -> list[dict]:
        out = []
        for r in self._conn.execute("SELECT * FROM profiles ORDER BY name"):
            d = dict(r)
            d["extra"] = json.loads(d.pop("extra_json") or "{}")
            out.append(d)
        return out

    # virtual relationships (persisted per database source; session-independent)
    def save_virtual_relationships(self, schema_key: str, rels: list[dict]):
        self._conn.execute("INSERT OR REPLACE INTO virtual_rels VALUES (?,?,?)",
                           (schema_key, json.dumps(rels), time.time()))
        self._conn.commit()

    def load_virtual_relationships(self, schema_key: str) -> list[dict]:
        r = self._conn.execute("SELECT rels_json FROM virtual_rels WHERE schema_key=?",
                               (schema_key,)).fetchone()
        return json.loads(r[0]) if r else []

    # per-database accepted / rejected inferred relationship ids
    def _id_list_setting(self, prefix: str, schema_key: str) -> list[str]:
        raw = self.get_setting(f"{prefix}::{schema_key}", "[]")
        try:
            return list(json.loads(raw))
        except Exception:
            return []

    def accepted_inferred(self, schema_key: str) -> list[str]:
        return self._id_list_setting("accepted_inferred", schema_key)

    def rejected_inferred(self, schema_key: str) -> list[str]:
        return self._id_list_setting("rejected_inferred", schema_key)

    def set_accepted_inferred(self, schema_key: str, ids):
        self.set_setting(f"accepted_inferred::{schema_key}", json.dumps(list(ids)))

    def set_rejected_inferred(self, schema_key: str, ids):
        self.set_setting(f"rejected_inferred::{schema_key}", json.dumps(list(ids)))

    # named workspaces: whole-session snapshots (DB + builder state + editors)
    def save_workspace(self, name: str, data: dict):
        self._conn.execute("INSERT OR REPLACE INTO workspaces VALUES (?,?,?)",
                           (name, json.dumps(scrub_secrets(data)), time.time()))
        self._conn.commit()

    def load_workspace(self, name: str) -> dict | None:
        r = self._conn.execute("SELECT data_json FROM workspaces WHERE name=?", (name,)).fetchone()
        return json.loads(r[0]) if r else None

    def workspace_names(self) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT name FROM workspaces ORDER BY updated_at DESC")]

    def delete_workspace(self, name: str):
        self._conn.execute("DELETE FROM workspaces WHERE name=?", (name,))
        self._conn.commit()

    # schema metadata cache (fingerprint = path|mtime|size for files)
    def cache_schema(self, cache_key: str, schema_json: str, fingerprint: str):
        self._conn.execute("INSERT OR REPLACE INTO schema_cache VALUES (?,?,?,?)",
                           (cache_key, schema_json, fingerprint, time.time()))
        self._conn.commit()

    def cached_schema(self, cache_key: str, fingerprint: str) -> str | None:
        r = self._conn.execute("SELECT schema_json, fingerprint FROM schema_cache WHERE cache_key=?",
                               (cache_key,)).fetchone()
        if r and r[1] == fingerprint:
            return r[0]
        return None

    def get_setting(self, key: str, default: str = "") -> str:
        r = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_setting(self, key: str, value: str):
        self._conn.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))
        self._conn.commit()


def _lock_all_public_methods() -> None:
    """Serialise every public store method on the instance RLock so the
    single sqlite3 connection is safe from background worker threads."""
    names = ["close", "add_recent", "recents", "save_layout", "load_layout",
             "layout_names", "add_history", "history", "save_query",
             "saved_queries", "save_profile", "profiles",
             "save_virtual_relationships", "load_virtual_relationships",
             "accepted_inferred", "rejected_inferred", "set_accepted_inferred",
             "set_rejected_inferred", "save_workspace", "load_workspace",
             "workspace_names", "delete_workspace", "cache_schema",
             "cached_schema", "get_setting", "set_setting"]
    for _name in names:
        _orig = getattr(WorkspaceStore, _name)

        def _make(fn):
            def wrapper(self, *a, **k):
                with self._lock:
                    return fn(self, *a, **k)
            wrapper.__name__ = fn.__name__
            wrapper.__doc__ = fn.__doc__
            return wrapper

        setattr(WorkspaceStore, _name, _make(_orig))


_lock_all_public_methods()
