"""Interactive ER diagram: draggable/resizable/collapsible table cards with
per-column selection checkboxes, Crow's-foot relationship lines, wheel zoom,
drag panning, search dimming and connected-table highlighting."""
from __future__ import annotations
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QPainter, QPainterPath, QPen)
from PySide6.QtWidgets import (QGraphicsItem, QGraphicsPathItem, QGraphicsScene,
                               QGraphicsView, QMenu)
from core.models import Relationship, Schema, Table
from core.query_builder import JOIN_TYPES

HEADER_H = 32
ROW_H = 22


class TableCardItem(QGraphicsItem):
    def __init__(self, table: Table, x: float, y: float, width: float = 280.0):
        super().__init__()
        self.table = table
        self.width = width
        self.collapsed = False
        self.hidden_columns: set[str] = set()
        self.selected_columns: set[str] = set()
        self.dimmed = False
        self.resizing = False
        self.on_column_toggle = None   # callable(table, column, checked)
        self.on_open_table = None      # callable(table)
        self.on_selected = None        # callable(table)
        self.on_context = None         # callable(table, global_pos)
        self.setPos(x, y)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, True)
        self.setZValue(2)

    # geometry -------------------------------------------------------------
    @property
    def visible_columns(self):
        if self.collapsed:
            return []
        return [c for c in self.table.columns if c.name not in self.hidden_columns]

    @property
    def height(self) -> float:
        return HEADER_H + len(self.visible_columns) * ROW_H + 6

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self.width, self.height)

    def row_center_y(self, column: str) -> float:
        for i, c in enumerate(self.visible_columns):
            if c.name == column:
                return HEADER_H + i * ROW_H + ROW_H / 2
        return HEADER_H + 10

    def column_at(self, pos: QPointF):
        for i, c in enumerate(self.visible_columns):
            y = HEADER_H + i * ROW_H
            if y <= pos.y() < y + ROW_H:
                return c, QRectF(8, y + 5, 12, 12)
        return None, None

    def itemChange(self, change, value):
        result = super().itemChange(change, value)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            scene = self.scene()
            if scene is not None:
                for it in scene.items():
                    if isinstance(it, RelationshipLineItem) and self in (it.from_card, it.to_card):
                        it.update_path()
        return result

    # painting -------------------------------------------------------------
    def paint(self, painter: QPainter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.dimmed:
            painter.setOpacity(0.25)
        rect = QRectF(0, 0, self.width, self.height)
        _views = self.scene().views() if self.scene() is not None else []
        _dark = _views[0].property("dark") if _views else True
        body = QColor("#313244") if _dark else QColor("#ffffff")
        header_c = QColor("#45475a")
        border = QColor("#89b4fa") if self.isSelected() else QColor("#585b70")
        painter.setPen(QPen(border, 1.6 if self.isSelected() else 1.0))
        painter.setBrush(QBrush(body))
        painter.drawRoundedRect(rect, 8, 8)
        painter.setBrush(QBrush(header_c))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(0, 0, self.width, HEADER_H), 8, 8)
        painter.drawRect(QRectF(0, HEADER_H - 8, self.width, 8))
        painter.setPen(QPen(QColor("#cdd6f4")))
        f = QFont("Consolas", 11); f.setBold(True)
        painter.setFont(f)
        painter.drawText(QRectF(10, 0, self.width - 40, HEADER_H),
                         Qt.AlignmentFlag.AlignVCenter, self.table.name)
        chevron = "▸" if self.collapsed else "▾"
        painter.drawText(QRectF(self.width - 26, 0, 20, HEADER_H),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter, chevron)
        if self.collapsed:
            painter.setFont(QFont("Consolas", 9))
            painter.setPen(QPen(QColor("#a6adc8")))
            painter.drawText(QRectF(10, HEADER_H + 2, self.width - 20, 18),
                             Qt.AlignmentFlag.AlignVCenter,
                             f"{len(self.table.columns)} columns — click ▸ to expand")
            return
        row_font = QFont("Consolas", 10)
        type_font = QFont("Consolas", 9)
        fk_cols = self.table.fk_column_names
        for i, col in enumerate(self.visible_columns):
            y = HEADER_H + i * ROW_H
            check = QRectF(8, y + 5, 12, 12)
            selected = col.name in self.selected_columns
            painter.setPen(QPen(QColor("#89b4fa")))
            painter.setBrush(QBrush(QColor("#89b4fa") if selected else QColor("#181825")))
            painter.drawRoundedRect(check, 3, 3)
            if selected:
                painter.setPen(QPen(QColor("#11111b")))
                painter.setFont(QFont("Consolas", 9, QFont.Weight.Bold))
                painter.drawText(check, Qt.AlignmentFlag.AlignCenter, "✓")
            badge = ""
            if col.primary_key:
                badge = "PK"
            elif col.name in fk_cols:
                badge = "FK"
            elif col.unique:
                badge = "UQ"
            xoff = 26
            if badge:
                painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                bc = QColor("#f9e2af") if badge == "PK" else (QColor("#cba6f7") if badge == "FK" else QColor("#89dceb"))
                painter.setPen(QPen(bc))
                painter.drawText(QRectF(xoff, y, 24, ROW_H), Qt.AlignmentFlag.AlignVCenter, badge)
                xoff += 26
            painter.setFont(row_font)
            painter.setPen(QPen(QColor("#cdd6f4")))
            name = col.name + ("" if col.nullable else " *")
            painter.drawText(QRectF(xoff, y, self.width - xoff - 90, ROW_H),
                             Qt.AlignmentFlag.AlignVCenter, name)
            painter.setFont(type_font)
            painter.setPen(QPen(QColor("#a6adc8")))
            painter.drawText(QRectF(self.width - 92, y, 84, ROW_H),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                             col.data_type or "")
        # resize handle
        painter.setPen(QPen(QColor("#89b4fa")))
        hx = self.width - 12
        painter.drawLine(QPointF(hx, self.height - 3), QPointF(self.width - 3, self.height - 12))

    # interaction ----------------------------------------------------------
    def mousePressEvent(self, event):
        p = event.pos()
        # resize handle (bottom-right)
        if p.x() > self.width - 16 and p.y() > self.height - 16 and event.button() == Qt.MouseButton.LeftButton:
            self.resizing = True
            event.accept()
            return
        # collapse chevron
        if p.y() < HEADER_H and p.x() > self.width - 30 and event.button() == Qt.MouseButton.LeftButton:
            self.collapsed = not self.collapsed
            self.prepareGeometryChange()
            event.accept()
            return
        col, check = self.column_at(p)
        if col is not None and check is not None and check.contains(p) \
                and event.button() == Qt.MouseButton.LeftButton:
            checked = col.name not in self.selected_columns
            if checked:
                self.selected_columns.add(col.name)
            else:
                self.selected_columns.discard(col.name)
            self.update()
            if self.on_column_toggle:
                self.on_column_toggle(self.table.name, col.name, checked)
            event.accept()
            return
        if self.on_selected:
            self.on_selected(self.table.name)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.resizing:
            self.width = max(180.0, event.scenePos().x() - self.scenePos().x() + self.width
                             if False else max(180.0, event.pos().x()))
            self.prepareGeometryChange()
            self.update()
            scene = self.scene()
            if scene:
                for it in scene.items():
                    if isinstance(it, RelationshipLineItem) and self in (it.from_card, it.to_card):
                        it.update_path()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.resizing = False
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.on_open_table:
            self.on_open_table(self.table.name)
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        if self.on_context:
            self.on_context(self.table.name, event.screenPos())
            event.accept()
            return
        super().contextMenuEvent(event)


class RelationshipLineItem(QGraphicsPathItem):
    def __init__(self, rel: Relationship, from_card: TableCardItem, to_card: TableCardItem):
        super().__init__()
        self.relationship = rel
        self.from_card = from_card
        self.to_card = to_card
        self.on_selected = None        # callable(rel)
        self.on_context = None         # callable(rel, global_pos)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setZValue(1)
        self.update_path()

    def _anchor(self, card: TableCardItem, column: str, other: TableCardItem) -> QPointF:
        y = card.pos().y() + card.row_center_y(column)
        my_cx = card.pos().x() + card.width / 2
        other_cx = other.pos().x() + other.width / 2
        x = card.pos().x() + (card.width if other_cx >= my_cx else 0)
        return QPointF(x, y)

    def update_path(self):
        a = self._anchor(self.from_card, self.relationship.from_column, self.to_card)
        b = self._anchor(self.to_card, self.relationship.to_column, self.from_card)
        # orthogonal-ish bezier: control points pushed horizontally from ends
        dx = max(40.0, abs(b.x() - a.x()) * 0.45)
        c1 = QPointF(a.x() + (dx if b.x() >= a.x() else -dx), a.y())
        c2 = QPointF(b.x() - (dx if b.x() >= a.x() else -dx), b.y())
        path = QPainterPath(a)
        path.cubicTo(c1, c2, b)
        self.setPath(path)
        self._end = b
        self._start = a

    def paint(self, painter: QPainter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        kind = self.relationship.kind
        color = QColor("#89b4fa") if kind == "confirmed" else (
            QColor("#f9e2af") if kind == "virtual" else QColor("#fab387"))
        width = 2.5 if self.isSelected() else 1.6
        pen = QPen(color, width)
        if kind != "confirmed":
            pen.setDashPattern([6, 4])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(self.path())
        # Crow's foot at the "one"/PK end (to_card) and a tick/bar at FK end
        end = getattr(self, "_end", self.path().pointAtPercent(1.0))
        start = getattr(self, "_start", self.path().pointAtPercent(0.0))
        painter.setPen(QPen(color, 1.6))
        direction = 1 if end.x() >= start.x() else -1
        # crow foot: three prongs opening toward the target card
        for dy in (-7, 0, 7):
            painter.drawLine(end, QPointF(end.x() - 12 * direction, end.y() + dy))
        painter.drawLine(QPointF(start.x() - 5 * -direction * 0, start.y() - 6),
                         QPointF(start.x() - 5 * -direction * 0, start.y() + 6))
        if self.relationship.cardinality == "one-to-one":
            painter.drawLine(QPointF(end.x() - 6 * direction, end.y() - 6),
                             QPointF(end.x() - 6 * direction, end.y() + 6))
        # cardinality label at the line midpoint (1..1 / 1..* / *..*)
        card_label = {"one-to-one": "1..1", "one-to-many": "1..*", "many-to-many": "*..*"}.get(
            self.relationship.cardinality, self.relationship.cardinality)
        mid = self.path().pointAtPercent(0.5)
        from PySide6.QtGui import QFontMetrics
        fm = QFontMetrics(QFont("Consolas", 8))
        tw = fm.horizontalAdvance(card_label) + 8
        painter.setPen(QPen(QColor("#585b70")))
        painter.setBrush(QBrush(QColor("#181825")))
        painter.drawRoundedRect(QRectF(mid.x() - tw / 2, mid.y() - 9, tw, 18), 4, 4)
        painter.setPen(QPen(color))
        painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        painter.drawText(QRectF(mid.x() - tw / 2, mid.y() - 9, tw, 18),
                         Qt.AlignmentFlag.AlignCenter, card_label)

    def mousePressEvent(self, event):
        if self.on_selected:
            self.on_selected(self.relationship)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.on_context:
            self.on_context(self.relationship, QCursor_pos(event))
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        if self.on_context:
            self.on_context(self.relationship, event.screenPos())
            event.accept()
            return
        super().contextMenuEvent(event)


def QCursor_pos(event):
    try:
        return event.screenPos()
    except Exception:
        return QPointF()


class DiagramView(QGraphicsView):
    """Scene + view. Callbacks are assigned by MainWindow."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor("#11111b")))
        self.setProperty("dark", True)
        self.cards: dict[str, TableCardItem] = {}
        self.lines: dict[str, RelationshipLineItem] = {}
        self.schema: Schema | None = None
        self.widths: dict[str, float] = {}
        self.on_column_toggle = None
        self.on_table_selected = None
        self.on_open_table = None
        self.on_relationship_selected = None
        self.on_card_context = None
        self.on_line_context = None
        self._pan_start: QPointF | None = None
        self._panning = False

    # build ---------------------------------------------------------------
    def set_schema(self, schema: Schema, positions: dict[str, tuple[float, float]],
                   selected: dict[str, set[str]] | None = None, widths: dict | None = None):
        self.schema = schema
        self._scene.clear()
        self.cards, self.lines = {}, {}
        selected = selected or {}
        widths = widths or {}
        # Level-of-detail (§2/§11): with hundreds of tables, cards start
        # collapsed (header + column count only) so painting stays fast;
        # users expand what they need. Small schemas are unaffected.
        lod_collapse = len(schema.tables) > 120
        for t in schema.tables:
            x, y = positions.get(t.name, (0.0, 0.0))
            card = TableCardItem(t, x, y, widths.get(t.name, 280.0))
            card.collapsed = lod_collapse
            card.selected_columns = set(selected.get(t.name, set()))
            card.on_column_toggle = lambda tb, col, chk: self.on_column_toggle and self.on_column_toggle(tb, col, chk)
            card.on_open_table = lambda tb: self.on_open_table and self.on_open_table(tb)
            card.on_selected = lambda tb: self.on_table_selected and self.on_table_selected(tb)
            card.on_context = lambda tb, pos: self.on_card_context and self.on_card_context(tb, pos)
            self._scene.addItem(card)
            self.cards[t.name] = card
        for rel in schema.relationships:
            if rel.from_table in self.cards and rel.to_table in self.cards:
                line = RelationshipLineItem(rel, self.cards[rel.from_table], self.cards[rel.to_table])
                line.on_selected = lambda r: self.on_relationship_selected and self.on_relationship_selected(r)
                line.on_context = lambda r, pos: self.on_line_context and self.on_line_context(r, pos)
                self._scene.addItem(line)
                self.lines[rel.id] = line
        self._scene.setSceneRect(self._scene.itemsBoundingRect())
        if self.viewport().width() > 10 and self.viewport().height() > 10:
            self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def showEvent(self, event):
        super().showEvent(event)
        # Fit once actually visible (async opens can finish while hidden)
        if self.cards and self._scene.sceneRect().width() > 0 and self.viewport().width() > 10:
            self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def positions(self) -> dict[str, tuple[float, float]]:
        return {name: (float(c.pos().x()), float(c.pos().y())) for name, c in self.cards.items()}

    def widths_map(self) -> dict[str, float]:
        return {name: float(c.width) for name, c in self.cards.items()}

    def refresh_lines(self):
        for line in self.lines.values():
            line.update_path()

    def make_minimap(self, parent=None):
        """A small non-interactive second view of the same scene (minimap for
        large diagrams). Stays in sync automatically — same QGraphicsScene."""
        from PySide6.QtWidgets import QGraphicsView as _GV
        mm = _GV(self.scene(), parent)
        mm.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        mm.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        mm.setInteractive(False)
        mm.setMinimumHeight(110)
        mm.setMaximumHeight(150)
        mm.setBackgroundBrush(QBrush(QColor("#11111b")))
        mm.setRenderHint(QPainter.RenderHint.Antialiasing)
        def _fit():
            try:
                if mm.viewport().width() > 10 and self.scene().sceneRect().width() > 0:
                    mm.fitInView(self.scene().sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
            except RuntimeError:
                pass
        from PySide6.QtCore import QTimer
        QTimer.singleShot(60, _fit)
        return mm

    # view controls ---------------------------------------------------------
    def wheelEvent(self, event):
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.scale(factor, factor)

    def zoom(self, factor: float):
        self.scale(factor, factor)

    def zoom_level(self) -> float:
        return self.transform().m11()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton or \
                (event.button() == Qt.MouseButton.LeftButton
                 and event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self._pan_start = event.pos()
            self._panning = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._panning and self._pan_start is not None:
            delta = event.pos() - self._pan_start
            self._pan_start = event.pos()
            hs = self.horizontalScrollBar()
            vs = self.verticalScrollBar()
            hs.setValue(hs.value() - delta.x())
            vs.setValue(vs.value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._panning:
            self._panning = False
            self._pan_start = None
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseReleaseEvent(event)

    # filtering / highlighting ---------------------------------------------
    def set_search(self, text: str):
        text = text.strip().lower()
        for name, card in self.cards.items():
            if not text:
                card.dimmed = False
            else:
                hit = text in name.lower() or any(text in c.name.lower() for c in card.table.columns)
                card.dimmed = not hit
            card.update()

    def highlight_connected(self, table: str | None):
        if not table or table not in self.cards:
            for c in self.cards.values():
                c.setOpacity(1.0)
            return
        keep = {table}
        for rel in (self.schema.relationships if self.schema else []):
            if rel.from_table == table:
                keep.add(rel.to_table)
            if rel.to_table == table:
                keep.add(rel.from_table)
        for name, card in self.cards.items():
            card.setOpacity(1.0 if name in keep else 0.3)

    def set_visible_tables(self, visible: set[str] | None):
        for name, card in self.cards.items():
            card.setVisible(visible is None or name in visible)
        for line in self.lines.values():
            line.setVisible(visible is None or
                            (line.relationship.from_table in visible and line.relationship.to_table in visible))
