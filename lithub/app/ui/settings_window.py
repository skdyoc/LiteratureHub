"""「⚙ 设置」窗口:项目里全部开关都在这里,启用还是禁用由用户决定(与页面的 settings-modal 对等)。

改动先留在窗口里:「应用」= 写入并立即生效,窗口留着;「保存」= 写入并关闭;「取消」/ ✕ /
Esc / 点窗口外面 = 放弃修改(有未应用的修改会先问)。每一项旁边的「恢复默认」只是改窗口里的值,
同样要点应用 / 保存才生效。服务端把它写进 config/config.local.json(先留备份),不用重启。

页面靠一层遮罩挡住背景、并实现「点外面 = 取消」。顶层窗口没有遮罩,这里用一个应用级的
事件过滤器做同样的事:窗口开着时,落在它外面的鼠标按下 / 滚轮 = 「点了外面」(被吞掉,与遮罩相同)。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from .. import paths
from ..api import friendly_error
from ..logic import settings_draft as draft_mod
from ..logic.settings_draft import SettingsDraft, default_text, read_json, read_list, read_number, secret_state_text
from . import theme
from .flow import FlowLayout
from .widgets import Toggle, confirm

_TIP = ("<b>应用</b>= 写入并立即生效,窗口留着 · <b>保存</b>= 写入并关闭 · <b>取消</b>= 放弃修改<br>"
        "写进 config/config.local.json(先自动留一份备份);端口、数据库路径、路径映射这类仍在配置文件里改")


# ---------------------------------------------------------------- the control of one switch

def _control(s: dict) -> QtWidgets.QWidget:
    """The widget that edits this kind of switch."""
    kind = s.get("kind")
    if kind == "bool":
        return Toggle()
    if kind == "choice":
        box = QtWidgets.QComboBox()
        box.setMinimumWidth(240)
        for c in s.get("choices") or []:
            box.addItem(str(c.get("label")), c.get("value"))
        return box
    if kind in ("list", "json"):
        box = QtWidgets.QPlainTextEdit()
        box.setFixedHeight(84)
        box.setPlaceholderText(s.get("placeholder") or ("每行一项" if kind == "list" else ""))
        if kind == "json":
            font = QtGui.QFont("Consolas")
            font.setStyleHint(QtGui.QFont.StyleHint.Monospace)
            font.setPointSize(10)
            box.setFont(font)
        return box
    edit = QtWidgets.QLineEdit()
    if kind in ("int", "float"):
        low = float(s.get("min") if s.get("min") is not None else -1e12)
        high = float(s.get("max") if s.get("max") is not None else 1e12)
        validator = QtGui.QDoubleValidator(low, high, 0 if kind == "int" else 6)
        validator.setNotation(QtGui.QDoubleValidator.Notation.StandardNotation)
        edit.setValidator(validator)
        edit.setMaximumWidth(140)
        if s.get("step") is not None:
            edit.setToolTip(f"步长 {s.get('step')}")
    elif kind == "secret":
        edit.setPlaceholderText("已保存,输入新值即可覆盖" if s.get("set") else "在这里输入")
        edit.setMaximumWidth(340)
    elif kind == "str":
        edit.setPlaceholderText(s.get("placeholder") or "")
        edit.setMaximumWidth(340)
    return edit


class SettingsRow(QtWidgets.QWidget):
    """One switch: label, tags (默认 / 链路 / 来历 / 已修改 / 需重启 / 未应用), hint, control, 恢复默认.

    ``edited(key)`` when the control changes; ``ask_reset(key)`` when 恢复默认 is pressed.
    The window reads / writes the value through ``read()`` / ``write()``."""

    edited = QtCore.Signal(str)
    ask_reset = QtCore.Signal(str)

    def __init__(self, s: dict) -> None:
        super().__init__()
        self.s = s
        self.key = s["key"]
        kind = s.get("kind")
        secret = kind == "secret"
        area = kind in ("list", "json")
        self._sig = None
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(5)
        main = QtWidgets.QHBoxLayout()
        main.setSpacing(14)
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(4)
        name = QtWidgets.QLabel(s.get("label") or "")
        name.setWordWrap(True)
        font = QtGui.QFont(name.font())
        font.setBold(True)
        name.setFont(font)
        text.addWidget(name)
        self.tags = FlowLayout()
        text.addLayout(self.tags)
        self.hint = theme.label(s.get("hint") or "", "hint", wrap=True)
        self.hint.setVisible(bool(s.get("hint")))
        text.addWidget(self.hint)
        self.secret_state = theme.label("", "hint", wrap=True)
        self.secret_state.setVisible(secret)
        text.addWidget(self.secret_state)
        self.err = theme.label("", "note", wrap=True)
        self.err.setVisible(False)
        text.addWidget(self.err)
        main.addLayout(text, 1)

        self.control = _control(s)
        self._wire()
        self.b_reset = theme.button("恢复默认",
                                    tip="清除已保存的密钥(点应用 / 保存后才生效)" if secret
                                    else "回到默认值(点应用 / 保存后才生效)")
        self.b_reset.clicked.connect(lambda *_: self.ask_reset.emit(self.key))
        if area:                                  # multi-line: full width, below the description
            outer.addLayout(main)
            outer.addWidget(self.control)
            row = QtWidgets.QHBoxLayout()
            row.addStretch(1)
            row.addWidget(self.b_reset)
            outer.addLayout(row)
        else:
            side = QtWidgets.QVBoxLayout()
            side.setSpacing(6)
            line = QtWidgets.QHBoxLayout()
            line.addWidget(self.control, 0, QtCore.Qt.AlignmentFlag.AlignRight)
            self.state = theme.label("", "hint")
            self.state.setVisible(kind == "bool")
            line.addWidget(self.state)
            line.addStretch(1)
            side.addLayout(line)
            side.addWidget(self.b_reset, 0, QtCore.Qt.AlignmentFlag.AlignRight)
            main.addLayout(side, 0)
            outer.addLayout(main)
        self.build_tags()

    # ---- the widget ↔ value bridge -------------------------------------------
    def _wire(self) -> None:
        w, kind = self.control, self.s.get("kind")
        if kind == "bool":
            self._sig = w.toggled
        elif kind == "choice":
            self._sig = w.currentIndexChanged
        else:
            self._sig = w.textChanged
        self._sig.connect(lambda *_: self.edited.emit(self.key))

    def read(self) -> Any:
        w, kind = self.control, self.s.get("kind")
        if kind == "bool":
            return w.isChecked()
        if kind == "choice":
            return w.currentData()
        if kind in ("int", "float"):
            return read_number(w.text())
        if kind == "list":
            return read_list(w.toPlainText())
        if kind == "json":
            return read_json(w.toPlainText())
        return w.text()

    def write(self, v: Any) -> None:
        """Show a value without counting it as an edit."""
        w, kind = self.control, self.s.get("kind")
        w.blockSignals(True)             # the WIDGET: a signal has no blockSignals of its own
        if kind == "bool":
            w.setChecked(bool(v))
        elif kind == "choice":
            w.setCurrentIndex(max(0, w.findData(v)))
        elif kind in ("int", "float"):
            w.setText("" if v is None else draft_mod._js_number(v))
        elif kind == "list":
            w.setPlainText("\n".join(v or []))
        elif kind == "json":
            w.setPlainText("" if v is None else json.dumps(v, ensure_ascii=False, indent=2))
        else:
            w.setText("" if v is None else str(v))
        w.blockSignals(False)

    # ---- what changes while the user types -----------------------------------
    def build_tags(self) -> None:
        s = self.s
        self.tags.clear()
        if s.get("kind") != "secret":
            lbl = QtWidgets.QLabel(f"默认 <b>{theme.escape(default_text(s))}</b>")
            lbl.setObjectName("tag-default")
            lbl.setToolTip("默认值(「恢复默认」回到这里)。完整内容:"
                           + json.dumps(s.get("default"), ensure_ascii=False))
            self.tags.addWidget(lbl)
        if not s.get("built_in", True) and s.get("chain"):
            self.tags.addWidget(theme.tag(s["chain"], tip="声明这个开关的链路"))
        if s.get("origin"):
            self.tags.addWidget(theme.tag(s["origin"],
                                          tip="这个默认值的来历:保持原有行为,还是新加的、默认关"))
        if s.get("explicit"):
            self.tags.addWidget(theme.tag("已配置" if s.get("kind") == "secret" else "已修改", "explicit",
                                          tip="密钥文件里已有内容" if s.get("kind") == "secret"
                                          else "config/config.local.json 里写着一个与默认不同的值"))
        if s.get("restart"):
            self.tags.addWidget(theme.tag("需重启", "restart", tip="改了要重启服务才生效"))
        self.tag_pending = theme.tag("未应用", "pending",
                                     tip="在窗口里改了,还没应用(点「应用」或「保存」才生效)")
        self.tag_pending.setVisible(False)
        self.tags.addWidget(self.tag_pending)

    def refresh(self, v: Any, pending: bool, can_reset: bool, err: str = "") -> None:
        """Only this row's moving parts - a rebuild would interrupt typing."""
        s = self.s
        if s.get("kind") == "bool":
            self.state.setText("开" if v else "关")
        if s.get("kind") == "secret":
            self.secret_state.setText(secret_state_text(s, v))
        self.tag_pending.setVisible(pending)
        self.b_reset.setVisible(can_reset)
        self.err.setText(err or "")
        self.err.setVisible(bool(err))


# ---------------------------------------------------------------- outside click = the page's backdrop

class _OutsideGuard(QtCore.QObject):
    """While the settings window is open, a mouse press / wheel outside it counts as
    「点了外面」and is swallowed - exactly what the page's backdrop did. The window's own
    pop-ups and message boxes count as inside (their Qt parent chain leads back to it)."""

    def __init__(self, dialog, on_outside: Callable[[], None]) -> None:
        super().__init__(dialog)
        self.dialog = dialog
        self.on_outside = on_outside

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() not in (QtCore.QEvent.Type.MouseButtonPress,
                                QtCore.QEvent.Type.MouseButtonDblClick,
                                QtCore.QEvent.Type.Wheel):
            return False
        w = obj if isinstance(obj, QtWidgets.QWidget) else None
        if w is None:
            return False
        x = w
        while x is not None and x is not self.dialog:
            x = x.parentWidget()
        if x is self.dialog:
            return False
        self.on_outside()
        return True


# ---------------------------------------------------------------- the window

class SettingsWindow(QtWidgets.QDialog):
    applied = QtCore.Signal(list)                 # the keys that were written

    def __init__(self, win, parent=None) -> None:
        super().__init__(parent if parent is not None else win)
        self.win = win
        self.api = win.api
        self.draft = SettingsDraft()
        self.group: str | None = None
        self.busy = False
        self.errors: dict[str, str] = {}
        self.rows: dict[str, SettingsRow] = {}
        self._force_close = False
        self.setWindowTitle("设置")
        self.resize(1000, 700)
        self.setModal(False)
        self.guard = _OutsideGuard(self, lambda: self.st_close(False))

        lay = QtWidgets.QVBoxLayout(self)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(theme.label("设置", "title"))
        self.dirty = theme.label("● 有未保存的修改", "note")
        self.dirty.setVisible(False)
        head.addWidget(self.dirty)
        head.addStretch(1)
        head.addWidget(theme.tool_button("✕", "关闭(没点应用 / 保存的修改不会生效)",
                                         lambda: self.st_close(False)))
        lay.addLayout(head)
        body = QtWidgets.QHBoxLayout()
        self.nav = QtWidgets.QListWidget()
        self.nav.setFixedWidth(210)
        self.nav.currentRowChanged.connect(self._pick_group)
        body.addWidget(self.nav)
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.content = QtWidgets.QWidget()
        self.content_lay = QtWidgets.QVBoxLayout(self.content)
        self.content_lay.setContentsMargins(12, 0, 8, 0)
        self.content_lay.setSpacing(0)
        self.content_lay.addStretch(1)
        self.scroll.setWidget(self.content)
        body.addWidget(self.scroll, 1)
        lay.addLayout(body, 1)
        foot = QtWidgets.QHBoxLayout()
        foot.addWidget(theme.label(_TIP, "hint", wrap=True), 1)
        self.b_cancel = theme.button("取消", slot=lambda: self.st_close(False))
        self.b_apply = theme.button("应用", tip="写入并立即生效,窗口不关,可以继续改",
                                    slot=lambda: self.st_apply(False))
        self.b_save = theme.button("保存", "primary", tip="写入并关闭窗口", slot=lambda: self.st_apply(True))
        for b in (self.b_cancel, self.b_apply, self.b_save):
            foot.addWidget(b)
        lay.addLayout(foot)

    # ---- open / close ----------------------------------------------------------
    def pop_up(self, group: str | None = None) -> None:
        def job() -> dict:
            return self.api.get(paths.SETTINGS)

        def done(data: dict) -> None:
            self.draft = SettingsDraft(data)
            self.errors = {}
            self.busy = False
            self.group = self.draft.pick_group(group)
            self.render()
            # 先装过滤器再显示:hideEvent() 负责摘掉它,两者成对
            QtWidgets.QApplication.instance().removeEventFilter(self.guard)
            QtWidgets.QApplication.instance().installEventFilter(self.guard)
            self.show()
            self.raise_()
            self.activateWindow()

        def fail(e: Exception) -> None:
            self.win.toast(friendly_error(e, "读取设置"), True)
        self.win.run("读取设置", job, done=done, fail=fail)

    def st_close(self, force: bool) -> None:
        if not force and self.draft.changed():
            if not confirm(self, "有还没应用的修改,确定放弃吗?"):
                return
        self._force_close = True
        self.hide()
        self._force_close = False

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._force_close and self.draft.changed() and not confirm(self, "有还没应用的修改,确定放弃吗?"):
            event.ignore()
            return
        QtWidgets.QApplication.instance().removeEventFilter(self.guard)
        super().closeEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        # 取消 / 保存 / ✕ / Esc 走的是 hide():「点窗口外面 = 取消」的过滤器必须在这里摘掉,
        # 否则窗口藏了它还留着——之后主窗口上的每一次鼠标按下都会被它当成「点了外面」吞掉
        QtWidgets.QApplication.instance().removeEventFilter(self.guard)
        super().hideEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == QtCore.Qt.Key.Key_Escape:
            self.st_close(False)             # Esc = 取消 (the CDP panel is a dock, not a modal, here)
            event.accept()
            return
        super().keyPressEvent(event)

    # ---- rendering -------------------------------------------------------------
    def render(self) -> None:
        self.nav.blockSignals(True)
        self.nav.clear()
        for name, text in self._nav_texts():
            self.nav.addItem(text)
        names = [g["name"] for g in self.draft.groups]
        self.nav.setCurrentRow(names.index(self.group) if self.group in names else 0)
        self.nav.blockSignals(False)
        self.render_content()
        self.refresh_foot()

    def _nav_texts(self) -> list[tuple[str, str]]:
        changed = set(self.draft.changed())
        out = []
        for g in self.draft.groups:
            n = self.draft.dirty_count(g, changed)
            out.append((g["name"], g["name"] + (f"   ({n})" if n else "")))
        return out

    def render_content(self) -> None:
        while self.content_lay.count() > 1:
            item = self.content_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        self.rows = {}
        for e in self.draft.data.get("errors") or []:
            self._add(theme.label("有开关没加载出来(其余不受影响):"
                                  f"{e.get('file')} — {e.get('error')}", "note", wrap=True))
        g = next((x for x in self.draft.groups if x["name"] == self.group), {"switches": []})
        self._add(theme.label(g.get("name") or "设置", "title"))
        for s in g.get("switches") or []:
            row = SettingsRow(s)
            row.write(self.draft.val(s["key"]))
            row.edited.connect(self._edited)
            row.ask_reset.connect(self._reset_key)
            row.refresh(*self._row_state(s["key"]))
            line = QtWidgets.QFrame()
            line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
            line.setStyleSheet(f"color:{theme.LINE};")
            self._add(row)
            self._add(line)
            self.rows[s["key"]] = row

    def _add(self, widget: QtWidgets.QWidget) -> None:
        self.content_lay.insertWidget(self.content_lay.count() - 1, widget)

    def _pick_group(self, row: int) -> None:
        if 0 <= row < len(self.draft.groups):
            self.group = self.draft.groups[row]["name"]
            self.render_content()              # the left list is not rebuilt: highlight stays put

    def _row_state(self, key: str) -> tuple[Any, bool, bool, str]:
        s = self.draft.by_key[key]
        v = self.draft.val(key)
        pending = not draft_mod.st_same(v, self.draft.orig.get(key))
        return v, pending, self.draft.can_reset(s, v), self.errors.get(key, "")

    # ---- editing (never a full repaint: that would interrupt typing) -------------
    def _edited(self, key: str) -> None:
        self.draft.set_from_control(key, self.rows[key].read())
        self.errors.pop(key, None)
        self.rows[key].refresh(*self._row_state(key))
        self._refresh_nav_and_foot()

    def _reset_key(self, key: str) -> None:
        self.draft.reset_key(key)
        self.errors.pop(key, None)
        self.rows[key].write(self.draft.val(key))
        self.rows[key].refresh(*self._row_state(key))
        self._refresh_nav_and_foot()

    def _refresh_nav_and_foot(self) -> None:
        self.nav.blockSignals(True)
        for i, (_name, text) in enumerate(self._nav_texts()):
            item = self.nav.item(i)
            if item is not None:
                item.setText(text)
        self.nav.blockSignals(False)
        self.refresh_foot()

    def refresh_foot(self) -> None:
        dirty = bool(self.draft.changed())
        self.dirty.setVisible(dirty)
        self.b_apply.setEnabled(dirty and not self.busy)
        self.b_save.setEnabled(dirty and not self.busy)

    # ---- apply / save ------------------------------------------------------------
    def st_apply(self, close_after: bool) -> None:
        keys = self.draft.changed()
        if not keys:
            if close_after:
                self.st_close(True)
            return
        values = self.draft.pending_values()
        self.busy = True
        self.refresh_foot()

        def job() -> dict:
            return self.api.post(paths.SETTINGS, {"values": values})

        def done(r: dict) -> None:
            self.busy = False
            # rejected = {键: 原因}:没通过检查的项(此时一项都没有写入);errors 是加载错误,另算。
            # 服务端回的是最新全貌:以它为准重设基线。没保存成功时(一项都没写入),用户正在
            # 编辑的值全部留着——不能因为一项填错就把其余改过的也弹回去
            errs = r.get("rejected") or {}
            keep = dict(self.draft.draft)
            self.draft.adopt(r)
            if errs:
                self.draft.keep_after_failure(keep)
            self.errors = errs
            if errs:
                self.win.toast(f"有 {len(errs)} 项没有通过检查,这一次一项都没有写入(原因标在对应项下面)", True)
                self.render()
                return
            self.win.toast("设置已保存并生效" if close_after else f"已应用 {len(keys)} 项,立即生效")
            self.applied.emit(list(keys))
            if close_after:
                self.st_close(True)
            else:
                self.render()

        def fail(e: Exception) -> None:
            self.busy = False
            self.win.toast(friendly_error(e, "保存设置"), True)
            self.refresh_foot()
        self.win.run("保存设置", job, done=done, fail=fail)
