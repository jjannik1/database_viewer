"""DBUniverse entrypoint: python -m app.main [database_file]

Also accepts a database path on the command line / drag-drop equivalent.
"""
from __future__ import annotations
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Non-GUI smoke path: --check imports everything and exits.
    if "--check" in argv:
        import ui.main_window  # noqa: F401
        import adapters.sqlite_adapter  # noqa: F401
        print("DBUniverse imports OK")
        return 0
    from core.app_logging import configure_logging, get_logger
    configure_logging()
    get_logger("dbuniverse.app").info("DBUniverse starting")
    from PySide6.QtWidgets import QApplication
    from core.workspace_store import WorkspaceStore
    from ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("DBUniverse")
    app.setOrganizationName("DBUniverse")
    window = MainWindow(store=WorkspaceStore())
    window.show()
    for arg in argv:
        if not arg.startswith("-") and Path(arg).exists():
            window.open_path(arg)
            break
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
