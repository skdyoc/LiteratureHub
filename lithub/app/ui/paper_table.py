"""列表(中栏):文献表格——复选框 / PDF / MD / 标题 / 第一作者 / 年份 / 期刊 / DOI。

勾选状态由主窗口管(模型只负责画),这样才能实现页面上的 **Shift 连选**:按住 Shift 点复选框,
把锚点到这一行之间的全部勾上。点行(复选框以外的位置)= 选中这篇、看详情。
"""
from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets

from ..logic.texts import basename
from . import theme
from .widgets import CheckHeader


class PaperTableModel(QtCore.QAbstractTableModel):
    HEAD = ("", "PDF", "MD", "标题", "第一作者", "年份", "期刊", "DOI")
    COL_CHECK, COL_PDF, COL_MD, COL_TITLE, COL_AUTHOR, COL_YEAR, COL_JOURNAL, COL_DOI = range(8)
    ID_ROLE = QtCore.Qt.ItemDataRole.UserRole + 1

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict] = []
        self.checked: set[int] = set()
        self.selected: int | None = None

    @staticmethod
    def is_searchable(row: dict) -> bool:
        return row.get("body_status") == "indexed"

    # ---- state -----------------------------------------------------------
    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self.rows = list(rows)
        self.endResetModel()

    def set_checked(self, checked: set[int]) -> None:
        self.checked = set(checked)
        self._changed_col(self.COL_CHECK)

    def set_selected(self, pid: int | None) -> None:
        old, self.selected = self.selected, pid
        for p in (old, pid):
            row = self.row_of(p) if p is not None else None
            if row is not None:
                self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))

    def row_of(self, pid: int | None) -> int | None:
        for i, r in enumerate(self.rows):
            if r["id"] == pid:
                return i
        return None

    def id_at(self, row: int) -> int:
        return self.rows[row]["id"]

    def _changed_col(self, col: int) -> None:
        if self.rows:
            self.dataChanged.emit(self.index(0, col), self.index(len(self.rows) - 1, col))

    # ---- Qt model --------------------------------------------------------
    def rowCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEAD)

    def flags(self, index: QtCore.QModelIndex) -> QtCore.Qt.ItemFlag:
        return QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsSelectable

    def headerData(self, section: int, orientation: QtCore.Qt.Orientation,
                   role: int = QtCore.Qt.ItemDataRole.DisplayRole):
        if (orientation == QtCore.Qt.Orientation.Horizontal
                and role == QtCore.Qt.ItemDataRole.DisplayRole):
            return self.HEAD[section]
        return None

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        col = index.column()
        if role == self.ID_ROLE:
            return row["id"]
        if role == QtCore.Qt.ItemDataRole.CheckStateRole and col == self.COL_CHECK:
            return (QtCore.Qt.CheckState.Checked if row["id"] in self.checked
                    else QtCore.Qt.CheckState.Unchecked)
        if role == QtCore.Qt.ItemDataRole.ToolTipRole and col in (self.COL_TITLE, self.COL_DOI):
            if col == self.COL_TITLE:
                title = row.get("title") or basename(row.get("folder")) or ""
                return "\n".join(str(part) for part in (title, row.get("snippet")) if part)
            return str(row.get("doi") or "")
        if role == QtCore.Qt.ItemDataRole.ForegroundRole and col in (self.COL_PDF, self.COL_MD):
            ok = row.get(f"{'pdf' if col == self.COL_PDF else 'md'}_status") == "available"
            return QtGui.QColor(theme.OK if ok else theme.BAD)
        if role == QtCore.Qt.ItemDataRole.FontRole and col in (self.COL_PDF, self.COL_MD):
            font = QtGui.QFont()
            font.setBold(True)
            return font
        if role == QtCore.Qt.ItemDataRole.TextAlignmentRole and col in (self.COL_PDF, self.COL_MD, self.COL_YEAR):
            return QtCore.Qt.AlignmentFlag.AlignCenter
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            if col == self.COL_PDF:
                return "✓" if row.get("pdf_status") == "available" else "✗"
            if col == self.COL_MD:
                return "✓" if row.get("md_status") == "available" else "✗"
            if col == self.COL_TITLE:
                return row.get("title") or basename(row.get("folder"))
            if col == self.COL_AUTHOR:
                return (row.get("authors") or ["—"])[0] or "—"
            if col == self.COL_YEAR:
                return row.get("year") if row.get("year") is not None else "—"
            if col == self.COL_JOURNAL:
                return row.get("journal") or "—"
            if col == self.COL_DOI:
                return row.get("doi") or "—"
        return None


class PaperRowDelegate(QtWidgets.QStyledItemDelegate):
    """Paint the title column as a readable two-line library row.

    The model still returns the exact title for keyboard access and existing
    callers. The delegate adds author, year and journal on the second line.
    """
    def paint(self, painter, option, index):
        if index.column() != PaperTableModel.COL_TITLE:
            return super().paint(painter, option, index)
        row = index.model().rows[index.row()]
        painter.save()
        selected = bool(option.state & QtWidgets.QStyle.StateFlag.State_Selected)
        if selected:
            painter.fillRect(option.rect, QtGui.QColor("#ddf3ef"))
        elif option.state & QtWidgets.QStyle.StateFlag.State_MouseOver:
            painter.fillRect(option.rect, QtGui.QColor("#f1f8f7"))
        title = str(row.get("title") or basename(row.get("folder")) or "(无标题)")
        meta = " · ".join(str(x) for x in ((row.get("authors") or ["—"])[0],
                                             row.get("year") or "—",
                                             row.get("journal") or "—"))
        title_font = QtGui.QFont(option.font)
        title_font.setBold(True)
        title_font.setPixelSize(15)
        painter.setFont(title_font); painter.setPen(QtGui.QColor("#096b62" if selected else "#142b3a"))
        rect = option.rect.adjusted(8, 4, -6, -option.rect.height() // 2)
        painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                         QtGui.QFontMetrics(title_font).elidedText(title, QtCore.Qt.TextElideMode.ElideRight, rect.width()))
        meta_font = QtGui.QFont(option.font)
        meta_font.setPixelSize(13)
        painter.setFont(meta_font); painter.setPen(QtGui.QColor("#647b8a"))
        meta_rect = option.rect.adjusted(8, option.rect.height() // 2, -6, -3)
        snippet = " ".join(str(row.get("snippet") or "").split())
        secondary = meta if not snippet or snippet.startswith(title) else snippet
        painter.drawText(meta_rect, QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                         QtGui.QFontMetrics(meta_font).elidedText(secondary, QtCore.Qt.TextElideMode.ElideRight,
                                                                meta_rect.width()))
        painter.setPen(QtGui.QColor("#dce4e9"))
        painter.drawLine(option.rect.bottomLeft(), option.rect.bottomRight())
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.column() == PaperTableModel.COL_TITLE:
            size.setHeight(max(size.height(), 48))
        return size


class SelectionDelegate(QtWidgets.QStyledItemDelegate):
    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if (not self.parent().compact
                and option.state & QtWidgets.QStyle.StateFlag.State_Selected):
            edge = QtCore.QRect(option.rect)
            edge.setWidth(3)
            painter.fillRect(edge, QtGui.QColor(theme.ACCENT))


class BodyStatusDelegate(QtWidgets.QStyledItemDelegate):
    def paint(self, painter, option, index):
        table = self.parent()
        if table.compact:
            return super().paint(painter, option, index)
        paper = index.model().rows[index.row()]
        if PaperTableModel.is_searchable(paper):
            text, ink, background = "可检索", "#096b62", "#dff2ee"
        elif paper.get("pdf_status") == "available":
            text, ink, background = "仅 PDF", "#405f7d", "#e8eff7"
        else:
            text, ink, background = "↓ 获取全文", "#935a15", "#fff3dd"
        painter.save()
        if option.state & QtWidgets.QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, QtGui.QColor("#dff2ee"))
        painter.setPen(QtGui.QColor("#dce4e9"))
        painter.drawLine(option.rect.bottomLeft(), option.rect.bottomRight())
        badge = QtCore.QRect(option.rect)
        badge.setWidth(min(badge.width(), 76))
        badge.setHeight(24)
        badge.moveCenter(option.rect.center())
        if background:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor(background))
            painter.drawRoundedRect(badge, 5, 5)
        painter.setPen(QtGui.QColor(ink))
        font = QtGui.QFont(option.font)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(badge, QtCore.Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class PaperTable(QtWidgets.QTableView):
    """The list itself. Two signals: a row was clicked (look at this paper) and the
    check box of a row was clicked (tick it - with Shift: the whole range)."""

    clicked_paper = QtCore.Signal(int)
    ticked = QtCore.Signal(int, bool)           # (paper id, shift held?)
    acquire_paper = QtCore.Signal(int)

    #: the narrow columns: fixed
    WIDTHS = {PaperTableModel.COL_CHECK: 30, PaperTableModel.COL_PDF: 38,
              PaperTableModel.COL_MD: 38, PaperTableModel.COL_YEAR: 58}
    #: the text columns share whatever is left in these proportions (标题 gets the lion's share),
    #: at any window width - Qt's own Stretch mode would split it four ways equally
    FLEX = {PaperTableModel.COL_TITLE: 270, PaperTableModel.COL_AUTHOR: 110,
            PaperTableModel.COL_JOURNAL: 125, PaperTableModel.COL_DOI: 150}

    def __init__(self, model: PaperTableModel, parent=None) -> None:
        super().__init__(parent)
        self.model_ = model
        self.setModel(model)
        self.setObjectName("library-table")
        self.compact = True
        self._title_delegate = PaperRowDelegate(self)
        self.setItemDelegateForColumn(PaperTableModel.COL_CHECK, SelectionDelegate(self))
        self.setItemDelegateForColumn(PaperTableModel.COL_PDF, BodyStatusDelegate(self))
        self.header = CheckHeader(QtCore.Qt.Orientation.Horizontal, self)
        self.setHorizontalHeader(self.header)
        self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.setShowGrid(False)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollPerPixel)
        self.setWordWrap(False)
        self.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(48)
        hh = self.horizontalHeader()
        hh.setSectionsClickable(False)          # no column-select; the check box handles its own clicks
        hh.setHighlightSections(False)
        hh.setStretchLastSection(False)
        hh.setMinimumSectionSize(24)
        for col, width in self.WIDTHS.items():
            self.setColumnWidth(col, width)
        self._spread_at: int | None = None
        self._vp = self.viewport()               # kept: no C++ call from the filter while it is dying
        self._vp.installEventFilter(self)
        self.set_compact(False)

    def set_compact(self, compact: bool) -> None:
        self.compact = compact
        model = PaperTableModel
        for col in (model.COL_MD, model.COL_AUTHOR, model.COL_YEAR, model.COL_JOURNAL, model.COL_DOI):
            self.setColumnHidden(col, not compact)
        status = self.header.visualIndex(model.COL_PDF)
        self.header.moveSection(status, 1 if compact else self.header.count() - 1)
        self.header.setVisible(compact)
        self.verticalHeader().setDefaultSectionSize(34 if compact else 64)
        self.setItemDelegateForColumn(model.COL_TITLE, None if compact else self._title_delegate)
        for col, width in self.WIDTHS.items():
            if not self.isColumnHidden(col):
                self.setColumnWidth(col, width)
        self.spread_columns(force=True)

    def spread_columns(self, force: bool = False, width: int | None = None) -> None:
        """Give the text columns their share of the viewport's width, to the pixel: the shares
        are whole pixels whose sum is exactly that width, so no horizontal scroll bar ever
        appears. Runs when the VIEWPORT's width changes (eventFilter) - not on every repaint, and
        not from the table's own resize event: on the real desktop at 150 % the splitter's last
        layout pass left the viewport 63 px narrower than it was when that event was delivered
        (2026-12-08) - sized for the old width, the columns ran past the edge. A width dragged
        by hand is left alone until the viewport changes."""
        if width is None:
            width = self.viewport().width()
        if not force and width == self._spread_at:
            return
        self._spread_at = width
        if not self.compact:
            self.setColumnWidth(PaperTableModel.COL_CHECK, 44)
            self.setColumnWidth(PaperTableModel.COL_PDF, 100)
            self.setColumnWidth(PaperTableModel.COL_TITLE, max(24, width - 144))
            return
        room = max(0, width - sum(self.WIDTHS.values()))
        total = sum(self.FLEX.values())
        shares = [room * weight // total for weight in self.FLEX.values()]
        for i in range(room - sum(shares)):        # what the integer division left over: one each
            shares[i] += 1
        for col, share in zip(self.FLEX, shares):
            self.setColumnWidth(col, max(40, share))

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 (Qt name)
        if (event.type() == QtCore.QEvent.Type.Resize and watched is self._vp
                and self._spread_at is not None):
            self.spread_columns(width=event.size().width())
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        keys = QtCore.Qt.Key
        key = event.key()
        current = self.currentIndex()
        if current.isValid() and key in (keys.Key_Space, keys.Key_Enter, keys.Key_Return):
            pid = self.model_.id_at(current.row())
            if key == keys.Key_Space:
                if not event.isAutoRepeat():
                    self.ticked.emit(pid, bool(event.modifiers() & QtCore.Qt.ShiftModifier))
            else:
                self.clicked_paper.emit(pid)
            event.accept()
            return
        super().keyPressEvent(event)
        if key in (keys.Key_Up, keys.Key_Down, keys.Key_Home, keys.Key_End,
                   keys.Key_PageUp, keys.Key_PageDown):
            target = self.currentIndex()
            if target.isValid() and self.model_.id_at(target.row()) != self.model_.selected:
                self.clicked_paper.emit(self.model_.id_at(target.row()))

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        index = self.indexAt(event.position().toPoint())
        # A tick or a context menu must not move the highlight away from
        # the paper being edited in the detail pane.
        if index.isValid() and (event.button() == QtCore.Qt.MouseButton.RightButton
                                or index.column() == PaperTableModel.COL_CHECK):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        # position() is in viewport coordinates - the viewport's events are what reach us
        index = self.indexAt(event.position().toPoint())
        if index.isValid() and event.button() == QtCore.Qt.MouseButton.LeftButton:
            pid = self.model_.id_at(index.row())
            if index.column() == PaperTableModel.COL_CHECK:
                shift = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
                self.ticked.emit(pid, shift)
                event.accept()
                return
            elif (not self.compact and index.column() == PaperTableModel.COL_PDF
                  and not PaperTableModel.is_searchable(self.model_.rows[index.row()])
                  and self.model_.rows[index.row()].get("pdf_status") != "available"):
                self.acquire_paper.emit(pid)
            else:
                self.clicked_paper.emit(pid)
        super().mouseReleaseEvent(event)
