"""Functions for every database language: catalogue coverage + descriptions,
per-dialect rendering, error identification (unknown / wrong dialect /
wrong arg count / aggregate in WHERE / type mismatch / missing OVER),
functions in WHERE clauses (SQL + parameterised execution, MongoDB $expr,
Cassandra DATEOF, Elasticsearch/Redis honest refusal), the ƒx UI pickers
and reference dialog, editor linting, and workspace round-trip."""
import json
import os
import sqlite3

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

from core.dialect_manager import DIALECTS, list_dialects
from core.function_catalog import (categories_for_dialect,
                                   function_description_text,
                                   functions_for_dialect, get_function,
                                   lint_sql, render_function_expr,
                                   render_name, validate_function,
                                   validate_query_functions)


# --------------------------------------------------------------- catalogue
def test_catalogue_covers_every_language_with_descriptions():
    assert set(DIALECTS) == {d for d, _ in list_dialects()}
    for dialect in DIALECTS:
        specs = functions_for_dialect(dialect)
        assert len(specs) >= 5, (dialect, len(specs))
        for s in specs:
            assert s.name and s.description and s.example, (dialect, s.id)
            assert len(s.description) >= 15 and len(s.example) >= 3
    # SQL dialects are rich; NoSQL languages are honest but present.
    for d in ("sqlite", "postgresql", "mysql", "mariadb", "sqlserver",
              "oracle", "duckdb", "cockroachdb"):
        assert len(functions_for_dialect(d, builder_only=True)) >= 20, d
        assert "aggregate" in categories_for_dialect(d)
    assert len(functions_for_dialect("mongodb")) >= 10
    assert {"$toUpper"} <= {render_name(s, "mongodb")
                             for s in functions_for_dialect("mongodb")}
    # Redis has commands, not scalar functions: catalogued, builder=False.
    redis = functions_for_dialect("redis")
    assert {s.name for s in redis} >= {"GET", "SET", "SCAN"}
    assert functions_for_dialect("redis", builder_only=True) == []
    assert any(s.id == "dateof" for s in functions_for_dialect("cassandra"))
    assert any(s.id == "es_cardinality" for s in functions_for_dialect("elasticsearch"))
    # descriptions mention dialect spelling when it differs
    spec = get_function("length", "sqlserver")
    assert "LEN" in function_description_text(spec, "sqlserver")


def test_per_dialect_rendering():
    col = '"t"."name"'
    assert render_function_expr("length", col, "sqlserver") == f'LEN({col})'
    assert render_function_expr("length", col, "sqlite") == f'LENGTH({col})'
    assert render_function_expr("ceil", '"t"."price"', "sqlserver") == 'CEILING("t"."price")'
    assert render_function_expr("substring", col, "oracle", ["1", "3"]) == f"SUBSTR({col}, 1, 3)"
    assert render_function_expr("substring", col, "postgresql", ["1", "3"]) == f"SUBSTRING({col}, 1, 3)"
    assert (render_function_expr("year", '"t"."d"', "postgresql")
            == 'EXTRACT(YEAR FROM "t"."d")')
    assert (render_function_expr("year", '"t"."d"', "sqlite")
            == "CAST(strftime('%Y', \"t\".\"d\") AS INTEGER)")
    assert render_function_expr("count_distinct", col, "sqlite") == f"COUNT(DISTINCT {col})"
    # unknown names render plainly (validation reports them separately)
    assert render_function_expr("FOOO", col, "sqlite") == f"FOOO({col})"


# --------------------------------------------------------------- validation
def _codes(issues):
    return [(i.severity, i.code) for i in issues]


def test_validate_function_errors():
    # unknown function, with a suggestion
    iss = validate_function("sqlite", "FOOO", "select", 1)
    assert _codes(iss) == [("error", "unknown_function")]
    assert "Did you mean" in iss[0].suggestion or "reference" in iss[0].suggestion
    # right function, wrong dialect spelling (LEN is SQL Server, not SQLite)
    assert _codes(validate_function("sqlite", "LEN", "select", 1, "TEXT")) == \
        [("error", "unsupported_dialect")]
    assert validate_function("sqlserver", "LEN", "select", 1, "TEXT") == []
    # aggregate in WHERE is the classic mistake
    iss = validate_function("sqlite", "SUM", "where", 1, "REAL")
    assert _codes(iss) == [("error", "aggregate_in_where")]
    assert "HAVING" in iss[0].suggestion
    assert validate_function("sqlite", "SUM", "having", 1, "REAL") == []
    # wrong argument counts (column counts as the first)
    assert ("error", "wrong_arg_count") in _codes(
        validate_function("sqlite", "REPLACE", "select", 2, "TEXT"))
    assert ("error", "wrong_arg_count") in _codes(
        validate_function("sqlite", "UPPER", "select", 2, "TEXT"))
    assert validate_function("sqlite", "REPLACE", "select", 3, "TEXT") == []
    assert validate_function("sqlite", "ROUND", "select", 2, "REAL") == []
    # type mismatch: UPPER on an integer column
    assert ("error", "type_mismatch") in _codes(
        validate_function("sqlite", "UPPER", "where", 1, "INTEGER"))
    # zero-arg / special-syntax functions from the visual builder
    assert ("error", "reference_only") in _codes(
        validate_function("sqlite", "CAST", "select", 2, None, check_builder=True))
    assert ("error", "wrong_arg_count") in _codes(
        validate_function("sqlite", "NOW", "select", 1, None))
    # valid uses are clean
    assert validate_function("sqlite", "UPPER", "where", 1, "TEXT") == []
    assert validate_function("sqlite", "YEAR", "where", 1, "DATE") == []
    assert validate_function("postgresql", "YEAR", "where", 1, "DATE") == []
    assert validate_function("mongodb", "$toUpper", "where", 1, "TEXT") == []
    # date function on ISO-text dates (SQLite) is a warning, not an error
    iss = validate_function("sqlite", "YEAR", "where", 1, "TEXT")
    assert _codes(iss) == [("warning", "type_mismatch")]


def test_lint_sql_identifies_errors():
    assert [i.code for i in lint_sql("SELECT * FROM t WHERE SUM(x) > 1", "sqlite")] == \
        ["aggregate_in_where"]
    assert [i.code for i in lint_sql("SELECT LEN(name) FROM t", "sqlite")] == \
        ["unsupported_dialect"]
    assert lint_sql("SELECT LEN(name) FROM t", "sqlserver") == []
    assert [i.code for i in lint_sql("SELECT REPLACE(name, 'a') FROM t", "sqlite")] == \
        ["wrong_arg_count"]
    assert [i.code for i in lint_sql("SELECT ROW_NUMBER() FROM t", "postgresql")] == \
        ["missing_over"]
    assert lint_sql("SELECT ROW_NUMBER() OVER (ORDER BY x) FROM t", "postgresql") == []
    iss = lint_sql("SELECT FOOO(x), BAAAAR(y) FROM t", "sqlite")
    assert [i.code for i in iss] == ["unknown_function", "unknown_function"]
    assert all(i.severity == "warning" for i in iss)  # may be user-defined
    # valid scalar use in WHERE lints clean, glue keywords are ignored
    assert lint_sql("SELECT UPPER(name) FROM t WHERE UPPER(name) = 'ADA'", "sqlite") == []
    assert lint_sql("SELECT CAST(x AS INTEGER) FROM t", "sqlite") == []
    assert lint_sql("SELECT strftime('%Y', d) FROM t", "sqlite") == []
    assert lint_sql("SELECT * FROM t WHERE x IN (1, 2)", "sqlite") == []
    assert lint_sql("", "sqlite") == []


# ------------------------------------------------------- SQL builder + WHERE
def _fn_db(tmp_path):
    from core.database_manager import open_file
    path = tmp_path / "fn.db"
    c = sqlite3.connect(path)
    c.executescript("""
      CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, total REAL, order_date TEXT);
      INSERT INTO t VALUES (1,'ada',9.56,'2026-03-04'),(2,'Alan',-4.2,'2025-01-01'),
                           (3,'GRACE',7.0,'2026-12-01');
    """)
    c.commit(); c.close()
    return open_file(str(path))


def test_sql_select_and_where_functions_execute_parameterized(tmp_path):
    from core.query_builder import (VisualQueryBuilder, WhereClause,
                                    generate_parameterized, generate_sql)
    adapter, schema, _d = _fn_db(tmp_path)
    spec = VisualQueryBuilder(schema, []).build(
        {"t": ["name", "total"]}, dialect="sqlite")
    spec.selects[0].function = "upper"
    spec.selects[1].function = "round"
    spec.selects[1].function_args = [1]
    spec.selects[1].alias = "rounded"
    spec.where = [WhereClause("t", "name", "=", "ADA", function="upper"),
                  WhereClause("t", "order_date", "=", 2026, function="year"),
                  WhereClause("t", "total", ">", -10, function="abs")]
    sql = generate_sql(spec)
    assert 'UPPER("t"."name")' in sql and 'ROUND("t"."total", 1)' in sql
    assert "CAST(strftime('%Y'" in sql and 'ABS("t"."total") > -10' in sql
    psql, params = generate_parameterized(spec, "sqlite")
    # SELECT-function args bind first (textual order), then WHERE fn args/values
    assert params == [1, "ADA", 2026, -10]
    cols, rows = adapter.execute_query(psql, params)
    assert rows == [("ADA", 9.6)]
    # no errors (the YEAR-on-TEXT note is only a warning: ISO text dates work)
    issues = validate_query_functions(spec, "sqlite", schema)
    assert [i for i in issues if i.severity == "error"] == []
    adapter.close()


def test_sql_count_distinct_and_aggregate_validation(tmp_path):
    from core.query_builder import VisualQueryBuilder, WhereClause, generate_sql
    adapter, schema, _d = _fn_db(tmp_path)
    spec = VisualQueryBuilder(schema, []).build({"t": ["order_date"]}, dialect="sqlite")
    spec.selects[0].function = "count_distinct"
    assert "COUNT(DISTINCT" in generate_sql(spec)
    _c, rows = adapter.execute_query(generate_sql(spec))
    assert rows == [(3,)]
    # aggregate wrapped in WHERE: generated for visibility but flagged
    bad = VisualQueryBuilder(schema, []).build({"t": ["name"]}, dialect="sqlite")
    bad.where = [WhereClause("t", "total", ">", 5, function="sum")]
    assert "SUM(" in generate_sql(bad)
    codes = [i.code for i in validate_query_functions(bad, "sqlite", schema)]
    assert codes == ["aggregate_in_where"]
    adapter.close()


# ------------------------------------------------------------------- NoSQL
def test_nosql_function_generation_and_refusals():
    from core.language_engine import generate
    from core.models import Column, Schema, Table
    from core.query_builder import QuerySpec, SelectedColumn, WhereClause
    schema = Schema(database_name="x", dialect="mongodb")
    schema.tables = [Table("users", columns=[Column("name", "TEXT"),
                                             Column("age", "INTEGER")])]
    # MongoDB: scalar functions become operators; WHERE uses $expr
    spec = QuerySpec(dialect="mongodb", from_table="users",
                     selects=[SelectedColumn("users", "name", function="upper", alias="NAME"),
                              SelectedColumn("users", "age", function="abs")],
                     where=[WhereClause("users", "age", ">", 30, function="abs"),
                            WhereClause("users", "name", "=", "ada", function="upper")])
    out = generate("mongodb", schema, spec)
    assert '"$toUpper": "$name"' in out and '"$abs": "$age"' in out
    assert '"$expr": {"$gt": [{"$abs": "$age"}, 30]}' in out
    assert '"$expr": {"$eq": [{"$toUpper": "$name"}, "ada"]}' in out
    # MongoDB has no COUNT accumulator in the builder: honest refusal
    with pytest.raises(ValueError, match="not available in mongodb"):
        generate("mongodb", schema, QuerySpec(
            dialect="mongodb", from_table="users",
            selects=[SelectedColumn("users", "age", aggregate="COUNT")]))
    # Cassandra: DATEOF in SELECT and WHERE
    cspec = QuerySpec(dialect="cassandra", from_table="ks.events",
                      selects=[SelectedColumn("ks.events", "created_at", function="dateof")],
                      where=[WhereClause("ks.events", "created_at", ">=", "2026-01-01",
                                         function="dateof")])
    cout = generate("cassandra", schema, cspec)
    assert "SELECT DATEOF(created_at)" in cout and "DATEOF(created_at) >= '2026-01-01'" in cout
    # Elasticsearch: scalar UPPER has no Query-DSL equivalent -> refusal;
    # cardinality/value_count aggregations work.
    with pytest.raises(ValueError, match="not available in elasticsearch"):
        generate("elasticsearch", schema, QuerySpec(
            dialect="elasticsearch", from_table="idx",
            selects=[SelectedColumn("idx", "name", function="upper")]))
    eout = generate("elasticsearch", schema, QuerySpec(
        dialect="elasticsearch", from_table="idx",
        selects=[SelectedColumn("idx", "customer", function="cardinality"),
                 SelectedColumn("idx", "customer", aggregate="COUNT", alias="n")]))
    assert '"cardinality": {\n        "field": "customer"' in eout.replace("\n        ", "\n        ") or \
        '"cardinality"' in eout
    assert '"value_count"' in eout
    # Redis: no scalar functions at all -> refusal, never silent dropping
    with pytest.raises(ValueError):
        generate("redis", schema, QuerySpec(
            dialect="redis", from_table="keys",
            selects=[SelectedColumn("keys", "key", function="upper")]))


# ---------------------------------------------------------------------- UI
def _make_win(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core.workspace_store import WorkspaceStore
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    win = MainWindow(store=WorkspaceStore(tmp_path / "ws.db"))
    db = tmp_path / "fn.db"
    c = sqlite3.connect(db)
    c.executescript("""
      CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, total REAL, order_date TEXT);
      INSERT INTO t VALUES (1,'ada',9.56,'2026-03-04'),(2,'Alan',-4.2,'2025-01-01'),
                           (3,'GRACE',7.0,'2026-12-01');
    """)
    c.commit(); c.close()
    win.open_path(str(db))
    app.processEvents()
    return app, win


def _pick(combo, fn_id):
    idx = combo.findData(fn_id)
    assert idx >= 0, fn_id
    combo.setCurrentIndex(idx)


def test_ui_function_pickers_where_execution_and_reference(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    app, win = _make_win(tmp_path)
    win._on_column_toggled("t", "name", True)
    win._on_column_toggled("t", "total", True)
    win._on_column_toggled("t", "order_date", True)
    app.processEvents()
    # SELECT-field function via the picker (first field, UPPER), with description
    _pick(win._fn_box, "upper")
    app.processEvents()
    assert win._sel_functions[("t", "name")] == ("upper", [])
    assert 'UPPER("t"."name")' in win._generated.toPlainText()
    assert "upper case" in win._fn_desc.text().lower()
    # ROUND(total, 1) on the second field
    win._sel_list.setCurrentRow(1)
    _pick(win._fn_box, "round")
    win._fn_args_edit.setText("1")
    win._on_fn_args_changed()
    app.processEvents()
    assert 'ROUND("t"."total", 1)' in win._generated.toPlainText()
    assert win._sel_functions[("t", "total")] == ("round", [1])
    # WHERE function: YEAR(order_date) = 2026, through the WHERE row widgets
    win._field_combo.setCurrentText("t.order_date")
    _pick(win._gw_fn_box, "year")
    app.processEvents()
    assert "YEAR" in win._gw_fn_desc.text()
    win._where_val.setText("2026")
    win._add_where()
    app.processEvents()
    gen = win._generated.toPlainText()
    assert "CAST(strftime('%Y'" in gen and "= 2026" in gen
    assert win._where[0].function == "year"
    # explicit execution returns the two 2026 rows, upper-cased
    win._execute_generated()
    assert win._worker.wait(5000)
    app.processEvents()
    assert win._last_rows == [("ADA", 9.6, "2026-03-04"), ("GRACE", 7.0, "2026-12-01")]
    # ƒx reference dialog: every sqlite function with a description pane
    state = win._make_function_reference()
    assert state["list"].count() == len(functions_for_dialect("sqlite"))
    assert "COUNT" in state["list"].item(0).text()
    assert state["desc"].toPlainText()
    # search-everywhere indexes functions too
    hits = win._global_search_index("UPPER")
    assert any(h[1] == "function" for h in hits)
    win.close()


def test_ui_aggregate_in_where_and_editor_lint_block_execution(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    warned = []
    def fake_warn(*a, **k):
        warned.append(a)
        return QMessageBox.StandardButton.No
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(fake_warn))
    app, win = _make_win(tmp_path)
    win._on_column_toggled("t", "name", True)
    win._on_column_toggled("t", "total", True)
    app.processEvents()
    win._execute_generated()
    assert win._worker.wait(5000)
    app.processEvents()
    good_rows = list(win._last_rows)
    assert good_rows
    # aggregate in WHERE through the widgets: identified, execution blocked
    win._field_combo.setCurrentText("t.total")
    _pick(win._gw_fn_box, "sum")
    win._where_val.setText("5")
    win._add_where()
    app.processEvents()
    assert "cannot be used in WHERE" in win._gen_warn.text()
    win._execute_generated()
    app.processEvents()
    assert win._last_rows == good_rows  # unchanged: nothing executed
    assert any("Aggregate" in str(a) for a in warned)
    # unknown typed function in the SELECT picker is flagged as well
    win._sel_list.setCurrentRow(0)
    win._fn_box.setCurrentText("FOOO")
    app.processEvents()
    assert "Unknown function" in win._gen_warn.text()
    # editor lint: SUM in WHERE is blocked before execution
    ed = win._new_editor_tab()
    ed.setPlainText("SELECT name FROM t WHERE SUM(total) > 1")
    win._execute_active_editor()
    app.processEvents()
    assert win._last_rows == good_rows
    # ...while a valid scalar-function query in the editor runs
    ed.setPlainText("SELECT UPPER(name) FROM t WHERE UPPER(name) = 'ADA'")
    win._execute_active_editor()
    assert win._worker.wait(5000)
    app.processEvents()
    assert win._last_rows == [("ADA",)]
    win.close()


def test_ui_function_workspace_roundtrip(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    app, win = _make_win(tmp_path)
    win._on_column_toggled("t", "name", True)
    win._on_column_toggled("t", "total", True)
    app.processEvents()
    win._sel_list.setCurrentRow(1)
    _pick(win._fn_box, "abs")
    app.processEvents()
    win._field_combo.setCurrentText("t.name")
    _pick(win._gw_fn_box, "upper")
    win._where_val.setText("ADA")
    win._add_where()
    app.processEvents()
    captured = win._capture_workspace()
    assert captured["sel_functions"] == [["t", "total", "abs", []]]
    assert captured["where"][0]["function"] == "upper"
    win._clear_selection()
    app.processEvents()
    assert win._sel_functions == {}
    win._apply_workspace_data(captured)
    app.processEvents()
    assert win._sel_functions[("t", "total")] == ("abs", [])
    assert win._where[0].function == "upper"
    gen = win._generated.toPlainText()
    assert 'ABS("t"."total")' in gen and 'UPPER("t"."name") = \'ADA\'' in gen
    assert json.dumps(captured)  # still plain-data serialisable
    win.close()


def test_ui_functions_are_discoverable_and_scroll_into_view(tmp_path, monkeypatch):
    """Regression: the ƒx pickers sit far down the tall right-hand builder
    panel (content ~4x the viewport), so there must be a prominent entry
    point (toolbar + builder-top button) that scrolls them into view —
    and COUNT vs COUNT(DISTINCT …) must not look identical in the picker."""
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    app, win = _make_win(tmp_path)
    win.resize(1500, 900)
    win.show()
    app.processEvents()
    toolbar_texts = [a.text() for a in win.findChildren(type(win._make_toolbar()))] if False else \
        [a.text() for tb in win.findChildren(__import__("PySide6.QtWidgets", fromlist=["QToolBar"]).QToolBar)
         for a in tb.actions()]
    assert any("ƒx" in t for t in toolbar_texts), toolbar_texts
    labels = [win._fn_box.itemText(i) for i in range(win._fn_box.count())]
    assert "COUNT(DISTINCT …)" in labels and labels.count("COUNT") == 1
    # picker starts below the fold; the ƒx entry point scrolls it into view
    bar = win._right_scroll.verticalScrollBar()
    win._show_function_controls(open_dialog=False)
    app.processEvents()
    assert bar.value() > 0
    rendered = win._fn_box.mapTo(win._right_scroll.viewport(), win._fn_box.rect().topLeft())
    assert 0 <= rendered.y() < win._right_scroll.viewport().height()
    win.close()


def test_sql_editor_dialect_completion_words():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from ui.sql_editor import SqlEditor
    app = QApplication.instance() or QApplication([])
    ed = SqlEditor()
    ed.set_dialect("sqlserver")
    assert "LEN" in ed._words and "CEILING" in ed._words
    ed.set_dialect("sqlite")
    assert "LENGTH" in ed._words and "LEN" not in ed._words
    assert "UPPER" in ed._words
