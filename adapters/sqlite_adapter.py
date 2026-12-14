"""SQLite adapter — real metadata inspection via sqlite3 PRAGMA + sqlite_master.

Opened read-only (URI mode=ro) by default so inspection can never modify the
source file. Write execution only happens through an explicit, user-confirmed
query and only when read_only=False was requested (connection dialog warns).
"""
from __future__ import annotations
import sqlite3
from pathlib import Path
from urllib.parse import quote
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError, column_filter_clause
from core.models import Column, ForeignKey, Index, Schema, Table


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class SQLiteAdapter(BaseAdapter):
    adapter_id = "sqlite"
    display_name = "SQLite"
    dialect = "sqlite"
    kind = "file"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        if not config.path:
            raise AdapterError("SQLite adapter requires a file path.")
        p = Path(config.path)
        if config.path != ":memory:" and not p.exists():
            raise AdapterError(f"File not found: {config.path}")
        read_only = config.extra.get("read_only", True)
        if config.path == ":memory:":
            uri = config.path
        elif read_only:
            uri = f"file:{quote(str(p.resolve()))}?mode=ro"
        else:
            uri = f"file:{quote(str(p.resolve()))}?mode=rw"
        try:
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        except sqlite3.Error as e:
            raise AdapterError(f"Could not open SQLite database '{config.path}': {e}") from e
        self._conn.row_factory = sqlite3.Row

    @classmethod
    def matches_file(cls, head: bytes, path: str) -> bool:
        return head.startswith(b"SQLite format 3\x00")

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    # -- inspection -------------------------------------------------------
    def inspect_schema(self) -> Schema:
        cur = self._conn.cursor()
        schema = Schema(database_name=Path(self.config.path).name or ":memory:",
                        dialect="sqlite", source=self.config.path)
        rows = cur.execute(
            "SELECT name, type, sql FROM sqlite_master "
            "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for r in rows:
            name, ttype = r["name"], r["type"]
            table = Table(name=name, table_type="VIEW" if ttype == "view" else "TABLE")
            cols = cur.execute(f"PRAGMA table_info({_q(name)})").fetchall()
            index_info = self._index_columns(cur, name)
            unique_cols = {c for ix in index_info.values() if ix.unique and len(ix.columns) == 1
                           for c in ix.columns}
            for c in cols:
                col = Column(
                    name=c["name"], data_type=c["type"] or "",
                    nullable=not bool(c["notnull"]), primary_key=bool(c["pk"]),
                    unique=c["name"] in unique_cols,
                    default=c["dflt_value"],
                    indexed=any(c["name"] in ix.columns for ix in index_info.values()))
                table.columns.append(col)
            table.indexes = list(index_info.values())
            # foreign keys (group composite FKs by id)
            groups: dict[int, list] = {}
            for fk in cur.execute(f"PRAGMA foreign_key_list({_q(name)})").fetchall():
                groups.setdefault(fk["id"], []).append(fk)
            for gid, parts in groups.items():
                parts.sort(key=lambda x: x["seq"])
                table.foreign_keys.append(ForeignKey(
                    name=f"fk_{name}_{gid}",
                    from_table=name, from_columns=[p["from"] for p in parts],
                    to_table=parts[0]["table"], to_columns=[p["to"] for p in parts],
                    on_delete=parts[0]["on_delete"] or "", on_update=parts[0]["on_update"] or ""))
            schema.tables.append(table)
        return schema

    def _index_columns(self, cur, table: str) -> dict[str, Index]:
        out: dict[str, Index] = {}
        for ix in cur.execute(f"PRAGMA index_list({_q(table)})").fetchall():
            origin = ix["origin"] if "origin" in ix.keys() else ""
            cols = [r["name"] for r in
                    cur.execute(f"PRAGMA index_info({_q(ix['name'])})").fetchall()]
            out[ix["name"]] = Index(name=ix["name"], columns=cols,
                                    unique=bool(ix["unique"]) and origin != "pk")
        return out

    # -- data access ------------------------------------------------------
    def _count(self, table: str, search: str, cur) -> int:
        if not search:
            return cur.execute(f"SELECT COUNT(*) FROM {_q(table)}").fetchone()[0]
        cols = [r["name"] for r in cur.execute(f"PRAGMA table_info({_q(table)})").fetchall()]
        where = " OR ".join(f"CAST({_q(c)} AS TEXT) LIKE ?" for c in cols)
        pat = f"%{search}%"
        return cur.execute(f"SELECT COUNT(*) FROM {_q(table)} WHERE {where}",
                           tuple(pat for _ in cols)).fetchone()[0]

    supports_column_filter = True

    def fetch_page(self, table, page=1, page_size=100, order_by=None,
                   order_dir="ASC", search="", column_filter=None):
        cur = self._conn.cursor()
        cols = [r[1] for r in cur.execute(f"PRAGMA table_info({_q(table)})").fetchall()]
        if not cols:  # view: use cursor description via a probe
            probe = cur.execute(f"SELECT * FROM {_q(table)} LIMIT 0")
            cols = [d[0] for d in probe.description]
        conds: list[str] = []
        params: list = []
        if search and cols:
            conds.append("(" + " OR ".join(f"CAST({_q(c)} AS TEXT) LIKE ?" for c in cols) + ")")
            params += [f"%{search}%"] * len(cols)
        cf_sql, cf_params = column_filter_clause(column_filter, cols, _q, "?")
        if cf_sql:
            conds.append(cf_sql)
            params += cf_params
        where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""
        total = cur.execute(f"SELECT COUNT(*) FROM {_q(table)}{where_sql}", params).fetchone()[0]
        sql = f"SELECT * FROM {_q(table)}{where_sql}"
        if order_by and order_by in cols:
            sql += f" ORDER BY {_q(order_by)} {'DESC' if order_dir.upper()=='DESC' else 'ASC'}"
        offset = max(0, page - 1) * page_size
        sql += " LIMIT ? OFFSET ?"
        params += [page_size, offset]
        rows = [tuple(r) for r in cur.execute(sql, params).fetchall()]
        return cols, rows, total

    def execute_query(self, sql, params=()):
        cur = self._conn.cursor()
        try:
            cur.execute(sql, params)
            if cur.description is None:
                self._conn.commit()
                return [], []
            cols = [d[0] for d in cur.description]
            rows = [tuple(r) for r in cur.fetchmany(10001)]
            return cols, rows
        except sqlite3.Error as e:
            self._conn.rollback()
            raise AdapterError(str(e)) from e
