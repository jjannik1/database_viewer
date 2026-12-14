"""DuckDB file adapter (native `duckdb` driver; clear error if absent)."""
from __future__ import annotations
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError, column_filter_clause
from core.dialect_manager import quote_ident
from core.models import Column, ForeignKey, Index, Schema, Table


class DuckDBAdapter(BaseAdapter):
    adapter_id = "duckdb"
    display_name = "DuckDB"
    dialect = "duckdb"
    kind = "file"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        try:
            import duckdb
        except ImportError as e:
            raise AdapterError("DuckDB driver is not installed. Run: pip install duckdb") from e
        try:
            self._conn = duckdb.connect(config.path, read_only=config.extra.get("read_only", True))
        except Exception as e:
            raise AdapterError(f"Could not open DuckDB file '{config.path}': {e}") from e

    @classmethod
    def matches_file(cls, head: bytes, path: str) -> bool:
        return len(head) > 12 and head[8:12] == b"DUCK"

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def inspect_schema(self) -> Schema:
        schema = Schema(database_name=self.config.path, dialect="duckdb", source=self.config.path)
        tables = self._conn.execute(
            "SELECT table_name, table_type FROM information_schema.tables ORDER BY table_name").fetchall()
        for name, ttype in tables:
            t = Table(name=name, table_type=ttype)
            cols = self._conn.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_name=? ORDER BY ordinal_position",
                [name]).fetchall()
            pk_cols = set()
            try:
                pk_cols = {r[0] for r in self._conn.execute(
                    "SELECT column_name FROM duckdb_constraints() WHERE table_name=? "
                    "AND constraint_type='PRIMARY KEY'", [name]).fetchall()}
            except Exception:
                pass
            for cn, dt, nullable, default in cols:
                t.columns.append(Column(name=cn, data_type=dt, nullable=(nullable == "YES"),
                                        primary_key=cn in pk_cols,
                                        default=str(default) if default is not None else None))
            try:
                for (idx_name, cols_csv, is_unique) in self._conn.execute(
                        "SELECT index_name, expressions, is_unique FROM duckdb_indexes() "
                        "WHERE table_name=?", [name]).fetchall():
                    t.indexes.append(Index(name=idx_name,
                                           columns=[c.strip().strip('"') for c in cols_csv.split(",")],
                                           unique=bool(is_unique)))
            except Exception:
                pass
            # FKs via information_schema
            try:
                fks = self._conn.execute(
                    "SELECT constraint_name, column_name, referenced_table_name, referenced_column_name "
                    "FROM information_schema.referential_constraints rc "
                    "JOIN information_schema.key_column_usage kcu "
                    "ON rc.constraint_name=kcu.constraint_name "
                    "WHERE rc.constraint_schema='main' AND kcu.table_name=?", [name]).fetchall()
                groups: dict[str, list] = {}
                for cname, col, ref_t, ref_c in fks:
                    groups.setdefault(cname, []).append((col, ref_t, ref_c))
                for cname, parts in groups.items():
                    t.foreign_keys.append(ForeignKey(
                        name=cname, from_table=name, from_columns=[p[0] for p in parts],
                        to_table=parts[0][1], to_columns=[p[2] for p in parts]))
            except Exception:
                pass
            for col in t.columns:
                col.indexed = any(col.name in ix.columns for ix in t.indexes)
            schema.tables.append(t)
        return schema

    supports_column_filter = True

    def fetch_page(self, table, page=1, page_size=100, order_by=None, order_dir="ASC",
                   search="", column_filter=None):
        qt = quote_ident(table, "duckdb")
        probe = self._conn.execute(f"SELECT * FROM {qt} LIMIT 0")
        cols = [d[0] for d in probe.description]
        conds: list[str] = []
        params: list = []
        if search and cols:
            conds.append("(" + " OR ".join(f"CAST({quote_ident(c,'duckdb')} AS VARCHAR) LIKE ?" for c in cols) + ")")
            params += [f"%{search}%"] * len(cols)
        cf_sql, cf_params = column_filter_clause(column_filter, cols,
                                                 lambda c: quote_ident(c, "duckdb"), "?")
        if cf_sql:
            conds.append(cf_sql)  # CAST(... AS TEXT) is valid DuckDB syntax
            params += cf_params
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        total = self._conn.execute(f"SELECT COUNT(*) FROM {qt}{where}", params).fetchone()[0]
        sql = f"SELECT * FROM {qt}{where}"
        if order_by and order_by in cols:
            sql += f" ORDER BY {quote_ident(order_by,'duckdb')} {'DESC' if order_dir.upper()=='DESC' else 'ASC'}"
        sql += " LIMIT ? OFFSET ?"
        rows = self._conn.execute(sql, params + [page_size, max(0, page-1)*page_size]).fetchall()
        return cols, [tuple(r) for r in rows], int(total)

    def execute_query(self, sql, params=()):
        cur = self._conn.execute(sql, list(params)) if params else self._conn.execute(sql)
        if cur.description is None:
            return [], []
        cols = [d[0] for d in cur.description]
        return cols, [tuple(r) for r in cur.fetchmany(10001)]
