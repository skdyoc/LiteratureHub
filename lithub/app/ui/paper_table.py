"""列表(中栏):文献表格。列与页面的 ``#papers`` 相同——复选框 / PDF / MD / 标题 / 第一作者 / 年份 / 期刊 / DOI。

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
            return str(row.get("title") or basename(row.get("folder")) if col == self.COL_TITLE
                       else row.get("doi") or "")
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


class PaperTable(QtWidgets.QTableView):
    """The list itself. Two signals: a row was clicked (look at this paper) and the
    check box of a row was clicked (tick it - with Shift: the whole range)."""

    clicked_paper = QtCore.Signal(int)
    ticked = QtCore.Signal(int, bool)           # (paper id, shift held?)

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
        self.header = CheckHeader(QtCore.Qt.Orientation.Horizontal, self)
        self.setHorizontalHeader(self.header)
        self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(28)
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

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        # position() is in viewport coordinates - the viewport's events are what reach us
        index = self.indexAt(event.position().toPoint())
        if index.isValid() and event.button() == QtCore.Qt.MouseButton.LeftButton:
            pid = self.model_.id_at(index.row())
            if index.column() == PaperTableModel.COL_CHECK:
                shift = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
                self.ticked.emit(pid, shift)
            else:
                self.clicked_paper.emit(pid)
        super().mouseReleaseEvent(event)
