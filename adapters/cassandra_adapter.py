"""Apache Cassandra adapter — real inspection via system_schema over CQL.

Keyspaces/tables/columns come from `system_schema.tables|columns` (no
information_schema in CQL). Pagination: CQL has no OFFSET, so fetch_page
requests a bounded LIMIT window and slices it in Python (documented).
Requires `pip install cassandra-driver`; a session+cluster may be injected
via config.extra for tests/embeddings.
"""
from __future__ import annotations
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError
from core.models import Column, Schema, Table


def _result_rows(result):
    try:
        cols = list(result.column_names)  # type: ignore[attr-defined]
    except Exception:
        cols = []
    rows = []
    for r in result:
        if isinstance(r, dict):
            if not cols:
                cols = list(r.keys())
            rows.append(tuple(r.get(c) for c in cols))
        else:
            rows.append(tuple(r) if isinstance(r, (list, tuple)) else
                        tuple(getattr(r, c, None) for c in cols))
    return cols, rows


class CassandraAdapter(BaseAdapter):
    adapter_id = "cassandra"
    display_name = "Apache Cassandra (CQL)"
    dialect = "cassandra"
    kind = "remote"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._cluster = config.extra.get("cluster")
        self._session = config.extra.get("session")
        if self._session is None:
            try:
                from cassandra.cluster import Cluster
            except ImportError as e:
                raise AdapterError("Cassandra driver is not installed. "
                                   "Run: pip install cassandra-driver") from e
            try:
                self._cluster = Cluster([config.host], port=config.port or 9042)
                self._session = self._cluster.connect(config.database or None)
            except Exception as e:
                raise AdapterError(f"Cassandra connection failed: {e}") from e

    def close(self):
        try:
            if self._session is not None and hasattr(self._session, "shutdown"):
                self._session.shutdown()
            if self._cluster is not None and hasattr(self._cluster, "shutdown"):
                self._cluster.shutdown()
        except Exception:
            pass

    def _keyspaces(self) -> list[str]:
        if self.config.database:
            return [self.config.database]
        _c, rows = _result_rows(self._session.execute(
            "SELECT keyspace_name FROM system_schema.keyspaces"))
        return [r[0] for r in rows]

    def inspect_schema(self) -> Schema:
        schema = Schema(database_name=self.config.database or ", ".join(self._keyspaces()),
                        dialect="cassandra", source=self.config.safe_label())
        for ks in self._keyspaces():
            _c, tables = _result_rows(self._session.execute(
                "SELECT table_name FROM system_schema.tables WHERE keyspace_name=%s", (ks,)))
            for (tname,) in tables:
                t = Table(name=f"{ks}.{tname}")
                _c2, cols = _result_rows(self._session.execute(
                    "SELECT column_name, kind, type FROM system_schema.columns "
                    "WHERE keyspace_name=%s AND table_name=%s", (ks, tname)))
                for cname, kind, ctype in cols:
                    t.columns.append(Column(
                        name=cname, data_type=str(ctype).upper(),
                        nullable=kind not in ("partition_key", "clustering"),
                        primary_key=kind in ("partition_key", "clustering")))
                schema.tables.append(t)
        return schema

    def _qualify(self, table: str) -> str:
        if "." in table:
            return table
        ks = self.config.database
        return f"{ks}.{table}" if ks else table

    def fetch_page(self, table, page=1, page_size=100, order_by=None, order_dir="ASC",
                   search="", column_filter=None):  # CQL: per-column filter needs ALLOW FILTERING; search only
        qt = self._qualify(table)
        offset = max(0, page - 1) * page_size
        limit = offset + page_size
        cols, rows = _result_rows(self._session.execute(f"SELECT * FROM {qt} LIMIT {limit}"))
        total = len(rows)
        try:
            _tc, trows = _result_rows(self._session.execute(f"SELECT COUNT(*) FROM {qt}"))
            if trows:
                total = int(trows[0][0])
        except Exception:
            pass
        page_rows = rows[offset:offset + page_size]
        if search:
            needle = search.lower()
            page_rows = [r for r in page_rows
                         if any(needle in str(v).lower() for v in r if v is not None)]
        return cols, page_rows, total

    def execute_query(self, sql, params=()):
        try:
            result = self._session.execute(sql, params or None)
        except Exception as e:
            raise AdapterError(f"CQL execution failed: {e}") from e
        cols, rows = _result_rows(result)
        return cols, rows[:10001]
