"""Adapter registry, file-type detection (by signature, not just extension)
and the plugin API. Additional adapters register without touching the app."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError
from adapters.sqlite_adapter import SQLiteAdapter
from adapters.sqlalchemy_adapter import SQLAlchemyAdapter, REMOTE_PROVIDERS
from adapters.duckdb_adapter import DuckDBAdapter
from adapters.nosql_adapter import MongoDBAdapter, RedisAdapter
from adapters.access_adapter import AccessAdapter
from adapters.elasticsearch_adapter import ElasticsearchAdapter
from adapters.cassandra_adapter import CassandraAdapter
from core.models import Schema


@dataclass
class Detection:
    adapter_id: str | None
    kind: str            # file | remote | unknown
    confidence: str      # signature | extension | none
    note: str = ""


# Plugin registry: id -> adapter class
_REGISTRY: dict[str, type[BaseAdapter]] = {}


def register_adapter(cls: type[BaseAdapter]) -> type[BaseAdapter]:
    _REGISTRY[cls.adapter_id] = cls
    return cls


def registered_adapters() -> dict[str, type[BaseAdapter]]:
    return dict(_REGISTRY)


def _register_builtins() -> None:
    for cls in (SQLiteAdapter, DuckDBAdapter, AccessAdapter, MongoDBAdapter, RedisAdapter,
                ElasticsearchAdapter, CassandraAdapter):
        _REGISTRY.setdefault(cls.adapter_id, cls)
    for pid in REMOTE_PROVIDERS:
        _REGISTRY.setdefault(pid, SQLAlchemyAdapter)


_register_builtins()

FILE_EXTENSIONS = {
    ".db": "sqlite", ".sqlite": "sqlite", ".sqlite3": "sqlite", ".db3": "sqlite",
    ".duckdb": "duckdb", ".mdb": "access", ".accdb": "access",
}


def detect_file(path: str) -> Detection:
    p = Path(path)
    if not p.exists():
        return Detection("sqlite", "file", "extension", "File does not exist yet; assuming SQLite by extension.")
    try:
        head = p.read_bytes()[:64]
    except OSError as e:
        return Detection(None, "unknown", "none", f"Unreadable file: {e}")
    if SQLiteAdapter.matches_file(head, path):
        return Detection("sqlite", "file", "signature", "SQLite format 3 header detected.")
    if DuckDBAdapter.matches_file(head, path):
        return Detection("duckdb", "file", "signature", "DuckDB file signature detected.")
    if AccessAdapter.matches_file(head, path):
        return Detection("access", "file", "signature", "Microsoft Access (Jet/ACE) signature detected.")
    ext = p.suffix.lower()
    if ext in FILE_EXTENSIONS:
        aid = FILE_EXTENSIONS[ext]
        return Detection(aid, "file", "extension",
                         f"No known signature; assuming {aid} from extension '{ext}'. "
                         "The adapter will confirm by attempting to open it.")
    return Detection(None, "unknown", "none",
                     "Unrecognised file signature. DBUniverse does not pretend unsupported "
                     "formats (backups/exports) can be opened directly; pick an adapter or "
                     "restore the file into a supported database first.")


def open_database(config: ConnectionConfig) -> tuple[BaseAdapter, Schema]:
    """Open + inspect. Returns (adapter, schema). Raises AdapterError on failure."""
    cls = _REGISTRY.get(config.adapter_id)
    if cls is None:
        raise AdapterError(f"No adapter registered for '{config.adapter_id}'. "
                           "Registered: " + ", ".join(sorted(_REGISTRY)))
    # SQLAlchemyAdapter instances carry the provider id in config, class is shared
    adapter = cls(config)
    try:
        adapter.display_name = getattr(adapter, "display_name", cls.display_name)
        schema = adapter.inspect_schema()
    except Exception:
        adapter.close()
        raise
    return adapter, schema


def open_file(path: str, read_only: bool = True) -> tuple[BaseAdapter, Schema, Detection]:
    det = detect_file(path)
    if det.adapter_id is None:
        raise AdapterError(det.note)
    cfg = ConnectionConfig(adapter_id=det.adapter_id, kind="file", path=path,
                           extra={"read_only": read_only})
    adapter, schema = open_database(cfg)
    return adapter, schema, det
