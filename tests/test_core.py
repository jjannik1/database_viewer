"""Core-engine tests: adapter, detection, relationships, query builder,
dialects, layout, exporters, compare/docs, workspace store, SQL utils."""
import sqlite3
import pytest

from adapters.base import ConnectionConfig
from core.database_manager import detect_file, open_database, open_file
from core.dialect_manager import quote_ident
from core.documentation import schema_to_html, schema_to_markdown
from core.models import Schema, Table, Column, Relationship
from core.query_builder import (VisualQueryBuilder, WhereClause, OrderClause,
                                generate_sql, generate_parameterized)
from core.relationship_engine import (NoJoinPathError, confirmed_relationships,
                                      detect_many_to_many, find_join_path,
                                      inferred_relationships)
from core.schema_compare import compare_schemas
from core.sql_utils import format_sql, is_destructive
from core.workspace_store import WorkspaceStore
from visualization.exporters import export_pdf, export_png, export_svg
from visualization.layout_engine import auto_layout, grid_layout


SHOP = """
CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, first_name TEXT, email TEXT UNIQUE);
CREATE TABLE products(product_id INTEGER PRIMARY KEY, name TEXT, price REAL);
CREATE TABLE orders(order_id INTEGER PRIMARY KEY,
  customer_id INTEGER REFERENCES customers(customer_id), total REAL, order_date TEXT);
CREATE TABLE order_items(item_id INTEGER PRIMARY KEY,
  order_id INTEGER REFERENCES orders(order_id),
  product_id INTEGER REFERENCES products(product_id), quantity INTEGER);
CREATE VIEW v_orders AS SELECT order_id, total FROM orders;
"""


@pytest.fixture()
def shop_db(tmp_path):
    path = tmp_path / "shop.db"
    conn = sqlite3.connect(path)
    conn.executescript(SHOP)
    conn.executemany("INSERT INTO customers VALUES (?,?,?)",
                     [(1, "Ada", "ada@x.io"), (2, "Alan", None)])
    conn.executemany("INSERT INTO orders VALUES (?,?,?,?)",
                     [(1, 1, 10.0, "2024-01-01"), (2, 1, 20.0, "2024-01-02"),
                      (3, 2, 5.0, "2024-01-03")])
    conn.executemany("INSERT INTO order_items VALUES (?,?,?,?)",
                     [(1, 1, 1, 2), (2, 1, 2, 1)])
    conn.commit(); conn.close()
    return str(path)


@pytest.fixture()
def opened(shop_db):
    adapter, schema, det = open_file(shop_db)
    rels = confirmed_relationships(schema)
    schema.relationships = rels
    yield adapter, schema, rels
    adapter.close()


# -- detection -------------------------------------------------------------
def test_detect_sqlite_by_signature(shop_db):
    det = detect_file(shop_db)
    assert det.adapter_id == "sqlite" and det.confidence == "signature"


def test_detect_unknown(tmp_path):
    f = tmp_path / "mystery.bin"; f.write_bytes(b"NOTADB" + b"\x00" * 32)
    det = detect_file(str(f))
    assert det.adapter_id is None


# -- adapter inspection -----------------------------------------------------
def test_inspect_schema(opened):
    _a, schema, rels = opened
    names = {t.name for t in schema.tables}
    assert {"customers", "products", "orders", "order_items", "v_orders"} <= names
    customers = schema.table("customers")
    assert customers.pk_columns[0].name == "customer_id"
    assert customers.column("email").unique is True
    orders = schema.table("orders")
    assert orders.foreign_keys and orders.foreign_keys[0].to_table == "customers"
    assert len(rels) == 3


def test_readonly_does_not_modify(opened, shop_db):
    import hashlib
    before = hashlib.sha256(open(shop_db, "rb").read()).hexdigest()
    opened[0].inspect_schema()
    opened[0].fetch_page("orders")
    after = hashlib.sha256(open(shop_db, "rb").read()).hexdigest()
    assert before == after


def test_fetch_page_pagination_and_search(opened):
    adapter = opened[0]
    cols, rows, total = adapter.fetch_page("orders", page=1, page_size=2)
    assert cols == ["order_id", "customer_id", "total", "order_date"]
    assert len(rows) == 2 and total == 3
    _c, rows2, _t = adapter.fetch_page("orders", page=2, page_size=2)
    assert len(rows2) == 1 and rows2[0][0] == 3
    _c, rows3, total3 = adapter.fetch_page("orders", search="2024-01-01")
    assert total3 == 1


def test_execute_query(opened):
    cols, rows = opened[0].execute_query("SELECT first_name FROM customers ORDER BY customer_id")
    assert cols == ["first_name"] and rows == [("Ada",), ("Alan",)]


# -- relationships ----------------------------------------------------------
def test_cardinality(opened):
    _a, _s, rels = opened
    rel = [r for r in rels if r.from_table == "orders"][0]
    assert rel.cardinality == "one-to-many" and rel.kind == "confirmed"


def test_inferred_when_fk_missing(tmp_path):
    path = tmp_path / "nofk.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
      CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, name TEXT);
      CREATE TABLE orders(order_id INTEGER PRIMARY KEY, customer_id INTEGER, total REAL);
    """); conn.commit(); conn.close()
    adapter, schema, _d = open_file(str(path))
    inferred = inferred_relationships(schema)
    adapter.close()
    assert any(r.kind == "inferred" and r.from_table == "orders"
               and r.to_table == "customers" for r in inferred)


def test_join_path_bfs(opened):
    _a, _s, rels = opened
    path = find_join_path(rels, "customers", "order_items")
    involved = set()
    for r in path:
        involved |= {r.from_table, r.to_table}
    assert len(path) == 2 and involved == {"customers", "orders", "order_items"}


def test_no_path_raises(opened):
    rels = opened[2]
    with pytest.raises(NoJoinPathError):
        find_join_path(rels, "customers", "nonexistent_table")


# -- query builder ----------------------------------------------------------
def _spec(opened, selection, dialect="sqlite"):
    _a, schema, rels = opened
    return VisualQueryBuilder(schema, rels).build(selection, dialect=dialect)


def test_spec_example_from_prompt(opened):
    spec = _spec(opened, {"customers": ["first_name", "last_name"] if False else ["first_name"],
                          "orders": ["order_date", "total"],
                          "order_items": ["quantity"]})
    sql = generate_sql(spec, "sqlite")
    assert 'SELECT "customers"."first_name", "orders"."order_date", "orders"."total", "order_items"."quantity"' in sql
    assert 'FROM "customers"' in sql
    assert 'INNER JOIN "orders" ON "customers"."customer_id" = "orders"."customer_id"' in sql
    assert 'INNER JOIN "order_items" ON "orders"."order_id" = "order_items"."order_id"' in sql


def test_builder_never_invents_join(opened, tmp_path):
    path = tmp_path / "iso.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE a(id INTEGER PRIMARY KEY, x TEXT);"
                       "CREATE TABLE b(id INTEGER PRIMARY KEY, y TEXT);")
    conn.commit(); conn.close()
    adapter, schema, _d = open_file(str(path))
    builder = VisualQueryBuilder(schema, confirmed_relationships(schema))
    with pytest.raises(NoJoinPathError):
        builder.build({"a": ["x"], "b": ["y"]})
    adapter.close()


def test_dialect_quoting_and_limit(opened):
    spec = _spec(opened, {"orders": ["order_id"]}, dialect="sqlserver")
    spec.limit = 5
    sql = generate_sql(spec, "sqlserver")
    assert "SELECT TOP 5" in sql and "[orders].[order_id]" in sql
    spec2 = _spec(opened, {"orders": ["order_id"]}, dialect="mysql")
    spec2.limit = 5
    sql2 = generate_sql(spec2, "mysql")
    assert "`orders`.`order_id`" in sql2 and "LIMIT 5" in sql2
    spec3 = _spec(opened, {"orders": ["order_id"]}, dialect="oracle")
    spec3.limit = 7
    assert "FETCH FIRST 7 ROWS ONLY" in generate_sql(spec3, "oracle")


def test_where_group_order_distinct(opened):
    spec = _spec(opened, {"orders": ["customer_id"]})
    spec.where = [WhereClause("orders", "total", ">", 10)]
    spec.group_by = [("orders", "customer_id")]
    spec.order_by = [OrderClause("orders", "customer_id", "DESC")]
    spec.distinct = True
    sql = generate_sql(spec)
    assert "DISTINCT" in sql and '"orders"."total" > 10' in sql
    assert "GROUP BY" in sql and "DESC" in sql


def test_join_type_override(opened):
    _a, schema, rels = opened
    rel = [r for r in rels if r.from_table == "orders" and r.to_table == "customers"][0]
    key = (rel.from_table, rel.from_column, rel.to_table, rel.to_column)
    spec = VisualQueryBuilder(schema, rels).build(
        {"customers": ["first_name"], "orders": ["total"]},
        join_type_overrides={key: "LEFT JOIN"})
    assert "LEFT JOIN" in generate_sql(spec)


def test_parameterized_generation(opened):
    spec = _spec(opened, {"customers": ["first_name"]})
    spec.where = [WhereClause("customers", "first_name", "=", "Ada")]
    sql, params = generate_parameterized(spec, "sqlite")
    assert "?" in sql and params == ["Ada"] and "'Ada'" not in sql


def test_injection_value_is_escaped(opened):
    spec = _spec(opened, {"customers": ["first_name"]})
    spec.where = [WhereClause("customers", "first_name", "=", "x'; DROP TABLE customers; --")]
    sql = generate_sql(spec)
    assert "''; DROP" in sql  # quote doubled, stays a literal


# -- layout / export --------------------------------------------------------
def test_auto_layout_places_parents_left(opened):
    _a, schema, _r = opened
    pos = auto_layout(schema)
    assert set(pos) == {t.name for t in schema.tables}
    assert pos["customers"][0] < pos["orders"][0] < pos["order_items"][0]


def test_exports(opened, tmp_path):
    _a, schema, _r = opened
    pos = auto_layout(schema)
    svg = tmp_path / "d.svg"; export_svg(schema, pos, str(svg))
    assert "<svg" in svg.read_text() and "customers" in svg.read_text()
    png = tmp_path / "d.png"; export_png(schema, pos, str(png))
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    pdf = tmp_path / "d.pdf"; export_pdf(schema, pos, str(pdf))
    assert pdf.read_bytes()[:5] == b"%PDF-"


# -- compare / docs / store / utils ----------------------------------------
def test_compare_and_docs(opened):
    _a, schema, _r = opened
    other = Schema(database_name="other", dialect="sqlite",
                   tables=[Table(name="customers", columns=[Column("customer_id", "INTEGER", primary_key=True)]),
                           Table(name="extra", columns=[Column("id", "INTEGER")])])
    diffs = compare_schemas(schema, other)
    kinds = {(d.kind, d.table) for d in diffs}
    assert ("table_added", "extra") in kinds
    assert ("column_removed", "customers") in kinds
    md = schema_to_markdown(schema)
    assert "# Database Documentation" in md and "customers" in md
    assert "<html" in schema_to_html(schema)


def test_workspace_store(tmp_path):
    store = WorkspaceStore(tmp_path / "ws.db")
    positions = {"a": (1.0, 2.0)}
    store.save_layout("L1", "shop.db", positions)
    assert store.load_layout("L1") == positions
    store.add_recent("/x/shop.db", "sqlite")
    assert store.recents()[0]["path"] == "/x/shop.db"
    store.add_history("SELECT 1", "sqlite", True, 5)
    assert store.history()[0]["sql"] == "SELECT 1"
    store.save_query("q1", "SELECT 1", "sqlite")
    assert store.saved_queries()[0]["name"] == "q1"
    store.save_profile("prod", {"adapter_id": "postgresql", "kind": "remote",
                                "host": "db.local", "port": 5432, "database": "app",
                                "username": "reader", "extra": {}})
    assert store.profiles()[0]["host"] == "db.local"
    assert "password" not in store.profiles()[0]
    store.close()


def test_destructive_detection_and_format():
    assert is_destructive("DROP TABLE x") is True
    assert is_destructive("DELETE FROM t WHERE id=1") is True
    assert is_destructive("SELECT * FROM t") is False
    assert "select" in format_sql("select a from t where a=1").lower()


def test_quote_ident():
    assert quote_ident("my col", "postgresql") == '"my col"'
    assert quote_ident("t", "mysql") == "`t`"
    assert quote_ident("t", "sqlserver") == "[t]"


def test_many_to_many_detection(tmp_path):
    path = tmp_path / "m2m.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
      CREATE TABLE students(id INTEGER PRIMARY KEY, name TEXT);
      CREATE TABLE courses(id INTEGER PRIMARY KEY, title TEXT);
      CREATE TABLE enrollments(student_id INTEGER REFERENCES students(id),
                               course_id INTEGER REFERENCES courses(id),
                               PRIMARY KEY(student_id, course_id));
    """); conn.commit(); conn.close()
    adapter, schema, _d = open_file(str(path))
    schema.relationships = confirmed_relationships(schema)
    pairs = detect_many_to_many(schema, schema.relationships)
    adapter.close()
    assert ("courses", "students") in pairs
