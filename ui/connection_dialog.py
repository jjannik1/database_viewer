"""Connection dialog: local files (SQLite/DuckDB/Access) and remote servers.

"Test Connection" performs a REAL open + schema inspection and reports the
outcome; failures (missing driver, wrong host...) are shown verbatim.
Passwords are never logged and are only persisted if the user opts into the
OS keyring (optional `keyring` package); otherwise profiles store no secret.
"""
from __future__ import annotations
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPushButton, QSpinBox,
                               QVBoxLayout, QWidget)
from adapters.base import ConnectionConfig
from adapters.sqlalchemy_adapter import REMOTE_PROVIDERS
from core.database_manager import detect_file, open_database


class ConnectionDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Open / Connect Database")
        self.resize(560, 420)
        self.config: ConnectionConfig | None = None

        self._kind = QComboBox()
        self._kind.addItems(["Local database file", "Remote database server"])
        self._kind.currentIndexChanged.connect(self._toggle_kind)

        self._file_edit = QLineEdit()
        self._file_hint = QLabel("")
        self._file_hint.setWordWrap(True)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        file_row = QHBoxLayout(); file_row.addWidget(self._file_edit, 1); file_row.addWidget(browse)

        self._provider = QComboBox()
        for pid, (display, port, _drv) in REMOTE_PROVIDERS.items():
            self._provider.addItem(display, pid)
        self._provider.addItem("MongoDB", "mongodb")
        self._provider.addItem("Redis", "redis")
        self._provider.addItem("Elasticsearch", "elasticsearch")
        self._provider.addItem("Apache Cassandra (CQL)", "cassandra")
        self._provider.currentIndexChanged.connect(self._provider_changed)
        self._host = QLineEdit("localhost")
        self._port = QSpinBox(); self._port.setRange(0, 65535); self._port.setValue(5432)
        self._database = QLineEdit()
        self._username = QLineEdit()
        self._password = QLineEdit(); self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._url = QLineEdit()
        self._url.setPlaceholderText("Optional SQLAlchemy URL override (passwords hidden in logs)")

        self._readonly = QCheckBox("Open read-only (recommended for inspection)")
        self._readonly.setChecked(True)
        self._save_pw = QCheckBox("Remember password in OS keyring (if available)")
        self._profile_name = QLineEdit()
        self._profile_name.setPlaceholderText("Save as connection profile (no password stored)")

        form = QFormLayout()
        form.addRow("Connection type", self._kind)
        self._file_row_widget = QWidget(); self._file_row_widget.setLayout(file_row)
        form.addRow("Database file", self._file_row_widget)
        form.addRow("Detected", self._file_hint)
        self._remote_widgets = []
        for label, w in [("Provider", self._provider), ("Host", self._host),
                         ("Port", self._port), ("Database", self._database),
                         ("Username", self._username), ("Password", self._password),
                         ("URL override", self._url)]:
            form.addRow(label, w)
            self._remote_widgets.append(w)
        form.addRow("", self._readonly)
        form.addRow("", self._save_pw)
        form.addRow("Profile name", self._profile_name)

        self._test_btn = QPushButton("Test Connection")
        self._test_btn.clicked.connect(self._test)
        self._result = QLabel("")
        self._result.setWordWrap(True)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self._test_btn)
        lay.addWidget(self._result)
        lay.addWidget(buttons)
        self._form = form
        self._remote_row_indexes = list(range(4, 11))  # Provider..URL override rows
        self._toggle_kind(0)
        self._provider_changed(0)

    # helpers ----------------------------------------------------------------
    def _toggle_kind(self, idx: int):
        is_file = idx == 0
        self._file_row_widget.setVisible(is_file)
        self._file_hint.setVisible(is_file)
        # hide whole form rows (label + field), not just the fields
        if hasattr(self, "_form"):
            for row in getattr(self, "_remote_row_indexes", []):
                try:
                    self._form.setRowVisible(row, not is_file)
                except Exception:
                    pass
        for w in self._remote_widgets:
            w.setVisible(not is_file)
        self._save_pw.setVisible(not is_file)

    def _provider_changed(self, idx: int):
        pid = self._provider.currentData()
        defaults = {"postgresql": 5432, "mysql": 3306, "mariadb": 3306, "sqlserver": 1433,
                    "oracle": 1521, "cockroachdb": 26257, "firebird": 3050, "snowflake": 443,
                    "clickhouse": 9000, "hive": 10000, "mongodb": 27017, "redis": 6379,
                    "elasticsearch": 9200, "cassandra": 9042}
        self._port.setValue(defaults.get(pid, 5432))

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open database file", "",
            "Database files (*.db *.sqlite *.sqlite3 *.duckdb *.mdb *.accdb);;All files (*)")
        if path:
            self._file_edit.setText(path)
            det = detect_file(path)
            self._file_hint.setText(f"{det.adapter_id or 'unknown'} ({det.confidence}): {det.note}")

    def _build_config(self) -> ConnectionConfig:
        if self._kind.currentIndex() == 0:
            path = self._file_edit.text().strip()
            det = detect_file(path) if path else None
            aid = (det.adapter_id if det else None) or "sqlite"
            return ConnectionConfig(adapter_id=aid, kind="file", path=path,
                                    extra={"read_only": self._readonly.isChecked()})
        pid = self._provider.currentData()
        return ConnectionConfig(adapter_id=pid, kind="remote", host=self._host.text().strip(),
                                port=self._port.value(), database=self._database.text().strip(),
                                username=self._username.text().strip(),
                                password=self._password.text(),
                                extra={"url": self._url.text().strip() or None,
                                       "read_only": self._readonly.isChecked()})

    def _test(self):
        try:
            cfg = self._build_config()
            adapter, schema = open_database(cfg)
            n_rel = len(schema.relationships)
            self._result.setText(f"✓ Connected — {len(schema.tables)} table(s)/view(s) found. "
                                 f"({adapter.display_name})")
            adapter.close()
        except Exception as e:
            QMessageBox.warning(self, "Connection failed", str(e))
            self._result.setText(f"✗ {e}")

    def _accept(self):
        cfg = self._build_config()
        if cfg.kind == "file" and not cfg.path:
            QMessageBox.warning(self, "No file", "Choose a database file first.")
            return
        self.config = cfg
        # Optional keyring persistence (never plain-text in workspace DB)
        if self._save_pw.isChecked() and cfg.password:
            try:
                import keyring
                keyring.set_password("dbuniverse", cfg.safe_label(), cfg.password)
            except Exception:
                pass  # keyring unavailable: password simply is not stored
        self.accept()

    def profile(self) -> dict | None:
        name = self._profile_name.text().strip()
        if not name or not self.config:
            return None
        c = self.config
        return {"name": name, "adapter_id": c.adapter_id, "kind": c.kind, "host": c.host,
                "port": c.port, "database": c.database, "username": c.username,
                "extra": {"path": c.path, "url": "" if not c.extra.get("url") else ""}}
