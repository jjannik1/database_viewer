"""DBUniverse main window.

Layout (per spec §10): left sidebar (objects) / centre ER diagram /
right inspector + builder controls / bottom tabs (generated query, SQL
editor, data explorer, results, history). Everything is functional:
no dead buttons — each action drives a real adapter/builder/storage call.
"""
from __future__ import annotations
import copy, csv, json, time
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QSplitter,
    QStatusBar, QTabWidget, QTableWidget, QTableWidgetItem, QTextBrowser,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

import json as _json
from dataclasses import asdict
from PySide6.QtWidgets import QProgressBar
from adapters.base import AdapterError, BaseAdapter, ConnectionConfig
from core import database_manager as dbm
from core import language_engine
from core.dialect_manager import list_dialects, quote_ident
from core.documentation import (documentation_to_pdf, schema_to_html,
                                schema_to_json, schema_to_markdown)
from core.health import analyze_schema
from core.function_catalog import (categories_for_dialect,
                                   function_description_text,
                                   functions_for_dialect, get_function,
                                   lint_sql, render_name as fn_render_name,
                                   search_functions, validate_function,
                                   validate_query_functions)
from core.models import Relationship, Schema
from core.schema_serialize import schema_from_dict, schema_to_dict
from core.query_builder import (AGGREGATES, JOIN_TYPES, JoinSpec, OrderClause,
                                QuerySpec, SelectedColumn, VisualQueryBuilder,
                                WhereClause, generate_parameterized, generate_sql)
from core.relationship_engine import (NoJoinPathError, all_paths,
                                      confirmed_relationships,
                                      inferred_relationships,
                                      profile_value_relationships)
from core.schema_compare import compare_schemas
from core.sql_utils import ensure_single_statement, format_sql, is_destructive
from core.workspace_store import WorkspaceStore
from ui.connection_dialog import ConnectionDialog
from ui.diagram_view import DiagramView
from ui.sql_editor import SqlEditor
from ui.table_viewer import DataViewer, format_value
from ui.themes import stylesheet
from visualization.exporters import export_pdf, export_png, export_svg
from visualization.layout_engine import auto_layout, grid_layout, grouped_layout
from core.app_logging import get_logger

log = get_logger("dbuniverse.ui")


class _OpenWorker(QThread):
    """Background open+inspect (additional prompt §11: never freeze the UI)."""
    done = Signal(object, object)
    failed = Signal(str)

    def __init__(self, window, config):
        super().__init__(window)
        self._window, self._cfg = window, config

    def run(self):
        try:
            adapter, schema = self._window._load_with_cache(self._cfg)
            self.done.emit(adapter, schema)
        except Exception as e:
            self.failed.emit(str(e))


class _QueryWorker(QThread):
    done = Signal(list, list, float)
    failed = Signal(str)

    def __init__(self, adapter, sql, params=()):
        super().__init__()
        self._adapter, self._sql, self._params = adapter, sql, params

    def run(self):
        t0 = time.time()
        try:
            cols, rows = self._adapter.execute_query(self._sql, self._params)
            self.done.emit(cols, rows, (time.time() - t0) * 1000)
        except Exception as e:
            self.failed.emit(str(e))


class _ProfileWorker(QThread):
    """Background value profiling (§1/§11) — never blocks the UI thread."""
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, adapter, schema):
        super().__init__()
        self._adapter, self._schema = adapter, schema

    def run(self):
        try:
            found = profile_value_relationships(
                self._adapter, self._schema,
                should_cancel=lambda: self.isInterruptionRequested())
            if self.isInterruptionRequested():
                self.done.emit([])  # cancelled: caller keeps existing suggestions
                return
            self.done.emit(found)
        except Exception as e:
            self.failed.emit(str(e))


class _HealthWorker(QThread):
    """Background health analysis (§9/§11) with row counts + cancellation."""
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, adapter, schema):
        super().__init__()
        self._adapter, self._schema = adapter, schema

    def run(self):
        try:
            counts: dict[str, int] = {}
            qd = self._schema.dialect if self._schema.dialect in (
                "sqlite", "postgresql", "mysql", "mariadb", "sqlserver", "oracle",
                "duckdb", "cockroachdb") else "sqlite"
            if self._adapter is not None:
                for t in self._schema.tables:
                    if self.isInterruptionRequested():
                        break
                    if t.table_type != "TABLE":
                        continue
                    try:
                        _c, rows = self._adapter.execute_query(
                            f"SELECT COUNT(*) FROM {quote_ident(t.name, qd)}")
                        if rows:
                            counts[t.name] = int(rows[0][0])
                    except Exception:
                        continue
            findings = analyze_schema(
                self._schema, adapter=self._adapter, row_counts=counts,
                should_cancel=lambda: self.isInterruptionRequested())
            self.done.emit(findings)
        except Exception as e:
            self.failed.emit(str(e))


def _where_from_dict(d: dict) -> WhereClause:
    """Inverse of asdict(WhereClause) for workspace restore, including
    nested subquery specs (§3)."""
    d = dict(d or {})
    sub = d.pop("subquery", None)
    return WhereClause(subquery=_spec_from_dict(sub) if sub else None, **d)


def _spec_from_dict(d: dict | None) -> QuerySpec | None:
    if not d:
        return None
    d = dict(d)
    selects = [SelectedColumn(**s) for s in d.pop("selects", []) or []]
    joins = []
    for j in d.pop("joins", []) or []:
        j = dict(j)
        rel = j.pop("relationship", {}) or {}
        joins.append(JoinSpec(relationship=Relationship(**rel), **j))
    where = [_where_from_dict(w) for w in d.pop("where", []) or []]
    order_by = [OrderClause(**o) for o in d.pop("order_by", []) or []]
    group_by = [tuple(g) for g in d.pop("group_by", []) or []]
    from_sub = _spec_from_dict(d.pop("from_subquery", None))
    spec = QuerySpec(selects=selects, joins=joins, where=where,
                     order_by=order_by, group_by=group_by,
                     from_subquery=from_sub, **d)
    return spec


class MainWindow(QMainWindow):
    def __init__(self, store: WorkspaceStore | None = None):
        super().__init__()
        self.setWindowTitle("DBUniverse — Universal Database Visualizer")
        self.resize(1500, 900)
        self.store = store or WorkspaceStore()
        self.adapter: BaseAdapter | None = None
        self.schema: Schema | None = None
        self.det = None
        self._confirmed: list[Relationship] = []
        self._inferred: list[Relationship] = []
        self._virtual: list[Relationship] = []
        self._accepted_inferred: set[str] = set()
        self._rejected_inferred: set[str] = set()
        self._preferred_paths: dict[tuple, list[str]] = {}
        self._open_generation = 0
        self._pending_workspace: dict | None = None
        self._show_inferred = False
        self._selection: dict[str, list[str]] = {}     # ordered
        self._aggregates: dict[tuple, str] = {}
        self._aliases: dict[tuple, str] = {}
        # per-field scalar function wrapper: (table, col) -> (function_id, [extra args])
        self._sel_functions: dict[tuple, tuple[str, list]] = {}
        self._where: list[WhereClause] = []
        self._group_by: list[tuple] = []
        self._order_by: list[OrderClause] = []
        self._join_overrides: dict[tuple, str] = {}
        self._spec = None
        self._function_issues: list = []
        self._last_cols: list[str] = []
        self._last_rows: list[tuple] = []
        self._dark = self.store.get_setting("theme", "dark") != "light"
        self.setAcceptDrops(True)
        self._build_ui()
        self._apply_theme()
        self._refresh_recent_menu()
        self.statusBar().showMessage("Drag & drop a database file, or press Ctrl+O to open one.")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self._build_actions()
        self.setToolBar(self._make_toolbar())
        # left ------------------------------------------------------------
        left = QWidget()
        lay = QVBoxLayout(left)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search tables / columns…  (Ctrl+F)")
        self._search.textChanged.connect(self._on_search)
        lay.addWidget(QLabel("Database Objects"))
        lay.addWidget(self._search)
        self._tree = QTreeWidget()
        self._tree.setHeaderLabel("Schema")
        self._tree.setAlternatingRowColors(True)
        self._tree.itemClicked.connect(self._on_tree_click)
        self._tree.itemDoubleClicked.connect(self._on_tree_double)
        lay.addWidget(self._tree, 1)
        self._show_inferred_cb = QCheckBox("Show inferred relationships (dashed)")
        self._show_inferred_cb.toggled.connect(self._on_toggle_inferred)
        lay.addWidget(self._show_inferred_cb)
        self._only_connected_cb = QCheckBox("Show only tables connected to selected")
        self._only_connected_cb.toggled.connect(lambda _: self._apply_connected_filter())
        lay.addWidget(self._only_connected_cb)

        # centre ----------------------------------------------------------
        centre = QWidget()
        cl = QVBoxLayout(centre)
        # multiple diagram views (tabs) of the same live schema
        self._diagram_tabs = QTabWidget()
        self._diagram_tabs.setTabsClosable(True)
        self._diagram_tabs.tabCloseRequested.connect(self._close_diagram_tab)
        self._diagram_tabs.currentChanged.connect(self._on_diagram_tab_changed)
        _corner = QPushButton("＋ New diagram view")
        _corner.clicked.connect(lambda: self._new_diagram_tab())
        self._diagram_tabs.setCornerWidget(_corner)
        self.diagram = self._make_diagram_view()
        self._diagram_tabs.addTab(self.diagram, "Diagram 1")
        zoom_row = QHBoxLayout()
        for txt, slot in [("➖ Zoom out", lambda: self.diagram.zoom(0.85)),
                          ("➕ Zoom in", lambda: self.diagram.zoom(1.18)),
                          ("⌂ Fit", lambda: self.diagram.fitInView(self.diagram._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)),
                          ("✨ Auto-layout", self._auto_layout),
                          ("▤ Grouped", self._grouped_layout),
                          ("▦ Grid layout", self._grid_layout)]:
            b = QPushButton(txt); b.clicked.connect(slot); zoom_row.addWidget(b)
        zoom_row.addStretch(1)
        self._zoom_label = QLabel("100%")
        zoom_row.addWidget(self._zoom_label)
        cl.addLayout(zoom_row)
        cl.addWidget(self._diagram_tabs, 1)
        mm_row = QHBoxLayout()
        mm_row.addWidget(QLabel("Minimap:"))
        self._minimap_holder = QHBoxLayout()
        mm_row.addLayout(self._minimap_holder, 1)
        cl.addLayout(mm_row)

        # right -----------------------------------------------------------
        right_scroll = QScrollArea()
        self._right_scroll = right_scroll  # lets ƒx buttons scroll pickers into view
        right_scroll.setWidgetResizable(True)
        right = QWidget()
        rl = QVBoxLayout(right)
        self._inspector = QTextBrowser()
        self._inspector.setMaximumHeight(230)
        rl.addWidget(QLabel("Selected Table / Relationship"))
        rl.addWidget(self._inspector)
        # builder controls
        bgroup = QGroupBox("Visual Query Builder")
        bl = QVBoxLayout(bgroup)
        self._dialect_box = QComboBox()
        for did, disp in list_dialects():
            self._dialect_box.addItem(disp, did)
        self._dialect_box.currentIndexChanged.connect(lambda _: self._on_dialect_changed())
        bl.addWidget(QLabel("SQL dialect:")); bl.addWidget(self._dialect_box)
        # Prominent entry point — the pickers themselves live further down
        # this (scrollable) panel, next to the selected-field and WHERE rows.
        fn_top_btn = QPushButton("ƒx Functions reference & pickers ↓")
        fn_top_btn.setToolTip("Open the function reference for the current dialect, or jump to the "
                              "function pickers in this panel: wrap a selected field (e.g. UPPER(name)) "
                              "or a WHERE column (e.g. YEAR(order_date) = 2026).")
        fn_top_btn.clicked.connect(lambda: self._show_function_controls(open_dialog=True))
        bl.addWidget(fn_top_btn)
        self._distinct_cb = QCheckBox("DISTINCT")
        self._distinct_cb.toggled.connect(lambda _: self._rebuild_query())
        bl.addWidget(self._distinct_cb)
        lim_row = QHBoxLayout()
        self._limit_spin = QSpinBox(); self._limit_spin.setRange(0, 1000000); self._limit_spin.setValue(0)
        self._limit_spin.setSpecialValueText("No LIMIT")
        self._limit_spin.valueChanged.connect(lambda _: self._rebuild_query())
        lim_row.addWidget(QLabel("LIMIT/TOP:")); lim_row.addWidget(self._limit_spin)
        bl.addWidget(self._limit_box_widget(lim_row))
        # aggregates + alias for current selected field
        self._sel_list = QListWidget()
        self._sel_list.currentRowChanged.connect(self._on_sel_row_changed)
        bl.addWidget(QLabel("Selected fields (click to edit aggregate/alias):"))
        bl.addWidget(self._sel_list)
        agg_row = QHBoxLayout()
        self._agg_box = QComboBox(); self._agg_box.addItems([a or "(none)" for a in AGGREGATES])
        self._agg_box.currentTextChanged.connect(self._on_agg_changed)
        self._alias_edit = QLineEdit(); self._alias_edit.setPlaceholderText("Alias…")
        self._alias_edit.editingFinished.connect(self._on_alias_changed)
        agg_row.addWidget(self._agg_box); agg_row.addWidget(self._alias_edit)
        bl.addWidget(self._agg_row_widget(agg_row))
        # scalar function wrapping the selected field (e.g. UPPER(name))
        bl.addWidget(QLabel("Function ƒx wrapping selected field (SELECT):"))
        fn_row = QHBoxLayout()
        self._fn_box = QComboBox()
        self._fn_box.setEditable(True)
        self._fn_box.setToolTip("Scalar function applied to the selected field, e.g. UPPER(name), ROUND(total, 2). "
                                "Type a name to test validation, or pick one — descriptions appear below.")
        self._fn_box.currentTextChanged.connect(lambda _t: self._on_fn_changed())
        self._fn_args_edit = QLineEdit()
        self._fn_args_edit.setPlaceholderText("Extra args, comma-sep (e.g. 2 or ' ', 'x')…")
        self._fn_args_edit.editingFinished.connect(self._on_fn_args_changed)
        fn_ref_btn = QPushButton("ƒx Reference…")
        fn_ref_btn.clicked.connect(lambda: self._function_reference_dialog("select"))
        fn_row.addWidget(self._fn_box, 1); fn_row.addWidget(self._fn_args_edit, 1); fn_row.addWidget(fn_ref_btn)
        bl.addWidget(self._agg_row_widget(fn_row))
        self._fn_desc = QLabel("")
        self._fn_desc.setWordWrap(True)
        self._fn_desc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bl.addWidget(self._fn_desc)
        self._fn_warn = QLabel("")
        self._fn_warn.setWordWrap(True)
        self._fn_warn.setStyleSheet("color:#f38ba8;")
        bl.addWidget(self._fn_warn)
        # where / group / order / having / union
        bl.addWidget(self._mini_builder())
        self._joins_list = QListWidget()
        bl.addWidget(QLabel("Joins (change type here or right-click a line):"))
        bl.addWidget(self._joins_list)
        btn_row = QHBoxLayout()
        for txt, slot in [("⟲ Regenerate", self._rebuild_query),
                          ("✕ Clear selection", self._clear_selection),
                          ("＋ Virtual relationship…", self._add_virtual_relationship)]:
            b = QPushButton(txt); b.clicked.connect(slot); btn_row.addWidget(b)
        bl.addLayout(btn_row)
        rl.addWidget(bgroup)
        # relationships list
        rgroup = QGroupBox("Relationships")
        rlay = QVBoxLayout(rgroup)
        self._rel_list = QListWidget()
        self._rel_list.itemClicked.connect(self._on_rel_list_click)
        rlay.addWidget(self._rel_list)
        rel_btns = QHBoxLayout()
        for txt, slot in [("✔ Accept", self._accept_selected_rel),
                          ("✖ Reject", self._reject_selected_rel),
                          ("✎ Edit…", self._edit_selected_rel),
                          ("🗑 Delete", self._delete_selected_rel)]:
            b = QPushButton(txt); b.clicked.connect(slot); rel_btns.addWidget(b)
        rlay.addLayout(rel_btns)
        analyze_btn = QPushButton("🔍 Analyze actual values for more suggestions")
        analyze_btn.clicked.connect(self._analyze_values)
        rlay.addWidget(analyze_btn)
        self._rel_hint = QLabel("Solid = confirmed FK · dashed orange = inferred · dashed gold = virtual. "
                               "Inferred joins are never used until you Accept them.")
        self._rel_hint.setWordWrap(True)
        rlay.addWidget(self._rel_hint)
        rl.addWidget(rgroup)
        rl.addStretch(1)
        right_scroll.setWidget(right)

        # splitters ---------------------------------------------------------
        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(left); top.addWidget(centre); top.addWidget(right_scroll)
        top.setSizes([300, 850, 340])
        main_split = QSplitter(Qt.Orientation.Vertical)
        main_split.addWidget(top)
        main_split.addWidget(self._build_bottom_tabs())
        main_split.setSizes([620, 300])
        self.setCentralWidget(main_split)
        self.setStatusBar(QStatusBar(self))
        self._open_progress = QProgressBar()
        self._open_progress.setRange(0, 0)
        self._open_progress.setMaximumWidth(180)
        self._open_progress.setVisible(False)
        self._cancel_open_btn = QPushButton("Cancel opening")
        self._cancel_open_btn.setVisible(False)
        self._cancel_open_btn.clicked.connect(self._cancel_opening)
        self._cancel_job_btn = QPushButton("Cancel analysis")
        self._cancel_job_btn.setVisible(False)
        self._cancel_job_btn.clicked.connect(self._cancel_background_job)
        self._job_worker = None
        self.statusBar().addPermanentWidget(self._open_progress)
        self.statusBar().addPermanentWidget(self._cancel_open_btn)
        self.statusBar().addPermanentWidget(self._cancel_job_btn)
        self._zoom_timer = None

    def _limit_box_widget(self, row_layout):
        w = QWidget(); w.setLayout(row_layout); return w

    def _agg_row_widget(self, row_layout):
        w = QWidget(); w.setLayout(row_layout); return w

    def _mini_builder(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self._field_combo = QComboBox()  # filled from selection
        self._op_combo = QComboBox(); self._op_combo.addItems(
            ["=", "<>", "<", "<=", ">", ">=", "LIKE", "IN", "IS NULL", "IS NOT NULL", "BETWEEN"])
        self._where_val = QLineEdit(); self._where_val.setPlaceholderText("Value (for IN: a,b,c · BETWEEN: lo,hi)")
        row = QHBoxLayout()
        add_where = QPushButton("＋ WHERE")
        add_where.clicked.connect(self._add_where)
        row.addWidget(self._field_combo, 1); row.addWidget(self._op_combo); row.addWidget(self._where_val, 1); row.addWidget(add_where)
        lay.addLayout(row)
        # optional scalar function on the WHERE column, e.g. UPPER(name) = 'ADA'
        fnw_row = QHBoxLayout()
        fnw_row.addWidget(QLabel("WHERE function ƒx:"))
        self._gw_fn_box = QComboBox()
        self._gw_fn_box.setEditable(True)
        self._gw_fn_box.setToolTip("Function applied to the WHERE column before comparing — "
                                   "e.g. UPPER(name) = 'ADA', YEAR(order_date) = 2026. "
                                   "Aggregates (SUM/COUNT/…) are rejected here; use HAVING.")
        self._gw_fn_box.currentTextChanged.connect(lambda _t: self._update_where_fn_desc())
        self._gw_fn_args_edit = QLineEdit()
        self._gw_fn_args_edit.setPlaceholderText("Extra fn args… (e.g. 2)")
        self._gw_fn_args_edit.setMaximumWidth(150)
        gw_ref_btn = QPushButton("ƒx …")
        gw_ref_btn.clicked.connect(lambda: self._function_reference_dialog("where"))
        fnw_row.addWidget(self._gw_fn_box, 1); fnw_row.addWidget(self._gw_fn_args_edit); fnw_row.addWidget(gw_ref_btn)
        lay.addLayout(fnw_row)
        self._gw_fn_desc = QLabel("")
        self._gw_fn_desc.setWordWrap(True)
        lay.addWidget(self._gw_fn_desc)
        self._where_list = QListWidget(); lay.addWidget(self._where_list)
        del_row = QHBoxLayout()
        for txt, slot in [("✕ Remove WHERE", self._remove_where),
                          ("＋ GROUP BY field", lambda: self._add_group_order("group")),
                          ("＋ ORDER BY field", lambda: self._add_group_order("order"))]:
            b = QPushButton(txt); b.clicked.connect(slot); del_row.addWidget(b)
        lay.addLayout(del_row)
        self._group_list = QListWidget(); lay.addWidget(self._group_list)
        self._having_edit = QLineEdit(); self._having_edit.setPlaceholderText("HAVING (e.g. COUNT(*) > 2)")
        self._having_edit.editingFinished.connect(lambda: self._rebuild_query())
        lay.addWidget(self._having_edit)
        self._union_cb = QCheckBox("UNION with:")
        self._union_all_cb = QCheckBox("UNION ALL")
        self._union_edit = QLineEdit(); self._union_edit.setPlaceholderText("Second SELECT …")
        self._union_edit.editingFinished.connect(lambda: self._rebuild_query())
        urow = QHBoxLayout(); urow.addWidget(self._union_cb); urow.addWidget(self._union_all_cb); urow.addWidget(self._union_edit, 1)
        lay.addLayout(urow)
        self._cte_cb = QCheckBox("Wrap as CTE / nested query: WITH visual_query AS (…)")
        self._cte_cb.toggled.connect(lambda _: self._rebuild_query())
        lay.addWidget(self._cte_cb)
        # true subqueries (§3): IN-subquery WHERE + derived-table wrapping
        subq_row = QHBoxLayout()
        add_subq = QPushButton("＋ WHERE col IN (subquery…)")
        add_subq.clicked.connect(self._add_subquery_where)
        subq_row.addWidget(add_subq)
        subq_row.addStretch(1)
        lay.addLayout(subq_row)
        self._derived_cb = QCheckBox("Wrap selection as derived table: FROM (SELECT …) AS <alias> (LIMIT applies outside)")
        self._derived_cb.toggled.connect(lambda _: self._rebuild_query())
        self._derived_alias = QLineEdit("subquery")
        self._derived_alias.setMaximumWidth(140)
        self._derived_alias.editingFinished.connect(lambda: self._rebuild_query())
        der_row = QHBoxLayout()
        der_row.addWidget(self._derived_cb, 1)
        der_row.addWidget(QLabel("alias:")); der_row.addWidget(self._derived_alias)
        lay.addLayout(der_row)
        return w

    def _build_bottom_tabs(self) -> QWidget:
        self._tabs = QTabWidget()
        # generated query tab
        gen = QWidget()
        gl = QVBoxLayout(gen)
        self._gen_warn = QLabel("")
        self._gen_warn.setStyleSheet("color:#f38ba8;")
        self._generated = QPlainTextEdit()
        self._generated.setReadOnly(True)
        self._generated.setFont(self._editor_font())
        gl.addWidget(self._gen_warn); gl.addWidget(self._generated, 1)
        grow = QHBoxLayout()
        for txt, slot in [("⧉ Copy SQL", lambda: QApplication.clipboard().setText(self._generated.toPlainText())),
                          ("⇪ Save query…", self._save_generated_to_file),
                          ("▶ Execute generated (never automatic)", self._execute_generated),
                          ("💾 Save query (named)", self._save_named_query)]:
            b = QPushButton(txt); b.clicked.connect(slot); grow.addWidget(b)
        gl.addLayout(grow)
        self._tabs.addTab(gen, "Generated Query")
        # sql editor tab
        ed_wrap = QWidget()
        el = QVBoxLayout(ed_wrap)
        self._editor_tabs = QTabWidget()
        self._editor_tabs.setTabsClosable(True)
        self._editor_tabs.tabCloseRequested.connect(self._close_editor_tab)
        el.addWidget(self._editor_tabs, 1)
        erow = QHBoxLayout()
        for txt, slot in [("➕ New tab", self._new_editor_tab),
                          ("▶ Run (Ctrl+Enter)", self._execute_active_editor),
                          ("✨ Format (Ctrl+Shift+F)", self._format_active_editor),
                          ("⇩ Export results CSV", lambda: self._export_results("csv")),
                          ("⇩ Export results JSON", lambda: self._export_results("json"))]:
            b = QPushButton(txt); b.clicked.connect(slot); erow.addWidget(b)
        el.addLayout(erow)
        self._tabs.addTab(ed_wrap, "SQL Editor")
        self._new_editor_tab()
        # data explorer
        self._data_viewer = DataViewer()
        self._data_viewer.navigate_requested.connect(self._on_navigate_related)
        self._tabs.addTab(self._data_viewer, "Data Explorer")
        # results
        res = QWidget()
        rll = QVBoxLayout(res)
        self._result_label = QLabel("No results yet — run a query (explicitly).")
        self._results = QTableWidget()
        self._results.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        rll.addWidget(self._result_label); rll.addWidget(self._results, 1)
        self._tabs.addTab(res, "Results")
        # history
        hist = QWidget()
        hl = QVBoxLayout(hist)
        self._history = QTableWidget()
        self._history.setColumnCount(4)
        self._history.setHorizontalHeaderLabels(["When", "Dialect", "OK", "SQL (double-click to load)"])
        self._history.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._history.itemDoubleClicked.connect(self._load_history_row)
        hl.addWidget(self._history, 1)
        ref = QPushButton("⟲ Refresh history")
        ref.clicked.connect(self._refresh_history)
        hl.addWidget(ref)
        self._tabs.addTab(hist, "Query History")
        return self._tabs

    def _editor_font(self):
        from PySide6.QtGui import QFont
        return QFont("Consolas", 11)

    def _build_actions(self):
        m = self.menuBar()
        file_m = m.addMenu("File")
        self._recent_menu = file_m.addMenu("Open Recent")
        for txt, slot, sc in [
                ("Open Database File…", self._open_file_dialog, "Ctrl+O"),
                ("Connect to Server…", self._connect_dialog, "Ctrl+Shift+O"),
                ("Save Diagram Layout…", self._save_layout_dialog, "Ctrl+Shift+L"),
                ("Load Diagram Layout…", self._load_layout_dialog, None),
                ("Export Diagram SVG…", lambda: self._export_diagram("svg"), None),
                ("Export Diagram PNG…", lambda: self._export_diagram("png"), None),
                ("Export Diagram PDF…", lambda: self._export_diagram("pdf"), None),
                ("Export Documentation (Markdown)…", lambda: self._export_docs("md"), None),
                ("Export Documentation (HTML)…", lambda: self._export_docs("html"), None),
                ("Export Documentation (JSON)…", lambda: self._export_docs("json"), None),
                ("Export Documentation (PDF)…", lambda: self._export_docs("pdf"), None),
                ("Compare Schemas…", self._compare_schemas, None),
                ("Save Workspace…", self._save_workspace_dialog, None),
                ("Restore Workspace…", self._restore_workspace_dialog, None),
                ("Delete Workspace…", self._delete_workspace_dialog, None)]:
            a = QAction(txt, self); a.triggered.connect(slot)
            if sc:
                a.setShortcut(QKeySequence(sc))
            file_m.addAction(a)
        file_m.addSeparator()
        a = QAction("Exit", self); a.triggered.connect(self.close); file_m.addAction(a)
        view_m = m.addMenu("View")
        for txt, slot, sc in [
                ("Zoom In", lambda: self.diagram.zoom(1.2), "Ctrl++"),
                ("Zoom Out", lambda: self.diagram.zoom(0.84), "Ctrl+-"),
                ("Fit Diagram", lambda: self.diagram.fitInView(self.diagram._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio), "Ctrl+0"),
                ("Auto-Layout Diagram", self._auto_layout, "Ctrl+L"),
                ("Toggle Dark/Light Theme", self._toggle_theme, "Ctrl+T"),
                ("New Diagram View Tab", lambda: self._new_diagram_tab(), "Ctrl+Shift+T"),
                ("Focus Search", lambda: self._search.setFocus(), "Ctrl+F"),
                ("Search Everywhere…", self._global_search_dialog, "Ctrl+K")]:
            a = QAction(txt, self); a.triggered.connect(slot)
            if sc:
                a.setShortcut(QKeySequence(sc))
            view_m.addAction(a)
        query_m = m.addMenu("Query")
        for txt, slot, sc in [
                ("Run SQL Editor Query", self._execute_active_editor, "Ctrl+Enter"),
                ("Format SQL", self._format_active_editor, "Ctrl+Shift+F"),
                ("Copy Generated SQL", lambda: QApplication.clipboard().setText(self._generated.toPlainText()), "Ctrl+Shift+C"),
                ("Save Generated Query…", self._save_generated_to_file, "Ctrl+S")]:
            a = QAction(txt, self); a.triggered.connect(slot)
            if sc:
                a.setShortcut(QKeySequence(sc))
            query_m.addAction(a)
        analysis_m = m.addMenu("Analysis")
        for txt, slot in [("Run Database Health Check…", self._run_health_check),
                          ("Analyze Values for Relationships…", self._analyze_values)]:
            a = QAction(txt, self); a.triggered.connect(slot); analysis_m.addAction(a)
        functions_m = m.addMenu("Functions")
        a = QAction("Function Reference (ƒx)…", self)
        a.triggered.connect(lambda: self._function_reference_dialog("select")); functions_m.addAction(a)
        a = QAction("Functions in WHERE clause…", self)
        a.triggered.connect(lambda: self._function_reference_dialog("where")); functions_m.addAction(a)
        help_m = m.addMenu("Help")
        a = QAction("About DBUniverse", self); a.triggered.connect(self._about); help_m.addAction(a)
        a = QAction("Keyboard Shortcuts", self); a.triggered.connect(self._shortcuts_dialog); help_m.addAction(a)

    def _make_toolbar(self):
        from PySide6.QtWidgets import QToolBar
        tb = QToolBar("Main")
        tb.setMovable(False)
        for txt, slot in [("📂 Open", self._open_file_dialog),
                          ("🌐 Connect", self._connect_dialog),
                          ("✨ Auto-layout", self._auto_layout),
                          ("ƒx Functions", lambda: self._show_function_controls(open_dialog=True)),
                          ("▶ Run SQL", self._execute_active_editor),
                          ("🌙/☀ Theme", self._toggle_theme)]:
            a = QAction(txt, self); a.triggered.connect(slot); tb.addAction(a)
        return tb

    def setToolBar(self, tb):  # helper alias (QMainWindow.addToolBar)
        self.addToolBar(tb)

    # ------------------------------------------------------------------ open
    def open_path_async(self, path: str):
        det = dbm.detect_file(path)
        if det.adapter_id is None:
            QMessageBox.warning(self, "Unsupported file", det.note)
            return
        cfg = ConnectionConfig(adapter_id=det.adapter_id, kind="file", path=path,
                               extra={"read_only": True})
        self._open_config_async(cfg, det)

    def _open_file_dialog(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Database", "",
            "Database files (*.db *.sqlite *.sqlite3 *.duckdb *.mdb *.accdb);;All files (*)")
        if path:
            self.open_path_async(path)

    def open_path(self, path: str):
        det = dbm.detect_file(path)
        if det.adapter_id is None:
            QMessageBox.warning(self, "Unsupported file", det.note)
            return
        cfg = ConnectionConfig(adapter_id=det.adapter_id, kind="file", path=path,
                               extra={"read_only": True})
        self._open_config(cfg, det)

    def _connect_dialog(self):
        dlg = ConnectionDialog(self)
        if dlg.exec() and dlg.config:
            cfg = dlg.config
            prof = dlg.profile()
            if prof:
                self.store.save_profile(prof.pop("name"), prof)
            self._open_config_async(cfg, None)

    # -- opening: cached sync path + background async path ------------------
    def _fingerprint(self, cfg: ConnectionConfig) -> str:
        if cfg.kind == "file" and cfg.path:
            try:
                st = Path(cfg.path).stat()
                return f"{cfg.path}|{st.st_mtime_ns}|{st.st_size}"
            except OSError:
                return ""
        return ""

    def _load_with_cache(self, cfg: ConnectionConfig):
        """Create adapter; reuse cached schema metadata when the file is
        unchanged (path+mtime+size fingerprint), else inspect and cache."""
        cls = dbm.registered_adapters().get(cfg.adapter_id)
        if cls is None:
            raise AdapterError(f"No adapter registered for '{cfg.adapter_id}'.")
        adapter = cls(cfg)
        fp = self._fingerprint(cfg)
        key = cfg.path or cfg.safe_label()
        cached = self.store.cached_schema(key, fp) if fp else None
        if cached:
            schema = schema_from_dict(_json.loads(cached))
            if cfg.path:
                schema.source = cfg.path
            return adapter, schema
        schema = adapter.inspect_schema()
        if fp:
            try:
                self.store.cache_schema(key, _json.dumps(schema_to_dict(schema)), fp)
            except Exception:
                pass
        return adapter, schema

    def _open_config(self, cfg: ConnectionConfig, det):
        try:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            adapter, schema = self._load_with_cache(cfg)
        except Exception as e:
            log.exception("Open failed for %s", cfg.safe_label())
            QMessageBox.warning(self, "Could not open database", str(e))
            return
        finally:
            QApplication.restoreOverrideCursor()
        self._finish_open(adapter, schema, cfg, det)

    def _open_config_async(self, cfg: ConnectionConfig, det=None):
        self._open_generation += 1
        gen = self._open_generation
        self._open_progress.setVisible(True)
        self._cancel_open_btn.setVisible(True)
        self.statusBar().showMessage(f"Opening {cfg.safe_label()} — inspecting schema in background…")
        worker = _OpenWorker(self, cfg)
        self._open_worker = worker
        worker.done.connect(lambda ad, sc: self._on_async_open_done(gen, cfg, det, ad, sc))
        worker.failed.connect(lambda m: self._on_async_open_failed(gen, cfg, m))
        worker.start()

    def _on_async_open_done(self, gen, cfg, det, adapter, schema):
        self._open_progress.setVisible(False)
        self._cancel_open_btn.setVisible(False)
        if gen != self._open_generation:
            adapter.close()  # cancelled: discard result, never disturb current DB
            return
        self._finish_open(adapter, schema, cfg, det)

    def _on_async_open_failed(self, gen, cfg, msg):
        self._open_progress.setVisible(False)
        self._cancel_open_btn.setVisible(False)
        if gen == self._open_generation:
            log.error("Background open failed for %s: %s",
                      cfg.safe_label() if cfg is not None else "?", msg)
            QMessageBox.warning(self, "Could not open database", msg)

    def _cancel_opening(self):
        self._open_generation += 1
        self._open_progress.setVisible(False)
        self._cancel_open_btn.setVisible(False)
        self.statusBar().showMessage("Opening cancelled — current database unchanged.")

    # -- long-running analysis jobs (profile / health): progress + cancel --
    def _begin_background_job(self, worker, label: str):
        self._job_worker = worker
        self._open_progress.setVisible(True)
        self._cancel_job_btn.setVisible(True)
        self.statusBar().showMessage(label)
        worker.start()

    def _end_background_job(self):
        self._job_worker = None
        self._open_progress.setVisible(False)
        self._cancel_job_btn.setVisible(False)

    def _cancel_background_job(self):
        worker = getattr(self, "_job_worker", None)
        if worker is not None:
            worker.requestInterruption()
            self.statusBar().showMessage("Cancellation requested — finishing current read, then stopping…")

    def _finish_open(self, adapter, schema, cfg: ConnectionConfig, det):
        if self.adapter is not None:
            self.adapter.close()
        self.adapter, self.schema = adapter, schema
        self.det = det
        self._confirmed = confirmed_relationships(schema)
        key = schema.source or cfg.path or cfg.safe_label()
        self._rejected_inferred = set(self.store.rejected_inferred(key))
        self._inferred = [r for r in inferred_relationships(schema)
                          if r.id not in self._rejected_inferred]
        self._virtual = []
        for rd in self.store.load_virtual_relationships(key):
            try:
                self._virtual.append(Relationship(**rd))
            except Exception:
                continue
        self._accepted_inferred = set(self.store.accepted_inferred(key)) & \
            {r.id for r in self._inferred}
        self._preferred_paths = {}
        self._selection, self._aggregates, self._aliases = {}, {}, {}
        self._sel_functions = {}
        self._where, self._group_by, self._order_by = [], [], []
        self._join_overrides = {}
        self._where_list.clear(); self._group_list.clear()
        if cfg.kind == "file":
            self.store.add_recent(cfg.path, cfg.adapter_id)
            self._refresh_recent_menu()
        # dialect combo follows source DB
        idx = self._dialect_box.findData(schema.dialect)
        if idx >= 0:
            self._dialect_box.setCurrentIndex(idx)
        self.setWindowTitle(f"DBUniverse — {schema.database_name}  ({det.note if det else cfg.safe_label()})")
        self._refresh_diagram(auto=True)
        self._populate_tree()
        self._refresh_relationship_list()
        self._refresh_field_combo()
        self._refresh_fn_combos()
        for ed in self._all_editors():
            ed.set_schema(schema)
            ed.set_dialect(schema.dialect or self._current_dialect())
        infer_note = f" · {len(self._inferred)} inferred suggestion(s) available" if self._inferred else ""
        virt_note = f" · {len(self._virtual)} saved virtual relationship(s)" if self._virtual else ""
        self.statusBar().showMessage(
            f"Opened {schema.database_name}: {len(schema.tables)} table(s)/view(s), "
            f"{len(self._confirmed)} confirmed relationship(s){infer_note}{virt_note}. "
            "Click column checkboxes on the diagram to build a query.")
        log.info("Opened %s (%s tables, %s confirmed rels)", schema.database_name,
                 len(schema.tables), len(self._confirmed))
        self._rebuild_query()
        if self._pending_workspace:
            pending, self._pending_workspace = self._pending_workspace, None
            self._apply_workspace_data(pending)

    def _rels_for_diagram(self) -> list[Relationship]:
        rels = list(self._confirmed) + list(self._virtual)
        if self._show_inferred:
            rels += [r for r in self._inferred if r.id not in {c.id for c in self._confirmed}]
        return rels

    def _rels_for_builder(self) -> list[Relationship]:
        return list(self._confirmed) + list(self._virtual) + \
            [r for r in self._inferred if r.id in self._accepted_inferred]

    def _refresh_diagram(self, auto: bool = False, positions=None):
        if not self.schema:
            return
        self.schema.relationships = self._rels_for_diagram()
        if positions is None:
            positions = auto_layout(self.schema)
            if auto and self.schema.source:
                saved = self.store.load_layout(f"auto::{self.schema.source}")
                if saved:
                    positions = {**positions, **saved}
        sel = {t: set(cols) for t, cols in self._selection.items()}
        for view in (self._diagram_views() or [self.diagram]):
            widths = view.widths_map() if view.cards else {}
            view.set_schema(self.schema, positions, sel, widths)
            view.set_search(self._search.text())
        if self._only_connected_cb.isChecked() and self.diagram.cards:
            self._apply_connected_filter()
        self._refresh_minimap()

    def _populate_tree(self):
        self._tree.clear()
        if not self.schema:
            return
        db_item = QTreeWidgetItem([f"⛁ {self.schema.database_name}"])
        db_item.setData(0, Qt.ItemDataRole.UserRole, ("__db__", ""))
        self._tree.addTopLevelItem(db_item)
        tables_g = QTreeWidgetItem(["Tables"])
        views_g = QTreeWidgetItem(["Views"])
        idx_g = QTreeWidgetItem(["Indexes"])
        for t in self.schema.tables:
            parent = tables_g if t.table_type == "TABLE" else views_g
            item = QTreeWidgetItem([f"{'▦' if t.table_type=='TABLE' else '◫'} {t.name}"])
            item.setData(0, Qt.ItemDataRole.UserRole, ("table", t.name))
            badge = []
            for c in t.columns:
                tag = "PK" if c.primary_key else ("FK" if c.name in t.fk_column_names else "")
                txt = f"{tag} {c.name}  {c.data_type}" if tag else f"{c.name}  {c.data_type}"
                child = QTreeWidgetItem([txt])
                child.setData(0, Qt.ItemDataRole.UserRole, ("column", (t.name, c.name)))
                item.addChild(child)
            parent.addChild(item)
            for ix in t.indexes:
                idx_g.addChild(QTreeWidgetItem([f"{t.name}.{ix.name} ({', '.join(ix.columns)})"]))
        if tables_g.childCount():
            db_item.addChild(tables_g)
        if views_g.childCount():
            db_item.addChild(views_g)
        if idx_g.childCount():
            db_item.addChild(idx_g)
        json_note = QTreeWidgetItem([f"Dialect: {self.schema.dialect} · Source: {self.schema.source or 'remote'}"])
        db_item.addChild(json_note)
        db_item.setExpanded(True)
        tables_g.setExpanded(True)

    def _refresh_relationship_list(self):
        self._rel_list.clear()
        def add(rel, status):
            item = QListWidgetItem(f"[{status}] {rel.from_table}.{rel.from_column} → "
                                   f"{rel.to_table}.{rel.to_column} · {rel.cardinality}")
            item.setData(Qt.ItemDataRole.UserRole, rel)
            self._rel_list.addItem(item)
        for r in self._confirmed:
            add(r, "confirmed ✓")
        for r in self._virtual:
            add(r, "virtual")
        for r in self._inferred:
            add(r, "inferred — Accept to use" if r.id not in self._accepted_inferred else "inferred ✓ accepted")

    def _refresh_field_combo(self):
        fields = [f"{t}.{c}" for t, cols in self._selection.items() for c in cols]
        cur = self._field_combo.currentText()
        self._field_combo.blockSignals(True)
        self._field_combo.clear(); self._field_combo.addItems(fields or ["(select columns first)"])
        if cur in fields:
            self._field_combo.setCurrentText(cur)
        self._field_combo.blockSignals(False)

    # ------------------------------------------------------------------ diagram events
    def _on_column_toggled(self, table, column, checked):
        if self.schema:
            t = self.schema.table(table)
            if t is None or t.column(column) is None:
                return  # ignore stale/phantom toggles
        cols = self._selection.setdefault(table, [])
        if checked and column not in cols:
            cols.append(column)
        elif not checked and column in cols:
            cols.remove(column)
        if not cols:
            self._selection.pop(table, None)
        self._sync_selection_to_views()
        self._refresh_sel_list()
        self._refresh_field_combo()
        self._rebuild_query()

    def _refresh_sel_list(self):
        self._sel_list.blockSignals(True)
        self._sel_list.clear()
        for t, cols in self._selection.items():
            for c in cols:
                self._sel_list.addItem(f"{t}.{c}")
        self._sel_list.blockSignals(False)

    def _on_sel_row_changed(self, row):
        if row < 0:
            return
        keys = [(t, c) for t, cols in self._selection.items() for c in cols]
        if row >= len(keys):
            return
        agg = self._aggregates.get(keys[row], "")
        self._agg_box.blockSignals(True)
        self._agg_box.setCurrentText(agg or "(none)")
        self._agg_box.blockSignals(False)
        self._alias_edit.blockSignals(True)
        self._alias_edit.setText(self._aliases.get(keys[row], ""))
        self._alias_edit.blockSignals(False)
        fn_id, fn_args = self._sel_functions.get(keys[row], ("", []))
        self._fn_box.blockSignals(True)
        self._set_fn_combo(self._fn_box, fn_id)
        self._fn_box.blockSignals(False)
        self._fn_args_edit.blockSignals(True)
        self._fn_args_edit.setText(", ".join(str(a) for a in fn_args))
        self._fn_args_edit.blockSignals(False)
        self._update_fn_desc()

    def _selected_key(self):
        row = self._sel_list.currentRow()
        keys = [(t, c) for t, cols in self._selection.items() for c in cols]
        return keys[row] if 0 <= row < len(keys) else None

    def _on_agg_changed(self, text):
        k = self._selected_key()
        if k:
            self._aggregates[k] = "" if text == "(none)" else text
            self._rebuild_query()

    def _on_alias_changed(self):
        k = self._selected_key()
        if k:
            a = self._alias_edit.text().strip()
            if a:
                self._aliases[k] = a
            else:
                self._aliases.pop(k, None)
            self._rebuild_query()

    # -------------------------------------------------------- function picker
    @staticmethod
    def _coerce_value(v):
        if isinstance(v, (int, float)):
            return v
        s = str(v).strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
            return s[1:-1]
        try:
            return int(s)
        except (TypeError, ValueError):
            try:
                return float(s)
            except (TypeError, ValueError):
                return s

    @classmethod
    def _parse_fn_args(cls, text):
        text = (text or "").strip()
        if not text:
            return []
        return [cls._coerce_value(p) for p in text.split(",") if p.strip() != ""]

    def _current_dialect(self) -> str:
        return self._dialect_box.currentData() or "sqlite"

    @staticmethod
    def _fn_display(spec, dialect) -> str:
        """Picker label: distinguish COUNT from COUNT(DISTINCT …) (both
        render as COUNT in some dialects); otherwise the dialect spelling."""
        if spec.id == "count_distinct":
            return spec.name
        return fn_render_name(spec, dialect)

    def _show_function_controls(self, open_dialog=False):
        """Scroll the right panel so the function pickers are in view (they
        sit below the fold in the tall builder panel), then optionally open
        the reference dialog."""
        if hasattr(self, "_right_scroll") and hasattr(self, "_fn_box"):
            self._right_scroll.ensureWidgetVisible(self._fn_box, 0, 140)
            self._fn_box.setFocus()
        if open_dialog:
            self._function_reference_dialog("select")

    def _populate_fn_combo(self, combo, dialect=None):
        """(Re)fill an editable function combo for `dialect`, preserving the
        current function id when it still exists there."""
        dialect = dialect or self._current_dialect()
        cur = self._fn_combo_value(combo) if combo.count() else ""
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("(none)", "")
        for spec in functions_for_dialect(dialect, builder_only=True):
            combo.addItem(self._fn_display(spec, dialect), spec.id)
        combo.blockSignals(False)
        self._set_fn_combo(combo, cur, quiet=True)

    def _set_fn_combo(self, combo, fn_id, quiet=False):
        if not quiet:
            combo.blockSignals(True)
        try:
            if fn_id:
                idx = combo.findData(fn_id)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                    return
                spec = get_function(fn_id, self._current_dialect())
                combo.setCurrentText(fn_render_name(spec, self._current_dialect())
                                     if spec else str(fn_id))
            else:
                combo.setCurrentText("(none)")
        finally:
            if not quiet:
                combo.blockSignals(False)

    @staticmethod
    def _fn_combo_value(combo) -> str:
        """Canonical function id typed/picked in an editable combo ('' = none).

        The visible text is authoritative: a typed-but-unknown name must be
        returned verbatim so validation can flag it as an unknown function
        (Qt's currentData() would otherwise still report the previous item)."""
        if combo is None:
            return ""
        text = (combo.currentText() or "").strip()
        if not text or text == "(none)":
            return ""
        for i in range(combo.count()):
            if (combo.itemText(i) or "").upper() == text.upper():
                data = combo.itemData(i)
                return str(data) if data else text
        spec = get_function(text)
        return spec.id if spec else text

    def _refresh_fn_combos(self):
        dialect = self._current_dialect()
        if hasattr(self, "_fn_box"):
            self._populate_fn_combo(self._fn_box, dialect)
        if hasattr(self, "_gw_fn_box"):
            self._populate_fn_combo(self._gw_fn_box, dialect)
        # restore the selected field's function (populate preserves by id,
        # but the row may have changed)
        k = self._selected_key()
        if k and hasattr(self, "_fn_box"):
            fn_id, _args = self._sel_functions.get(k, ("", []))
            self._fn_box.blockSignals(True)
            self._set_fn_combo(self._fn_box, fn_id, quiet=True)
            self._fn_box.blockSignals(False)
        self._update_fn_desc()
        self._update_where_fn_desc()

    def _col_type(self, table, column):
        if not self.schema or not table or not column:
            return None
        t = self.schema.table(table)
        if t is None:
            return None
        c = t.column(column)
        return c.data_type if c else None

    def _update_fn_desc(self, show_warn=True):
        if not hasattr(self, "_fn_desc"):
            return
        dialect = self._current_dialect()
        fn = self._fn_combo_value(self._fn_box)
        if not fn:
            self._fn_desc.setText("No function — the field is used as-is. Pick e.g. UPPER, ROUND or YEAR, "
                                  "or press ƒx Reference… for descriptions of every function in "
                                  f"{dialect}.")
            if show_warn:
                self._fn_warn.setText("")
            return
        spec = get_function(fn, dialect)
        if spec is None:
            self._fn_desc.setText(f"“{fn}” is not in the {dialect} function catalogue.")
        else:
            self._fn_desc.setText(function_description_text(spec, dialect))
        if show_warn:
            k = self._selected_key()
            ct = self._col_type(k[0], k[1]) if k else None
            argc = 1 + len(self._parse_fn_args(self._fn_args_edit.text()))
            issues = validate_function(dialect, fn, "select", argc, ct, check_builder=True)
            errs = [i for i in issues if i.severity == "error"]
            warns = [i for i in issues if i.severity != "error"]
            if errs:
                self._fn_warn.setText("⚠ " + " ".join(str(i) for i in errs))
            elif warns:
                self._fn_warn.setText("⚠ " + " ".join(str(i) for i in warns))
            else:
                self._fn_warn.setText("")

    def _update_where_fn_desc(self):
        if not hasattr(self, "_gw_fn_desc"):
            return
        dialect = self._current_dialect()
        fn = self._fn_combo_value(self._gw_fn_box)
        if not fn:
            self._gw_fn_desc.setText("No WHERE function — the column is compared directly "
                                     "(e.g. name = 'Ada').")
            return
        spec = get_function(fn, dialect)
        if spec is None:
            self._gw_fn_desc.setText(f"⚠ “{fn}” is unknown in {dialect} — it will be flagged when you add the condition.")
            return
        kind = "aggregate — NOT allowed in WHERE (use HAVING)" if spec.aggregate else "scalar function"
        self._gw_fn_desc.setText(
            f"{fn_render_name(spec, dialect)} ({kind}): {spec.description} Example: {spec.example}")

    def _on_fn_changed(self):
        fn = self._fn_combo_value(self._fn_box)
        k = self._selected_key()
        if k is None:
            # No field row clicked yet: fall back to the first selected field
            # so picking a function is never silently ignored.
            keys = [(t, c) for t, cols in self._selection.items() for c in cols]
            if keys:
                k = keys[0]
                self._sel_list.blockSignals(True)
                self._sel_list.setCurrentRow(0)
                self._sel_list.blockSignals(False)
        if k:
            if fn:
                _old, args = self._sel_functions.get(k, ("", []))
                typed = self._parse_fn_args(self._fn_args_edit.text())
                self._sel_functions[k] = (fn, typed if self._fn_args_edit.text().strip() else list(args))
            else:
                self._sel_functions.pop(k, None)
            self._on_sel_row_changed(self._sel_list.currentRow())
        self._update_fn_desc()
        self._rebuild_query()

    def _on_fn_args_changed(self):
        k = self._selected_key()
        if k and k in self._sel_functions:
            fn, _args = self._sel_functions[k]
            self._sel_functions[k] = (fn, self._parse_fn_args(self._fn_args_edit.text()))
        self._update_fn_desc()
        self._rebuild_query()

    def _on_dialect_changed(self):
        dialect = self._current_dialect()
        if hasattr(self, "_fn_box"):
            self._refresh_fn_combos()
        for ed in (self._all_editors() if hasattr(self, "_editor_tabs") else []):
            ed.set_dialect(dialect)
        self._rebuild_query()

    def _function_issues_text(self, issues) -> str:
        return "\n".join(f"• {i.message} {i.suggestion}".strip() for i in issues)

    def _show_function_errors(self, issues, title="Function error(s)"):
        """Surface validation errors (identification requirement): inline
        warning + status bar + dialog. Returns True when errors exist."""
        errors = [i for i in issues if i.severity == "error"]
        if not errors:
            return False
        text = self._function_issues_text(errors)
        self._gen_warn.setText("⚠ " + text.replace("\n", " "))
        if hasattr(self, "_fn_warn"):
            self._fn_warn.setText("⚠ " + text.replace("\n", " "))
        self.statusBar().showMessage(f"{title} — query not executed. See Generated Query tab.")
        QMessageBox.warning(self, title, text + "\n\nThe query was NOT executed — fix the function use above.")
        return True

    def _make_function_reference(self):
        """Build (but do not show) the ƒx reference dialog so tests/UI share
        exactly one implementation. Returns (dlg, list_widget, desc, ...)."""
        dialect = self._current_dialect()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Function reference ƒx — {dialect} (every function with description)")
        dlg.resize(920, 600)
        lay = QVBoxLayout(dlg)
        top_row = QHBoxLayout()
        search = QLineEdit(); search.setPlaceholderText("Search functions (e.g. upper, year, len)…")
        cat = QComboBox(); cat.addItems(["(all)"] + categories_for_dialect(dialect))
        dbox = QComboBox()
        for did, disp in list_dialects():
            dbox.addItem(disp, did)
        didx = dbox.findData(dialect)
        if didx >= 0:
            dbox.setCurrentIndex(didx)
        top_row.addWidget(QLabel("Dialect:")); top_row.addWidget(dbox)
        top_row.addWidget(cat); top_row.addWidget(search, 1)
        lay.addLayout(top_row)
        body = QHBoxLayout()
        self._fn_ref_list = QListWidget()
        self._fn_ref_list.setMinimumWidth(340)
        self._fn_ref_desc = QTextBrowser()
        body.addWidget(self._fn_ref_list, 1); body.addWidget(self._fn_ref_desc, 1)
        lay.addLayout(body, 1)
        btn_row = QHBoxLayout()
        use_sel = QPushButton("Use for selected field")
        use_where = QPushButton("Use in WHERE")
        close_btn = QPushButton("Close")
        btn_row.addWidget(use_sel); btn_row.addWidget(use_where); btn_row.addStretch(1); btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)
        state = {"dlg": dlg, "list": self._fn_ref_list, "desc": self._fn_ref_desc,
                 "search": search, "cat": cat, "dialect_box": dbox, "chosen": ""}

        def cur_dialect():
            return dbox.currentData() or dialect

        def refresh():
            d = cur_dialect()
            cats = ["(all)"] + categories_for_dialect(d)
            cur_cat = cat.currentText()
            cat.blockSignals(True); cat.clear(); cat.addItems(cats)
            cat.setCurrentText(cur_cat if cur_cat in cats else "(all)")
            cat.blockSignals(False)
            self._fn_ref_list.clear()
            for spec in search_functions(search.text(), d, cat.currentText()):
                item = QListWidgetItem(f"{self._fn_display(spec, d)}  [{spec.category}]")
                item.setData(Qt.ItemDataRole.UserRole, spec.id)
                item.setToolTip(spec.description)
                self._fn_ref_list.addItem(item)
            if self._fn_ref_list.count():
                self._fn_ref_list.setCurrentRow(0)

        def show_desc(row=None):
            item = self._fn_ref_list.currentItem()
            if item is None:
                self._fn_ref_desc.setPlainText("No functions match.")
                return
            spec = get_function(item.data(Qt.ItemDataRole.UserRole), cur_dialect())
            if spec:
                self._fn_ref_desc.setPlainText(function_description_text(spec, cur_dialect()))

        def apply(target):
            item = self._fn_ref_list.currentItem()
            if item is None:
                return
            fn_id = item.data(Qt.ItemDataRole.UserRole)
            state["chosen"] = fn_id
            if target == "select" and hasattr(self, "_fn_box"):
                self._fn_box.blockSignals(True)
                self._set_fn_combo(self._fn_box, fn_id, quiet=True)
                self._fn_box.blockSignals(False)
                self._on_fn_changed()
            elif target == "where" and hasattr(self, "_gw_fn_box"):
                self._gw_fn_box.blockSignals(True)
                self._set_fn_combo(self._gw_fn_box, fn_id, quiet=True)
                self._gw_fn_box.blockSignals(False)
                self._update_where_fn_desc()
            dlg.accept()

        search.textChanged.connect(lambda _t: refresh())
        cat.currentTextChanged.connect(lambda _t: refresh())
        dbox.currentTextChanged.connect(
            lambda _t: (dlg.setWindowTitle(
                f"Function reference ƒx — {cur_dialect()} (every function with description)"), refresh()))
        self._fn_ref_list.currentRowChanged.connect(lambda _r: show_desc())
        self._fn_ref_list.itemDoubleClicked.connect(lambda _i: apply("select"))
        use_sel.clicked.connect(lambda: apply("select"))
        use_where.clicked.connect(lambda: apply("where"))
        close_btn.clicked.connect(dlg.reject)
        refresh()
        self._fn_ref_state = state
        return state

    def _function_reference_dialog(self, target="select"):
        state = self._make_function_reference()
        state["dlg"].exec()
        return state.get("chosen", "")

    def _on_table_selected(self, table):
        if not self.schema:
            return
        t = self.schema.table(table)
        if t:
            lines = [f"<b>{t.table_type} {t.name}</b>", f"{len(t.columns)} columns"]
            for c in t.columns:
                tags = ("PK " if c.primary_key else "") + ("FK " if c.name in t.fk_column_names else "") + \
                       ("UQ " if c.unique else "")
                lines.append(f"• {tags}<code>{c.name}</code> {c.data_type}"
                             + ("" if c.nullable else " <i>NOT NULL</i>"))
            if t.indexes:
                lines.append("<b>Indexes:</b> " + ", ".join(
                    f"{ix.name}{' (UNIQUE)' if ix.unique else ''}" for ix in t.indexes))
            rels = self.schema.relationships_for(table)
            if rels:
                lines.append("<b>Relationships:</b>")
                for r in rels:
                    lines.append(f"• {r.from_table}.{r.from_column} → {r.to_table}.{r.to_column} "
                                 f"({r.kind}, {r.cardinality})")
            self._inspector.setHtml("<br>".join(lines))
        self._apply_connected_filter(table)

    def _on_relationship_selected(self, rel: Relationship):
        self._inspector.setHtml(
            f"<b>Relationship ({rel.kind})</b><br><code>{rel.from_table}.{rel.from_column}</code> → "
            f"<code>{rel.to_table}.{rel.to_column}</code><br>Cardinality: {rel.cardinality}"
            + (f"<br>Confidence: {rel.confidence}" if rel.kind == "inferred" else "")
            + (f"<br>{rel.note}" if rel.note else "")
            + "<br><br>Right-click the line to change the join type.")

    def _on_rel_list_click(self, item):
        rel = item.data(Qt.ItemDataRole.UserRole)
        if rel:
            self._on_relationship_selected(rel)
            # centre the related tables in the diagram
            try:
                c = self.diagram.cards.get(rel.from_table)
                if c:
                    self.diagram.centerOn(c.pos().x() + c.width / 2, c.pos().y() + c.height / 2)
            except Exception:
                pass

    def _card_context(self, table: str, pos):
        menu = self._qmenu()
        menu.addAction("Open in Data Explorer", lambda: self._open_data_tab(table))
        menu.addAction("Select all columns", lambda: self._select_all_columns(table))
        menu.addAction("Clear column selection", lambda: self._clear_table_selection(table))
        menu.addAction("Highlight connected tables", lambda: self.diagram.highlight_connected(table))
        menu.addAction("Show only connected tables", lambda: self._apply_connected_filter(table))
        card = self.diagram.cards.get(table)
        if card:
            menu.addAction("Collapse / expand card",
                           lambda: (setattr(card, "collapsed", not card.collapsed),
                                    card.prepareGeometryChange(),
                                    self.diagram.refresh_lines()))
        menu.exec(pos)

    def _line_context(self, rel: Relationship, pos):
        menu = self._qmenu()
        cur = self._join_overrides.get(
            (rel.from_table, rel.from_column, rel.to_table, rel.to_column), "INNER JOIN")
        for jt in JOIN_TYPES:
            a = menu.addAction(jt)
            a.setCheckable(True); a.setChecked(jt == cur)
            a.triggered.connect(lambda _=False, j=jt: self._set_join_type(rel, j))
        if rel.kind == "inferred":
            menu.addSeparator()
            menu.addAction("Accept inferred relationship (allow joins)",
                           lambda: self._accept_inferred(rel))
        menu.exec(pos)

    def _qmenu(self):
        from PySide6.QtWidgets import QMenu
        return QMenu(self)

    def _set_join_type(self, rel: Relationship, join_type: str):
        key = (rel.from_table, rel.from_column, rel.to_table, rel.to_column)
        self._join_overrides[key] = join_type
        self._rebuild_query()
        self.statusBar().showMessage(f"Join changed to {join_type} for "
                                     f"{rel.from_table}.{rel.from_column} → {rel.to_table}.{rel.to_column}")

    def _accept_inferred(self, rel: Relationship):
        self._accepted_inferred.add(rel.id)
        self._persist_rel_state()
        self._refresh_diagram(positions=self.diagram.positions())
        self._refresh_relationship_list()
        self._rebuild_query()

    # -- relationship management (accept/reject/edit/delete/persist) --------
    def _rel_key(self) -> str:
        return (self.schema.source or self.schema.database_name) if self.schema else ""

    def _persist_rel_state(self):
        if not self.schema:
            return
        key = self._rel_key()
        self.store.set_accepted_inferred(key, sorted(self._accepted_inferred))
        self.store.set_rejected_inferred(key, sorted(self._rejected_inferred))
        self.store.save_virtual_relationships(key, [asdict(r) for r in self._virtual])

    def _selected_rel(self) -> Relationship | None:
        item = self._rel_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _accept_selected_rel(self):
        rel = self._selected_rel()
        if rel and rel.kind == "inferred":
            self._accept_inferred(rel)
        elif rel:
            QMessageBox.information(self, "Already usable",
                                    f"This {rel.kind} relationship is already used for joins.")

    def _reject_selected_rel(self):
        rel = self._selected_rel()
        if not rel:
            return
        if rel.kind != "inferred":
            QMessageBox.information(self, "Cannot reject",
                                    "Only inferred suggestions can be rejected here. "
                                    "Confirmed FKs come from the database itself.")
            return
        self._inferred = [r for r in self._inferred if r.id != rel.id]
        self._accepted_inferred.discard(rel.id)
        self._rejected_inferred.add(rel.id)
        self._persist_rel_state()
        self._refresh_diagram(positions=self.diagram.positions())
        self._refresh_relationship_list()
        self._rebuild_query()
        self.statusBar().showMessage(f"Rejected suggestion {rel.from_table}.{rel.from_column} → "
                                     f"{rel.to_table}.{rel.to_column} (saved for this database).")

    def _delete_selected_rel(self):
        rel = self._selected_rel()
        if not rel:
            return
        if rel.kind == "virtual":
            self._virtual = [r for r in self._virtual if r.id != rel.id]
            self._persist_rel_state()
            self._refresh_diagram(positions=self.diagram.positions())
            self._refresh_relationship_list()
            self._rebuild_query()
        elif rel.kind == "inferred":
            self._reject_selected_rel()
        else:
            QMessageBox.information(self, "Confirmed relationship",
                                    "Confirmed foreign keys belong to the database schema "
                                    "and cannot be deleted from DBUniverse (it never modifies your DB).")

    def _edit_selected_rel(self):
        rel = self._selected_rel()
        if not rel or rel.kind == "confirmed":
            if rel:
                QMessageBox.information(self, "Confirmed relationship",
                                        "Confirmed FKs are read from the database; editing is "
                                        "available for inferred and virtual relationships.")
            return
        self._show_relationship_editor(rel)

    def _show_relationship_editor(self, rel: Relationship):
        dlg = QDialog(self)
        dlg.setWindowTitle("Edit Relationship")
        tables = [t.name for t in self.schema.tables]
        ft, tt = QComboBox(), QComboBox()
        ft.addItems(tables); tt.addItems(tables)
        fc, tc = QComboBox(), QComboBox()
        def fill(combo, table_name):
            combo.clear()
            t = self.schema.table(table_name)
            if t:
                combo.addItems([c.name for c in t.columns])
        ft.currentTextChanged.connect(lambda n: fill(fc, n))
        tt.currentTextChanged.connect(lambda n: fill(tc, n))
        ft.setCurrentText(rel.from_table); tt.setCurrentText(rel.to_table)
        fill(fc, ft.currentText()); fill(tc, tt.currentText())
        fc.setCurrentText(rel.from_column); tc.setCurrentText(rel.to_column)
        form = QFormLayout(dlg)
        form.addRow("From table", ft); form.addRow("From column", fc)
        form.addRow("To table", tt); form.addRow("To column", tc)
        note = QLabel("Saving an edited suggestion makes it a virtual (user-asserted) "
                     "relationship that joins may use. The database itself is not altered.")
        note.setWordWrap(True); form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept); buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec():
            new_rel = Relationship(from_table=ft.currentText(), from_column=fc.currentText(),
                                   to_table=tt.currentText(), to_column=tc.currentText(),
                                   kind="virtual", confidence=1.0,
                                   cardinality=rel.cardinality, note="Edited by user.")
            self._inferred = [r for r in self._inferred if r.id != rel.id]
            self._virtual = [r for r in self._virtual if r.id != rel.id]
            self._accepted_inferred.discard(rel.id)
            if rel.kind == "inferred":
                self._rejected_inferred.add(rel.id)
            self._virtual.append(new_rel)
            self._persist_rel_state()
            self._refresh_diagram(positions=self.diagram.positions())
            self._refresh_relationship_list()
            self._rebuild_query()
            self.statusBar().showMessage("Relationship updated (saved as virtual).")

    def _analyze_values(self):
        """Value-profiling discovery over actual data (paginated samples),
        in a background thread with progress + cancellation (§11)."""
        if not self.adapter or not self.schema:
            return
        if self._job_worker is not None and self._job_worker.isRunning():
            self.statusBar().showMessage("An analysis is already running — cancel it first if needed.")
            return
        worker = _ProfileWorker(self.adapter, self.schema)
        worker.done.connect(self._on_profile_done)
        worker.failed.connect(self._on_profile_failed)
        worker.finished.connect(self._end_background_job)
        self._begin_background_job(
            worker, "Profiling sampled values in background… (Cancel analysis to stop)")

    def _on_profile_done(self, found):
        if getattr(self, "_job_worker", None) is not None and self._job_worker.isInterruptionRequested():
            self.statusBar().showMessage("Value profiling cancelled — existing suggestions unchanged.")
            return
        existing = {r.id for r in self._inferred}
        new = [r for r in found if r.id not in existing and r.id not in self._rejected_inferred]
        self._inferred.extend(new)
        self._refresh_relationship_list()
        if self._show_inferred:
            self._refresh_diagram(positions=self.diagram.positions())
        self.statusBar().showMessage(
            f"Value profiling: {len(new)} new inferred suggestion(s) "
            f"({len(self._inferred)} total). Tick “Show inferred” to see them dashed; "
            "Accept before they are used in joins.")

    def _on_profile_failed(self, msg):
        QMessageBox.warning(self, "Value analysis failed", msg)

    def _on_toggle_inferred(self, checked):
        self._show_inferred = checked
        if self.schema:
            self._refresh_diagram(positions=self.diagram.positions())

    def _apply_connected_filter(self, table: str | None = None):
        if not self._only_connected_cb.isChecked():
            self.diagram.set_visible_tables(None)
            return
        # find last selected table from inspector usage: use argument or first card selected
        target = table
        if target is None:
            for name, card in self.diagram.cards.items():
                if card.isSelected():
                    target = name; break
        if target is None or not self.schema:
            self.diagram.set_visible_tables(None)
            return
        keep = {target}
        for r in self._rels_for_diagram():
            if r.from_table == target:
                keep.add(r.to_table)
            if r.to_table == target:
                keep.add(r.from_table)
        self.diagram.set_visible_tables(keep)

    def _select_all_columns(self, table):
        t = self.schema.table(table) if self.schema else None
        if not t:
            return
        self._selection[table] = [c.name for c in t.columns]
        card = self.diagram.cards.get(table)
        if card:
            card.selected_columns = set(self._selection[table]); card.update()
        self._refresh_sel_list(); self._refresh_field_combo(); self._rebuild_query()

    def _clear_table_selection(self, table):
        self._selection.pop(table, None)
        card = self.diagram.cards.get(table)
        if card:
            card.selected_columns = set(); card.update()
        self._refresh_sel_list(); self._refresh_field_combo(); self._rebuild_query()

    def _clear_selection(self):
        self._selection, self._aggregates, self._aliases = {}, {}, {}
        self._sel_functions = {}
        if hasattr(self, "_fn_box"):
            self._fn_box.blockSignals(True)
            self._set_fn_combo(self._fn_box, "", quiet=True)
            self._fn_box.blockSignals(False)
            self._fn_args_edit.clear()
        if hasattr(self, "_gw_fn_box"):
            self._gw_fn_box.blockSignals(True)
            self._set_fn_combo(self._gw_fn_box, "", quiet=True)
            self._gw_fn_box.blockSignals(False)
            self._gw_fn_args_edit.clear()
        self._where, self._group_by, self._order_by = [], [], []
        self._where_list.clear(); self._group_list.clear()
        for card in self.diagram.cards.values():
            card.selected_columns = set(); card.update()
        self._refresh_sel_list(); self._refresh_field_combo(); self._rebuild_query()

    # ------------------------------------------------------------------ builder
    def _split_field(self, text: str):
        t, _, c = text.partition(".")
        return t, c

    def _add_where(self):
        text = self._field_combo.currentText()
        if "." not in text:
            return
        t, c = self._split_field(text)
        op = self._op_combo.currentText()
        raw = self._where_val.text().strip()
        if op == "IN":
            value = [v.strip() for v in raw.split(",") if v.strip()]
        elif op == "BETWEEN":
            value = [v.strip() for v in raw.split(",")][:2]
        else:
            value = raw
        # coerce numeric literals where possible
        def coerce(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return v
        if isinstance(value, list):
            value = [coerce(v) for v in value]
        else:
            value = coerce(value)
        fn = self._fn_combo_value(self._gw_fn_box) if hasattr(self, "_gw_fn_box") else ""
        fn_args = self._parse_fn_args(self._gw_fn_args_edit.text()) if fn else []
        clause = WhereClause(table=t, column=c, operator=op, value=value,
                             function=fn, function_args=fn_args)
        self._where.append(clause)
        if fn:
            spec = get_function(fn, self._current_dialect())
            disp = fn_render_name(spec, self._current_dialect()) if spec else fn.upper()
            extra = (", " + ", ".join(str(a) for a in fn_args)) if fn_args else ""
            self._where_list.addItem(f"{disp}({t}.{c}{extra}) {op} {value}")
        else:
            self._where_list.addItem(f"{t}.{c} {op} {value}")
        self._rebuild_query()

    def _remove_where(self):
        row = self._where_list.currentRow()
        if 0 <= row < len(self._where):
            self._where.pop(row)
            self._where_list.takeItem(row)
            self._rebuild_query()

    def _make_in_subquery(self, sub_table, sub_column, filter_col=None,
                          filter_op="=", filter_val=""):
        """Build the inner QuerySpec for a WHERE … IN (SELECT …) clause (§3):
        one column from one table, optionally filtered. Used by the dialog
        and directly testable."""
        dialect = self._dialect_box.currentData() or "sqlite"
        inner = VisualQueryBuilder(self.schema, []).build(
            {sub_table: [sub_column]}, dialect=dialect)
        if filter_col and filter_col != "(none)":
            def coerce(v):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return v
            fval = None if str(filter_op).upper() in ("IS NULL", "IS NOT NULL") \
                else coerce(filter_val)
            inner.where = [WhereClause(sub_table, filter_col, filter_op, fval)]
        return inner

    def _add_subquery_where(self):
        """Dialog: outer field + subquery (table, column, optional filter)."""
        if not self.schema:
            return
        fields = [f"{t}.{c}" for t, cols in self._selection.items() for c in cols]
        if not fields:
            QMessageBox.information(self, "Select columns first",
                                    "Tick column checkboxes on the diagram, then add the subquery condition.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("WHERE … IN (SELECT …) — subquery condition")
        outer = QComboBox(); outer.addItems(fields)
        stab = QComboBox(); stab.addItems([t.name for t in self.schema.tables])
        scol = QComboBox()
        fcol = QComboBox()
        def fill_cols():
            t = self.schema.table(stab.currentText())
            names = [c.name for c in t.columns] if t else []
            scol.clear(); scol.addItems(names)
            fcol.clear(); fcol.addItems(["(none)"] + names)
        stab.currentTextChanged.connect(lambda _: fill_cols())
        fill_cols()
        fop = QComboBox(); fop.addItems(
            ["=", "<>", "<", "<=", ">", ">=", "LIKE", "IS NULL", "IS NOT NULL"])
        fval = QLineEdit(); fval.setPlaceholderText("Subquery filter value (optional)…")
        form = QFormLayout(dlg)
        form.addRow("Outer column", outer)
        form.addRow("Subquery table", stab)
        form.addRow("Subquery column (must match OUTER type)", scol)
        form.addRow("Subquery filter column", fcol)
        form.addRow("Subquery filter operator", fop)
        form.addRow("Subquery filter value", fval)
        note = QLabel("Adds: outer IN (SELECT sub_column FROM sub_table "
                      "[WHERE filter…]) — a real nested query, parameterised on execution.")
        note.setWordWrap(True); form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept); buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if not dlg.exec():
            return
        ot, oc = self._split_field(outer.currentText())
        inner = self._make_in_subquery(stab.currentText(), scol.currentText(),
                                       fcol.currentText(), fop.currentText(),
                                       fval.text().strip())
        clause = WhereClause(ot, oc, "IN", "", subquery=inner)
        self._where.append(clause)
        self._where_list.addItem(
            f"{ot}.{oc} IN (SELECT {stab.currentText()}.{scol.currentText()} …)")
        self._rebuild_query()

    def _add_group_order(self, kind):
        text = self._field_combo.currentText()
        if "." not in text:
            return
        t, c = self._split_field(text)
        if kind == "group":
            if (t, c) not in self._group_by:
                self._group_by.append((t, c))
        else:
            self._order_by.append(OrderClause(table=t, column=c,
                                              direction="DESC" if self._order_by and
                                              self._order_by[-1].column == c else "ASC"))
        self._group_list.clear()
        for gt, gc in self._group_by:
            self._group_list.addItem(f"GROUP BY {gt}.{gc}")
        for o in self._order_by:
            self._group_list.addItem(f"ORDER BY {o.table}.{o.column} {o.direction}")
        self._rebuild_query()

    def _rebuild_query(self):
        if not self.schema:
            return
        dialect = self._dialect_box.currentData() or "sqlite"
        self._gen_warn.setText("")
        if not self._selection:
            self._generated.setPlainText("-- Select columns on the diagram (checkboxes) to generate a query.\n"
                                         "-- Joins are resolved only through confirmed/virtual (or accepted inferred) relationships.")
            self._joins_list.clear()
            self._spec = None
            self._function_issues = []
            return
        if not language_engine.is_nosql(dialect):
            self._maybe_choose_paths(dict(self._selection))
        builder = VisualQueryBuilder(self.schema, self._rels_for_builder())
        try:
            spec = builder.build(dict(self._selection), dialect=dialect,
                                 join_type_overrides=self._join_overrides,
                                 preferred_paths=self._preferred_paths)
        except NoJoinPathError as e:
            self._generated.setPlainText(f"-- {e}")
            self._gen_warn.setText(f"⚠ {e}")
            self._joins_list.clear()
            self._spec = None
            return
        for s in spec.selects:
            s.aggregate = self._aggregates.get(s.key, "")
            s.alias = self._aliases.get(s.key, "")
            fn_id, fn_args = self._sel_functions.get(s.key, ("", []))
            s.function = fn_id
            s.function_args = list(fn_args)
        spec.distinct = self._distinct_cb.isChecked()
        spec.where = list(self._where)
        spec.group_by = list(self._group_by)
        spec.having = self._having_edit.text()
        spec.order_by = list(self._order_by)
        lim = self._limit_spin.value()
        spec.limit = lim if lim > 0 else None
        if self._union_cb.isChecked() and self._union_edit.text().strip():
            spec.union_sql = self._union_edit.text().strip()
            spec.union_all = self._union_all_cb.isChecked()
        joins_spec = spec
        if (not language_engine.is_nosql(dialect) and hasattr(self, "_derived_cb")
                and self._derived_cb.isChecked()):
            # Derived-table nesting (§3): the current spec (selection, WHERE,
            # GROUP BY, ORDER BY, joins) becomes the inner query; the outer
            # query reads its output columns from the alias and applies LIMIT.
            alias = (self._derived_alias.text().strip() or "subquery")
            inner = copy.deepcopy(spec)
            inner.limit = None
            inner.union_sql = ""
            inner.union_all = False
            spec = QuerySpec(
                dialect=dialect, from_table=alias, from_alias=alias,
                from_subquery=inner,
                selects=[SelectedColumn(table=alias, column=(s.alias or s.column))
                         for s in joins_spec.selects],
                limit=joins_spec.limit)
        self._spec = spec
        # Identify function misuse (unknown / wrong dialect / wrong arg count /
        # aggregate in WHERE / type mismatch …) inline — never silently.
        try:
            self._function_issues = validate_query_functions(spec, dialect, self.schema)
        except Exception:
            self._function_issues = []
        _fn_errs = [i for i in self._function_issues if i.severity == "error"]
        _fn_warns = [i for i in self._function_issues if i.severity != "error"]
        if _fn_errs or _fn_warns:
            _txt = " ".join(str(i) for i in (_fn_errs or _fn_warns))
            self._gen_warn.setText("⚠ " + _txt)
            if hasattr(self, "_fn_warn"):
                self._fn_warn.setText("⚠ " + _txt)
        if language_engine.is_nosql(dialect):
            try:
                sql = language_engine.generate(dialect, self.schema, spec)
            except Exception as e:
                self._generated.setPlainText(f"-- {e}")
                self._gen_warn.setText(f"⚠ {e}")
                self._refresh_joins_list(spec)
                return
        else:
            sql = generate_sql(spec, dialect)
            if getattr(self, "_cte_cb", None) is not None and self._cte_cb.isChecked():
                core_sql = sql.strip().rstrip(";")
                sql = f"WITH visual_query AS (\n{core_sql}\n)\nSELECT * FROM visual_query;"
        self._generated.setPlainText(sql)
        self._refresh_joins_list(joins_spec)

    def _maybe_choose_paths(self, selection):
        """If several valid join paths connect needed tables, ask the user
        (additional prompt §3) instead of silently picking one."""
        needed = [t for t, cols in selection.items() if cols]
        if len(needed) < 2:
            return
        rels = self._rels_for_builder()
        start = needed[0]
        for target in needed[1:]:
            key = (start, target)
            if key in self._preferred_paths:
                continue
            paths = all_paths(rels, start, target, max_paths=6)
            if not paths:
                continue
            if len(paths) == 1:
                self._preferred_paths[key] = [r.id for r in paths[0]]
                continue
            def describe(path):
                nodes = [start]
                cur = start
                for r in path:
                    cur = r.to_table if r.from_table == cur else r.from_table
                    nodes.append(cur)
                return " → ".join(nodes)
            items = [describe(p) for p in paths]
            choice, ok = QInputDialog.getItem(
                self, "Multiple join paths",
                f"Several valid relationship paths connect {start} and {target}. Choose one:",
                items, editable=False)
            idx = items.index(choice) if ok and choice in items else 0
            self._preferred_paths[key] = [r.id for r in paths[idx]]
            break  # one choice per rebuild; others are resolved on the next pass

    def _refresh_joins_list(self, spec):
        self._joins_list.blockSignals(True)
        self._joins_list.clear()
        for j in spec.joins:
            item = QListWidgetItem(f"{j.join_type} {j.to_table}  "
                                   f"({j.relationship.from_table}.{j.relationship.from_column} = "
                                   f"{j.relationship.to_table}.{j.relationship.to_column})")
            self._joins_list.addItem(item)
            combo = QComboBox()
            combo.addItems(JOIN_TYPES)
            combo.setCurrentText(j.join_type)
            combo.currentTextChanged.connect(
                lambda jt, rel=j.relationship: self._set_join_type(rel, jt))
            self._joins_list.setItemWidget(item, combo)
        self._joins_list.blockSignals(False)

    def _add_virtual_relationship(self):
        if not self.schema:
            QMessageBox.information(self, "No database", "Open a database first.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Create Virtual Relationship")
        tables = [t.name for t in self.schema.tables]
        ft, tt = QComboBox(), QComboBox()
        ft.addItems(tables); tt.addItems(tables)
        fc, tc = QComboBox(), QComboBox()
        def fill(combo, table_name):
            combo.clear()
            t = self.schema.table(table_name)
            if t:
                combo.addItems([c.name for c in t.columns])
        ft.currentTextChanged.connect(lambda n: fill(fc, n))
        tt.currentTextChanged.connect(lambda n: fill(tc, n))
        fill(fc, tables[0]); fill(tc, tables[0])
        form = QFormLayout(dlg)
        form.addRow("From table", ft); form.addRow("From column", fc)
        form.addRow("To table", tt); form.addRow("To column", tc)
        note = QLabel("Virtual relationships are dashed gold and are used for joins "
                      "in this session only — they do not alter the database.")
        note.setWordWrap(True); form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept); buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec():
            from_t, from_c = ft.currentText(), fc.currentText()
            to_t, to_c = tt.currentText(), tc.currentText()
            if not from_c or not to_c:
                return
            rel = Relationship(from_table=from_t, from_column=from_c, to_table=to_t, to_column=to_c,
                               kind="virtual", confidence=1.0,
                               cardinality="one-to-many",
                               note="User-created virtual relationship (does not modify the database).")
            self._virtual.append(rel)
            self._persist_rel_state()
            self._refresh_diagram(positions=self.diagram.positions())
            self._refresh_relationship_list()
            self._rebuild_query()
            self.statusBar().showMessage(f"Virtual relationship added: {from_t}.{from_c} → {to_t}.{to_c}")

    # ------------------------------------------------------------------ diagram tabs / minimap
    def _make_diagram_view(self) -> DiagramView:
        v = DiagramView(self)
        v.on_column_toggle = self._on_column_toggled
        v.on_table_selected = self._on_table_selected
        v.on_open_table = self._open_data_tab
        v.on_relationship_selected = self._on_relationship_selected
        v.on_card_context = self._card_context
        v.on_line_context = self._line_context
        return v

    def _diagram_views(self) -> list[DiagramView]:
        return [self._diagram_tabs.widget(i) for i in range(self._diagram_tabs.count())
                if isinstance(self._diagram_tabs.widget(i), DiagramView)]

    def _new_diagram_tab(self):
        v = self._make_diagram_view()
        idx = self._diagram_tabs.addTab(v, f"Diagram {self._diagram_tabs.count() + 1}")
        if self.schema:
            self.schema.relationships = self._rels_for_diagram()
            v.set_schema(self.schema, auto_layout(self.schema),
                         {t: set(c) for t, c in self._selection.items()})
        self._diagram_tabs.setCurrentIndex(idx)
        self._on_diagram_tab_changed(idx)
        return v

    def _close_diagram_tab(self, idx):
        if self._diagram_tabs.count() <= 1:
            return
        w = self._diagram_tabs.widget(idx)
        self._diagram_tabs.removeTab(idx)
        w.deleteLater()
        self._on_diagram_tab_changed(self._diagram_tabs.currentIndex())

    def _on_diagram_tab_changed(self, idx):
        w = self._diagram_tabs.widget(idx)
        if isinstance(w, DiagramView):
            self.diagram = w
            for name, card in w.cards.items():
                card.selected_columns = set(self._selection.get(name, []))
                card.update()
            self._refresh_minimap()

    def _refresh_minimap(self):
        if not hasattr(self, "_minimap_holder"):
            return
        while self._minimap_holder.count():
            item = self._minimap_holder.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()
        if self.diagram is not None and self.diagram.cards:
            mm = self.diagram.make_minimap(self)
            self._minimap_holder.addWidget(mm)

    def _sync_selection_to_views(self):
        for view in self._diagram_views():
            for name, card in view.cards.items():
                card.selected_columns = set(self._selection.get(name, []))
                card.update()

    # ------------------------------------------------------------------ layout / export
    def _auto_layout(self):
        if not self.schema:
            return
        positions = auto_layout(self.schema)
        self._refresh_diagram(positions=positions)
        self.statusBar().showMessage("Diagram auto-layout applied (parents left, dependents right).")

    def _grouped_layout(self):
        if not self.schema:
            return
        self._refresh_diagram(positions=grouped_layout(self.schema))
        self.statusBar().showMessage("Tables grouped by name prefix / component.")

    def _grid_layout(self):
        if not self.schema:
            return
        self._refresh_diagram(positions=grid_layout(self.schema))

    def _save_layout_dialog(self):
        if not self.schema:
            return
        name, ok = QInputDialog.getText(self, "Save layout", "Layout name:")
        if ok and name.strip():
            self._save_layout(name.strip())

    def _save_layout(self, name):
        positions = self.diagram.positions()
        self.store.save_layout(name, self.schema.source or self.schema.database_name, positions)
        self.store.set_setting(f"layout_widths::{name}",
                               json.dumps(self.diagram.widths_map()))
        if self.schema:
            self.store.save_layout(f"auto::{self.schema.source}",
                                   self.schema.source, positions)
        self.statusBar().showMessage(f"Layout '{name}' saved.")

    # -- workspaces: whole-session snapshots (§10 multiple workspaces) -------
    def _capture_workspace(self) -> dict:
        cfg = self.adapter.config if self.adapter else None
        cfg_data = {}
        if cfg is not None:
            extra = {k: v for k, v in (cfg.extra or {}).items()
                     if k not in ("url", "password", "client", "session", "cluster")}
            cfg_data = {"adapter_id": cfg.adapter_id, "kind": cfg.kind, "path": cfg.path,
                        "host": cfg.host, "port": cfg.port, "database": cfg.database,
                        "username": cfg.username, "extra": extra}
        return {
            "config": cfg_data,
            "selection": {t: list(cols) for t, cols in self._selection.items()},
            "aggregates": [[t, c, v] for (t, c), v in self._aggregates.items()],
            "aliases": [[t, c, v] for (t, c), v in self._aliases.items()],
            "sel_functions": [[t, c, fn, list(args)] for (t, c), (fn, args)
                              in self._sel_functions.items()],
            "join_overrides": [[*k, v] for k, v in self._join_overrides.items()],
            "where": [asdict(w) for w in self._where],
            "group_by": [list(g) for g in self._group_by],
            "order_by": [asdict(o) for o in self._order_by],
            "distinct": self._distinct_cb.isChecked(),
            "limit": self._limit_spin.value(),
            "having": self._having_edit.text(),
            "union": self._union_edit.text(), "union_all": self._union_all_cb.isChecked(),
            "cte": self._cte_cb.isChecked() if hasattr(self, "_cte_cb") else False,
            "derived": self._derived_cb.isChecked() if hasattr(self, "_derived_cb") else False,
            "derived_alias": self._derived_alias.text() if hasattr(self, "_derived_alias") else "subquery",
            "dialect": self._dialect_box.currentData(),
            "editor_sqls": [ed.toPlainText() for ed in self._all_editors()],
            "positions": {k: list(v) for k, v in self.diagram.positions().items()},
        }

    def _apply_workspace_data(self, data: dict):
        if not data or not self.schema:
            return
        # validate selection against the live schema (workspace may be stale)
        self._selection = {}
        for tname, cols in (data.get("selection") or {}).items():
            t = self.schema.table(tname)
            if t:
                valid = [c for c in cols if t.column(c) is not None]
                if valid:
                    self._selection[tname] = valid
        self._aggregates = {(t, c): v for t, c, v in data.get("aggregates") or []}
        self._aliases = {(t, c): v for t, c, v in data.get("aliases") or []}
        self._sel_functions = {}
        for entry in data.get("sel_functions") or []:
            try:
                t, c, fn, args = entry
                self._sel_functions[(t, c)] = (fn, list(args or []))
            except (TypeError, ValueError):
                continue
        self._join_overrides = {(a, b, c2, d): v for a, b, c2, d, v in data.get("join_overrides") or []}
        self._where = [_where_from_dict(w) for w in data.get("where") or []]
        self._group_by = [tuple(g) for g in data.get("group_by") or []]
        self._order_by = [OrderClause(**o) for o in data.get("order_by") or []]
        self._where_list.clear()
        for w in self._where:
            if getattr(w, "subquery", None) is not None:
                sq = w.subquery
                self._where_list.addItem(
                    f"{w.table}.{w.column} {w.operator} (SELECT "
                    f"{sq.from_table}.{sq.selects[0].column if sq.selects else '?'} …)")
            elif getattr(w, "function", ""):
                _spec = get_function(w.function, data.get("dialect") or self._current_dialect())
                _disp = fn_render_name(_spec, data.get("dialect") or self._current_dialect()) if _spec else w.function.upper()
                _extra = (", " + ", ".join(str(a) for a in (w.function_args or []))) if getattr(w, "function_args", None) else ""
                self._where_list.addItem(f"{_disp}({w.table}.{w.column}{_extra}) {w.operator} {w.value}")
            else:
                self._where_list.addItem(f"{w.table}.{w.column} {w.operator} {w.value}")
        self._group_list.clear()
        for gt, gc in self._group_by:
            self._group_list.addItem(f"GROUP BY {gt}.{gc}")
        for o in self._order_by:
            self._group_list.addItem(f"ORDER BY {o.table}.{o.column} {o.direction}")
        if data.get("dialect"):
            idx = self._dialect_box.findData(data["dialect"])
            if idx >= 0:
                self._dialect_box.setCurrentIndex(idx)
        self._distinct_cb.setChecked(bool(data.get("distinct")))
        self._limit_spin.setValue(int(data.get("limit") or 0))
        self._having_edit.setText(data.get("having") or "")
        self._union_edit.setText(data.get("union") or "")
        self._union_all_cb.setChecked(bool(data.get("union_all")))
        if hasattr(self, "_cte_cb"):
            self._cte_cb.setChecked(bool(data.get("cte")))
        if hasattr(self, "_derived_cb"):
            self._derived_alias.setText(data.get("derived_alias") or "subquery")
            self._derived_cb.setChecked(bool(data.get("derived")))
        positions = {k: tuple(v) for k, v in (data.get("positions") or {}).items()}
        if positions:
            self._refresh_diagram(positions=positions)
        self._sync_selection_to_views()
        self._refresh_sel_list()
        self._refresh_field_combo()
        self._on_sel_row_changed(self._sel_list.currentRow())
        self._refresh_fn_combos()
        for ed in self._all_editors():
            ed.set_dialect(self._current_dialect())
        sqls = data.get("editor_sqls") or []
        if sqls:
            editors = self._all_editors()
            if not editors:
                editors = [self._new_editor_tab()]
            editors[0].setPlainText(sqls[0])
            for extra_sql in sqls[1:]:
                self._new_editor_tab().setPlainText(extra_sql)
        self._rebuild_query()
        self.statusBar().showMessage("Workspace restored.")

    def _save_workspace_dialog(self):
        if not self.adapter:
            QMessageBox.information(self, "No database", "Open a database first.")
            return
        name, ok = QInputDialog.getText(self, "Save workspace", "Workspace name:")
        if ok and name.strip():
            self.store.save_workspace(name.strip(), self._capture_workspace())
            self.statusBar().showMessage(f"Workspace '{name.strip()}' saved.")

    def _restore_workspace_dialog(self):
        names = self.store.workspace_names()
        if not names:
            QMessageBox.information(self, "Workspaces", "No saved workspaces yet.")
            return
        name, ok = QInputDialog.getItem(self, "Restore workspace", "Workspace:", names, editable=False)
        if ok and name:
            self.restore_workspace(name)

    def restore_workspace(self, name: str):
        data = self.store.load_workspace(name)
        if not data:
            return
        self._pending_workspace = data
        cfgd = data.get("config") or {}
        cfg = ConnectionConfig(
            adapter_id=cfgd.get("adapter_id", "sqlite"), kind=cfgd.get("kind", "file"),
            path=cfgd.get("path", ""), host=cfgd.get("host", ""), port=cfgd.get("port") or 0,
            database=cfgd.get("database", ""), username=cfgd.get("username", ""),
            extra={**(cfgd.get("extra") or {}), "read_only": True})
        det = dbm.detect_file(cfg.path) if cfg.kind == "file" and cfg.path else None
        self._open_config_async(cfg, det)

    def _delete_workspace_dialog(self):
        names = self.store.workspace_names()
        if not names:
            QMessageBox.information(self, "Workspaces", "No saved workspaces yet.")
            return
        name, ok = QInputDialog.getItem(self, "Delete workspace", "Workspace:", names, editable=False)
        if ok and name:
            self.store.delete_workspace(name)
            self.statusBar().showMessage(f"Workspace '{name}' deleted.")

    def _load_layout_dialog(self):
        names = self.store.layout_names()
        names = [n for n in names if not n.startswith("auto::")]
        if not names:
            QMessageBox.information(self, "Layouts", "No saved layouts yet.")
            return
        name, ok = QInputDialog.getItem(self, "Load layout", "Layout:", names, editable=False)
        if ok and name:
            pos = self.store.load_layout(name)
            if pos:
                self._refresh_diagram(positions=pos)
                self.statusBar().showMessage(f"Layout '{name}' loaded.")

    def _export_diagram(self, fmt):
        if not self.schema or not self.diagram.cards:
            return
        path, _ = QFileDialog.getSaveFileName(self, f"Export diagram ({fmt.upper()})", "",
                                              f"{fmt.upper()} (*.{fmt})")
        if not path:
            return
        positions = self.diagram.positions()
        try:
            if fmt == "svg":
                export_svg(self.schema, positions, path)
            elif fmt == "png":
                export_png(self.schema, positions, path)
            else:
                export_pdf(self.schema, positions, path)
            self.statusBar().showMessage(f"Diagram exported to {path}")
        except Exception as e:
            QMessageBox.warning(self, "Export failed", str(e))

    def _collect_row_counts(self) -> dict[str, int]:
        """Best-effort COUNT(*) per table (read-only SELECTs; failures skipped)."""
        counts: dict[str, int] = {}
        if not self.adapter or not self.schema:
            return counts
        qd = self.schema.dialect if self.schema.dialect in (
            "sqlite", "postgresql", "mysql", "mariadb", "sqlserver", "oracle",
            "duckdb", "cockroachdb") else "sqlite"
        for t in self.schema.tables:
            if t.table_type != "TABLE":
                continue
            try:
                _c, rows = self.adapter.execute_query(
                    f"SELECT COUNT(*) FROM {quote_ident(t.name, qd)}")
                if rows:
                    counts[t.name] = int(rows[0][0])
            except Exception:
                continue
        return counts

    def _export_docs(self, fmt):
        if not self.schema:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export documentation", "", f"{fmt.upper()} (*.{fmt})")
        if not path:
            return
        counts = self._collect_row_counts()
        if fmt == "pdf":
            documentation_to_pdf(self.schema, path, counts)
        elif fmt == "json":
            Path(path).write_text(schema_to_json(self.schema, counts), encoding="utf-8")
        elif fmt == "html":
            Path(path).write_text(schema_to_html(self.schema, counts), encoding="utf-8")
        else:
            Path(path).write_text(schema_to_markdown(self.schema, counts), encoding="utf-8")
        self.statusBar().showMessage(f"Documentation exported to {path} ({len(counts)} table counts included)")

    def _run_health_check(self):
        if not self.schema:
            return
        if self._job_worker is not None and self._job_worker.isRunning():
            self.statusBar().showMessage("An analysis is already running — cancel it first if needed.")
            return
        worker = _HealthWorker(self.adapter, self.schema)
        worker.done.connect(self._on_health_done)
        worker.failed.connect(self._on_health_failed)
        worker.finished.connect(self._end_background_job)
        self._begin_background_job(
            worker, "Running database health check in background… (Cancel analysis to stop)")

    def _on_health_failed(self, msg):
        QMessageBox.warning(self, "Health check failed", msg)

    def _on_health_done(self, findings):
        cancelled = (getattr(self, "_job_worker", None) is not None
                     and self._job_worker.isInterruptionRequested())
        dlg = QDialog(self)
        dlg.setWindowTitle("Database Health Check — findings are suggestions only (nothing was changed)")
        dlg.resize(820, 460)
        lay = QVBoxLayout(dlg)
        table = QTableWidget(len(findings), 4)
        table.setHorizontalHeaderLabels(["Severity", "Category", "Table", "Finding"])
        for i, f in enumerate(findings):
            for j, v in enumerate([f.severity, f.category, f.table, f.detail]):
                table.setItem(i, j, QTableWidgetItem(v))
        lay.addWidget(table)
        _note = " (cancelled early — partial results)" if cancelled else ""
        lay.addWidget(QLabel(f"{len(findings)} finding(s){_note}. DBUniverse never applies fixes automatically."))
        dlg.exec()

    def _compare_schemas(self):
        if not self.schema:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Second database to compare against", "")
        if not path:
            return
        try:
            adapter2, schema2, _det = dbm.open_file(path)
        except Exception as e:
            QMessageBox.warning(self, "Could not open second database", str(e))
            return
        diffs = compare_schemas(self.schema, schema2)
        adapter2.close()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Schema comparison: {self.schema.database_name} → {schema2.database_name}")
        dlg.resize(700, 450)
        lay = QVBoxLayout(dlg)
        table = QTableWidget(len(diffs), 4)
        table.setHorizontalHeaderLabels(["Change", "Table", "Column", "Detail"])
        for i, d in enumerate(diffs):
            for j, v in enumerate([d.kind, d.table, d.column, d.detail]):
                table.setItem(i, j, QTableWidgetItem(v))
        lay.addWidget(table)
        lay.addWidget(QLabel(f"{len(diffs)} difference(s). Left = current, right = selected file."))
        dlg.setLayout(lay)
        dlg.exec()

    # ------------------------------------------------------------------ data / tree
    def _open_data_tab(self, table: str):
        if not self.adapter or not self.schema:
            return
        t = self.schema.table(table)
        fk_map = {}
        if t:
            for fk in t.foreign_keys:
                for fc, tc in zip(fk.from_columns, fk.to_columns):
                    fk_map[fc] = (fk.to_table, tc)
        # §5: navigation also follows accepted-inferred and virtual relationships
        for rel in self._rels_for_builder():
            if rel.from_table == table and rel.from_column not in fk_map:
                fk_map[rel.from_column] = (rel.to_table, rel.to_column)
        self._data_viewer.set_adapter(self.adapter)
        self._data_viewer.set_fk_map(fk_map)
        self._data_viewer.open_table(table)
        self._tabs.setCurrentWidget(self._data_viewer)
        self.statusBar().showMessage(f"Data Explorer: {table} (paginated, lazy-loaded).")

    def _on_navigate_related(self, table, _column, value):
        prev_table = self._data_viewer.current_table()
        previous = (prev_table, self._data_viewer._search.text()) if prev_table else None
        self._open_data_tab(table)
        self._data_viewer.navigate_to(table, value, previous=previous)
        self.statusBar().showMessage(f"Navigated to related records in {table} matching “{value}” "
                                     "(see the navigation trail in the Data Explorer).")

    def _on_tree_click(self, item):
        kind, payload = item.data(0, Qt.ItemDataRole.UserRole) or (None, None)
        if kind == "table":
            self._on_table_selected(payload)
            card = self.diagram.cards.get(payload)
            if card:
                self.diagram.centerOn(card.pos().x() + card.width / 2, card.pos().y() + card.height / 2)
        elif kind == "column":
            tname, cname = payload
            card = self.diagram.cards.get(tname)
            if card:
                checked = cname not in self._selection.get(tname, [])
                self._on_column_toggled(tname, cname, checked)
                card.selected_columns = set(self._selection.get(tname, []))
                card.update()

    def _on_tree_double(self, item):
        kind, payload = item.data(0, Qt.ItemDataRole.UserRole) or (None, None)
        if kind == "table":
            self._open_data_tab(payload)

    def _on_search(self, text):
        self.diagram.set_search(text)
        low = text.strip().lower()
        def walk(item):
            match = (not low) or (low in item.text(0).lower())
            child_match = False
            for i in range(item.childCount()):
                if walk(item.child(i)):
                    child_match = True
            item.setHidden(bool(low) and not (match or child_match))
            return match or child_match
        for i in range(self._tree.topLevelItemCount()):
            walk(self._tree.topLevelItem(i))

    # -- search everywhere (§10): schema, relationships, saved queries, history
    def _global_search_index(self, needle: str) -> list[tuple[str, str, object]]:
        """(label, kind, payload) hits across every searchable surface."""
        low = (needle or "").strip().lower()
        hits: list[tuple[str, str, object]] = []
        if not low:
            return hits

        def add(label, kind, payload):
            if low in label.lower():
                hits.append((label, kind, payload))

        if self.schema:
            for t in self.schema.tables:
                add(f"Table/View: {t.name} ({t.table_type})", "table", t.name)
                for c in t.columns:
                    add(f"Column: {t.name}.{c.name} {c.data_type}", "column", (t.name, c.name))
                for ix in t.indexes:
                    add(f"Index: {t.name}.{ix.name} ({', '.join(ix.columns)})", "table", t.name)
            for proc in getattr(self.schema, "procedures", []) or []:
                add(f"Procedure: {proc}", "procedure", proc)
            for fspec in functions_for_dialect(self._current_dialect()):
                add(f"Function: {fn_render_name(fspec, self._current_dialect())} — {fspec.description}",
                    "function", fspec.id)
            for rel in (list(self._confirmed) + list(self._virtual) + list(self._inferred)):
                add(f"Relationship ({rel.kind}): {rel.from_table}.{rel.from_column} → "
                    f"{rel.to_table}.{rel.to_column}", "relationship", rel)
        for q in self.store.saved_queries():
            add(f"Saved query: {q['name']}", "saved_query", q)
        for h in self.store.history(50):
            add(f"History: {(h['sql'] or '')[:80]}", "history", h)
        return hits

    def _global_search_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Search everywhere — tables, columns, relationships, saved queries, history")
        dlg.resize(720, 380)
        lay = QVBoxLayout(dlg)
        edit = QLineEdit()
        edit.setPlaceholderText("Type to search everything (Ctrl+K)…")
        results = QListWidget()
        lay.addWidget(edit)
        lay.addWidget(results, 1)
        lay.addWidget(QLabel("Double-click a hit to jump to it (table/column centres the diagram; "
                             "saved/history queries open in the editor)."))

        def refresh():
            results.clear()
            for label, kind, payload in self._global_search_index(edit.text()):
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, (kind, payload))
                results.addItem(item)

        def activate():
            item = results.currentItem()
            if item is None:
                return
            kind, payload = item.data(Qt.ItemDataRole.UserRole)
            dlg.accept()
            if kind == "table" and isinstance(payload, str):
                self._on_table_selected(payload)
                card = self.diagram.cards.get(payload)
                if card:
                    self.diagram.centerOn(card.pos().x() + card.width / 2,
                                          card.pos().y() + card.height / 2)
            elif kind == "column":
                tname, cname = payload
                self._on_table_selected(tname)
                card = self.diagram.cards.get(tname)
                if card:
                    if card.collapsed:
                        card.collapsed = False
                        card.prepareGeometryChange()
                        self.diagram.refresh_lines()
                    self.diagram.centerOn(card.pos().x() + card.width / 2,
                                          card.pos().y() + card.height / 2)
                self.statusBar().showMessage(f"Column {tname}.{cname} — tick its checkbox on the diagram to select it.")
            elif kind == "relationship":
                self._on_relationship_selected(payload)
                card = self.diagram.cards.get(payload.from_table)
                if card:
                    self.diagram.centerOn(card.pos().x() + card.width / 2,
                                          card.pos().y() + card.height / 2)
            elif kind in ("saved_query", "history"):
                ed = self._new_editor_tab()
                ed.setPlainText(payload.get("sql") or "")
                self._tabs.setCurrentIndex(1)
            elif kind == "procedure":
                self.statusBar().showMessage(f"Stored procedure: {payload} (see schema tree / docs export).")
            elif kind == "function":
                if hasattr(self, "_fn_box"):
                    self._fn_box.blockSignals(True)
                    self._set_fn_combo(self._fn_box, payload, quiet=True)
                    self._fn_box.blockSignals(False)
                    self._on_fn_changed()
                    self._fn_box.setFocus()
                self.statusBar().showMessage("Function loaded into the builder picker — see its description there.")

        edit.textChanged.connect(refresh)
        results.itemDoubleClicked.connect(lambda _i: activate())
        edit.returnPressed.connect(activate)
        refresh()
        dlg.exec()

    # ------------------------------------------------------------------ editors / execution
    def _all_editors(self) -> list[SqlEditor]:
        out = []
        for i in range(self._editor_tabs.count()):
            w = self._editor_tabs.widget(i)
            if isinstance(w, SqlEditor):
                out.append(w)
        return out

    def _new_editor_tab(self):
        ed = SqlEditor(dark=self._dark)
        ed.set_dialect(self._current_dialect())
        if self.schema:
            ed.set_schema(self.schema)
            ed.set_dialect(self._current_dialect())
        idx = self._editor_tabs.addTab(ed, f"Query {self._editor_tabs.count()+1}")
        self._editor_tabs.setCurrentIndex(idx)
        return ed

    def _close_editor_tab(self, idx):
        if self._editor_tabs.count() <= 1:
            return
        w = self._editor_tabs.widget(idx)
        self._editor_tabs.removeTab(idx)
        w.deleteLater()

    def _active_editor(self) -> SqlEditor | None:
        w = self._editor_tabs.currentWidget()
        return w if isinstance(w, SqlEditor) else None

    def _format_active_editor(self):
        ed = self._active_editor()
        if ed:
            dialect = self._dialect_box.currentData() or "sqlite"
            ed.setPlainText(format_sql(ed.current_sql(), dialect))

    def _execute_active_editor(self):
        ed = self._active_editor()
        if ed:
            dialect = self._current_dialect()
            issues = lint_sql(ed.current_sql(), dialect) if not language_engine.is_nosql(dialect) else []
            self._function_issues = issues
            if self._show_function_errors(issues):
                return
            self._execute_sql(ed.current_sql())

    def _execute_generated(self):
        """Explicit user click — generated SQL is never run automatically.

        SQL dialects execute the *parameterized* rendering of the current
        QuerySpec (§12: WHERE values are bound, never interpolated); the
        literal SQL stays visible in the Generated tab and in history.
        NoSQL dialects go through language_engine.extract_runnable()."""
        dialect = self._dialect_box.currentData() or "sqlite"
        # Never execute a query whose functions are invalid — identify the
        # errors first (unknown / wrong dialect / wrong args / aggregate in WHERE).
        if self._spec is not None:
            issues = validate_query_functions(self._spec, dialect, self.schema)
            self._function_issues = issues
            if self._show_function_errors(issues):
                return
        display_sql = self._generated.toPlainText()
        if self._spec is not None and not language_engine.is_nosql(dialect):
            try:
                sql_p, params = generate_parameterized(self._spec, dialect)
            except Exception:
                self._execute_sql(display_sql)
                return
            if getattr(self, "_cte_cb", None) is not None and self._cte_cb.isChecked():
                core_sql = sql_p.strip().rstrip(";")
                sql_p = f"WITH visual_query AS (\n{core_sql}\n)\nSELECT * FROM visual_query;"
            self._execute_sql(sql_p, params=tuple(params), history_sql=display_sql)
            return
        self._execute_sql(display_sql)

    def _execute_sql(self, sql: str, params=(), history_sql: str | None = None):
        if not self.adapter:
            QMessageBox.warning(self, "No database", "Open a database first.")
            return
        sql = (sql or "").strip()
        if not sql or sql.startswith("--"):
            QMessageBox.information(self, "Nothing to run", "There is no executable SQL here.")
            return
        dialect = self._dialect_box.currentData() or "sqlite"
        exec_params = params
        if language_engine.is_nosql(dialect):
            # Generated NoSQL text (pipeline / DSL / commands / CQL with
            # comments) must be reduced to the runnable payload first.
            try:
                sql, exec_params = language_engine.extract_runnable(dialect, history_sql or sql)
            except ValueError as e:
                QMessageBox.warning(self, "Nothing runnable", str(e))
                return
            low = sql.lower()
            if dialect == "mongodb" and any(k in low for k in ('"$out"', '"$merge"')):
                ans = QMessageBox.warning(
                    self, "⚠ Destructive pipeline",
                    "This pipeline contains $out/$merge, which writes data.\n\nExecute it?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if ans != QMessageBox.StandardButton.Yes:
                    self.store.add_history(history_sql or sql, dialect, False, 0, "cancelled by user")
                    return
            sql_checked = sql
        else:
            try:
                sql_checked = ensure_single_statement(sql)
            except ValueError as e:
                QMessageBox.warning(self, "Blocked", str(e))
                return
        _destructive = is_destructive(sql_checked) and (
            not language_engine.is_nosql(dialect) or dialect == "cassandra")
        if _destructive:
            ans = QMessageBox.warning(
                self, "⚠ Destructive statement",
                "This statement modifies data or schema "
                f"({sql_checked.strip().split(None,1)[0].upper()}).\n\n{sql_checked}\n\nExecute it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                self.store.add_history(history_sql or sql_checked, dialect, False, 0, "cancelled by user")
                return
        hist = history_sql or sql_checked
        self._worker = _QueryWorker(self.adapter, sql_checked, exec_params)
        self._worker.done.connect(lambda c, r, ms: self._on_query_done(hist, dialect, c, r, ms))
        self._worker.failed.connect(lambda m: self._on_query_failed(hist, dialect, m))
        self._worker.start()
        self._result_label.setText("Running…")
        self._tabs.setCurrentIndex(3)

    def _on_query_done(self, sql, dialect, cols, rows, ms):
        self._last_cols, self._last_rows = cols, rows
        self._results.setColumnCount(len(cols))
        self._results.setHorizontalHeaderLabels(cols)
        self._results.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, v in enumerate(row):
                self._results.setItem(r, c, QTableWidgetItem(format_value(v)))
        self._results.resizeColumnsToContents()
        self._result_label.setText(f"{len(rows)} row(s) · {ms:.0f} ms · dialect {dialect}")
        self.store.add_history(sql, dialect, True, int(ms))
        self._refresh_history()
        self.statusBar().showMessage(f"Query OK — {len(rows)} row(s) in {ms:.0f} ms")

    def _on_query_failed(self, sql, dialect, msg):
        log.error("Query failed (%s): %s | SQL: %.200s", dialect, msg, sql)
        self._result_label.setText(f"Error: {msg}")
        self.store.add_history(sql, dialect, False, 0, msg[:200])
        self._refresh_history()
        QMessageBox.critical(self, "Query failed", msg)

    def _export_results(self, fmt):
        if not self._last_cols and not self._last_rows:
            QMessageBox.information(self, "No results", "Run a query first.")
            return
        path, _ = QFileDialog.getSaveFileName(self, f"Export results ({fmt})", "", f"{fmt.upper()} (*.{fmt})")
        if not path:
            return
        if fmt == "csv":
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(self._last_cols)
                w.writerows(self._last_rows)
        else:
            data = [dict(zip(self._last_cols, row)) for row in self._last_rows]
            Path(path).write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        self.statusBar().showMessage(f"Results exported to {path}")

    def _refresh_history(self):
        rows = self.store.history(100)
        self._history.setRowCount(len(rows))
        for i, r in enumerate(rows):
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["executed_at"]))
            self._history.setItem(i, 0, QTableWidgetItem(when))
            self._history.setItem(i, 1, QTableWidgetItem(r["dialect"]))
            self._history.setItem(i, 2, QTableWidgetItem("✓" if r["ok"] else "✗"))
            self._history.setItem(i, 3, QTableWidgetItem(r["sql"][:200]))
        self._history.resizeColumnsToContents()

    def _load_history_row(self, item):
        row = item.row()
        rows = self.store.history(100)
        if 0 <= row < len(rows):
            ed = self._new_editor_tab()
            ed.setPlainText(rows[row]["sql"])
            self._tabs.setCurrentIndex(1)

    def _save_generated_to_file(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save query", "query.sql", "SQL (*.sql)")
        if path:
            Path(path).write_text(self._generated.toPlainText(), encoding="utf-8")

    def _save_named_query(self):
        sql = self._generated.toPlainText()
        if not sql.strip() or sql.startswith("--"):
            QMessageBox.information(self, "Nothing to save", "Generate a query first.")
            return
        name, ok = QInputDialog.getText(self, "Save query", "Name:")
        if ok and name.strip():
            self.store.save_query(name.strip(), sql, self._dialect_box.currentData() or "sqlite")
            self.statusBar().showMessage(f"Query '{name}' saved to workspace.")

    # ------------------------------------------------------------------ misc
    def _refresh_recent_menu(self):
        self._recent_menu.clear()
        for r in self.store.recents():
            a = QAction(r["path"], self)
            a.triggered.connect(lambda _=False, p=r["path"]: self.open_path_async(p))
            self._recent_menu.addAction(a)
        if not self.store.recents():
            a = QAction("(none yet)", self); a.setEnabled(False); self._recent_menu.addAction(a)
        # saved profiles / queries quick access
        self._recent_menu.addSeparator()
        plats = QAction("Saved connection profiles are reopened via Connect…", self)
        plats.setEnabled(False); self._recent_menu.addAction(plats)
        for p in self.store.profiles():
            a = QAction(f"Profile: {p['name']}", self)
            a.triggered.connect(lambda _=False, pr=p: self._open_profile(pr))
            self._recent_menu.addAction(a)

    def _open_profile(self, profile: dict):
        cfg = ConnectionConfig(adapter_id=profile["adapter_id"], kind=profile.get("kind", "remote"),
                               host=profile.get("host", ""), port=profile.get("port") or 0,
                               database=profile.get("database", ""), username=profile.get("username", ""),
                               extra=profile.get("extra") or {})
        if cfg.kind == "file" and cfg.extra.get("path"):
            self.open_path_async(cfg.extra["path"])
            return
        self._open_config_async(cfg, None)

    def _toggle_theme(self):
        self._dark = not self._dark
        self.store.set_setting("theme", "dark" if self._dark else "light")
        self._apply_theme()

    def _apply_theme(self):
        qapp = QApplication.instance()
        if qapp:
            qapp.setStyleSheet(stylesheet("dark" if self._dark else "light"))
        from PySide6.QtGui import QBrush, QColor
        self.diagram.setBackgroundBrush(QBrush(QColor("#11111b" if self._dark else "#e8e9f2")))
        self.diagram.setProperty("dark", self._dark)
        for ed in self._all_editors():
            ed.set_dark(self._dark)
        self.diagram.update()

    def _about(self):
        QMessageBox.about(self, "About DBUniverse",
                          "DBUniverse — Universal Database Visualizer, Explorer & Query Builder.\n\n"
                          "Open a database file or connect to a server, explore its live schema as an "
                          "interactive ER diagram, select columns visually and generate dialect-correct SQL. "
                          "Inspection is read-only by default and queries are never executed automatically.")

    def _shortcuts_dialog(self):
        QMessageBox.information(self, "Keyboard shortcuts",
                                "Ctrl+O — Open file\nCtrl+Shift+O — Connect to server\n"
                                "Ctrl+Enter — Run editor SQL (destructive statements ask first)\n"
                                "Ctrl+Shift+F — Format SQL\nCtrl+S — Save generated query\n"
                                "Ctrl+F — Search objects\nCtrl+K — Search everywhere (tables, columns, relationships, saved queries, history)\nCtrl+L — Auto-layout diagram\n"
                                "Ctrl++/Ctrl+- — Zoom diagram\nCtrl+0 — Fit diagram\nCtrl+T — Toggle theme\n"
                                "Shift+drag / middle-drag — Pan diagram · Mouse wheel — Zoom")

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if urls:
            self.open_path_async(urls[0].toLocalFile())
            event.acceptProposedAction()

    def showEvent(self, event):
        super().showEvent(event)
        try:
            if self.diagram is not None and self.diagram.cards:
                self.diagram.fitInView(self.diagram._scene.sceneRect(),
                                       Qt.AspectRatioMode.KeepAspectRatio)
            self._refresh_minimap()
        except Exception:
            pass

    def closeEvent(self, event):
        if self.diagram.cards and self.schema:
            try:
                self._save_layout(f"auto::{self.schema.source}")
            except Exception:
                pass
        if self.adapter:
            self.adapter.close()
        self.store.close()
        super().closeEvent(event)
