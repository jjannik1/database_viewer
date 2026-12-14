"""Paginated, lazy-loading table data explorer.

Only one page (default 100 rows) is ever fetched — millions of rows never
enter memory. Sorting, searching (parameterised), column visibility and
FK navigation to related records are built in.
"""
from __future__ import annotations
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (QHBoxLayout, QComboBox, QLabel, QLineEdit,
                               QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)
from adapters.base import BaseAdapter


def format_value(v) -> str:
    """Data-type-aware cell formatting (§8): NULLs, blobs, dates, bools and
    nested documents render readably instead of raw repr() noise."""
    if v is None:
        return "∅ NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (bytes, bytearray)):
        raw = bytes(v)
        try:
            text = raw.decode("utf-8")
            if all(ch.isprintable() or ch in "\t\n" for ch in text):
                return text[:200] + ("…" if len(text) > 200 else "")
        except UnicodeDecodeError:
            pass
        return "0x" + raw.hex()[:64] + ("…" if len(raw) > 32 else "")
    if hasattr(v, "isoformat"):  # date / datetime / time
        try:
            return v.isoformat()
        except Exception:
            pass
    if isinstance(v, (dict, list)):
        import json as _json
        try:
            s = _json.dumps(v, default=str)
        except Exception:
            s = str(v)
        return s[:200] + ("…" if len(s) > 200 else "")
    return str(v)


class _FetchWorker(QThread):
    done = Signal(object, object, int, list)
    failed = Signal(str)

    def __init__(self, adapter: BaseAdapter, table: str, page: int, page_size: int,
                 order_by, order_dir, search, column_filter=None):
        super().__init__()
        self._adapter, self._table = adapter, table
        self._args = (page, page_size, order_by, order_dir, search)
        self._column_filter = column_filter if getattr(adapter, "supports_column_filter", False) else None

    def run(self):
        try:
            if self._column_filter is not None:
                cols, rows, total = self._adapter.fetch_page(
                    self._table, *self._args, column_filter=self._column_filter)
            else:
                cols, rows, total = self._adapter.fetch_page(self._table, *self._args)
            self.done.emit(cols, rows, total, [self._table, self._args[0]])
        except Exception as e:
            self.failed.emit(str(e))


def export_table_to_file(adapter, table, fmt, path, order_by=None, order_dir="ASC",
                         search="", column_filter=None, chunk=500,
                         should_cancel=None) -> int:
    """Stream a whole table to CSV/JSON page-by-page through fetch_page —
    the table is never held in memory (§8/§11). Returns rows written.
    Honours the adapter's column-filter support exactly like _load()."""
    import csv as _csv
    import json as _json
    from pathlib import Path as _P
    cf = column_filter if getattr(adapter, "supports_column_filter", False) else None
    written = 0
    page = 1
    if fmt == "csv":
        f = open(path, "w", newline="", encoding="utf-8")
        writer = None
        try:
            while True:
                if should_cancel and should_cancel():
                    break
                cols, rows, _total = adapter.fetch_page(
                    table, page=page, page_size=chunk, order_by=order_by,
                    order_dir=order_dir, search=search, column_filter=cf)
                if writer is None:
                    writer = _csv.writer(f)
                    writer.writerow(cols)
                if not rows:
                    break
                writer.writerows(rows)
                written += len(rows)
                if len(rows) < chunk:
                    break
                page += 1
        finally:
            f.close()
    else:
        f = open(path, "w", encoding="utf-8")
        try:
            f.write("[\n")
            first = True
            while True:
                if should_cancel and should_cancel():
                    break
                cols, rows, _total = adapter.fetch_page(
                    table, page=page, page_size=chunk, order_by=order_by,
                    order_dir=order_dir, search=search, column_filter=cf)
                if not rows:
                    break
                for r in rows:
                    if not first:
                        f.write(",\n")
                    first = False
                    f.write(_json.dumps(dict(zip(cols, r)), default=str))
                    written += 1
                if len(rows) < chunk:
                    break
                page += 1
            f.write("\n]\n")
        finally:
            f.close()
    return written


class _TableExportWorker(QThread):
    done = Signal(int, str)
    failed = Signal(str)

    def __init__(self, adapter, table, fmt, path, order_by=None, order_dir="ASC",
                 search="", column_filter=None):
        super().__init__()
        self._args = (adapter, table, fmt, path, order_by, order_dir, search, column_filter)

    def run(self):
        a, t, fmt, path, ob, od, s, cf = self._args
        try:
            n = export_table_to_file(a, t, fmt, path, order_by=ob, order_dir=od,
                                     search=s, column_filter=cf,
                                     should_cancel=lambda: self.isInterruptionRequested())
            self.done.emit(n, path)
        except Exception as e:
            self.failed.emit(str(e))


class DataViewer(QWidget):
    navigate_requested = Signal(str, str, object)  # table, column, value (FK navigation)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._adapter: BaseAdapter | None = None
        self._table = ""
        self._page = 1
        self._page_size = 100
        self._total = 0
        self._cols: list[str] = []
        self._worker: _FetchWorker | None = None
        self._fk_map: dict[str, tuple[str, str]] = {}  # column -> (ref_table, ref_column)

        self._grid = QTableWidget()
        self._grid.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._grid.setAlternatingRowColors(True)
        self._grid.setSortingEnabled(False)
        self._grid.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        self._grid.doubleClicked.connect(self._on_cell_double_clicked)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search values (parameterised LIKE)…")
        self._search.returnPressed.connect(lambda: self._load(1))
        self._sort_col = QComboBox()
        self._sort_dir = QComboBox(); self._sort_dir.addItems(["ASC", "DESC"])
        self._sort_dir.currentTextChanged.connect(lambda _: self._load(1))
        self._sort_col.currentTextChanged.connect(lambda _: self._load(1))
        self._page_size_box = QComboBox()
        self._page_size_box.addItems(["50", "100", "250", "500", "1000"])
        self._page_size_box.setCurrentText("100")
        self._page_size_box.currentTextChanged.connect(
            lambda t: (setattr(self, "_page_size", int(t)), self._load(1)))
        self._prev = QPushButton("◀ Prev")
        self._next = QPushButton("Next ▶")
        self._prev.clicked.connect(lambda: self._load(self._page - 1))
        self._next.clicked.connect(lambda: self._load(self._page + 1))
        self._label = QLabel("No table loaded")
        self._hide_btn = QPushButton("Hide selected column")
        self._hide_btn.clicked.connect(self._hide_selected_column)
        self._show_all = QPushButton("Show all columns")
        self._show_all.clicked.connect(self._show_all_columns)
        self._hidden: set[str] = set()

        # navigation trail (breadcrumb of FK hops)
        self._trail: list[tuple[str, str]] = []
        self._trail_label = QLabel("Navigation trail: — (double-click an FK cell to navigate)")
        self._back_btn = QPushButton("◀ Back")
        self._back_btn.setEnabled(False)
        self._back_btn.clicked.connect(self._go_back)
        trail_row = QHBoxLayout()
        trail_row.addWidget(self._trail_label, 1); trail_row.addWidget(self._back_btn)
        top = QHBoxLayout()
        top.addWidget(QLabel("Search:")); top.addWidget(self._search, 1)
        top.addWidget(QLabel("Sort:")); top.addWidget(self._sort_col)
        top.addWidget(self._sort_dir); top.addWidget(QLabel("Rows:")); top.addWidget(self._page_size_box)

        # advanced per-column filter (§8): applied server-side with bound
        # parameters by adapters that support it (SQLite/SQLAlchemy/DuckDB/
        # MongoDB/Elasticsearch); otherwise the label in _load says so.
        self._cf_col = QComboBox()
        self._cf_op = QComboBox()
        self._cf_op.addItems(["=", "<>", "<", "<=", ">", ">=", "LIKE", "IS NULL", "IS NOT NULL"])
        self._cf_val = QLineEdit()
        self._cf_val.setPlaceholderText("Filter value…")
        self._cf_val.returnPressed.connect(lambda: self._load(1))
        self._cf_apply = QPushButton("Apply column filter")
        self._cf_apply.clicked.connect(lambda: self._load(1))
        self._cf_clear = QPushButton("Clear filter")
        self._cf_clear.clicked.connect(self._clear_column_filter)
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Column filter:"))
        filter_row.addWidget(self._cf_col); filter_row.addWidget(self._cf_op)
        filter_row.addWidget(self._cf_val, 1)
        filter_row.addWidget(self._cf_apply); filter_row.addWidget(self._cf_clear)

        bot = QHBoxLayout()
        bot.addWidget(self._prev); bot.addWidget(self._next); bot.addWidget(self._label, 1)
        bot.addWidget(self._hide_btn); bot.addWidget(self._show_all)

        self._export_csv_btn = QPushButton("⇩ Page CSV")
        self._export_csv_btn.clicked.connect(lambda: self._export_page("csv"))
        self._export_json_btn = QPushButton("⇩ Page JSON")
        self._export_json_btn.clicked.connect(lambda: self._export_page("json"))
        self._export_all_csv_btn = QPushButton("⇩ Full CSV")
        self._export_all_csv_btn.clicked.connect(lambda: self._export_all("csv"))
        self._export_all_json_btn = QPushButton("⇩ Full JSON")
        self._export_all_json_btn.clicked.connect(lambda: self._export_all("json"))
        bot.addWidget(self._export_csv_btn); bot.addWidget(self._export_json_btn)
        bot.addWidget(self._export_all_csv_btn); bot.addWidget(self._export_all_json_btn)

        lay = QVBoxLayout(self)
        lay.addLayout(trail_row)
        lay.addLayout(top); lay.addLayout(filter_row)
        lay.addWidget(self._grid, 1); lay.addLayout(bot)

    def set_adapter(self, adapter: BaseAdapter):
        self._adapter = adapter

    def set_fk_map(self, fk_map: dict[str, tuple[str, str]]):
        self._fk_map = fk_map

    def open_table(self, table: str, search: str = ""):
        if self._table != table:
            self._hidden = set()
        self._table = table
        self._search.setText(search)
        self._sort_col.blockSignals(True)
        self._load(1)

    def navigate_to(self, table: str, value, previous: tuple[str, str] | None = None):
        """FK navigation with a visual trail (additional prompt §5)."""
        if previous and previous[0] != table:
            self._trail.append(previous)
        elif self._table and self._table != table:
            self._trail.append((self._table, self._search.text()))
        self._search.blockSignals(True)
        self.open_table(table, search=str(value))
        self._search.blockSignals(False)
        self._update_trail_label(f"via {table} matching “{value}”")

    def _go_back(self):
        if not self._trail:
            return
        table, search = self._trail.pop()
        self.open_table(table, search=search)
        self._update_trail_label("")

    def _update_trail_label(self, note: str):
        crumbs = " → ".join(t for t, _s in self._trail)
        self._trail_label.setText(
            f"Navigation trail: {crumbs}" + (f" {note}" if note else "") if crumbs or note
            else "Navigation trail: — (double-click an FK cell to navigate)")
        self._back_btn.setEnabled(bool(self._trail))

    def _export_page(self, fmt: str):
        import csv as _csv, json as _json
        from pathlib import Path as _P
        from PySide6.QtWidgets import QFileDialog as _FD
        if not hasattr(self, "_raw_cols") or not self._raw_rows:
            return
        path, _ = _FD.getSaveFileName(self, f"Export page ({fmt})", f"{self._table}.{fmt}",
                                      f"{fmt.upper()} (*.{fmt})")
        if not path:
            return
        if fmt == "csv":
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = _csv.writer(f); w.writerow(self._raw_cols); w.writerows(self._raw_rows)
        else:
            _P(path).write_text(_json.dumps(
                [dict(zip(self._raw_cols, r)) for r in self._raw_rows], indent=2, default=str),
                encoding="utf-8")

    def _export_all(self, fmt: str):
        """Stream-export the whole (filtered) table in a background thread —
        pages are fetched and written one at a time (§8/§11)."""
        from PySide6.QtWidgets import QFileDialog as _FD
        if not self._table or self._adapter is None:
            return
        path, _ = _FD.getSaveFileName(self, f"Export full table ({fmt})", f"{self._table}.{fmt}",
                                      f"{fmt.upper()} (*.{fmt})")
        if not path:
            return
        self._export_worker = _TableExportWorker(
            self._adapter, self._table, fmt, path,
            order_by=self._sort_col.currentText() or None,
            order_dir=self._sort_dir.currentText(),
            search=self._search.text().strip(),
            column_filter=self._current_column_filter())
        self._export_worker.done.connect(
            lambda n, p: self._label.setText(f"Exported {n:,} row(s) from {self._table} to {p} "
                                             "(streamed page-by-page; cancelled exports may be partial)."))
        self._export_worker.failed.connect(lambda m: self._label.setText(f"Export failed: {m}"))
        self._label.setText(f"Exporting {self._table} ({fmt.upper()}) in background…")
        self._export_worker.start()

    def _show_record(self, row_index: int):
        if not hasattr(self, "_raw_rows") or not (0 <= row_index < len(self._raw_rows)):
            return
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLineEdit as _LE
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Record — {self._table} (row {row_index + 1} of page)")
        dlg.resize(520, 380)
        form = QFormLayout(dlg)
        for col, val in zip(self._raw_cols, self._raw_rows[row_index]):
            edit = _LE(format_value(val))
            edit.setReadOnly(True)
            form.addRow(col, edit)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        bb.accepted.connect(dlg.accept)
        form.addRow(bb)
        dlg.exec()

    def _current_column_filter(self):
        col = self._cf_col.currentText().strip()
        op = self._cf_op.currentText().strip()
        val = self._cf_val.text().strip()
        if not col or col == "(none)":
            return None
        if op.upper() in ("IS NULL", "IS NOT NULL"):
            return (col, op, None)
        if val == "":
            return None
        return (col, op, val)

    def _clear_column_filter(self):
        self._cf_col.setCurrentIndex(0)
        self._cf_val.clear()
        self._load(1)

    def _load(self, page: int):
        if not self._table or self._adapter is None:
            return
        pages = max(1, -(-self._total // max(1, self._page_size)))
        self._page = min(max(1, page), pages if self._total else 1)
        order_by = self._sort_col.currentText() or None
        self._label.setText("Loading…")
        cf = self._current_column_filter()
        self._filter_note = ""
        if cf and not getattr(self._adapter, "supports_column_filter", False):
            cf = None
            self._filter_note = " (column filter not supported by this adapter — showing unfiltered page)"
        if self._worker is not None and self._worker.isRunning():
            self._worker.quit(); self._worker.wait(2000)
        self._worker = _FetchWorker(self._adapter, self._table, self._page,
                                    self._page_size, order_by,
                                    self._sort_dir.currentText(),
                                    self._search.text().strip(),
                                    column_filter=cf)
        self._worker.done.connect(self._on_loaded)
        self._worker.failed.connect(lambda m: self._label.setText(f"Error: {m}"))
        self._worker.start()

    def _on_loaded(self, cols, rows, total, meta):
        self._cols = [c for c in cols if c not in self._hidden] or cols
        self._total = total
        self._raw_cols, self._raw_rows = cols, rows
        _cur_sort = self._sort_col.currentText()
        self._sort_col.blockSignals(True)
        self._sort_col.clear()
        self._sort_col.addItems([""] + list(cols))
        if _cur_sort in cols:
            self._sort_col.setCurrentText(_cur_sort)
        self._sort_col.blockSignals(False)
        _cur_cf = self._cf_col.currentText()
        self._cf_col.blockSignals(True)
        self._cf_col.clear()
        self._cf_col.addItems(["(none)"] + list(cols))
        if _cur_cf in cols:
            self._cf_col.setCurrentText(_cur_cf)
        self._cf_col.blockSignals(False)
        pages = max(1, -(-total // max(1, self._page_size)))
        self._label.setText(
            f"{self._table} — {total:,} rows · page {self._page}/{pages} · "
            f"showing {len(rows)} (NULL shown as ∅){getattr(self, '_filter_note', '')}")
        self._grid.setColumnCount(len(self._cols))
        self._grid.setHorizontalHeaderLabels(self._cols)
        self._grid.setRowCount(len(rows))
        idx = [cols.index(c) if c in cols else -1 for c in self._cols]
        for r, row in enumerate(rows):
            for ci, si in enumerate(idx):
                v = row[si] if 0 <= si < len(row) else None
                item = QTableWidgetItem(format_value(v))
                self._grid.setItem(r, ci, item)
        self._grid.resizeColumnsToContents()

    def _on_header_clicked(self, logical_index: int):
        if 0 <= logical_index < len(self._cols):
            self._sort_col.setCurrentText(self._cols[logical_index])
            self._sort_dir.setCurrentText(
                "DESC" if self._sort_dir.currentText() == "ASC" else "ASC")
            self._load(1)

    def _on_cell_double_clicked(self, index):
        col_name = self._cols[index.column()] if index.column() < len(self._cols) else ""
        item = self._grid.item(index.row(), index.column())
        if item is not None and col_name in self._fk_map:
            ref_table, _ref_col = self._fk_map[col_name]
            self.navigate_requested.emit(ref_table, col_name, item.text())
        else:
            self._show_record(index.row())

    def _hide_selected_column(self):
        idx = self._grid.currentColumn()
        if 0 <= idx < len(self._cols):
            self._hidden.add(self._cols[idx])
            self._on_loaded(self._raw_cols, self._raw_rows, self._total, [self._table, self._page])

    def _show_all_columns(self):
        self._hidden = set()
        if hasattr(self, "_raw_cols"):
            self._on_loaded(self._raw_cols, self._raw_rows, self._total, [self._table, self._page])

    def current_table(self) -> str:
        return self._table
