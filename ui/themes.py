"""Dark / light QSS themes (JetBrains/VS Code inspired)."""
from __future__ import annotations

DARK = """
* { font-family: "Segoe UI", "Inter", "DejaVu Sans", sans-serif; font-size: 13px; }
QMainWindow, QWidget { background-color: #1e1e2e; color: #cdd6f4; }
QMenuBar { background-color: #181825; color: #cdd6f4; }
QMenuBar::item:selected { background: #313244; }
QMenu { background-color: #181825; color: #cdd6f4; border: 1px solid #45475a; }
QMenu::item:selected { background-color: #313244; }
QToolBar { background-color: #181825; border-bottom: 1px solid #313244; spacing: 4px; padding: 3px; }
QToolButton { border-radius: 6px; padding: 4px 8px; }
QToolButton:hover { background-color: #313244; }
QPushButton { background-color: #313244; color: #cdd6f4; border: 1px solid #45475a;
              border-radius: 6px; padding: 5px 12px; }
QPushButton:hover { background-color: #45475a; }
QPushButton:pressed { background-color: #585b70; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit {
    background-color: #181825; color: #cdd6f4; border: 1px solid #45475a; border-radius: 6px; padding: 4px; }
QComboBox QAbstractItemView { background-color: #181825; color: #cdd6f4; selection-background-color: #313244; }
QTreeWidget, QTableWidget, QListWidget { background-color: #181825; color: #cdd6f4;
    border: 1px solid #313244; alternate-background-color: #1e1e2e; outline: 0; }
QTreeWidget::item:selected, QTableWidget::item:selected, QListWidget::item:selected {
    background-color: #313244; }
QHeaderView::section { background-color: #313244; color: #cdd6f4; border: none; padding: 5px; }
QSplitter::handle { background-color: #313244; }
QSplitter::handle:hover { background-color: #45475a; }
QTabWidget::pane { border: 1px solid #313244; background-color: #1e1e2e; }
QTabBar::tab { background-color: #181825; color: #a6adc8; padding: 6px 14px; border: 1px solid #313244; }
QTabBar::tab:selected { background-color: #1e1e2e; color: #cdd6f4; }
QStatusBar { background-color: #181825; color: #a6adc8; }
QLabel { color: #cdd6f4; }
QCheckBox { spacing: 6px; }
QScrollBar:vertical { background: #181825; width: 12px; }
QScrollBar::handle:vertical { background: #45475a; border-radius: 6px; min-height: 24px; }
QScrollBar:horizontal { background: #181825; height: 12px; }
QScrollBar::handle:horizontal { background: #45475a; border-radius: 6px; min-width: 24px; }
QCompleter { background-color: #181825; color: #cdd6f4; }
QDialog { background-color: #1e1e2e; color: #cdd6f4; }
"""

LIGHT = """
* { font-family: "Segoe UI", "Inter", "DejaVu Sans", sans-serif; font-size: 13px; }
QMainWindow, QWidget { background-color: #f2f3f7; color: #1e1e2e; }
QMenuBar { background-color: #ffffff; color: #1e1e2e; }
QMenuBar::item:selected { background: #e4e6f0; }
QMenu { background-color: #ffffff; color: #1e1e2e; border: 1px solid #c9cbd8; }
QMenu::item:selected { background-color: #e4e6f0; }
QToolBar { background-color: #ffffff; border-bottom: 1px solid #d8dae6; spacing: 4px; padding: 3px; }
QToolButton { border-radius: 6px; padding: 4px 8px; }
QToolButton:hover { background-color: #e4e6f0; }
QPushButton { background-color: #e4e6f0; color: #1e1e2e; border: 1px solid #c9cbd8;
              border-radius: 6px; padding: 5px 12px; }
QPushButton:hover { background-color: #d5d8ea; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit {
    background-color: #ffffff; color: #1e1e2e; border: 1px solid #c9cbd8; border-radius: 6px; padding: 4px; }
QTreeWidget, QTableWidget, QListWidget { background-color: #ffffff; color: #1e1e2e;
    border: 1px solid #d8dae6; alternate-background-color: #f2f3f7; outline: 0; }
QTreeWidget::item:selected, QTableWidget::item:selected, QListWidget::item:selected { background-color: #d5d8ea; }
QHeaderView::section { background-color: #e4e6f0; color: #1e1e2e; border: none; padding: 5px; }
QSplitter::handle { background-color: #d8dae6; }
QTabWidget::pane { border: 1px solid #d8dae6; background-color: #f2f3f7; }
QTabBar::tab { background-color: #ffffff; color: #5a5e78; padding: 6px 14px; border: 1px solid #d8dae6; }
QTabBar::tab:selected { background-color: #f2f3f7; color: #1e1e2e; }
QStatusBar { background-color: #ffffff; color: #5a5e78; }
QDialog { background-color: #f2f3f7; color: #1e1e2e; }
"""


def stylesheet(theme: str) -> str:
    return LIGHT if theme == "light" else DARK
