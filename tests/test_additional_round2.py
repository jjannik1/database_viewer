"""Tests for the newest additional-prompt round: injected-client NoSQL
adapters (Elasticsearch/Cassandra/MongoDB/Redis), extract_runnable,
health categories, procedure/view compare, workspace scrubbing + thread
safety, logging idempotence, docs parity, CROSS JOIN, parameterized
generation, streaming full-table export, large-schema diagram LOD and
search-everywhere indexing."""
import json
import os
import sqlite3
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

from adapters.base import AdapterError, ConnectionConfig
from core.database_manager import open_file


# ------------------------------------------------------------------- fakes
class _FakeIndices:
    def get_mapping(self, index="*"):
        return {
            "orders": {"mappings": {"properties": {
                "id": {"type": "long"},
                "customer": {"type": "object", "properties": {"name": {"type": "keyword"}}},
                "total": {"type": "double"},
            }}},
            ".kibana": {"mappings": {"properties": {"x": {"type": "keyword"}}}},
        }


class FakeESClient:
    def __init__(self):
        self.indices = _FakeIndices()
        self.search_calls = []

    def search(self, index=None, body=None):
        self.search_calls.append((index, body))
        return {"hits": {"total": {"value": 1},
                         "hits": [{"_source": {"id": 7, "total": 9.5}}]}}

    def close(self):
        pass


class FakeCassandraSession:
    def __init__(self):
        self.calls = []

    def execute(self, cql, params=None):
        self.calls.append((cql, params))
        if "system_schema.keyspaces" in cql:
            return [{"keyspace_name": "shop"}]
        if "system_schema.tables" in cql:
            return [{"table_name": "orders"}]
        if "system_schema.columns" in cql:
            return [{"column_name": "id", "kind": "partition_key", "type": "int"},
                    {"column_name": "total", "kind": "regular", "type": "double"}]
        if "COUNT(*)" in cql:
            return [{"count": 2}]
        if "SELECT * FROM" in cql:
            return [{"id": 1, "total": 5.0}, {"id": 2, "total": 9.0}]
        return [{"id": 9, "total": 1.0}]


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def limit(self, n):
        return _FakeCursor(self._docs[:n])

    def skip(self, n):
        return _FakeCursor(self._docs[n:])

    def sort(self, col, direction):
        return _FakeCursor(sorted(self._docs, key=lambda d: str(d.get(col)),
                                  reverse=direction < 0))

    def __iter__(self):
        return iter(self._docs)


def _mongo_match(doc, query):
    import re as _re
    if not query:
        return True
    for key, cond in query.items():
        if key == "$and":
            if not all(_mongo_match(doc, c) for c in cond):
                return False
        elif key == "$or":
            if not any(_mongo_match(doc, c) for c in cond):
                return False
        elif isinstance(cond, dict):
            val = doc.get(key)
            for op, operand in cond.items():
                if op == "$regex":
                    if val is None or not _re.search(str(operand), str(val), _re.I):
                        return False
                elif op == "$eq" and val != operand:
                    return False
                elif op == "$ne" and val == operand:
                    return False
                elif op == "$gt" and not (val is not None and val > operand):
                    return False
                elif op == "$gte" and not (val is not None and val >= operand):
                    return False
                elif op == "$lt" and not (val is not None and val < operand):
                    return False
                elif op == "$lte" and not (val is not None and val <= operand):
                    return False
        elif doc.get(key) != cond:
            return False
    return True


class FakeMongoCollection:
    def __init__(self, docs):
        self._docs = docs
        self.aggregate_calls = []

    def find(self, query=None):
        return _FakeCursor([d for d in self._docs if _mongo_match(d, query or {})])

    def estimated_document_count(self):
        return len(self._docs)

    def count_documents(self, query):
        return len([d for d in self._docs if _mongo_match(d, query)])

    def aggregate(self, stages):
        self.aggregate_calls.append(stages)
        return [{"id": 1, "name": "ada"}, {"id": 2, "name": "alan"}]


class FakeMongoDB:
    def __init__(self, name, collections):
        self.name = name
        self._collections = collections

    def list_collection_names(self):
        return list(self._collections)

    def __getitem__(self, name):
        return self._collections[name]


class FakeMongoClient:
    def __init__(self):
        self._db = FakeMongoDB("shop", {
            "users": FakeMongoCollection([
                {"_id": 1, "name": "ada", "age": 36},
                {"_id": 2, "name": "alan", "age": 41},
                {"_id": 3, "name": "grace", "age": 85},
            ]),
        })
        self.admin = self

    def command(self, *a):
        return {"ok": 1}

    def list_databases(self):
        return [{"name": "shop"}]

    def __getitem__(self, name):
        return self._db

    def close(self):
        pass


class FakeRedisClient:
    def __init__(self):
        self.data = {"user:1": "ada", "user:2": "alan", "sess:9": "x"}
        self.commands = []

    def ping(self):
        return True

    def scan_iter(self, match=None):
        return [k for k in self.data if match is None or k.startswith(match.strip("*"))]

    def type(self, k):
        return "string" if k in self.data else "none"

    def get(self, k):
        return self.data.get(k)

    def ttl(self, k):
        return -1

    def execute_command(self, cmd, *args):
        self.commands.append((cmd, args))
        if cmd == "GET":
            return self.data.get(args[0])
        if cmd == "TYPE":
            return self.type(args[0])
        if cmd == "SCAN":
            return (0, list(self.data))
        raise AssertionError(f"unexpected {cmd}")

    def close(self):
        pass


# ------------------------------------------------------------------ adapters
def test_elasticsearch_adapter_fake_client():
    from adapters.elasticsearch_adapter import ElasticsearchAdapter
    client = FakeESClient()
    cfg = ConnectionConfig(adapter_id="elasticsearch", kind="remote", host="localhost",
                           port=9200, database="orders", extra={"client": client})
    ad = ElasticsearchAdapter(cfg)
    schema = ad.inspect_schema()
    names = [t.name for t in schema.tables]
    assert names == ["orders"]  # system indices skipped
    cols = {c.name: c.data_type for c in schema.tables[0].columns}
    assert cols["customer.name"] == "VARCHAR" and cols["total"] == "DOUBLE"
    # column filter becomes a range clause
    _c, rows, total = ad.fetch_page("orders", page=1, page_size=10,
                                    column_filter=("total", ">=", 5))
    assert total == 1 and rows and rows[0][0] == 7
    body = client.search_calls[-1][1]
    assert body["query"]["bool"]["must"][1]["range"]["total"] == {"gte": 5}
    # execute with dict params
    cc, rr = ad.execute_query("ignored", {"query": {"match_all": {}}})
    assert cc and rr[0][0] == 7
    ad.close()


def test_cassandra_adapter_fake_session():
    from adapters.cassandra_adapter import CassandraAdapter
    session = FakeCassandraSession()
    cfg = ConnectionConfig(adapter_id="cassandra", kind="remote", host="localhost",
                           port=9042, database="shop", extra={"session": session})
    ad = CassandraAdapter(cfg)
    schema = ad.inspect_schema()
    assert [t.name for t in schema.tables] == ["shop.orders"]
    cols = {c.name: (c.data_type, c.primary_key) for c in schema.tables[0].columns}
    assert cols["id"] == ("INT", True) and cols["total"] == ("DOUBLE", False)
    _c, rows, total = ad.fetch_page("shop.orders", page=2, page_size=1)
    assert total == 2 and len(rows) == 1
    cc, rr = ad.execute_query("SELECT id FROM shop.orders;")
    assert cc == ["id", "total"] and rr
    ad.close()


def test_mongodb_adapter_fake_client_pipeline_and_filter():
    from adapters.nosql_adapter import MongoDBAdapter
    client = FakeMongoClient()
    cfg = ConnectionConfig(adapter_id="mongodb", kind="remote", database="shop",
                           extra={"client": client, "collection": "users"})
    ad = MongoDBAdapter(cfg)
    schema = ad.inspect_schema()
    t = schema.tables[0]
    assert t.name == "shop.users"
    assert any(c.name == "_id" and c.primary_key for c in t.columns)
    # column filter $gte
    _c, rows, total = ad.fetch_page("shop.users", page=1, page_size=10,
                                    column_filter=("age", ">=", 41))
    assert total == 2
    # pipeline execution (params=list path used by extract_runnable)
    stages = [{"$match": {"age": {"$gte": 36}}}, {"$project": {"_id": 0, "name": 1}}]
    cc, rr = ad.execute_query(json.dumps(stages), stages)
    assert client._db._collections["users"].aggregate_calls[-1] == stages
    assert cc == ["id", "name"] and len(rr) == 2
    ad.close()


def test_redis_adapter_fake_client_whitelist():
    from adapters.nosql_adapter import RedisAdapter
    client = FakeRedisClient()
    cfg = ConnectionConfig(adapter_id="redis", kind="remote", database="0",
                           extra={"client": client})
    ad = RedisAdapter(cfg)
    schema = ad.inspect_schema()
    assert schema.tables[0].name == "keys"
    _c, rows, total = ad.fetch_page("keys", page=1, page_size=2, search="user")
    assert total == 2 and rows[0][0].startswith("user:")
    cc, rr = ad.execute_query("GET user:1")
    assert rr == [("ada",)]
    for bad in ("SET user:9 hacker", "DEL user:1", "FLUSHALL"):
        with pytest.raises(AdapterError):
            ad.execute_query(bad)
    ad.close()


# --------------------------------------------------------------- language eng
def test_extract_runnable_roundtrip():
    from core.language_engine import extract_runnable, generate
    from core.models import Schema, Table, Column
    from core.query_builder import VisualQueryBuilder, WhereClause

    schema = Schema(database_name="x", dialect="mongodb")
    schema.tables = [Table("users", columns=[Column("id", "INTEGER", primary_key=True),
                                             Column("name", "TEXT")])]
    spec = VisualQueryBuilder(schema, []).build({"users": ["name"]}, dialect="mongodb")
    spec.where = [WhereClause("users", "name", "=", "ada")]
    spec.limit = 5
    text = generate("mongodb", schema, spec)
    sql_text, stages = extract_runnable("mongodb", text)
    assert isinstance(stages, list) and stages[0] == {"$match": {"name": {"$eq": "ada"}}}
    # elasticsearch
    spec2 = VisualQueryBuilder(schema, []).build({"users": ["name"]}, dialect="elasticsearch")
    spec2.limit = 3
    _t, body = extract_runnable("elasticsearch", generate("elasticsearch", schema, spec2))
    assert body["size"] == 3 and "_source" in body
    # redis: first command line is SCAN
    spec3 = VisualQueryBuilder(schema, []).build({"users": ["name"]}, dialect="redis")
    cmd, _p = extract_runnable("redis", generate("redis", schema, spec3))
    assert cmd.startswith("SCAN")
    # cassandra statement survives extraction
    spec4 = VisualQueryBuilder(schema, []).build({"users": ["name"]}, dialect="cassandra")
    stmt, _p = extract_runnable("cassandra", generate("cassandra", schema, spec4))
    assert stmt.startswith("SELECT") and stmt.endswith(";")
    with pytest.raises(ValueError):
        extract_runnable("mongodb", "no pipeline here")


def test_mongo_lookup_bare_collection_joined_project_and_direction():
    """Live MongoDB 7 found: $lookup `from` must be the bare collection
    (not db.collection), `as` must be field-safe, joined selects must
    project from the alias path, and reversed traversal swaps local/foreign."""
    from core.language_engine import generate
    from core.models import Relationship
    from core.query_builder import JoinSpec, QuerySpec, SelectedColumn, WhereClause
    from core.models import Schema
    schema = Schema(database_name="x", dialect="mongodb")
    rel = Relationship("shop.users", "_id", "shop.orders", "user_id", kind="confirmed")
    spec = QuerySpec(dialect="mongodb", from_table="shop.users",
                       selects=[SelectedColumn("shop.users", "name"),
                                SelectedColumn("shop.orders", "total", alias="totals")],
                       joins=[JoinSpec(rel, from_table="shop.users", to_table="shop.orders")],
                       where=[WhereClause("shop.orders", "total", ">=", 5)])
    out = generate("mongodb", schema, spec)
    assert '"from": "orders"' in out and '"as": "shop_orders"' in out, out
    assert '"$shop_orders.total"' in out
    assert '"shop_orders.total": {"$gte": 5}' in out  # $match after $lookup, qualified
    # reversed traversal: start at orders, join users
    rev = QuerySpec(dialect="mongodb", from_table="shop.orders",
                    selects=[SelectedColumn("shop.orders", "total"),
                             SelectedColumn("shop.users", "name")],
                    joins=[JoinSpec(rel, from_table="shop.orders", to_table="shop.users")])
    out2 = generate("mongodb", schema, rev)
    assert '"localField": "user_id"' in out2 and '"foreignField": "_id"' in out2, out2


def test_elastic_range_keys_are_gte_not_symbolic():
    """Live ES 9 rejects [>=] in range queries; keys must be gte/lte/gt/lt."""
    from core.language_engine import extract_runnable, generate
    from core.query_builder import VisualQueryBuilder, WhereClause
    from core.models import Schema, Table, Column
    schema = Schema(database_name="x", dialect="elasticsearch")
    schema.tables = [Table("orders", columns=[Column("id", "INTEGER", primary_key=True),
                                             Column("total", "DOUBLE")])]
    spec = VisualQueryBuilder(schema, []).build({"orders": ["id"]}, dialect="elasticsearch")
    spec.where = [WhereClause("orders", "total", ">=", 5), WhereClause("orders", "total", "<", 9)]
    _t, body = extract_runnable("elasticsearch", generate("elasticsearch", schema, spec))
    must = body["query"]["bool"]["must"]
    assert must[0] == {"range": {"total": {"gte": 5}}}
    assert must[1] == {"range": {"total": {"lt": 9}}}


def test_generate_parameterized_alignment():
    from core.query_builder import (VisualQueryBuilder, WhereClause,
                                    generate_parameterized, generate_sql)
    from core.database_manager import open_file as _of
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "p.db")
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, tag TEXT);"
                    "INSERT INTO t VALUES (1,'?','y'),(2,'ada','x');")
    c.commit(); c.close()
    adapter, schema, _d = _of(path)
    spec = VisualQueryBuilder(schema, []).build({"t": ["name"]}, dialect="sqlite")
    # value that looks like a placeholder must not corrupt alignment
    spec.where = [WhereClause("t", "name", "=", "?"),
                  WhereClause("t", "tag", "=", "y")]
    sql, params = generate_parameterized(spec, "sqlite")
    assert params == ["?", "y"]
    assert sql.count("?") == 2
    cols, rows = adapter.execute_query(sql, params)
    assert rows == [("?",)]
    # literal rendering still produces display SQL
    assert "'?'" in generate_sql(spec, "sqlite")
    adapter.close()


def test_cross_join_generation(tmp_path):
    from core.query_builder import JOIN_TYPES, VisualQueryBuilder, generate_sql
    from core.models import Relationship
    from core.relationship_engine import confirmed_relationships
    path = tmp_path / "x.db"
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE a(id INTEGER PRIMARY KEY, v TEXT);"
                    "CREATE TABLE b(id INTEGER PRIMARY KEY, a_id INTEGER REFERENCES a(id));")
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    rels = confirmed_relationships(schema)
    spec = VisualQueryBuilder(schema, rels).build(
        {"a": ["v"], "b": ["id"]},
        join_type_overrides={(rels[0].from_table, rels[0].from_column,
                              rels[0].to_table, rels[0].to_column): "CROSS JOIN"})
    sql = generate_sql(spec)
    adapter.close()
    assert "CROSS JOIN" in sql and " ON " not in sql.split("WHERE")[0].split("CROSS JOIN")[1] \
        or "CROSS JOIN \"b\"" in sql


# -------------------------------------------------------------------- health
def test_health_suspicious_inconsistent_large_missing_fk(tmp_path):
    from core.health import analyze_schema
    from core.models import Column, ForeignKey, Schema, Table
    schema = Schema(database_name="h", dialect="sqlite")
    parent = Table("parent", columns=[Column("id", "INTEGER", primary_key=True),
                                      Column("code", "TEXT")])
    child = Table("child", columns=[
        Column("cid", "INTEGER", primary_key=True),
        Column("code", "INTEGER"),
        Column("owner_id", "INTEGER"),          # looks like FK, none declared
        Column("parent_ref", "INTEGER"),
    ])
    child.foreign_keys = [ForeignKey("fk1", "child", ["parent_ref"], "parent", ["code"])]
    schema.tables = [parent, child]
    findings = analyze_schema(schema, row_counts={"child": 2_000_000})
    by_cat = {(f.category, f.table) for f in findings}
    assert ("suspicious_relationship", "child") in by_cat  # undeclared owner_id
    # FK targets parent.code which is not PK/unique -> also suspicious
    assert any(f.category == "suspicious_relationship" and "parent.code" in f.detail
               for f in findings)
    assert ("inconsistent_column_types", "") in by_cat     # code TEXT vs INTEGER
    assert ("large_table", "child") in by_cat
    assert ("missing_fk_index", "child") in by_cat         # parent_ref not indexed


def test_health_duplicate_unique_values(tmp_path):
    from core.health import analyze_schema
    path = tmp_path / "dup.db"
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, code TEXT);"
                    "INSERT INTO t VALUES (1,'a'),(2,'a'),(3,'b');")
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    # simulate a DB reporting code as unique (the check queries real data)
    schema.table("t").column("code").unique = True
    findings = analyze_schema(schema, adapter=adapter)
    adapter.close()
    assert any(f.category == "duplicate_unique_values" and f.table == "t" for f in findings)


def test_health_cancellation(tmp_path):
    from core.health import analyze_schema
    path = tmp_path / "c.db"
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, x TEXT);")
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    findings = analyze_schema(schema, adapter=adapter, should_cancel=lambda: True)
    adapter.close()
    assert not any(f.category == "orphaned_records" for f in findings)


# ------------------------------------------------------------------- compare
def test_compare_procedures_and_view_type_change():
    from core.models import Column, Schema, Table
    from core.schema_compare import compare_schemas
    a = Schema(database_name="a", dialect="postgresql", procedures=["old_proc"])
    b = Schema(database_name="b", dialect="postgresql", procedures=["new_proc"])
    a.tables = [Table("v1", table_type="TABLE", columns=[Column("id", "INTEGER", primary_key=True)])]
    b.tables = [Table("v1", table_type="VIEW", columns=[Column("id", "INTEGER", primary_key=True)]),
                Table("v2", table_type="VIEW", columns=[Column("id", "INTEGER")])]
    diffs = compare_schemas(a, b)
    kinds = {(d.kind, d.table or d.column) for d in diffs}
    assert ("procedure_added", "new_proc") in kinds
    assert ("procedure_removed", "old_proc") in kinds
    assert ("type_changed", "v1") in kinds
    assert ("view_added", "v2") in kinds


# -------------------------------------------------------------- workspace/log
def test_workspace_scrub_and_thread_safety(tmp_path):
    from core.workspace_store import WorkspaceStore, scrub_secrets
    assert scrub_secrets({"password": "x", "nested": {"api_key": "y", "ok": 1}}) == \
        {"nested": {"ok": 1}}
    store = WorkspaceStore(tmp_path / "ws.db")
    store.save_workspace("w1", {"config": {"password": "secret", "host": "h"},
                                "selection": {"t": ["id"]}})
    loaded = store.load_workspace("w1")
    assert "password" not in json.dumps(loaded) and loaded["selection"] == {"t": ["id"]}
    store.save_profile("p1", {"adapter_id": "postgresql", "host": "h",
                              "extra": {"password": "pw", "sslmode": "require"}})
    prof = store.profiles()[0]
    assert "password" not in json.dumps(prof["extra"]) and prof["extra"]["sslmode"] == "require"
    # concurrent writers share the connection safely (RLock-serialised)
    errors = []

    def write(i):
        try:
            store.cache_schema(f"k{i}", "{}", f"fp{i}")
            store.set_setting(f"s{i}", str(i))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert store.cached_schema("k7", "fp7") == "{}"
    store.close()


def test_app_logging_idempotent(tmp_path):
    import logging
    from core.app_logging import configure_logging, get_logger
    p = configure_logging(tmp_path / "log.txt")
    configure_logging(tmp_path / "log.txt")  # second call must not stack handlers
    root = logging.getLogger("dbuniverse")
    flagged = [h for h in root.handlers if getattr(h, "_dbuniverse", False)]
    assert len(flagged) == 1
    get_logger("dbuniverse.ui").info("opened example.db (2 tables)")
    for h in flagged:
        h.flush()
    text = (tmp_path / "log.txt").read_text(encoding="utf-8")
    assert "opened example.db" in text
    assert p == tmp_path / "log.txt"


# ---------------------------------------------------------------------- docs
def test_docs_parity_description_indexes_fks(tmp_path):
    from core.documentation import (documentation_to_pdf, schema_to_html,
                                    schema_to_json, schema_to_markdown)
    from core.models import Column, ForeignKey, Index, Relationship, Schema, Table
    schema = Schema(database_name="d", dialect="sqlite")
    p = Table("parent", comment="The parent table", columns=[
        Column("id", "INTEGER", primary_key=True)])
    ch = Table("child", comment="Child rows", columns=[
        Column("id", "INTEGER", primary_key=True),
        Column("parent_id", "INTEGER"), Column("name", "TEXT", unique=True)],
        indexes=[Index("ix_child_name", ["name"], unique=True)])
    ch.foreign_keys = [ForeignKey("fk_c_p", "child", ["parent_id"], "parent", ["id"])]
    schema.tables = [p, ch]
    schema.relationships = [Relationship("child", "parent_id", "parent", "id")]
    md = schema_to_markdown(schema, {"child": 3})
    for needle in ("The parent table", "ix_child_name", "fk_c_p", "depends on parent(id)", "Records: 3"):
        assert needle in md, needle
    html_doc = schema_to_html(schema, {"child": 3})
    for needle in ("The parent table", "ix_child_name", "fk_c_p", "depends on"):
        assert needle in html_doc, needle
    js = json.loads(schema_to_json(schema, {"child": 3}))
    assert js["tables"][1]["comment"] == "Child rows"
    assert js["dependencies"]["child"] and js["tables"][1]["row_count"] == 3
    pdf = tmp_path / "d.pdf"
    documentation_to_pdf(schema, str(pdf), {"child": 3})
    assert pdf.read_bytes()[:5] == b"%PDF-" and len(pdf.read_bytes()) > 500


# ------------------------------------------------------------- streaming exp
def test_streaming_full_export(tmp_path):
    from ui.table_viewer import export_table_to_file
    path = tmp_path / "big.db"
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, grp TEXT);")
    c.executemany("INSERT INTO t VALUES (?,?,?)",
                  [(i, f"n{i}", "a" if i % 2 else "b") for i in range(1, 26)])
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    csv_path = str(tmp_path / "out.csv")
    n = export_table_to_file(adapter, "t", "csv", csv_path, chunk=10)
    assert n == 25
    lines = open(csv_path, encoding="utf-8").read().strip().splitlines()
    assert lines[0] == "id,name,grp" and len(lines) == 26
    # filtered export honours the column filter
    json_path = str(tmp_path / "out.json")
    n2 = export_table_to_file(adapter, "t", "json", json_path, chunk=10,
                              column_filter=("grp", "=", "b"))
    data = json.load(open(json_path, encoding="utf-8"))
    assert n2 == len(data) == 12 and all(r["grp"] == "b" for r in data)
    # cancellation stops early
    partial = str(tmp_path / "partial.csv")
    n3 = export_table_to_file(adapter, "t", "csv", partial, chunk=10,
                              should_cancel=lambda: True)
    assert n3 == 0
    adapter.close()


def test_format_value_types():
    from ui.table_viewer import format_value
    import datetime
    assert format_value(None) == "∅ NULL"
    assert format_value(True) == "TRUE"
    assert format_value(b"hello") == "hello"
    assert format_value(b"\xff\x00\x01").startswith("0x")
    assert format_value(datetime.date(2024, 1, 2)) == "2024-01-02"
    assert format_value({"a": 1}).startswith("{")
    assert format_value(42) == "42"


# ------------------------------------------------------------ UI: LOD/search
def test_large_schema_lod_and_global_search(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core.models import Column, Schema, Table
    from core.workspace_store import WorkspaceStore
    from ui.diagram_view import DiagramView
    from ui.main_window import MainWindow
    from visualization.layout_engine import grid_layout

    app = QApplication.instance() or QApplication([])
    schema = Schema(database_name="big", dialect="sqlite")
    for i in range(150):
        schema.tables.append(Table(f"t{i:03d}", columns=[
            Column("id", "INTEGER", primary_key=True), Column("name", "TEXT")]))
    view = DiagramView()
    view.resize(800, 600)
    view.set_schema(schema, grid_layout(schema))
    assert len(view.cards) == 150
    assert all(c.collapsed for c in view.cards.values())  # LOD collapse >120

    win = MainWindow(store=WorkspaceStore(tmp_path / "ws.db"))
    db = tmp_path / "s.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE authors(author_id INTEGER PRIMARY KEY, pen_name TEXT UNIQUE);"
                    "CREATE TABLE books(book_id INTEGER PRIMARY KEY,"
                    " author_id INTEGER REFERENCES authors(author_id), title TEXT);"
                    "CREATE INDEX ix_books_title ON books(title);")
    c.commit(); c.close()
    win.open_path(str(db))
    app.processEvents()
    hits = win._global_search_index("author")
    labels = " | ".join(h[0] for h in hits)
    assert "authors" in labels and "books.author_id" in labels
    assert any(h[1] == "relationship" for h in hits)
    assert win._global_search_index("ix_books_title")
    win.store.save_query("my author query", "SELECT * FROM authors", "sqlite")
    assert any(h[1] == "saved_query" for h in win._global_search_index("my author"))
    win.close()


def test_1000_table_schema_layout_diagram_and_open(tmp_path):
    """§2/§11 at scale: 1000 tables must layout, draw (LOD-collapsed) and
    open/inspect without quadratic blow-ups or UI freezes."""
    import time as _time
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core.models import Column, ForeignKey, Schema, Table
    from core.relationship_engine import confirmed_relationships
    from ui.diagram_view import DiagramView
    from visualization.layout_engine import auto_layout, grid_layout, grouped_layout
    app = QApplication.instance() or QApplication([])

    # in-memory schema: 1000 tables in a chain (t_i -> t_{i-1})
    schema = Schema(database_name="big", dialect="sqlite")
    for i in range(1000):
        t = Table(f"t{i:04d}", columns=[
            Column("id", "INTEGER", primary_key=True),
            Column("name", "TEXT"),
            Column("ref_id", "INTEGER"),
        ])
        if i:
            t.foreign_keys = [ForeignKey(f"fk{i}", t.name, ["ref_id"],
                                         f"t{i-1:04d}", ["id"])]
        schema.tables.append(t)
    schema.relationships = confirmed_relationships(schema)
    assert len(schema.relationships) == 999

    t0 = _time.perf_counter(); pos = grid_layout(schema); dt_grid = _time.perf_counter() - t0
    t0 = _time.perf_counter(); pos2 = auto_layout(schema); dt_auto = _time.perf_counter() - t0
    t0 = _time.perf_counter(); pos3 = grouped_layout(schema); dt_grp = _time.perf_counter() - t0
    for p in (pos, pos2, pos3):
        assert len(p) == 1000 and len(set(p.values())) == 1000
    # generous ceilings (CI-safe) that still catch accidental O(n^2)+ blowups
    assert dt_grid < 2 and dt_auto < 10 and dt_grp < 10

    view = DiagramView()
    view.resize(1000, 700)
    t0 = _time.perf_counter()
    view.set_schema(schema, pos)
    dt_draw = _time.perf_counter() - t0
    assert len(view.cards) == 1000 and len(view.lines) == 999
    assert all(c.collapsed for c in view.cards.values())  # LOD for large schemas
    assert dt_draw < 15
    # search + highlight over 1000 cards stay responsive
    t0 = _time.perf_counter()
    view.set_search("t0377")
    view.highlight_connected("t0377")
    dt_search = _time.perf_counter() - t0
    assert dt_search < 5
    dimmed = [n for n, c in view.cards.items() if c.dimmed]
    assert "t0377" not in dimmed and len(dimmed) > 900

    # a real 1000-table SQLite file through the real adapter
    db = tmp_path / "big1000.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=OFF")
    stmts = []
    for i in range(1000):
        fk = f", ref_id INTEGER REFERENCES t{i-1:04d}(id)" if i else ""
        stmts.append(f"CREATE TABLE t{i:04d}(id INTEGER PRIMARY KEY, name TEXT{fk});")
    conn.executescript("\n".join(stmts))
    conn.commit(); conn.close()
    t0 = _time.perf_counter()
    adapter, schema2, _d = open_file(str(db))
    dt_open = _time.perf_counter() - t0
    assert len(schema2.tables) == 1000
    assert dt_open < 15
    adapter.close()


def test_ui_parameterized_generated_execution_and_workspace(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core.workspace_store import WorkspaceStore
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    win = MainWindow(store=WorkspaceStore(tmp_path / "ws.db"))
    db = tmp_path / "shop.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, first_name TEXT);"
                    "CREATE TABLE orders(order_id INTEGER PRIMARY KEY,"
                    " customer_id INTEGER REFERENCES customers(customer_id), total REAL);"
                    "INSERT INTO customers VALUES (1,'Ada'),(2,'Alan');"
                    "INSERT INTO orders VALUES (10,1,9.5),(11,2,4.0);")
    c.commit(); c.close()
    win.open_path(str(db))
    app.processEvents()
    win._on_column_toggled("customers", "first_name", True)
    win._on_column_toggled("orders", "total", True)
    app.processEvents()
    assert "INNER JOIN" in win._generated.toPlainText()
    # parameterized execution: run the generated query explicitly, wait for worker
    win._execute_generated()
    assert win._worker.wait(5000)
    app.processEvents()
    assert win._last_rows and len(win._last_rows) == 2
    # history stores the readable literal SQL, not bare placeholders
    hist_sql = win.store.history(5)[0]["sql"]
    assert "?" not in hist_sql.split("WHERE")[0]
    # CTE-wrapped generated query executes (parameterized inner query)
    win._cte_cb.setChecked(True)
    app.processEvents()
    assert "WITH visual_query AS" in win._generated.toPlainText()
    win._execute_generated()
    assert win._worker.wait(5000)
    app.processEvents()
    assert len(win._last_rows) == 2
    win._cte_cb.setChecked(False)
    app.processEvents()
    # workspace capture -> clear -> restore round-trip
    captured = win._capture_workspace()
    assert "password" not in json.dumps(captured).lower()
    win._clear_selection()
    app.processEvents()
    win._apply_workspace_data(captured)
    app.processEvents()
    assert '"customers"."first_name"' in win._generated.toPlainText()
    assert win._selection.get("orders") == ["total"]
    win.close()


def test_subquery_in_scalar_derived_and_parameterized(tmp_path):
    from core.query_builder import (QuerySpec, SelectedColumn, VisualQueryBuilder,
                                    WhereClause, generate_parameterized, generate_sql)
    path = tmp_path / "subq.db"
    c = sqlite3.connect(path)
    c.executescript("""
      CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, first_name TEXT, city TEXT);
      CREATE TABLE orders(order_id INTEGER PRIMARY KEY, customer_id INTEGER, total REAL);
      INSERT INTO customers VALUES (1,'Ada','London'),(2,'Alan','Paris'),(3,'Grace','London');
      INSERT INTO orders VALUES (10,1,9.5),(11,2,4.0),(12,3,7.5);
    """)
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    b = VisualQueryBuilder(schema, [])
    # ---- IN subquery, executed with bound params (inner param comes first)
    inner = b.build({"customers": ["customer_id"]}, dialect="sqlite")
    inner.where = [WhereClause("customers", "city", "=", "London")]
    outer = b.build({"orders": ["order_id", "total"]}, dialect="sqlite")
    outer.where = [WhereClause("orders", "customer_id", "IN", subquery=inner),
                   WhereClause("orders", "total", ">", 5.0)]
    sql = generate_sql(outer)
    assert "IN (SELECT" in sql and '"customers"."city" = \'London\'' in sql
    psql, params = generate_parameterized(outer, "sqlite")
    assert params == ["London", 5.0] and psql.count("?") == 2
    _cc, rows = adapter.execute_query(psql, params)
    assert rows == [(10, 9.5), (12, 7.5)]
    # ---- scalar subquery
    inner_max = b.build({"orders": ["total"]}, dialect="sqlite")
    inner_max.selects[0].aggregate = "MAX"
    scalar = b.build({"orders": ["order_id"]}, dialect="sqlite")
    scalar.where = [WhereClause("orders", "total", "=", subquery=inner_max)]
    assert "= (SELECT MAX(" in generate_sql(scalar)
    _cc, rows = adapter.execute_query(generate_sql(scalar))
    assert rows == [(10,)]
    # ---- derived table (FROM (SELECT …) AS alias) with GROUP BY inside
    inner_agg = b.build({"orders": ["customer_id", "total"]}, dialect="sqlite")
    inner_agg.selects[1].aggregate = "SUM"
    inner_agg.selects[1].alias = "spent"
    inner_agg.group_by = [("orders", "customer_id")]
    derived = QuerySpec(dialect="sqlite", from_table="agg", from_alias="agg",
                        from_subquery=inner_agg,
                        selects=[SelectedColumn("agg", "customer_id"),
                                 SelectedColumn("agg", "spent")], limit=2)
    dsql = generate_sql(derived)
    assert 'FROM (SELECT "orders"."customer_id", SUM(' in dsql and 'AS "agg"' in dsql
    _cc, rows = adapter.execute_query(dsql)
    assert len(rows) == 2
    # parameterized derived: inner WHERE param binds correctly
    inner_agg.where = [WhereClause("orders", "total", ">", 5.0)]
    psql, params = generate_parameterized(derived, "sqlite")
    assert params == [5.0]
    _cc, rows = adapter.execute_query(psql, params)
    assert (3, 7.5) in rows
    adapter.close()
    # ---- NoSQL generators refuse subqueries instead of dropping them
    from core.language_engine import generate as lang_generate
    for dialect in ("mongodb", "redis", "elasticsearch", "cassandra"):
        spec = VisualQueryBuilder(schema, []).build({"orders": ["order_id"]}, dialect=dialect)
        spec.where = [WhereClause("orders", "customer_id", "IN", subquery=inner)]
        with pytest.raises(ValueError, match="not supported"):
            lang_generate(dialect, schema, spec)


def test_ui_subquery_and_derived_execution(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core.workspace_store import WorkspaceStore
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    win = MainWindow(store=WorkspaceStore(tmp_path / "ws.db"))
    db = tmp_path / "shop.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, city TEXT);"
                    "CREATE TABLE orders(order_id INTEGER PRIMARY KEY, customer_id INTEGER, total REAL);"
                    "INSERT INTO customers VALUES (1,'London'),(2,'Paris'),(3,'London');"
                    "INSERT INTO orders VALUES (10,1,9.5),(11,2,4.0),(12,3,7.5);")
    c.commit(); c.close()
    win.open_path(str(db))
    app.processEvents()
    win._on_column_toggled("orders", "order_id", True)
    win._on_column_toggled("orders", "total", True)
    app.processEvents()
    # IN-subquery built through the same helper the dialog uses
    inner = win._make_in_subquery("customers", "customer_id", "city", "=", "London")
    from core.query_builder import WhereClause
    win._where.append(WhereClause("orders", "customer_id", "IN", "", subquery=inner))
    win._rebuild_query()
    app.processEvents()
    gen = win._generated.toPlainText()
    assert "IN (SELECT" in gen and '"customers"."city"' in gen
    win._execute_generated()
    assert win._worker.wait(5000)
    app.processEvents()
    assert sorted(r[0] for r in win._last_rows) == [10, 12]
    # derived-table wrap: FROM (SELECT …) AS "subquery", still executable
    win._derived_alias.setText("london_orders")
    win._derived_cb.setChecked(True)
    app.processEvents()
    gen = win._generated.toPlainText()
    assert 'FROM (SELECT "orders"."order_id"' in gen and 'AS "london_orders"' in gen
    win._execute_generated()
    assert win._worker.wait(5000)
    app.processEvents()
    assert sorted(r[0] for r in win._last_rows) == [10, 12]
    # workspace round-trip preserves the nested clause + derived wrapping
    captured = win._capture_workspace()
    assert captured["derived"] is True and captured["derived_alias"] == "london_orders"
    win._derived_cb.setChecked(False)
    win._where.clear(); win._rebuild_query()
    app.processEvents()
    win._apply_workspace_data(captured)
    app.processEvents()
    assert win._derived_cb.isChecked()
    assert win._where and win._where[0].subquery is not None
    assert "IN (SELECT" in win._generated.toPlainText()
    win.close()


def test_background_profile_and_health_workers(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from ui.main_window import _HealthWorker, _ProfileWorker
    app = QApplication.instance() or QApplication([])
    db = tmp_path / "nofk2.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT);"
                    "CREATE TABLE invoices(id INTEGER PRIMARY KEY, user_code INTEGER, total REAL);"
                    "CREATE TABLE logs(message TEXT, ref INTEGER);"
                    "INSERT INTO users VALUES (1,'ada'),(2,'alan'),(3,'grace');"
                    "INSERT INTO invoices VALUES (1,1,9.0),(2,2,4.0),(3,1,7.0);"
                    "INSERT INTO logs VALUES ('x',99),('y',100);")
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(db))
    got = []
    prof = _ProfileWorker(adapter, schema)
    prof.done.connect(got.append)
    prof.start()
    assert prof.wait(10000)
    app.processEvents()
    assert got and any(r.from_table == "invoices" and r.to_table == "users" for r in got[0])

    findings_got = []
    health = _HealthWorker(adapter, schema)
    health.done.connect(findings_got.append)
    health.start()
    assert health.wait(10000)
    app.processEvents()
    cats = {f.category for f in findings_got[0]}
    assert "no_primary_key" in cats  # logs table
    adapter.close()
