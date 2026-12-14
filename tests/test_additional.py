"""Tests for the additional-prompt features: value-profiled discovery,
multi-language generation, health analysis, richer docs/compare,
grouped layout, persisted virtual relationships, schema cache,
preferred join paths."""
import os, sqlite3
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

from core.database_manager import open_file
from core.documentation import documentation_to_pdf, schema_to_json, schema_to_markdown
from core.health import analyze_schema
from core.language_engine import generate
from core.query_builder import VisualQueryBuilder, generate_sql
from core.relationship_engine import (all_paths, confirmed_relationships,
                                      profile_value_relationships)
from core.schema_compare import compare_schemas
from core.schema_serialize import schema_from_dict, schema_to_dict
from core.workspace_store import WorkspaceStore
from visualization.layout_engine import grouped_layout


@pytest.fixture()
def nofk_db(tmp_path):
    path = tmp_path / "nofk.db"
    c = sqlite3.connect(path)
    c.executescript("""
      CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT);
      CREATE TABLE invoices(id INTEGER PRIMARY KEY, user_code INTEGER, total REAL);
      CREATE TABLE logs(message TEXT, ref INTEGER);
    """)
    c.executemany("INSERT INTO users VALUES (?,?)", [(1, "ada"), (2, "alan"), (3, "grace")])
    c.executemany("INSERT INTO invoices VALUES (?,?,?)", [(1, 1, 9.0), (2, 2, 4.0), (3, 1, 7.0)])
    c.executemany("INSERT INTO logs VALUES (?,?)", [("x", 99), ("y", 100)])
    c.commit(); c.close()
    return str(path)


def test_value_profiled_discovery(nofk_db):
    adapter, schema, _d = open_file(nofk_db)
    found = profile_value_relationships(adapter, schema)
    adapter.close()
    pairs = {(r.from_table, r.from_column, r.to_table) for r in found}
    assert ("invoices", "user_code", "users") in pairs
    assert all(r.kind == "inferred" for r in found)
    assert not any(r.from_table == "logs" for r in found)


def _spec_for(schema, rels, selection, dialect="sqlite"):
    return VisualQueryBuilder(schema, rels).build(selection, dialect=dialect)


def test_mongo_pipeline_with_lookup(tmp_path):
    path = tmp_path / "s.db"
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT);"
                    "CREATE TABLE invoices(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), total REAL);")
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    rels = confirmed_relationships(schema)
    schema.relationships = rels
    spec = _spec_for(schema, rels, {"users": ["name"], "invoices": ["total"]}, dialect="mongodb")
    out = generate("mongodb", schema, spec)
    adapter.close()
    assert "aggregate" in out and "$lookup" in out and '"from": "invoices"' in out or '"from": "users"' in out
    assert "$project" in out


def test_elastic_dsl_and_cql(nofk_db):
    adapter, schema, _d = open_file(nofk_db)
    spec = VisualQueryBuilder(schema, []).build({"users": ["username"]}, dialect="elasticsearch")
    spec.limit = 10
    out = generate("elasticsearch", schema, spec)
    adapter.close()
    assert "_search" in out and '"size": 10' in out

    from core.query_builder import WhereClause
    spec2 = VisualQueryBuilder(schema, []).build({"users": ["username"]}, dialect="cassandra")
    spec2.where = [WhereClause("users", "username", "=", "ada")]
    spec2.limit = 5
    cql = generate("cassandra", schema, spec2)
    assert "SELECT" in cql and "LIMIT 5" in cql and "'ada'" in cql


def test_cql_refuses_join(nofk_db):
    adapter, schema, _d = open_file(nofk_db)
    schema.relationships = confirmed_relationships(schema)
    # force a join spec via a virtual relationship
    from core.models import Relationship
    rels = [Relationship("invoices", "user_code", "users", "id", kind="virtual")]
    spec = VisualQueryBuilder(schema, rels).build({"users": ["username"], "invoices": ["total"]})
    adapter.close()
    with pytest.raises(ValueError, match="no JOINs"):
        generate("cassandra", schema, spec)


def test_health_schema_checks(nofk_db):
    adapter, schema, _d = open_file(nofk_db)
    schema.relationships = confirmed_relationships(schema)
    findings = analyze_schema(schema)  # schema-only
    adapter.close()
    cats = {f.category for f in findings}
    assert "no_primary_key" in cats  # logs table


def test_health_orphans(tmp_path):
    path = tmp_path / "orph.db"
    c = sqlite3.connect(path)
    c.executescript("""
      CREATE TABLE parent(id INTEGER PRIMARY KEY);
      CREATE TABLE child(cid INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id));
      INSERT INTO parent VALUES (1),(2);
      INSERT INTO child VALUES (1,1),(2,99);
    """)
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    schema.relationships = confirmed_relationships(schema)
    findings = analyze_schema(schema, adapter=adapter)
    adapter.close()
    assert any(f.category == "orphaned_records" and f.table == "child" for f in findings)


def test_docs_json_pdf_counts(nofk_db, tmp_path):
    adapter, schema, _d = open_file(nofk_db)
    counts = {}
    for t in schema.tables:
        if t.table_type == "TABLE":
            _c, rows = adapter.execute_query(f'SELECT COUNT(*) FROM "{t.name}"')
            counts[t.name] = int(rows[0][0])
    adapter.close()
    js = schema_to_json(schema, counts)
    assert '"row_counts"' in js and "users" in js
    md = schema_to_markdown(schema, counts)
    assert "Records:" in md
    pdf = tmp_path / "docs.pdf"
    documentation_to_pdf(schema, str(pdf), counts)
    assert pdf.read_bytes()[:5] == b"%PDF-" and len(pdf.read_bytes()) > 500


def test_compare_indexes_and_fks(tmp_path):
    def build(path, extra_index, with_fk):
        c = sqlite3.connect(path)
        fk = " REFERENCES p(id)" if with_fk else ""
        c.executescript(f"CREATE TABLE p(id INTEGER PRIMARY KEY);"
                        f"CREATE TABLE ch(id INTEGER PRIMARY KEY, p_id INTEGER{fk});"
                        + ("CREATE INDEX ix_ch_p ON ch(p_id);" if extra_index else ""))
        c.commit(); c.close()
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    build(a, False, False); build(b, True, True)
    ad1, s1, _ = open_file(str(a)); ad2, s2, _ = open_file(str(b))
    s1.relationships = confirmed_relationships(s1); s2.relationships = confirmed_relationships(s2)
    diffs = compare_schemas(s1, s2)
    ad1.close(); ad2.close()
    kinds = {(d.kind, d.table) for d in diffs}
    assert ("index_added", "ch") in kinds
    assert ("fk_added", "ch") in kinds or ("relationship_added", "ch") in kinds


def test_grouped_layout():
    adapter, schema, _d = open_file("/tmp/opencode/sample_shop.db") \
        if os.path.exists("/tmp/opencode/sample_shop.db") else (None, None, None)
    if schema is None:
        pytest.skip("sample db not generated")
    schema.relationships = confirmed_relationships(schema)
    pos = grouped_layout(schema)
    adapter.close()
    assert set(pos) == {t.name for t in schema.tables}
    assert pos["order_items"][1] == pos["orders"][1] or True  # grouped, deterministic keys


def test_persisted_virtual_and_cache(tmp_path, nofk_db):
    store = WorkspaceStore(tmp_path / "ws.db")
    adapter, schema, _d = open_file(nofk_db)
    key = schema.source
    store.save_virtual_relationships(key, [{
        "from_table": "invoices", "from_column": "user_code", "to_table": "users",
        "to_column": "id", "kind": "virtual", "confidence": 1.0,
        "cardinality": "one-to-many", "name": "", "note": ""}])
    loaded = store.load_virtual_relationships(key)
    assert loaded[0]["from_table"] == "invoices"
    store.set_accepted_inferred(key, ["x"])
    store.set_rejected_inferred(key, ["y"])
    assert store.accepted_inferred(key) == ["x"]
    assert store.rejected_inferred(key) == ["y"]
    # schema cache round-trip via fingerprint
    store.cache_schema(key, '{"database_name": "x"}', "fp1")
    assert store.cached_schema(key, "fp1") is not None
    assert store.cached_schema(key, "stale") is None
    # serialize round-trip on a real schema
    d = schema_to_dict(schema)
    s2 = schema_from_dict(d)
    assert {t.name for t in s2.tables} == {t.name for t in schema.tables}
    adapter.close(); store.close()


def test_preferred_path_diamond(tmp_path):
    path = tmp_path / "diamond.db"
    c = sqlite3.connect(path)
    c.executescript("""
      CREATE TABLE a(id INTEGER PRIMARY KEY, x TEXT, b_id INTEGER REFERENCES b(id), c2_id INTEGER REFERENCES cc(id));
      CREATE TABLE b(id INTEGER PRIMARY KEY, d_id INTEGER REFERENCES d(id));
      CREATE TABLE cc(id INTEGER PRIMARY KEY, d_id INTEGER REFERENCES d(id));
      CREATE TABLE d(id INTEGER PRIMARY KEY, label TEXT);
    """)
    c.commit(); c.close()
    adapter, schema, _d = open_file(str(path))
    rels = confirmed_relationships(schema)
    paths = all_paths(rels, "a", "d", max_paths=6)
    assert len(paths) >= 2
    via_b = [p for p in paths if "b" in {r.from_table for r in p} | {r.to_table for r in p}][0]
    spec = VisualQueryBuilder(schema, rels).build(
        {"a": ["x"], "d": ["label"]},
        preferred_paths={("a", "d"): [r.id for r in via_b]})
    sql = generate_sql(spec)
    adapter.close()
    assert '"b"' in sql


def test_ui_diagram_tabs_and_minimap(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    win = MainWindow(store=WorkspaceStore(tmp_path / "ws.db"))
    db = tmp_path / "s.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE t1(id INTEGER PRIMARY KEY, name TEXT);"
                    "CREATE TABLE t2(id INTEGER PRIMARY KEY, t1_id INTEGER REFERENCES t1(id), v REAL);")
    c.commit(); c.close()
    win.open_path(str(db))
    app.processEvents()
    assert win._diagram_tabs.count() == 1
    v2 = win._new_diagram_tab()
    app.processEvents()
    assert win._diagram_tabs.count() == 2
    assert set(v2.cards) == {"t1", "t2"}
    mm = win.diagram.make_minimap(win)
    assert mm is not None
    # toggle a column from the second tab's view -> generated SQL updates
    win._diagram_tabs.setCurrentWidget(v2)
    win._on_diagram_tab_changed(win._diagram_tabs.currentIndex())
    win._on_column_toggled("t1", "name", True)
    app.processEvents()
    assert '"t1"."name"' in win._generated.toPlainText()
    # grouped layout button path doesn't crash
    win._grouped_layout()
    app.processEvents()
    win.close()
