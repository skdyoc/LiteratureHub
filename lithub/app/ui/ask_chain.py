"""「每次发起前先问我」的弹窗:这次先走哪条链路(与页面的 askChainDialog 相同)。

下面带几个最常用的下载开关(各链路声明了 quick 的那些):在这里改了,点「开始」才保存进「设置」,
点取消不保存;其余开关走「更多选项…」(同一个设置窗口)。基准值(``base``)与用户拨过的
(``touched``)分开记:从「更多选项…」的设置窗口应用之后会重读设置,基准变了,但用户拨过的
既不能被冲掉,也仍然要提交。
"""
from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from .. import paths
from ..api import friendly_error
from . import theme
from .flow import FlowLayout


class AskChainDialog(QtWidgets.QDialog):
    def __init__(self, win, count: int) -> None:
        super().__init__(win)
        self.win = win
        self.api = win.api
        self.result: dict | None = None
        self.quick: list[dict] = []
        self.touched: dict[str, bool] = {}
        self.radios: dict[str, QtWidgets.QRadioButton] = {}
        self.setWindowTitle("获取全文")
        self.setModal(True)
        self.setMinimumWidth(640)
        lay = QtWidgets.QVBoxLayout(self)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(theme.label(f"获取全文(共 {count} 篇):先走哪条链路?", "title", wrap=True), 1)
        head.addWidget(theme.tool_button("✕", "取消", self.reject))
        lay.addLayout(head)

        cur = win.chain
        # several radio buttons, each in its own row: only a button group makes them exclusive
        self._group = QtWidgets.QButtonGroup(self)
        self._group.setExclusive(True)
        for c in win.chains:
            lay.addWidget(self._chain_row(c, c.get("name") == cur))
        self.fallback = QtWidgets.QCheckBox("这条失败后自动换下一条")
        self.fallback.setChecked(win.chain_fallback_checked())
        lay.addWidget(self.fallback)

        box = QtWidgets.QFrame()
        box.setObjectName("card")
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(10, 8, 10, 10)
        hrow = QtWidgets.QHBoxLayout()
        hrow.addWidget(theme.label("下载选项", "group-title"))
        hrow.addWidget(theme.label("(在这里改的,点「开始」才保存到设置)", "hint"), 1)
        self.b_more = theme.tool_button("更多选项…", "打开设置窗口,改其余的下载开关"
                                        "(Sci-Hub 的超时与重试、代理与 VPN、镜像列表…)",
                                        lambda: self.win.open_settings("多源下载", parent=self,
                                                                       on_applied=lambda _keys: self.load_quick()))
        hrow.addWidget(self.b_more)
        v.addLayout(hrow)
        self.quick_flow = FlowLayout()
        v.addLayout(self.quick_flow)
        self.quick_note = theme.label("正在读取…", "hint", wrap=True)
        v.addWidget(self.quick_note)
        lay.addWidget(box)

        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        self.b_ok = theme.button("开始", "primary", slot=self.ok)
        foot.addWidget(theme.button("取消", slot=self.reject))
        foot.addWidget(self.b_ok)
        lay.addLayout(foot)
        self.load_quick()

    def _chain_row(self, c: dict, checked: bool) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(w)
        h.setContentsMargins(6, 6, 6, 6)
        radio = QtWidgets.QRadioButton()
        radio.setChecked(checked)
        self._group.addButton(radio)
        self.radios[c["name"]] = radio
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(2)
        line = QtWidgets.QHBoxLayout()
        name = theme.label(c.get("label") or "")
        font = name.font()
        font.setBold(True)
        name.setFont(font)
        line.addWidget(name)
        if not c.get("built_in"):
            line.addWidget(theme.tag("热插拔", tip="extensions/acquire/ 里的热插拔链路"))
        line.addStretch(1)
        col.addLayout(line)
        if c.get("summary"):
            col.addWidget(theme.label(c["summary"], "hint", wrap=True))
        if not c.get("configured"):
            col.addWidget(theme.label(f"未配置:{c.get('note') or ''}", "note", wrap=True))
        elif c.get("note"):
            col.addWidget(theme.label(c["note"], "hint", wrap=True))
        h.addWidget(radio, 0, QtCore.Qt.AlignmentFlag.AlignTop)
        h.addLayout(col, 1)
        return w

    # ---- the quick switches -----------------------------------------------------
    def load_quick(self) -> None:
        def job() -> dict:
            return self.api.get(paths.SETTINGS)

        def done(d: dict) -> None:
            seen: set[str] = set()
            self.quick = []
            for g in d.get("groups") or []:
                for s in g.get("switches") or []:
                    if s.get("quick") and s.get("kind") == "bool" and s["key"] not in seen:
                        seen.add(s["key"])
                        self.quick.append({"key": s["key"], "label": s.get("label") or s["key"],
                                           "base": bool(s.get("value"))})
            # 基准变了(设置窗口里应用过):拨的值已经与新基准一致的,就不算拨过了;
            # 其余的保留——从「更多选项…」回来,不能让用户刚才拨的白拨
            for k in list(self.touched):
                q = next((x for x in self.quick if x["key"] == k), None)
                if q is None or q["base"] == self.touched[k]:
                    del self.touched[k]
            self.render_quick()

        def fail(_e: Exception) -> None:
            self.quick_note.setText("下载选项读取失败(不影响获取全文)")
            self.quick_flow.clear()
        self.win.run("读取下载选项", job, done=done, fail=fail)

    def render_quick(self) -> None:
        self.quick_flow.clear()
        if not self.quick:
            self.quick_note.setText("没有可调的下载选项")
            return
        self.quick_note.setText("")
        for q in self.quick:
            box = QtWidgets.QCheckBox(q["label"])
            box.setChecked(self.touched.get(q["key"], q["base"]))

            def tick(state, _q=q, _b=box) -> None:
                on = state == QtCore.Qt.CheckState.Checked.value
                if on == _q["base"]:
                    self.touched.pop(_q["key"], None)
                else:
                    self.touched[_q["key"]] = on
            box.stateChanged.connect(tick)
            self.quick_flow.addWidget(box)

    # ---- the two exits ------------------------------------------------------------
    def ok(self) -> None:
        keys = {q["key"] for q in self.quick}
        changed = {k: v for k, v in self.touched.items() if k in keys}     # 只提交在这个弹窗里拨过的
        if not changed:
            self._finish()
            return
        self.b_ok.setEnabled(False)

        def job() -> dict:
            return self.api.post(paths.SETTINGS, {"values": changed})

        def done(r: dict) -> None:
            errs = list((r.get("rejected") or {}).values())
            if errs:
                self.win.toast("下载选项没有保存起来: " + "; ".join(errs), True)
                self.b_ok.setEnabled(True)
                return
            self.touched.clear()
            self.win.settings_applied(list(changed))        # the page's lh:settings event
            self._finish()

        def fail(e: Exception) -> None:
            self.win.toast(friendly_error(e, "保存下载选项"), True)
            self.b_ok.setEnabled(True)
        self.win.run("保存下载选项", job, done=done, fail=fail)

    def _finish(self) -> None:
        # 开关可能改变某条链路「是否已配置」,链路列表按最新的算
        self.win.load_chains(keep=True, then=self._close_with_result)

    def _close_with_result(self) -> None:
        picked = next((name for name, radio in self.radios.items() if radio.isChecked()), None)
        self.result = {"chain": picked or self.win.chain, "fallback": bool(self.fallback.isChecked())}
        self.accept()


def ask(win, count: int) -> dict | None:
    """Ask on the GUI thread (call through ui_call from an orchestration):
    -> {chain, fallback}, or None when cancelled."""
    dlg = AskChainDialog(win, count)
    dlg.exec()
    settings = getattr(win, "_settings_win", None)
    if settings is not None and settings.parentWidget() is dlg:
        # 「更多选项…」把设置窗口开在了这个弹窗上面。弹窗要走了:先把设置窗口还给主窗口,
        # 否则它会跟着自己的 parent 一起被销毁,而主窗口手里还留着对它的引用
        settings.hide()
        settings.setParent(win)
        settings.setWindowFlags(QtCore.Qt.WindowType.Dialog)
    dlg.deleteLater()
    return dlg.result
