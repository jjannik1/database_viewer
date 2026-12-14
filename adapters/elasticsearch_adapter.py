"""Elasticsearch adapter — real inspection via the official client.

Indices become tables; flattened mapping fields become columns. Requires
`pip install elasticsearch`; without it a clear AdapterError is raised.
A client object may be injected via config.extra["client"] (used by tests
and embeddings) — all calls still go through the real client API surface
(indices.get_mapping / search / count).
"""
from __future__ import annotations
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError
from core.models import Column, Schema, Table

_TYPE_MAP = {"keyword": "VARCHAR", "text": "TEXT", "long": "INTEGER", "integer": "INTEGER",
             "short": "INTEGER", "byte": "INTEGER", "float": "DOUBLE", "double": "DOUBLE",
             "boolean": "BOOLEAN", "date": "DATETIME", "object": "DOCUMENT", "nested": "DOCUMENT"}


def _flatten(props: dict, prefix: str = "") -> list[tuple[str, str]]:
    out = []
    for name, spec in (props or {}).items():
        path = f"{prefix}{name}"
        typ = (spec or {}).get("type", "object")
        if typ in ("object", "nested") and "properties" in (spec or {}):
            out += _flatten(spec["properties"], path + ".")
        else:
            out.append((path, _TYPE_MAP.get(typ, typ.upper())))
    return out


class ElasticsearchAdapter(BaseAdapter):
    adapter_id = "elasticsearch"
    display_name = "Elasticsearch"
    dialect = "elasticsearch"
    kind = "remote"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._client = config.extra.get("client")
        if self._client is None:
            try:
                from elasticsearch import Elasticsearch
            except ImportError as e:
                raise AdapterError("Elasticsearch driver is not installed. "
                                   "Run: pip install elasticsearch") from e
            hosts = config.extra.get("url") or f"http://{config.host}:{config.port or 9200}"
            kwargs = {}
            if config.username:
                kwargs["basic_auth"] = (config.username, config.password)
            if config.extra.get("verify_certs") is not None:
                kwargs["verify_certs"] = config.extra["verify_certs"]
            try:
                self._client = Elasticsearch(hosts, **kwargs)
            except Exception as e:
                raise AdapterError(f"Elasticsearch client creation failed: {e}") from e
        self._schema_cache: dict[str, list[str]] = {}

    def close(self):
        try:
            if hasattr(self._client, "close"):
                self._client.close()
        except Exception:
            pass

    def inspect_schema(self) -> Schema:
        schema = Schema(database_name=self.config.host or "elasticsearch",
                        dialect="elasticsearch", source=self.config.safe_label())
        try:
            mapping = self._client.indices.get_mapping(index="*")
        except Exception as e:
            raise AdapterError(f"Elasticsearch inspection failed: {e}") from e
        for index_name, body in (mapping or {}).items():
            if index_name.startswith("."):
                continue  # system indices (.kibana, .security, ...)
            props = (((body or {}).get("mappings") or {}).get("properties")) or {}
            t = Table(name=index_name)
            for col_name, dt in _flatten(props):
                t.columns.append(Column(name=col_name, data_type=dt))
            self._schema_cache[index_name] = [c.name for c in t.columns]
            schema.tables.append(t)
        return schema

    supports_column_filter = True

    def fetch_page(self, table, page=1, page_size=100, order_by=None, order_dir="ASC",
                   search="", column_filter=None):
        cols = self._schema_cache.get(table)
        body: dict = {"query": {"match_all": {}}, "size": page_size,
                      "from": max(0, page - 1) * page_size}
        if search:
            body["query"] = {"query_string": {"query": f"*{search}*", "fields": ["*"]}}
        if column_filter:
            try:
                _col, _op, _val = column_filter
            except (TypeError, ValueError):
                _col = None
            if _col and all(ch.isalnum() or ch in "_." for ch in str(_col)):
                _op = str(_op).upper()
                if _op in ("<", "<=", ">", ">="):
                    # ES range keys are gte/lte/gt/lt — ">=" is rejected live.
                    _es_op = {"<": "lt", "<=": "lte", ">": "gt", ">=": "gte"}[_op]
                    _clause = {"range": {_col: {_es_op: _val}}}
                elif _op == "LIKE":
                    _clause = {"wildcard": {_col: {"value": f"*{_val}*"}}}
                elif _op == "IS NULL":
                    _clause = {"bool": {"must_not": {"exists": {"field": _col}}}}
                elif _op == "IS NOT NULL":
                    _clause = {"exists": {"field": _col}}
                elif _op == "<>":
                    _clause = {"bool": {"must_not": {"term": {_col: {"value": _val}}}}}
                else:
                    _clause = {"term": {_col: {"value": _val}}}
                body["query"] = {"bool": {"must": [body["query"], _clause]}}
        if order_by and order_by in (cols or []):
            body["sort"] = [{order_by: {"order": "desc" if order_dir.upper() == "DESC" else "asc"}}]
        try:
            resp = self._client.search(index=table, body=body)
            hits = (resp.get("hits") or {}).get("hits") or []
            total = (resp.get("hits") or {}).get("total") or {}
            total_n = total.get("value", 0) if isinstance(total, dict) else int(total)
            if not cols:
                cols = []
                for h in hits:
                    for k in (h.get("_source") or {}):
                        if k not in cols:
                            cols.append(k)
                self._schema_cache[table] = cols
        except Exception as e:
            raise AdapterError(f"Elasticsearch search failed on '{table}': {e}") from e

        def val(src, col):
            cur = src
            for part in col.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return None
                cur = cur[part]
            return cur if not isinstance(cur, (dict, list)) else str(cur)

        rows = [tuple(val(h.get("_source") or {}, c) for c in cols) for h in hits]
        return list(cols or []), rows, int(total_n)

    def execute_query(self, sql, params=()):
        """sql = Elasticsearch Query DSL JSON body (the generated DSL without
        the GET line). Index from connection extra['index'] or '*'."""
        import json
        try:
            body = params if isinstance(params, dict) else json.loads(sql)
        except Exception as e:
            raise AdapterError("Elasticsearch execution expects a JSON Query DSL body. "
                               f"Generate one visually, then run the JSON part. ({e})") from e
        index = self.config.extra.get("index") or "*"
        try:
            resp = self._client.search(index=index, body=body)
        except Exception as e:
            raise AdapterError(f"Elasticsearch search failed: {e}") from e
        hits = (resp.get("hits") or {}).get("hits") or []
        cols: list[str] = []
        for h in hits:
            for k in (h.get("_source") or {}):
                if k not in cols:
                    cols.append(k)
        rows = [tuple((h.get("_source") or {}).get(c) for c in cols) for h in hits]
        return cols, rows
