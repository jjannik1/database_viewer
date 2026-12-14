"""NoSQL adapters: MongoDB & Redis.

Real implementations used when their drivers are installed; otherwise a
clear AdapterError explains what to install (never a fake connection).
Collections become tables; sampled document fields become columns.
"""
from __future__ import annotations
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError
from core.models import Column, Schema, Table


def _type_name(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "BOOLEAN"
    if isinstance(v, int):
        return "INTEGER"
    if isinstance(v, float):
        return "DOUBLE"
    if isinstance(v, str):
        return "VARCHAR"
    if isinstance(v, list):
        return "ARRAY"
    if isinstance(v, dict):
        return "DOCUMENT"
    return type(v).__name__.upper()


class MongoDBAdapter(BaseAdapter):
    adapter_id = "mongodb"
    display_name = "MongoDB"
    dialect = "mongodb"
    kind = "remote"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        c = config
        injected = c.extra.get("client")
        if injected is not None:
            # Tests/embeddings inject any object with the pymongo surface
            # (list_databases, __getitem__, find/aggregate cursors).
            self._client = injected
            self._db = self._client[c.database] if c.database else None
            return
        try:
            from pymongo import MongoClient
        except ImportError as e:
            raise AdapterError("MongoDB driver is not installed. Run: pip install pymongo") from e
        uri = c.extra.get("url") or (
            f"mongodb://{c.username}:{c.password}@{c.host}:{c.port or 27017}/{c.database}"
            if c.username else f"mongodb://{c.host}:{c.port or 27017}/{c.database}")
        try:
            self._client = MongoClient(uri, serverSelectionTimeoutMS=5000)
            self._client.admin.command("ping")
            self._db = self._client[c.database] if c.database else None
        except Exception as e:
            raise AdapterError(f"MongoDB connection failed: {e}") from e

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass

    def inspect_schema(self) -> Schema:
        dbs = [self._db] if self._db is not None else list(self._client.list_databases())
        db_names = [d.name for d in dbs] if self._db is None else [self._db.name]
        schema = Schema(database_name=", ".join(db_names), dialect="mongodb", source=self.config.safe_label())
        for db_name in db_names:
            db = self._client[db_name]
            for coll_name in db.list_collection_names():
                t = Table(name=f"{db_name}.{coll_name}")
                seen: dict[str, str] = {}
                for doc in db[coll_name].find().limit(200):
                    def walk(prefix, obj):
                        for k, v in obj.items():
                            key = f"{prefix}{k}"
                            seen.setdefault(key, _type_name(v))
                            if isinstance(v, dict):
                                walk(key + ".", v)
                    walk("", doc)
                for col_name, dt in seen.items():
                    t.columns.append(Column(name=col_name, data_type=dt,
                                            primary_key=(col_name == "_id")))
                schema.tables.append(t)
        return schema

    supports_column_filter = True

    def fetch_page(self, table, page=1, page_size=100, order_by=None, order_dir="ASC",
                   search="", column_filter=None):
        db_name, _, coll = table.partition(".")
        coll_obj = self._client[db_name][coll]
        query: dict = {}
        clauses: list[dict] = []
        if search:
            # discover sampled field names, then regex-$or across them
            sample_cols: list[str] = []
            for doc in coll_obj.find().limit(200):
                for k in doc:
                    if k not in sample_cols:
                        sample_cols.append(k)
            if sample_cols:
                clauses.append({"$or": [{k: {"$regex": search, "$options": "i"}}
                                         for k in sample_cols]})
        if column_filter:
            try:
                _col, _op, _val = column_filter
            except (TypeError, ValueError):
                _col = None
            if _col and all(ch.isalnum() or ch in "_." for ch in str(_col)):
                _opmap = {"=": "$eq", "<>": "$ne", "<": "$lt", "<=": "$lte",
                          ">": "$gt", ">=": "$gte"}
                _op = str(_op).upper()
                if _op == "LIKE":
                    clauses.append({_col: {"$regex": str(_val), "$options": "i"}})
                elif _op == "IS NULL":
                    clauses.append({_col: None})
                elif _op == "IS NOT NULL":
                    clauses.append({_col: {"$ne": None}})
                elif _op in _opmap:
                    clauses.append({_col: {_opmap[_op]: _val}})
        if clauses:
            query = {"$and": clauses} if len(clauses) > 1 else clauses[0]
        cursor = coll_obj.find(query)
        if hasattr(cursor, "sort") and order_by:
            try:
                cursor = cursor.sort(order_by, -1 if order_dir.upper() == "DESC" else 1)
            except Exception:
                pass
        docs = list(cursor.skip(max(0, page-1)*page_size).limit(page_size))
        if query and hasattr(coll_obj, "count_documents"):
            total = coll_obj.count_documents(query)
        else:
            total = coll_obj.estimated_document_count()
        cols: list[str] = []
        for d in docs:
            for k in d:
                if k not in cols:
                    cols.append(k)
        rows = [tuple(str(d.get(c)) if d.get(c) is not None else None for c in cols) for d in docs]
        return cols, rows, int(total)

    def execute_query(self, sql, params=()):
        """Execute a MongoDB aggregation pipeline given as a JSON list of
        stages (the generated pipeline without the db....aggregate() shell).
        Collection from config.extra['collection'] if set."""
        import json
        stages = params if isinstance(params, list) else None
        if stages is None:
            try:
                stages = json.loads(sql)
            except Exception as e:
                raise AdapterError(
                    "MongoDB execution expects an aggregation pipeline as JSON, e.g. "
                    '[{\"$match\": {...}}, {\"$project\": {...}}]. '
                    "Generate one visually, then run the JSON stages. SQL is not applicable."
                    f" ({e})") from e
        if not isinstance(stages, list):
            raise AdapterError("Pipeline must be a JSON list of stages.")
        # Collection resolution order: hint embedded by extract_runnable
        # ("// collection: <db>.<coll>" or a bare name) → connection
        # extra['collection'] → single-collection database fallback.
        import re as _re
        hint = None
        m = _re.search(r"collection:\s*([A-Za-z0-9_.\-]+)", sql or "")
        if m:
            hint = m.group(1)
        # NOTE: `self._db or …` would raise NotImplementedError — pymongo
        # Database objects deliberately reject truth-value testing.
        db = self._db if self._db is not None else (
            self._client[self.config.database] if self.config.database else None)
        coll_name = None
        if hint and "." in hint:
            db_name, _, coll_name = hint.partition(".")
            try:
                db = self._client[db_name]
                self._db = db
            except Exception:
                pass
        elif hint:
            coll_name = hint
        if not coll_name:
            coll_name = self.config.extra.get("collection")
        if coll_name and "." in str(coll_name):
            # "<db>.<collection>" form configured by hand / by the UI.
            db_name, _, coll_name = str(coll_name).partition(".")
            try:
                db = self._client[db_name]
            except Exception:
                pass
        if not coll_name:
            dbs = [self._db.name] if self._db is not None else \
                [d["name"] for d in self._client.list_databases()]
            colls = [c for c in self._client[dbs[0]].list_collection_names()] if dbs else []
            if len(colls) != 1:
                raise AdapterError("Set a collection in the connection (extra['collection']) "
                                   "to execute a pipeline, or use the Data Explorer.")
            coll_name = colls[0]
            self._db = self._client[dbs[0]]
            db = self._db
        if db is None:
            db = self._client[self.config.database]
        docs = list(db[coll_name].aggregate(stages))
        cols: list[str] = []
        for d in docs:
            for k in d:
                if k not in cols:
                    cols.append(k)
        rows = [tuple(str(d.get(c)) if isinstance(d.get(c), (dict, list)) else d.get(c)
                      for c in cols) for d in docs[:10001]]
        return cols, rows


class RedisAdapter(BaseAdapter):
    adapter_id = "redis"
    display_name = "Redis"
    dialect = "redis"
    kind = "remote"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        c = config
        injected = c.extra.get("client")
        if injected is not None:
            self._client = injected  # tests/embeddings: redis-py API surface
            return
        try:
            import redis as redis_lib
        except ImportError as e:
            raise AdapterError("Redis driver is not installed. Run: pip install redis") from e
        try:
            self._client = redis_lib.Redis(host=c.host, port=c.port or 6379,
                                           password=c.password or None, db=int(c.database or 0),
                                           decode_responses=True, socket_connect_timeout=5)
            self._client.ping()
        except Exception as e:
            raise AdapterError(f"Redis connection failed: {e}") from e

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass

    def inspect_schema(self) -> Schema:
        schema = Schema(database_name=f"redis db {self.config.database or 0}",
                        dialect="redis", source=self.config.safe_label())
        t = Table(name="keys")
        t.columns = [Column("key", "VARCHAR", primary_key=True),
                     Column("type", "VARCHAR"), Column("ttl_seconds", "INTEGER"),
                     Column("sample_value", "VARCHAR")]
        schema.tables.append(t)
        return schema

    def fetch_page(self, table, page=1, page_size=100, order_by=None, order_dir="ASC",
                   search="", column_filter=None):  # column_filter unsupported for keyspace listing
        keys = []
        for k in self._client.scan_iter(match=f"*{search}*" if search else None):
            keys.append(k)
            if len(keys) >= 10000:
                break
        total = len(keys)
        start = max(0, page-1) * page_size
        rows = []
        for k in keys[start:start+page_size]:
            try:
                typ = self._client.type(k)
                sample = self._client.get(k) if typ == "string" else f"<{typ}>"
                if isinstance(sample, bytes):
                    sample = sample.decode("utf-8", "replace")
                rows.append((k, typ, self._client.ttl(k), str(sample)[:500] if sample else None))
            except Exception:
                rows.append((k, "?", None, None))
        return ["key", "type", "ttl_seconds", "sample_value"], rows, total

    _READ_ONLY_COMMANDS = {
        "GET", "HGETALL", "HGET", "TYPE", "TTL", "PTTL", "STRLEN", "LLEN", "SCARD",
        "SMEMBERS", "ZRANGE", "ZREVRANGE", "ZRANK", "SCAN", "EXISTS",
    }

    def execute_query(self, sql, params=()):
        """Execute ONE read-only Redis command (whitelist). Writes such as
        SET/DEL/FLUSH* are refused — DBUniverse stays read-only for Redis."""
        import shlex
        try:
            parts = shlex.split(sql.strip())
        except Exception as e:
            raise AdapterError(f"Could not parse Redis command: {e}") from e
        if not parts:
            raise AdapterError("Empty Redis command.")
        cmd = parts[0].upper()
        if cmd not in self._READ_ONLY_COMMANDS:
            raise AdapterError(
                f"Refused: '{cmd}' is not a read-only command. DBUniverse executes only "
                f"{sorted(self._READ_ONLY_COMMANDS)} against Redis.")
        try:
            result = self._client.execute_command(cmd, *parts[1:])
        except Exception as e:
            raise AdapterError(f"Redis command failed: {e}") from e
        if isinstance(result, dict):
            rows = [(k, v) for k, v in result.items()]
            return ["field", "value"], rows
        if isinstance(result, (list, tuple)):
            # SCAN returns (cursor, [keys...])
            if cmd == "SCAN" and len(result) == 2 and isinstance(result[1], (list, tuple)):
                return ["cursor", "keys"], [(result[0], ", ".join(str(x) for x in result[1]))]
            return ["value"], [(str(x),) for x in result]
        return ["result"], [(result,)]
