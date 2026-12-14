"""Headless UI smoke test (offscreen Qt): builds the real MainWindow,
opens a real SQLite file, toggles columns on the diagram cards and checks
the generated SQL — the exact workflow from the spec."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import sqlite3
import pytest

pytest.importorskip("PySide6")


def _make_db(tmp_path):
    path = tmp_path / "shop.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
      CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT);
      CREATE TABLE orders(order_id INTEGER PRIMARY KEY,
        customer_id INTEGER REFERENCES customers(customer_id), order_date TEXT, total REAL);
      CREATE TABLE order_items(item_id INTEGER PRIMARY KEY,
        order_id INTEGER REFERENCES orders(order_id), quantity INTEGER);
    """)
    conn.execute("INSERT INTO customers VALUES (1,'Ada','L')")
    conn.commit(); conn.close()
    return str(path)


def test_main_window_end_to_end(tmp_path):
    from PySide6.QtWidgets import QApplication
    from core.workspace_store import WorkspaceStore
    from ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    win = MainWindow(store=WorkspaceStore(tmp_path / "ws.db"))
    win.open_path(_make_db(tmp_path))
    app.processEvents()

    assert win.diagram.cards.keys() == {"customers", "orders", "order_items"}
    assert len(win.diagram.lines) == 2
    texts = []
    def _walk(it):
        texts.append(it.text(0))
        for i in range(it.childCount()):
            _walk(it.child(i))
    for i in range(win._tree.topLevelItemCount()):
        _walk(win._tree.topLevelItem(i))
    assert any("customers" in t for t in texts)

    # click the real checkboxes on the cards (spec example)
    for table, col in [("customers", "first_name"), ("customers", "last_name"),
                       ("orders", "order_date"), ("orders", "total"),
                       ("order_items", "quantity")]:
        card = win.diagram.cards[table]
        idx = [c.name for c in card.visible_columns].index(col)
        from PySide6.QtCore import QPointF
        card.mousePressEvent(_FakeEvent(QPointF(14, 32 + idx * 22 + 11)))
        app.processEvents()

    sql = win._generated.toPlainText()
    assert '"customers"."first_name"' in sql
    assert 'INNER JOIN "orders" ON "customers"."customer_id" = "orders"."customer_id"' in sql
    assert 'INNER JOIN "order_items" ON "orders"."order_id" = "order_items"."order_id"' in sql

    # dialect switch -> T-SQL quoting
    idx = win._dialect_box.findData("sqlserver")
    win._dialect_box.setCurrentIndex(idx)
    assert "[customers].[first_name]" in win._generated.toPlainText()

    # export diagram SVG through the real exporter
    out = tmp_path / "diagram.svg"
    from visualization.exporters import export_svg
    export_svg(win.schema, win.diagram.positions(), str(out))
    assert "<svg" in out.read_text()

    # SQL editor exists, is schema-aware and highlights without crashing
    ed = win._active_editor()
    assert ed is not None
    assert "customers" in ed._words
    ed.setPlainText("SELECT first_name FROM customers -- comment\nWHERE customer_id = 1")
    app.processEvents()

    win.close()


class _FakeEvent:
    def __init__(self, pos):
        from PySide6.QtCore import Qt
        self._pos = pos
        self._btn = Qt.MouseButton.LeftButton
    def pos(self):
        return self._pos
    def button(self):
        return self._btn
    def scenePos(self):
        return self._pos
    def accept(self):
        pass
