"""Adapter plugin contract. Third-party adapters subclass BaseAdapter and
register via core.database_manager.register_adapter() — no app changes needed."""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from core.models import Schema


@dataclass
class ConnectionConfig:
    """Everything needed to open a database. Passwords are never logged."""
    adapter_id: str
    kind: str = "file"            # file | remote
    path: str = ""                # local file path
    host: str = "localhost"
    port: int = 0
    database: str = ""
    username: str = ""
    password: str = field(default="", repr=False)
    extra: dict = field(default_factory=dict)

    def safe_label(self) -> str:
        if self.kind == "file":
            return self.path or self.adapter_id
        return f"{self.adapter_id}://{self.username or '?'}@{self.host}:{self.port}/{self.database}"


class AdapterError(Exception):
    pass


class BaseAdapter(ABC):
    adapter_id: str = "base"
    display_name: str = "Base"
    dialect: str = "sqlite"
    kind: str = "file"  # file | remote

    def __init__(self, config: ConnectionConfig):
        self.config = config

    @abstractmethod
    def inspect_schema(self) -> Schema:
        """Read complete metadata without modifying the database."""

    supports_column_filter: bool = False  # SQL adapters override with True

    @abstractmethod
    def fetch_page(self, table: str, page: int = 1, page_size: int = 100,
                   order_by: str | None = None, order_dir: str = "ASC",
                   search: str = "", column_filter=None) -> tuple[list[str], list[tuple], int]:
        """Return (column_names, rows, total_row_count) for one page only.

        ``column_filter`` is an optional (column, operator, value) triple for
        advanced per-column filtering; adapters that set
        ``supports_column_filter`` apply it server-side with bound params."""

    @abstractmethod
    def execute_query(self, sql: str, params: tuple = ()) -> tuple[list[str], list[tuple]]:
        """Execute user-confirmed SQL; return (columns, rows). Caller gates writes."""

    def close(self) -> None:
        pass

    @classmethod
    def matches_file(cls, head: bytes, path: str) -> bool:
        return False


COLUMN_FILTER_OPS = {"=", "<>", "<", "<=", ">", ">=", "LIKE", "IS NULL", "IS NOT NULL"}


def coerce_filter_value(v):
    """'42' -> 42, '4.5' -> 4.5, anything else unchanged (text stays text)."""
    if not isinstance(v, str):
        return v
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def column_filter_clause(column_filter, valid_cols, quote_fn, placeholder="?",
                         named: bool = False):
    """Build a parameterised WHERE fragment for a (col, op, value) filter.

    Returns (sql_fragment_without_WHERE, params) — params is a list for
    qmark-style adapters or a one-entry dict when ``named`` (SQLAlchemy).
    Invalid columns/operators yield ("", []/{}): the filter is ignored
    rather than ever interpolating untrusted identifiers/operators."""
    empty = "" , ({ } if named else [])
    if not column_filter:
        return empty
    try:
        col, op, value = column_filter
    except (TypeError, ValueError):
        return empty
    op = str(op).upper().strip()
    if col not in (valid_cols or []) or op not in COLUMN_FILTER_OPS:
        return empty
    qc = quote_fn(col)
    if op in ("IS NULL", "IS NOT NULL"):
        return f"{qc} {op}", ({} if named else [])
    if op == "LIKE":
        frag = f"CAST({qc} AS TEXT) LIKE {placeholder}" if not named else \
            f"CAST({qc} AS VARCHAR) LIKE {placeholder}"
        param = f"%{value}%"
    else:
        frag = f"{qc} {op} {placeholder}"
        param = coerce_filter_value(value)
    return frag, ({placeholder.lstrip(':'): param} if named else [param])
