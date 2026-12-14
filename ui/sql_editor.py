"""SQL editor: syntax highlighting + schema-aware autocomplete (QCompleter)."""
from __future__ import annotations
import re
from PySide6.QtCore import Qt, QStringListModel
from PySide6.QtGui import (QColor, QFont, QSyntaxHighlighter,
                           QTextCharFormat, QTextCursor)
from PySide6.QtWidgets import QCompleter, QPlainTextEdit, QListView
from core.function_catalog import functions_for_dialect, render_name as fn_render_name
from core.models import Schema
from core.sql_utils import SQL_KEYWORDS

KEYWORDS = {k.upper() for k in SQL_KEYWORDS}


class SqlHighlighter(QSyntaxHighlighter):
    def __init__(self, doc, dark: bool = True):
        super().__init__(doc)
        self.dark = dark
        kw = QTextCharFormat()
        kw.setForeground(QColor("#89b4fa" if dark else "#1a56db"))
        kw.setFontWeight(QFont.Weight.Bold)
        s = QTextCharFormat(); s.setForeground(QColor("#a6e3a1" if dark else "#15803d"))
        n = QTextCharFormat(); n.setForeground(QColor("#fab387" if dark else "#b45309"))
        c = QTextCharFormat(); c.setForeground(QColor("#6c7086" if dark else "#888888"))
        c.setFontItalic(True)
        self.rules = [
            (re.compile(r"--[^\n]*"), c),
            (re.compile(r"'[^']*'"), s),
            (re.compile(r"\b\d+(?:\.\d+)?\b"), n),
            (re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b"), kw),
        ]

    def highlightBlock(self, text: str) -> None:
        for pattern, fmt in self.rules:
            for m in pattern.finditer(text):
                # keyword rule is last: only colour actual keywords
                if pattern.pattern.startswith(r"\b[A-Za-z_"):
                    if m.group(0).upper() not in KEYWORDS:
                        continue
                self.setFormat(m.start(), m.end() - m.start(), fmt)


class SqlEditor(QPlainTextEdit):
    def __init__(self, parent=None, dark: bool = True):
        super().__init__(parent)
        self.setFont(QFont("Consolas", 11))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.highlighter = SqlHighlighter(self.document(), dark)
        self._completer: QCompleter | None = None
        self._dialect = "sqlite"
        self._schema: Schema | None = None
        self._words: list[str] = list(SQL_KEYWORDS)
        self._install_completer()

    def set_dark(self, dark: bool):
        self.highlighter = SqlHighlighter(self.document(), dark)

    def set_dialect(self, dialect: str):
        """Dialect whose functions (spellings/descriptions) complete here."""
        self._dialect = dialect or "sqlite"
        self._refresh_words()

    def _refresh_words(self):
        words = list(SQL_KEYWORDS)
        schema = self._schema
        if schema:
            words += [t.name for t in schema.tables]
            words += schema.all_column_names()
            words += [f"{t.name}.{c.name}" for t in schema.tables for c in t.columns]
        # every function of the current dialect, in that dialect's spelling
        words += [fn_render_name(s, self._dialect) for s in functions_for_dialect(self._dialect)]
        words += [s.id for s in functions_for_dialect(self._dialect)]
        self._words = sorted(set(words))
        self._install_completer()

    def set_schema(self, schema: Schema | None):
        self._schema = schema
        if schema is not None and getattr(schema, "dialect", None):
            self._dialect = schema.dialect
        self._refresh_words()

    def _install_completer(self):
        if self._completer is not None:
            self._completer.setModel(None)
        self._completer = QCompleter(QStringListModel(self._words, self))
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        popup = self._completer.popup()
        if isinstance(popup, QListView):
            popup.setStyleSheet("background-color:#181825;color:#cdd6f4;")
        self._completer.setWidget(self)
        self._completer.activated.connect(self._insert_completion)

    def _current_word(self) -> tuple[str, int, int]:
        tc = self.textCursor()
        pos = tc.position()
        text = tc.document().toPlainText()
        start = pos
        while start > 0 and (text[start-1].isalnum() or text[start-1] in "_."):
            start -= 1
        return text[start:pos], start, pos

    def _insert_completion(self, completion: str):
        word, start, pos = self._current_word()
        tc = self.textCursor()
        tc.setPosition(start)
        tc.setPosition(pos, QTextCursor.MoveMode.KeepAnchor)
        tc.insertText(completion)
        self.setTextCursor(tc)

    def keyPressEvent(self, event):
        super().keyPressEvent(event)
        ch = event.text()
        if ch and (ch.isalnum() or ch in "_."):
            word, _, _ = self._current_word()
            if len(word) >= 2:
                self._completer.setCompletionPrefix(word)
                cr = self.cursorRect()
                if self._completer.completionCount() > 0:
                    self._completer.complete(cr)
                else:
                    self._completer.popup().hide()
        elif event.key() in (Qt.Key.Key_Escape,):
            self._completer.popup().hide()

    def current_sql(self) -> str:
        sel = self.textCursor().selectedText()
        return sel if sel.strip() else self.toPlainText()
