"""Application logging (§11: error handling and logging).

Writes to ~/.local/share/dbuniverse/logs/dbuniverse.log. Idempotent:
repeated calls do not stack handlers. Passwords must never be logged —
callers log safe labels only (ConnectionConfig.safe_label()).
"""
from __future__ import annotations
import logging
from pathlib import Path

_LOGGER_NAME = "dbuniverse"


def default_log_path() -> Path:
    base = Path.home() / ".local" / "share" / "dbuniverse" / "logs"
    base.mkdir(parents=True, exist_ok=True)
    return base / "dbuniverse.log"


def configure_logging(log_path: str | Path | None = None, level: int = logging.INFO) -> Path:
    path = Path(log_path) if log_path else default_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger(_LOGGER_NAME)
    root.setLevel(level)
    for h in list(root.handlers):
        if getattr(h, "_dbuniverse", False):
            root.removeHandler(h)
            h.close()
    handler = logging.FileHandler(path, encoding="utf-8")
    handler._dbuniverse = True  # type: ignore[attr-defined]
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.propagate = False
    return path


def get_logger(name: str = "dbuniverse") -> logging.Logger:
    return logging.getLogger(name)
