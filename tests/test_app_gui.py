"""桌面 app 窗口(Qt 离屏模式,不开真窗口)。

后端就是 ``client`` fixture 的临时库:HTTP 客户端注入一个同步的 ASGI 传输层——不开端口、不联网、
不碰真实的库。页面上的每一条主流程在这里走一遍:启动、列表、详情、搜索、勾选、分组、导入、设置窗口、
发起前询问、获取编排、CDP 任务面板、进度窗、内置 PDF 阅读、关窗口。

涉及远程服务的按钮(补全、Scopus、AI、获取链路)要么走到后端「未配置」的那一步就停(不联网),
要么换成按路径应答的假服务(``FakeApi``)——**测试不向 Crossref / OpenAlex / Elsevier / Sci-Hub / MinerU
发任何请求**。

设 ``LITHUB_SHOTS=<目录>`` 时每个用例把界面存成 PNG(离屏环境会加载系统字体,便于人眼检查)。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")     # must come before PySide6 creates anything

from lithub.app import qtsetup  # noqa: E402

qtsetup.ensure()

from PySide6 import QtCore, QtTest, QtGui, QtWidgets  # noqa: E402

from lithub.app import paths  # noqa: E402
from lithub.app.api import ApiError  # noqa: E402
from lithub.app.logic import chains as chain_logic  # noqa: E402
from lithub.app.ui import ask_chain, store as store_mod, widgets  # noqa: E402
from lithub.app.ui.main_window import MainWindow  # noqa: E402
from lithub.app.ui.paper_table import PaperTableModel  # noqa: E402
from lithub.app.ui.settings_window import SettingsWindow  # noqa: E402

_SHOTS = os.environ.get("LITHUB_SHOTS")
_FONTS_LOADED = False
_THEME_APPLIED = False


def _look_like_the_real_app_once(app) -> None:
    """With LITHUB_SHOTS only: the real palette and style sheet (normally applied once by
    gui.run_app) and a system font - the offscreen platform has none, Chinese would be boxes.
    Both exactly once per process: Qt needs a QApplication first, and re-applying a style sheet
    to every widget that still exists gets slower with each test."""
    global _FONTS_LOADED, _THEME_APPLIED
    if _SHOTS and not _FONTS_LOADED:
        _FONTS_LOADED = True
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        # what a real Windows desktop has: the UI font, and the symbol fonts every ✓ / ⚙ /
        # 📚 of the interface falls back to (the offscreen platform starts with none at all)
        for name in ("msyh.ttc", "msyhbd.ttc", "consola.ttf", "segoeui.ttf", "seguisym.ttf", "seguiemj.ttf"):
            QtGui.QFontDatabase.addApplicationFont(str(fonts / name))
    if _SHOTS and not _THEME_APPLIED:
        _THEME_APPLIED = True
        from lithub.app.ui import theme
        theme.apply(app)


def shot(widget, name: str) -> None:
    if _SHOTS:
        out = Path(_SHOTS)
        out.mkdir(parents=True, exist_ok=True)
        assert widget.grab().save(str(out / f"{name}.png")), name


# ================================================================ the sync ASGI transport

class SyncAsgi(httpx.BaseTransport):
    """A SYNC transport that drives the ASGI app directly (httpx.ASGITransport is async-only:
    it needs an AsyncClient). One blocking portal for the client's lifetime; worker threads
    call it concurrently. **close() must be called** - the portal thread is not a daemon."""

    def __init__(self, app) -> None:
        import anyio
        self.app = app
        self.requests: list[httpx.Request] = []          # what the window asked for, in order
        self._lock = threading.Lock()
        self._portal_cm = anyio.from_thread.start_blocking_portal("asyncio")
        self._portal = self._portal_cm.__enter__()

    def handle_request(self, request: httpx.Request) -> httpx.Response:  # noqa: N802
        body = request.read()
        with self._lock:
            self.requests.append(request)
        url = request.url
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": request.method, "scheme": "http", "path": url.path,
                 "raw_path": url.raw_path.split(b"?", 1)[0],
                 "query_string": url.query if isinstance(url.query, bytes) else url.query.encode("ascii"),
                 "root_path": "", "client": ("testclient", 50000), "server": ("testserver", 80),
                 "headers": [(k.lower(), v) for k, v in request.headers.raw], "extensions": {}}
        status, headers, chunks = self._portal.call(self._serve, scope, body)
        return httpx.Response(status or 500, headers=headers, content=b"".join(chunks), request=request)

    async def _serve(self, scope: dict, body: bytes):
        out = {"status": None, "headers": [], "chunks": []}
        sent = {"body": False}

        async def receive():
            if not sent["body"]:
                sent["body"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                out["status"] = message["status"]
                out["headers"] = [(k.decode("latin-1"), v.decode("latin-1"))
                                  for k, v in message.get("headers", [])]
            elif message["type"] == "http.response.body":
                out["chunks"].append(message.get("body", b""))
        await self.app(scope, receive, send)
        return out["status"], out["headers"], out["chunks"]

    def close(self) -> None:
        self._portal_cm.__exit__(None, None, None)


# ================================================================ pumping & fixtures

def settle(win: MainWindow, timeout: float = 20.0) -> None:
    """Pump events until every background task of this window is finished."""
    app = QtWidgets.QApplication.instance()
    end = time.time() + timeout
    quiet = 0
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)
        quiet = quiet + 1 if not win.tasks.running() else 0
        if quiet > 8:
            return
    raise AssertionError(f"后台任务没有结束: {win.tasks.running()}")


def wait_until(cond, timeout: float = 10.0) -> None:
    """Pump events while a worker is busy, until `cond()` holds (the GUI never freezes)."""
    app = QtWidgets.QApplication.instance()
    end = time.time() + timeout
    while time.time() < end and not cond():
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    assert cond(), "等了太久: 后台没有走到这一步"


@pytest.fixture()
def gui(client, papers_root):
    """A main window over the temporary library - with the synthetic papers imported,
    exactly as a user's first run would leave it (3 papers, 2 with Markdown)."""
    import lithub.main as m
    r = client.post("/api/v1/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200 and len(r.json()["papers"]) == 3, r.text
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    _look_like_the_real_app_once(app)
    transport = SyncAsgi(m.app)
    from lithub.core.bootstrap import current_context
    token = current_context().owner.token("desktop_owner")
    win = MainWindow("http://testserver", owns_service=False, transport=transport,
                     store=store_mod.MemoryKV(), poll_interval=0.01, token=token)
    win._transport = transport
    win.show()
    win.boot()
    settle(win)
    try:
        yield win
    finally:                       # nothing may be left behind, or the test process never exits
        try:
            settle(win)            # (the portal thread below is not a daemon: it HAS to be stopped)
        finally:
            win.closing = True
            from lithub.app.ui import workers
            workers.close_bridge()
            win.close()
            win.deleteLater()               # really gone, with every dialog in it: the next test starts clean
            QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            app.processEvents()
            try:
                win.api.close()
            except Exception:
                pass               # a test may have swapped in a FakeApi
            transport.close()


def _ui_modules() -> list:
    """The UI package and every module under it (each one imports confirm / prompt by name)."""
    import importlib
    import pkgutil
    import lithub.app.ui as ui_pkg
    mods = [ui_pkg]
    for info in pkgutil.walk_packages(ui_pkg.__path__, "lithub.app.ui."):
        mods.append(importlib.import_module(info.name))
    return mods


def _uses(mod, kind: str) -> bool:
    """`mod.<kind>` is still the real dialog - or the guard's blocker, not yet scripted."""
    target = getattr(widgets, kind)
    fn = getattr(mod, kind, None)
    return fn is target or getattr(fn, "_lithub_guard", None) == kind


def _blocker(kind: str):
    def refuse(*_a, **_k):
        raise AssertionError(f"这条用例走到了真的 {kind}():离屏环境下那是一个没人能点的模态框,"
                             "整轮测试会挂在这里。请请求 answers 夹具并写好应答")
    refuse._lithub_guard = kind
    return refuse


@pytest.fixture(autouse=True)
def no_real_dialogs(monkeypatch):
    """No test may reach a REAL confirm() / prompt(): offscreen that is a modal box nobody
    can click, and the run hangs. Request `answers` and script what the「user」answers."""
    for mod in _ui_modules() + [widgets]:
        for kind in ("confirm", "prompt"):
            if _uses(mod, kind):
                monkeypatch.setattr(mod, kind, _blocker(kind))


@pytest.fixture()
def answers(monkeypatch):
    """Scripted answers for every confirm() / prompt() the UI modules imported.
    An empty script answers「取消」/ None - nothing destructive happens by accident."""
    class Script:
        confirm: list[bool] = []
        prompt: list = []
        confirm_log: list[str] = []
        prompt_log: list[str] = []

    script = Script()

    def fake_confirm(parent, text, title="请确认", ok="确定", cancel="取消"):
        script.confirm_log.append(text)
        return script.confirm.pop(0) if script.confirm else False

    def fake_prompt(parent, label, text="", title="请输入"):
        script.prompt_log.append(label)
        return script.prompt.pop(0) if script.prompt else None

    for mod in _ui_modules() + [widgets]:
        if _uses(mod, "confirm"):
            monkeypatch.setattr(mod, "confirm", fake_confirm)
        if _uses(mod, "prompt"):
            monkeypatch.setattr(mod, "prompt", fake_prompt)
    return script


@pytest.fixture()
def toasts(monkeypatch):
    """Everything the window would show as a notice, in order."""
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(MainWindow, "toast", lambda self, msg, is_err=False: seen.append((msg, bool(is_err))))
    return seen


def _ids(win: MainWindow) -> list[int]:
    return [win.model.id_at(i) for i in range(win.model.rowCount())]


def _button(widget, text: str) -> QtWidgets.QAbstractButton:
    return next(b for b in widget.findChildren(QtWidgets.QAbstractButton) if b.text() == text)


def _action(widget, text: str) -> QtGui.QAction:
    return next(action for action in widget.findChildren(QtGui.QAction) if action.text() == text)


def _click_row(win: MainWindow, row: int, col: int, shift: bool = False) -> None:
    """A real mouse click on a table cell (the checkbox column ticks, any other column opens).
    The mouse is over the VIEWPORT: its events are what the table handles."""
    QtTest.QTest.mouseClick(
        win.table.viewport(), QtCore.Qt.MouseButton.LeftButton,
        QtCore.Qt.KeyboardModifier.ShiftModifier if shift else QtCore.Qt.KeyboardModifier.NoModifier,
        pos=win.table.visualRect(win.model.index(row, col)).center())


# ================================================================ boot / list / detail

def test_the_window_boots_against_the_temporary_library(gui):
    win = gui
    assert len(_ids(win)) == 3
    chip = win.stat_chip.text()
    assert chip.startswith("3 篇 / 3 PDF / 2 MD / ") and chip.endswith(" 文件")
    assert not win.chainbar.isVisible() and win.chain_select.count() >= 3
    win.chainbar_action.trigger()
    assert win.chainbar.isVisible()
    win.chainbar_action.trigger()
    assert {c["name"] for c in win.chains} >= {"multisource", "multisource_module", "cdp"}
    assert win.chain == win.chain_default == "multisource" and win.chain_fallback.isChecked()
    assert not win.chain_ask.isChecked()
    # the chain note is all there on the bar itself - it wraps, it is never cut to one line (the page's
    # does the same): on a 1440-wide window the elided version lost exactly「…会自动启动 D:/mihomo」
    note = chain_logic.chain_note(next(c for c in win.chains if c["name"] == win.chain))
    assert note and win.chain_note.wordWrap() and win.chain_note.text() == note
    assert win.chain_select.toolTip()
    assert win.sidebar.c_all.text() == "3" and win.sidebar.c_nomd.text() == "1" and win.sidebar.c_nopdf.text() == "0"
    assert win.list_title.text() == "全部文献" and win.sort == "updated_desc"
    assert win.detail.paper_id is None and not win.empty.isVisible()
    assert win.store.get("lh.acquire.chain") is None                    # nothing remembered yet
    assert "已连接" in win.conn.text()
    assert {b.text() for b in win.findChildren(QtWidgets.QPushButton)} >= {
        "搜索", "在线搜索(Elsevier)", "知识库问答", "设置", "⚙ 下载选项"}
    assert {a.text() for a in win.findChildren(QtGui.QAction)} >= {
        "导入目录…", "导入PDF", "审核队列", "重复处理"}
    shot(win, "01-main")


def test_clicking_a_row_shows_the_paper(gui):
    win = gui
    pid = _ids(win)[0]
    _click_row(win, 0, PaperTableModel.COL_TITLE)         # a real click on the title cell
    settle(win)
    assert win.selected_id == pid == win.detail.paper_id
    d = win.detail
    assert d.f_title.text() == win.model.data(win.model.index(0, PaperTableModel.COL_TITLE))
    assert d.b_pdf.isEnabled() and d.b_download.toolTip().startswith("按顶栏「获取链路」")
    assert d.f_authors.text() == "; ".join(win.api.get(paths.PAPER.format(pid))["authors"])
    assert len(d.values()) == 10 and d.f_keywords.text() == ", ".join(win.api.get(paths.PAPER.format(pid))["keywords"])
    provenance = next(l for l in d.findChildren(QtWidgets.QLabel) if l.text().startswith("字段来源:"))
    assert "(" in provenance.text() and ")" in provenance.text()
    assert not d.md.isVisible()                           # the Markdown preview waits for 预览MD
    assert {b.text() for b in d.findChildren(QtWidgets.QPushButton)} >= {
        "打开PDF", "预览MD", "保存修改", "补全元数据", "智能补齐", "引用 BibTeX", "引用 GB/T 7714",
        "转MD (MinerU)", "获取PDF", "移出库", "AI 摘要", "研究要点", "标签建议", "相似文献 Top5", "问这篇"}
    assert d.tabs.tabText(d.tabs.currentIndex()) == "概览"
    assert not d.f_title.isVisible()
    shot(win, "02-detail")


def test_markdown_preview_shows_the_server_side_html(gui):
    win = gui
    row = next(r for r in win._rows if "catalyst" in (r.get("title") or "").lower())   # the one with an image
    win.select_paper(row["id"])
    settle(win)
    win.detail.load_md()
    settle(win)
    assert win.detail.md.isVisible()
    html = win.detail.md.toHtml().lower()
    assert "introduction" in html and "abstract" in html and "<img" in html
    assert win.detail.md.base == "http://testserver/"    # images resolve against the service
    # the image is fetched through the SAME client (no other channel) - once, then cached
    url = f"http://testserver/api/v1/papers/{row['id']}/images/aaa111.jpg"
    assert [str(r.url) for r in win._transport.requests if "/images/" in str(r.url)] == [url]
    seen = len(win._transport.requests)
    win.detail.md.loadResource(2, QtCore.QUrl(url))      # 2 = QTextDocument.ImageResource
    assert len(win._transport.requests) == seen          # second time: from the cache
    shot(win, "03-markdown")


def test_a_slow_answer_for_a_paper_already_left_is_dropped(gui):
    win = gui
    a, b = _ids(win)[0], _ids(win)[1]
    win.select_paper(a)
    win.select_paper(b)                                  # the user moved on before `a` arrived
    settle(win)
    assert win.detail.paper_id == b and win.model.selected == b


def test_the_navigation_filters_the_list(gui):
    win = gui
    year = next(key for kind, key, _btn in win.sidebar._nav if kind == "year")
    win.sidebar._go("year", year)
    settle(win)
    assert win.filter.group == "year" and win.filter.year == year
    assert win.list_title.text() == f"{year} 年" and win.model.rowCount() >= 1
    assert win.sidebar.btn_all.isChecked() is False
    last = win._transport.requests[-1]
    assert last.url.params["year"] == str(year) and "has_md" not in last.url.params
    win.sidebar._go("nomd", None)
    settle(win)
    assert win.list_title.text() == "无 MD" and win.model.rowCount() == 1
    assert win._transport.requests[-1].url.params["has_md"] == "false"
    win.sidebar._go("nopdf", None)
    settle(win)
    assert win.list_title.text() == "无 PDF" and win.model.rowCount() == 0 and win.empty.isVisible()
    win.sidebar.btn_all.click()
    settle(win)
    assert win.filter.group == "all" and win.model.rowCount() == 3 and win.sidebar.btn_all.isChecked()


def test_sorting_is_done_by_the_service(gui):
    win = gui
    win.sort_box.setCurrentIndex(win.sort_box.findData("title_asc"))
    settle(win)
    assert win.sort == "title_asc" and win._transport.requests[-1].url.params["sort"] == "title_asc"


# ================================================================ search

def test_searching_in_chinese_switches_to_substring_mode(gui):
    win = gui
    seen = win._transport.requests
    win.search.setText("激波")
    win.do_search()
    settle(win)
    params = seen[-1].url.params
    assert params["query"] == "激波" and params["mode"] == "substring"
    win.search.setText("catalyst")
    win.do_search()
    settle(win)
    params = seen[-1].url.params
    assert params["query"] == "catalyst" and "mode" not in params      # word search, as before
    win.clear_search()
    settle(win)
    assert "query" not in seen[-1].url.params and win.search.text() == "" and win.query == ""


# ================================================================ ticking & bulk

def test_ticking_by_mouse_quick_select_select_all_and_shift_range(gui, toasts):
    win = gui
    ids = _ids(win)
    assert not win.bulkbar.isVisible()
    _click_row(win, 0, PaperTableModel.COL_CHECK)        # tick
    assert win.checked == {ids[0]} and win.bulkbar.isVisible() and win.bulk_count.text() == "已选 1"
    _click_row(win, 0, PaperTableModel.COL_CHECK)        # the same box again: untick
    assert win.checked == set() and not win.bulkbar.isVisible()
    _click_row(win, 0, PaperTableModel.COL_CHECK)
    _click_row(win, 2, PaperTableModel.COL_CHECK, shift=True)     # SHIFT: anchor → here
    assert win.checked == set(ids) and win.table.header._checked
    _click_row(win, 1, PaperTableModel.COL_CHECK)        # untick the middle one
    assert win.checked == {ids[0], ids[2]} and not win.table.header._checked
    win.table.set_compact(True)
    QtTest.QTest.mouseClick(win.table.header.viewport(), QtCore.Qt.MouseButton.LeftButton,
                            pos=QtCore.QPoint(15, win.table.header.height() // 2))      # the header's box
    assert win.checked == set(ids)                       # not all were → now all
    QtTest.QTest.mouseClick(win.table.header.viewport(), QtCore.Qt.MouseButton.LeftButton,
                            pos=QtCore.QPoint(15, win.table.header.height() // 2))
    assert win.checked == set() and not win.bulkbar.isVisible()

    win.quick_select("md", "missing")                    # in the CURRENT list only
    no_md = {i for i in ids if next(r for r in win._rows if r["id"] == i)["md_status"] != "available"}
    assert win.checked == no_md and toasts[-1] == (f"已选中当前列表中 {len(no_md)} 篇(MD未收录)", False)
    shot(win, "04-bulkbar")
    _action(win, "PDF已收录").trigger()
    assert win.checked == set(ids)
    _button(win, "取消选择").click()
    assert win.checked == set() and not win.bulkbar.isVisible()
    win.sidebar._go("nomd", None)
    settle(win)
    win.quick_select("pdf", "available")
    assert win.checked == no_md                          # only what this view lists
    win.clear_checked()


def test_bulk_add_and_remove_to_and_from_a_group(gui, client, toasts):
    win = gui
    g = client.post("/api/v1/groups", json={"name": "批量测试", "kind": "manual"}).json()
    win.refresh_groups()
    settle(win)
    ids = _ids(win)
    win.checked = set(ids)
    win.refresh_bulkbar()
    win.bk_group.setCurrentIndex(win.bk_group.findData(g["id"]))
    win.bulk_group("add")
    settle(win)
    assert next(x for x in client.get("/api/v1/groups").json() if x["id"] == g["id"])["count"] == 3
    assert win.sidebar._group_buttons[g["id"]].text() == "批量测试"
    win.bulk_group("remove")
    settle(win)
    assert next(x for x in client.get("/api/v1/groups").json() if x["id"] == g["id"])["count"] == 0
    win.bk_group.setCurrentIndex(0)
    win.bulk_group("add")
    assert toasts[-1] == ("请先在下拉框选择一个分组", False)


def test_bulk_remove_cancel_is_distinct_from_keeping_managed_files(gui, client, monkeypatch, toasts):
    win = gui
    ids = _ids(win)
    win.checked = set(ids)
    win.refresh_bulkbar()
    monkeypatch.setattr(widgets, "confirm_with_option", lambda *_: None)
    win.bulk_remove()
    settle(win)
    assert client.get("/api/v1/stats").json()["papers"] == 3
    assert win.checked == set(ids)
    monkeypatch.setattr(widgets, "confirm_with_option", lambda *_: False)
    win.bulk_remove()
    settle(win)
    assert client.get("/api/v1/stats").json()["papers"] == 0
    assert toasts[-1] == ("已移除 3/3(受管附件删除=false;原文件未动)", False)
    assert win.checked == set() and not win.bulkbar.isVisible() and win.model.rowCount() == 0
    assert win.empty.isVisible()


# ================================================================ groups

def test_groups_new_rename_delete_and_filter(gui, client, answers, monkeypatch):
    win = gui
    answers.prompt += ["风能"]                           # 新建手动分组名称
    win.new_group()
    settle(win)
    g = next(x for x in client.get("/api/v1/groups").json() if x["name"] == "风能")
    assert g["kind"] == "manual"
    from lithub.app.ui.smart_groups import SmartGroupDialog

    def fill(dialog):
        dialog.rows[0].value.setEditText("2025")
        dialog.name.setText("year=2025")
        dialog.save()
        return dialog.result()

    monkeypatch.setattr(SmartGroupDialog, "exec", fill)
    win.new_smart_group()
    settle(win)
    groups = client.get("/api/v1/groups").json()
    smart = next(x for x in groups if x["kind"] == "smart")
    assert smart["name"] == "year=2025" and smart["criteria"] == {"by": "year", "value": 2025}
    assert win.bk_group.findData(g["id"]) >= 0 and win.bk_group.findData(smart["id"]) < 0   # manual only

    row = win.sidebar._group_buttons[g["id"]]
    row.click()                                          # filter by the group…
    settle(win)
    assert win.filter.group_id == g["id"] and win.list_title.text() == "分组:风能"
    assert win.model.rowCount() == 0 and row.isChecked()  # …and nothing is in it yet
    assert win._transport.requests[-1].url.params["group_id"] == str(g["id"])
    row.click()                                          # click again = clear filter
    settle(win)
    assert win.filter.group_id is None and win.model.rowCount() == 3 and not row.isChecked()

    answers.prompt += ["海上风能"]                       # 分组重命名
    win.rename_group(g)
    settle(win)
    assert next(x for x in client.get("/api/v1/groups").json() if x["id"] == g["id"])["name"] == "海上风能"
    assert win.sidebar._group_buttons[g["id"]].text() == "海上风能"
    answers.prompt += [""]                               # an empty name changes nothing
    win.rename_group(g)
    settle(win)
    assert any(x["id"] == g["id"] for x in client.get("/api/v1/groups").json())

    answers.confirm += [False]
    win.delete_group(g)
    settle(win)
    assert any(x["id"] == g["id"] for x in client.get("/api/v1/groups").json())
    win.sidebar._group_buttons[g["id"]].click()         # filter by it, then delete it while it is the active filter
    settle(win)
    answers.confirm += [True]
    win.delete_group(g)
    settle(win)
    assert not any(x["id"] == g["id"] for x in client.get("/api/v1/groups").json())
    assert win.filter.group_id is None and win.list_title.text() == "全部文献" and win.model.rowCount() == 3
    assert g["id"] not in win.sidebar._group_buttons


def test_smart_editor_current_preview_and_presets(gui):
    from lithub.app.ui.smart_groups import SmartGroupDialog
    from lithub.app.logic.filters import Filter
    gui.filter = Filter(group="nopdf", nopdf=True)
    gui.query = "heat"
    dialog = SmartGroupDialog(gui, current=True)
    dialog.show()
    try:
        assert dialog.criteria() == {"match": "all", "rules": [
            {"by": "query", "value": "heat"}, {"by": "has_pdf", "value": False}]}
        dialog.mode.setCurrentIndex(1)
        assert dialog.criteria()["match"] == "any"
        dialog.preview()
        dialog.rows[0].value.setText("changed")
        settle(gui)
        assert not dialog.feedback.text()
        dialog.preset("待补 DOI")
        dialog.preview()
        settle(gui)
        assert "匹配" in dialog.feedback.text()
        for label, key in [("可转 Markdown", "convertible"), ("需复核", "review")]:
            dialog.preset(label)
            assert dialog.criteria() == {"by": key, "value": True}
        dialog.add()
        dialog.save()
        assert "年份" in dialog.feedback.text()
    finally:
        dialog.reject()


def test_an_empty_or_cancelled_group_name_creates_nothing(gui, client, answers, monkeypatch):
    from lithub.app.ui.smart_groups import SmartGroupDialog
    monkeypatch.setattr(SmartGroupDialog, "exec", lambda self: 0)
    win = gui
    win.new_group()
    settle(win)
    assert client.get("/api/v1/groups").json() == []
    win.new_smart_group()
    settle(win)
    assert client.get("/api/v1/groups").json() == []


# ================================================================ detail actions

def test_saving_the_detail_form_marks_the_fields_manual(gui, client, toasts):
    win = gui
    pid = _ids(win)[0]
    win.select_paper(pid)
    settle(win)
    win.detail.f_title.setText("  改过的标题  ")
    win.detail.f_keywords.setText("a, b,, c")
    win.detail.f_year.setText("2001")
    win.detail.f_notes.setPlainText("  一条笔记  ")        # the multi-line box is read too
    win.detail.save()
    settle(win)
    d = client.get(f"/api/v1/papers/{pid}").json()
    assert d["title"] == "改过的标题" and d["keywords"] == ["a", "b", "c"] and d["year"] == 2001
    assert d["notes"] == "一条笔记"
    assert {p["field"]: p["source"] for p in d["provenance"]}["title"] == "manual"
    assert toasts[-1][0].startswith("已保存(仅修改字段标记为 manual,置信度1.0):")
    assert win.model.data(win.model.index(0, PaperTableModel.COL_TITLE)) == "改过的标题"   # the list picked it up


def test_removing_a_tag_and_the_record(gui, client, answers, toasts):
    win = gui
    pid = _ids(win)[0]
    client.post(f"/api/v1/papers/{pid}/tags", json={"name": "待删"})
    win.select_paper(pid)
    settle(win)
    chip = _button(win.detail, "待删 ×")
    chip.click()
    settle(win)
    assert "待删" not in client.get(f"/api/v1/papers/{pid}").json()["tags"]
    assert not any(b.text() == "待删 ×" for b in win.detail.findChildren(QtWidgets.QAbstractButton))
    answers.confirm += [False]
    win.detail.remove_record()
    settle(win)
    assert client.get("/api/v1/stats").json()["papers"] == 3
    answers.confirm += [True]
    win.detail.remove_record()
    settle(win)
    assert client.get("/api/v1/stats").json()["papers"] == 2
    assert toasts[-1] == ("已移出库(文件未动)", False)
    assert win.detail.paper_id is None and win.model.rowCount() == 2


def test_unsaved_draft_belongs_to_one_paper_and_sends_only_changed_fields(gui, monkeypatch):
    win = gui
    first, second = _ids(win)[:2]
    win.select_paper(first)
    settle(win)
    revision = win.detail._revision
    win.detail.f_notes.setPlainText("第一篇的笔记")
    win.select_paper(second)
    settle(win)
    assert win.detail.f_notes.toPlainText() != "第一篇的笔记"
    win.select_paper(first)
    settle(win)
    assert win.detail.f_notes.toPlainText() == "第一篇的笔记"
    sent = []
    patch = win.api.patch

    def record(path, body):
        sent.append((path, body))
        return patch(path, body)

    monkeypatch.setattr(win.api, "patch", record)
    win.detail.save()
    settle(win)
    assert sent == [(paths.PAPER.format(first), {
        "notes": "第一篇的笔记", "expected_revision": revision,
    })]
    assert not win.detail.has_drafts()


def test_paper_scope_clears_detail_and_preserves_draft(answers, gui, client):
    answers.confirm.append(True)
    win = gui
    pid = _ids(win)[0]
    win.select_paper(pid)
    settle(win)
    win.detail.f_notes.setPlainText("离开搜索之前")
    win.select_all(True)
    win.search.setText("暂无这篇论文")
    win.do_search()
    assert not win._rows and not win.checked and win.detail.paper_id is None
    settle(win)
    assert win.empty.isVisible() and not win.retry_list.isVisible()
    assert win.selected_id is None and win.detail.has_drafts()
    win.search.setFocus()
    win.search.selectAll()
    QtTest.QTest.keyClick(win.search, QtCore.Qt.Key.Key_Backspace)
    settle(win)
    assert win.query == "" and len(win._rows) == 3
    win.select_paper(pid)
    settle(win)
    assert win.detail.f_notes.toPlainText() == "离开搜索之前"
    win.detail.save()
    settle(win)
    assert client.patch(paths.PAPER.format(pid), json={"title": "海上风机仿真"}).is_success
    win.search.setText("风机")
    win.do_search()
    settle(win)
    assert _ids(win) == [pid] and "风机" in win._rows[0]["snippet"]
    win.reset_query.click()
    settle(win)
    assert win.query == "" and len(win._rows) == 3


def test_failed_list_has_retry_and_ignores_late_error(gui, monkeypatch):
    win = gui
    captured = []
    with monkeypatch.context() as m:
        m.setattr(win, "run", lambda *a, **kw: captured.append(kw))
        win.load_papers()
        win.search.setText("catalyst")
        win.do_search()
        captured[1]["fail"](ApiError("offline", None))
        assert win.retry_list.isVisible() and not win._rows
        assert "失败" in win.empty.text()
    win.retry_list.click()
    settle(win)
    ids = _ids(win)
    assert ids and not win.retry_list.isVisible()
    captured[0]["fail"](ApiError("late", None))
    assert _ids(win) == ids and not win.retry_list.isVisible()


def test_keyboard_moves_detail_and_space_toggles_current_row(gui):
    win = gui
    first, second = _ids(win)[:2]
    _click_row(win, 0, PaperTableModel.COL_TITLE)
    settle(win)
    QtTest.QTest.keyClick(win.table, QtCore.Qt.Key.Key_Down)
    settle(win)
    assert win.selected_id == win.detail.paper_id == second
    QtTest.QTest.keyClick(win.table, QtCore.Qt.Key.Key_Space)
    assert win.checked == {second}
    QtTest.QTest.keyClick(win.table, QtCore.Qt.Key.Key_Up)
    settle(win)
    assert win.detail.paper_id == first and win.checked == {second}


def test_workspace_resizes_and_keeps_pane_choice(gui):
    win = gui
    win.resize(1360, 810)
    settle(win)
    assert win.sidebar.isVisible() and win.detail.isVisible()
    win.sidebar_button.click()
    assert not win.sidebar.isVisible()
    win.select_all(True)
    win.resize(820, 640)
    settle(win)
    assert win.width() == 820 and win.bulkbar.isVisible()
    win.list_count.setText("668 篇")
    QtWidgets.QApplication.processEvents()
    assert not win.list_count.isVisible()
    assert not win.quick_button.geometry().intersects(win.sort_box.geometry())
    assert not win.sort_box.geometry().intersects(win.view_toggle.geometry())
    assert win.bulk_layout.direction() == QtWidgets.QBoxLayout.TopToBottom
    assert win.detail.isVisible() and not win.sidebar.isVisible()
    win.sidebar_button.click()
    assert win.sidebar.isVisible() and not win.detail.isVisible()
    win.sidebar.btn_nomd.click()
    settle(win)
    assert not win.sidebar.isVisible() and win.detail.isVisible()
    win.resize(1360, 810)
    settle(win)
    assert not win.sidebar.isVisible() and win.detail.isVisible()
    assert win.bulk_layout.direction() == QtWidgets.QBoxLayout.LeftToRight
    assert win.list_count.isVisible()


def test_workspace_list_shortcuts_and_context_menu(gui, monkeypatch):
    win = gui
    first, second = _ids(win)[:2]
    win.activateWindow()
    win.table.setFocus()
    _click_row(win, 0, PaperTableModel.COL_TITLE)
    settle(win)
    _click_row(win, 1, PaperTableModel.COL_CHECK)
    assert win.table.currentIndex().row() == 0 and win.detail.paper_id == first
    assert win.checked == {second}
    win.table.setFocus()
    win.windowHandle().requestActivate()
    QtWidgets.QApplication.processEvents()
    assert win.table.hasFocus()
    QtTest.QTest.keyClick(win.table, QtCore.Qt.Key_A, QtCore.Qt.ControlModifier)
    assert win.checked == set(_ids(win))
    QtTest.QTest.keyClick(win.table, QtCore.Qt.Key_Escape)
    assert not win.checked
    opened = []
    monkeypatch.setattr(win, "open_pdf", lambda pid, *args: opened.append(pid))
    index = win.model.index(1, PaperTableModel.COL_TITLE)
    win._activate_paper(index)
    assert opened == [second]
    win._paper_menu(win.table.visualRect(index).center())
    popup = win.table.findChildren(QtWidgets.QMenu)[-1]
    next(a for a in popup.actions() if a.text() == "勾选此篇").trigger()
    popup.close()
    assert win.checked == {second} and win.detail.paper_id == first


def test_workspace_draft_save_and_refresh_keeps_editor(answers, gui, client):
    answers.confirm.append(True)
    win = gui
    win.activateWindow()
    pid = _ids(win)[0]
    win.select_paper(pid)
    settle(win)
    pane = win.detail
    pane.tabs.setCurrentIndex(1)
    pane.f_notes.setFocus()
    win.windowHandle().requestActivate()
    QtWidgets.QApplication.processEvents()
    assert pane.f_notes.hasFocus()
    pane.f_notes.setPlainText("改过的阅读笔记")
    assert "未保存" in pane.draft_status.text()
    QtTest.QTest.keyClick(pane.f_notes, QtCore.Qt.Key_S, QtCore.Qt.ControlModifier)
    settle(win)
    assert client.get(paths.PAPER.format(pid)).json()["notes"] == "改过的阅读笔记"
    assert pane.tabs.currentIndex() == 1 and pane.draft_status.text() == ""


def test_search_uses_new_checkbox_scope(gui):
    win = gui
    win.select_all(True)
    win.search.setText("Electrochemical")
    win.do_search()
    assert not win.checked and win._last_checked_id is None
    settle(win)
    assert len(win._rows) == 1
    win.select_all(True)
    assert win.checked == {win._rows[0]["id"]}


def test_the_detail_buttons_talk_to_the_right_endpoints(gui, monkeypatch, toasts):
    """补全 / 智能补齐 / 转MD / AI: these reach remote services, so the service is replaced by
    a recorder that answers by path. What is checked: the request, and what the pane shows."""
    win = gui
    ids = _ids(win)
    pid, other = ids[0], ids[1]
    win.select_paper(pid)
    settle(win)
    d = win.detail
    posted, got = [], []
    real_post, real_get = win.api.post, win.api.get

    def post(path, body=None, **params):
        posted.append((path, body))
        table = {
            f"/api/v1/enrich/{pid}": {"updated": ["doi"], "unchanged": ["title"]},
            f"/api/v1/enrich/smart/{pid}": {"elsevier": {"hit": True, "filled": ["doi"]},
                                         "deepseek": {"error": "未配置"}, "remaining": ["pages"]},
            f"/api/v1/convert/{pid}": {"task_id": "t-1", "status": "queued"},
            f"/api/v1/ai/{pid}/summarize": {"content": "这是摘要。", "model": "deepseek-chat"},
            f"/api/v1/ai/{pid}/tags": {"tags": ["激波", "边界层"]},
            f"/api/v1/ai/{pid}/ask": {"content": "这是回答。", "snippets": ["引用片段一"], "model": "deepseek-chat"},
        }
        if path in table:
            return table[path]
        return real_post(path, body, **params)           # anything else (adding a tag) is the real service

    def get(path, **params):
        if path == paths.PAPER_SIMILAR.format(pid):
            got.append((path, params))
            return {"items": [{"paper_id": other, "score": 0.91, "title": "另一篇文献",
                               "year": 2025, "journal": "J. Test", "folder": "f"}], "method": "tfidf"}
        return real_get(path, **params)

    monkeypatch.setattr(win.api, "post", post)
    monkeypatch.setattr(win.api, "get", get)

    d.enrich()
    settle(win)
    assert posted[-1] == (f"/api/v1/enrich/{pid}", None)
    assert toasts[-1] == ('补全结果: {"updated":["doi"],"unchanged":["title"]}', False)

    d.smart_enrich()
    settle(win)
    assert posted[-1] == (f"/api/v1/enrich/smart/{pid}", None)
    assert toasts[-1] == ("智能补齐: Elsevier命中:doi | DeepSeek:未配置 | 仍缺:pages", False)

    d.show_citation("bibtex")
    settle(win)
    assert toasts[-1] == ("BibTeX 已复制到剪贴板", False)
    assert "@" in QtGui.QGuiApplication.clipboard().text()
    box = next(x for x in win.findChildren(QtWidgets.QDialog) if x.windowTitle() == "引用 BibTeX")
    assert "@" in box.findChild(QtWidgets.QPlainTextEdit).toPlainText()
    box.reject()

    d.run_ai("summarize")
    settle(win)
    assert posted[-1] == (f"/api/v1/ai/{pid}/summarize", None)
    assert d.ai_result.text() == "这是摘要。" and d.ai_result.isVisible()
    assert toasts[-1] == ("AI 完成(模型 deepseek-chat,已记账)", False)

    d.ask()                                               # nothing typed
    assert toasts[-1] == ("请先输入问题", False)
    d.ai_question.setText("研究方法是什么")
    d.ask()
    settle(win)
    assert posted[-1] == (f"/api/v1/ai/{pid}/ask", {"question": "研究方法是什么"})
    assert d.ai_result.text() == "这是回答。\n\n引用片段(本地检索自本文):\n· 引用片段一"

    d.suggest_tags()
    settle(win)
    assert d.ai_result.text() == "建议标签(点击应用):"
    offer = _button(d, "+激波")
    _button(d, "+边界层")
    offer.click()
    settle(win)
    assert posted[-1] == (f"/api/v1/papers/{pid}/tags", {"name": "激波"}) and not offer.isEnabled()
    assert "激波" in real_get(f"/api/v1/papers/{pid}")["tags"]

    d.show_similar()
    settle(win)
    assert got == [(f"/api/v1/papers/{pid}/similar", {"top": 5})]
    assert d.ai_result.text() == "Top 1 相似文献   tfidf"
    shot(win, "05-detail-ai")
    _button(d, "另一篇文献").click()                     # a similar paper is one click away
    settle(win)
    assert win.detail.paper_id == other


def test_what_the_service_cannot_do_is_said_as_it_is(gui, toasts):
    """No key / token configured in the temporary data root: the service answers 501 and the
    pane shows exactly that - nothing is invented, nothing silently skipped."""
    win = gui
    # When import timestamps differ the first row can already have Markdown.
    # Exercise the actual unconfigured conversion path regardless of sort order.
    pid = next(r["id"] for r in win._rows
               if r["pdf_status"] == "available" and r["md_status"] != "available")
    win.select_paper(pid)
    settle(win)
    d = win.detail
    d.run_ai("keypoints")
    settle(win)
    assert toasts[-1][1] and toasts[-1][0].startswith("AI(未配置):") and not d.ai_result.isVisible()
    d.convert()
    settle(win)
    assert toasts[-1][0].startswith("转MD不可用:") and toasts[-1][1]


# ================================================================ PDF

def _make_pdf(pages: int = 3) -> bytes:
    import pymupdf
    with pymupdf.open() as doc:
        for i in range(pages):
            doc.new_page().insert_text((72, 72), f"LiteratureHub test page {i + 1}", fontsize=24)
        return doc.tobytes()


def test_open_pdf_uses_the_builtin_reader_or_the_system_by_the_switch(gui, client, monkeypatch, tmp_path):
    win = gui
    pdf = tmp_path / "reader_test.pdf"
    pdf.write_bytes(_make_pdf())
    r = client.post("/api/v1/import/pdf", files=[("files", ("2019_Reader_test.pdf", pdf.read_bytes(), "application/pdf"))],
                    params={"enrich": "false"})
    assert r.status_code == 200 and r.json()["results"][0]["status"] == "imported", r.text
    pid = r.json()["results"][0]["paper_id"]
    win.refresh_papers()
    settle(win)
    assert win.model.rowCount() == 4

    opened = []
    monkeypatch.setattr(win, "open_external", lambda path: opened.append(path))
    win.open_pdf(pid)                                    # default switch: 内置阅读器
    settle(win)
    reader = win._pdf_readers[pid]
    assert reader.isVisible() and reader.spin.maximum() == 3 and opened == []
    assert "内置阅读器" in reader.windowTitle()
    reader.next_page()
    assert reader.spin.value() == 2 and reader._page == 1
    QtTest.QTest.keyClick(reader, QtCore.Qt.Key.Key_PageDown)
    assert reader._page == 2
    QtTest.QTest.keyClick(reader, QtCore.Qt.Key.Key_Home)
    assert reader._page == 0
    reader.set_zoom(2.0)
    assert reader._current_zoom() == 2.0 and not reader._fit_width
    QtTest.QTest.keyClick(reader, QtCore.Qt.Key.Key_0)
    assert reader._fit_width and reader.b_fit.isChecked()
    shot(reader, "06-pdf-reader")
    reader.close()

    assert win.api.setting("app.pdf_reader") == "builtin"        # the switch, read at every click
    client.post("/api/v1/settings", json={"values": {"app.pdf_reader": "system"}})
    win.open_pdf(pid)
    settle(win)
    assert opened == [f"/api/v1/papers/{pid}/pdf"] and not reader.isVisible()


# ================================================================ import

def test_import_pdf_uses_the_system_file_dialog_and_offers_to_convert(gui, client, monkeypatch, answers, toasts,
                                                                      tmp_path):
    import lithub.importer as importer
    win = gui
    monkeypatch.setattr(importer, "enrich_from_remotes", lambda *a, **k: {})   # the page imports with enrich=true
    pdf = tmp_path / "2019_Imported_via_dialog.pdf"
    pdf.write_bytes(_make_pdf(1))
    asked = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileNames",
                        staticmethod(lambda *a, **k: (asked.append(a[1]) or [str(pdf)], "")))
    answers.confirm += [False]                           # 不立即转 MD
    _action(win, "导入PDF").trigger()
    settle(win)
    assert asked == ["选择要导入的 PDF"] and win.model.rowCount() == 4
    assert toasts[-1][0].startswith("PDF 导入:成功 1,重复跳过 0")
    assert len(answers.confirm_log) == 1 and "立即转 MD" in answers.confirm_log[0]
    assert win.store.get("lh.import.root") == str(pdf.parent)   # remembered for next time
    assert win.stat_chip.text().startswith("4 篇 / 4 PDF")


def test_import_folder_accepts_a_typed_path_and_the_browse_button(gui, client, monkeypatch, toasts, tmp_path):
    import lithub.importer as importer
    win = gui
    monkeypatch.setattr(importer, "enrich_from_remotes", lambda *a, **k: {})   # no network in tests
    root = tmp_path / "more" / "2020_Extra_paper_for_import"
    (root / "images").mkdir(parents=True)
    (root / "paper.pdf").write_bytes(b"%PDF-1.4 fake-bytes-" + b"y" * 128)
    (root / "full.md").write_text("# Extra paper\n\nAlex Morgan.\n\nAbstract. Some text.\n", encoding="utf-8")
    (root / "images" / "aaa111.jpg").write_bytes(b"\xff\xd8 fakejpg")
    (root / "layout.json").write_text('{"pages": []}', encoding="utf-8")
    picked = []

    def browse(*_a, **_k):
        picked.append(True)
        return str(root.parent)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", staticmethod(browse))

    def typed(self):                                     # stands in for the user at the import dialog
        assert self.windowTitle() == "导入目录"
        _button(self, "浏览…").click()                   # 浏览… → system folder picker
        edit = self.findChild(QtWidgets.QLineEdit, "importRoot")
        assert edit.text() == str(root.parent)           # what the picker returned is in the box
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(QtWidgets.QDialog, "exec", typed)
    _action(win, "导入目录…").trigger()
    settle(win)
    assert picked == [True] and win.model.rowCount() == 4
    assert toasts[-1][0].startswith("导入完成: 1 篇; 新文件") and toasts[-1][1] is False
    assert win.store.get("lh.import.root") == str(root.parent)


def test_cancelling_the_import_dialog_does_nothing(gui, monkeypatch, toasts):
    win = gui
    monkeypatch.setattr(QtWidgets.QDialog, "exec",
                        lambda self: QtWidgets.QDialog.DialogCode.Rejected)   # cancelled: nothing happens
    _action(win, "导入目录…").trigger()
    settle(win)
    assert toasts == [] and win.store.get("lh.import.root") is None and win.model.rowCount() == 3


# ================================================================ settings window

def test_the_settings_window_applies_and_keeps_drafts_on_failure(gui, client, answers, toasts):
    import lithub.main as m
    win = gui
    win.open_settings()
    settle(win)
    sw = win._settings_win
    assert isinstance(sw, SettingsWindow) and sw.isVisible()
    names = [g["name"] for g in sw.draft.groups]
    assert names == ["多源下载 · 来源", "多源下载 · Sci-Hub", "多源下载 · 代理与 VPN", "批量获取全文", "浏览器下载 (CDP)",
                     "AI 助手", "AI 工具", "在线服务", "导入与启动", "界面"]      # every group of the settings registry
    assert sw.nav.count() == len(names) and sw.group == names[0]
    assert len(sw.rows) == len(sw.draft.groups[0]["switches"])
    assert not sw.b_apply.isEnabled() and not sw.dirty.isVisible() and not sw.b_save.isEnabled()
    assert all(not row.tag_pending.isVisible() for row in sw.rows.values())

    # the chain bar's「下载选项」lands on the download group; a group name may be a prefix
    sw.st_close(True)
    assert not sw.isVisible()
    win.open_settings("界面")
    settle(win)
    assert win._settings_win is sw and sw.group == "界面" and set(sw.rows) == {"app.pdf_reader"}
    row = sw.rows["app.pdf_reader"]
    assert row.control.currentData() == "builtin" and m.cfg.get("app.pdf_reader") == "builtin"
    texts = [l.text() for l in row.findChildren(QtWidgets.QLabel)]
    assert "默认 <b>app 内置阅读器(翻页、缩放)</b>" in texts
    assert "原有行为" in texts
    assert not any("builtin" in t for t in texts)
    assert not row.tag_pending.isVisible()

    cdp_row = names.index("浏览器下载 (CDP)")
    sw.nav.setCurrentRow(cdp_row)                        # left list → right content only
    settle(win)                                          # the new rows are shown on the next round
    assert sw.group == "浏览器下载 (CDP)" and sw.nav.count() == len(names)
    key = "connectors.cdp.domain_gate"
    row = sw.rows[key]
    assert row.control.isChecked() is True and m.cfg.get(key) is True and row.state.text() == "开"
    row.control.setChecked(False)                        # only the draft so far
    assert sw.dirty.isVisible() and sw.b_apply.isEnabled() and sw.b_save.isEnabled()
    assert row.tag_pending.isVisible() and row.state.text() == "关"
    assert sw.nav.item(cdp_row).text() == f"{names[cdp_row]}   (1)" and m.cfg.get(key) is True
    assert sw.dirty.text() == "● 有未保存的修改"
    shot(sw, "07-settings")
    sw.b_apply.click()
    settle(win)
    assert m.cfg.get(key) is False                       # takes effect at once, same cfg object
    local = json.loads((Path(m.cfg.root) / "config" / "config.local.json").read_text("utf-8"))
    assert local["connectors"]["cdp"]["domain_gate"] is False
    assert sw.rows[key].tag_pending.isVisible() is False and sw.isVisible()      # 应用: written, window stays
    assert sw.rows[key].state.text() == "关" and toasts[-1] == ("已应用 1 项,立即生效", False)
    assert any(b.text() == "恢复默认" and b.isVisible() for b in sw.rows[key].findChildren(QtWidgets.QPushButton))

    # one bad value blocks the whole batch - and the user's drafts survive it
    sw.rows[key].b_reset.click()                         # 恢复默认: back to the default in the draft
    assert sw.rows[key].control.isChecked() is True and not sw.rows[key].b_reset.isVisible()
    bad = sw.rows["connectors.cdp.proxy_autostart"]
    bad.control.setPlainText("{not json")
    assert sw.nav.item(cdp_row).text().endswith("(2)")     # 恢复默认 is itself a pending change, like any edit
    sw.b_apply.click()
    settle(win)
    assert m.cfg.get(key) is False                       # nothing was written
    # the drafts are still there - a raw (invalid) JSON text comes back as a JSON string,
    # exactly as the page's JSON.stringify(v, null, 2) does
    assert sw.rows[bad.key].control.toPlainText() == '"{not json"'
    assert sw.rows[bad.key].err.isVisible() and "JSON" in sw.rows[bad.key].err.text().upper()
    assert sw.dirty.isVisible() and sw.b_apply.isEnabled() and toasts[-1][1]
    sw.b_save.click()                                    # 保存 = 写入并关闭
    settle(win)
    assert sw.isVisible()

    sw.st_close(False)                                   # 取消 with changes pending: asked; answers say 取消 → stays
    assert sw.isVisible()
    sw.st_close(True)
    assert not sw.isVisible()
    client.post("/api/v1/settings/reset", json={"keys": [key]})     # leave the temporary config as it was


def test_while_the_settings_window_is_open_a_click_outside_cancels_and_then_the_mouse_comes_back(gui, client):
    """The page's backdrop: a mouse press outside the open settings window closes it (and is
    swallowed, like a click on the backdrop). Once the window is closed the main window must
    take clicks again - the「outside」filter must not outlive the window."""
    win = gui
    win.open_settings()
    settle(win)
    sw = win._settings_win
    QtTest.QTest.mouseClick(win.sidebar.btn_nopdf, QtCore.Qt.MouseButton.LeftButton)
    assert not sw.isVisible() and win.filter.group == "all"        # closed, and the click did no more than that
    QtTest.QTest.mouseClick(win.sidebar.btn_nopdf, QtCore.Qt.MouseButton.LeftButton)
    settle(win)
    assert win.filter.group == "nopdf" and win.model.rowCount() == 0   # the next click arrives

    win.open_settings()
    settle(win)
    sw.st_close(True)                                    # 取消 / 保存 / ✕ / Esc all go through hide()
    assert not sw.isVisible()
    QtTest.QTest.mouseClick(win.sidebar.btn_nomd, QtCore.Qt.MouseButton.LeftButton)
    settle(win)
    assert win.filter.group == "nomd" and win.model.rowCount() == 1


def test_the_settings_window_reopens_as_the_same_window_and_follows_its_asker(gui, monkeypatch):
    """「更多选项…」opens the settings window above the 发起前询问 dialog (a modal): it must be
    that dialog's child while it is open, and it must go back to the main window when the
    dialog goes away - not be deleted under the main window's feet."""
    win = gui
    seen = []
    import shiboken6

    def at_the_ask_dialog(self):                         # stands in for the user at the ask dialog
        assert win.store.get("lh.acquire.ask") is None
        _button(self, "更多选项…").click()
        settle(win)
        sw = win._settings_win
        assert sw.isVisible() and sw.parentWidget() is self and sw.group.startswith("多源下载")
        seen.append(sw)
        return QtWidgets.QDialog.DialogCode.Rejected
    monkeypatch.setattr(QtWidgets.QDialog, "exec", at_the_ask_dialog)
    assert ask_chain.ask(win, 3) is None                 # cancelled
    sw = seen[0]
    assert win._settings_win is sw and not sw.isVisible() and sw.parentWidget() is win

    win.open_settings()
    settle(win)
    assert win._settings_win is sw and sw.isVisible() and shiboken6.isValid(sw)   # re-used, still alive
    win.open_settings("界面", on_applied=lambda _keys: None)
    settle(win)
    assert win._settings_win is sw and sw.group == "界面"
    sw.st_close(True)


# ================================================================ ask before a batch

def test_the_ask_dialog_submits_only_what_was_touched(gui, client, monkeypatch):
    win = gui
    monkeypatch.setattr(win, "load_chains", lambda keep=False, then=None: (then() if then else None))
    dlg = ask_chain.AskChainDialog(win, 3)
    settle(win)
    dlg.show()
    assert len(dlg.radios) == len(win.chains) and dlg.radios["multisource"].isChecked()
    assert dlg.fallback.isChecked()                      # the chain bar's box, as the default
    assert len(dlg.quick) == 4                           # the four quick switches the chains declare
    assert len([b for b in dlg.findChildren(QtWidgets.QCheckBox) if b is not dlg.fallback]) == 4
    first = dlg.quick[0]
    before = win.api.setting(first["key"])
    box = next(b for b in dlg.findChildren(QtWidgets.QCheckBox) if b.text() == first["label"])
    assert box.isChecked() == first["base"] and dlg.touched == {}
    box.setChecked(not first["base"])                    # 拨一下
    assert dlg.touched == {first["key"]: not first["base"]}
    box.setChecked(first["base"])                        # 拨回去 = 没拨过
    assert dlg.touched == {}
    box.setChecked(not first["base"])
    dlg.fallback.setChecked(False)
    dlg.radios["cdp"].setChecked(True)
    shot(dlg, "08-ask-chain")
    dlg.ok()
    settle(win)
    assert win.api.setting(first["key"]) == (not first["base"])   # saved on 开始
    assert dlg.result == {"chain": "cdp", "fallback": False}
    dlg.deleteLater()
    client.post("/api/v1/settings", json={"values": {first["key"]: before}})


def test_cancelling_the_ask_dialog_saves_nothing(gui, monkeypatch):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [])
    monkeypatch.setattr(win, "api", fake)
    monkeypatch.setattr(ask_chain, "ask", lambda w, n: None)      # the user pressed 取消
    win.store.set("lh.acquire.ask", "1")                           # 每次发起前先问我
    win.render_chain_bar()
    assert win.chain_ask_checked()
    win.acquire.start([1, 9])
    settle(win)
    assert [c for c in fake.calls if c[0] != "GET"] == []          # nothing was started, nothing chosen
    assert win.store.get("lh.acquire.chain") is None and win.chain == "multisource"


# ================================================================ acquire

_MISS = object()


class FakeApi:
    """Stands in for the service during an acquire run: answers by path, remembers the calls.
    Paper 9 is the one that never qualifies (no DOI). Progress polls consume ``steps`` in order."""

    def __init__(self, chains=(), papers=(), steps=()) -> None:
        self.chains, self.papers, self.steps = list(chains), list(papers), list(steps)
        self.calls: list[tuple[str, str, object]] = []
        self.on_get = None                # per-test hook: (path, params) -> answer, or _MISS

    def get(self, path, **params):
        self.calls.append(("GET", path, params))
        if self.on_get is not None:
            hit = self.on_get(path, params)
            if hit is not _MISS:
                return hit
        if path == paths.PAPERS:
            return list(self.papers)
        if path == paths.ACQUIRE_CHAINS:
            return {"chains": self.chains, "default_chain": "multisource", "fallback": True, "errors": []}
        if path.startswith("/api/v1/batch-progress/") or path == paths.CDP_PROGRESS.format(12):
            assert self.steps, f"no progress step left for {path}"
            return self.steps.pop(0)
        if path == paths.STATS:
            return {"papers": 2, "with_pdf": 0, "with_md": 2, "files": 2, "years": [], "tags": []}
        if path in (paths.GROUPS, paths.JOBS):
            return []
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path, body=None, **_params):
        self.calls.append(("POST", path, body))
        ids = (body or {}).get("paper_ids") or []
        eligible = [i for i in ids if i != 9]
        rejected = [{"paper_id": i, "reason": "no doi"} for i in ids if i == 9]
        if path == paths.ACQUIRE_BATCH:
            if body.get("chain") == "hot":
                raise ApiError("这条链路没有配置好(演示)", 501)
            return {"batch_id": 11, "total": len(eligible), "eligible": eligible, "rejected": rejected}
        if path == paths.CONVERT_BATCH:
            return {"batch_id": 11, "total": len(ids)}
        if path == paths.CDP_BATCH:
            return {"batch_id": 12, "eligible": eligible, "rejected": rejected}
        if path.startswith("/api/v1/acquire/batch/") or path.startswith("/api/v1/cdp/batch/"):
            return {}
        raise AssertionError(f"unexpected POST {path}")

    def delete(self, path, **params):
        self.calls.append(("DELETE", path, dict(params)))
        return {}

    def close(self):
        pass


CHAINS = [
    {"name": "multisource", "label": "多源下载", "configured": True, "built_in": True, "execution": "framework"},
    {"name": "cdp", "label": "浏览器下载 (CDP)", "configured": True, "built_in": True, "execution": "chain"},
    {"name": "hot", "label": "没配置的链路", "configured": False, "built_in": False, "execution": "framework"},
]
NO_PDF = [{"id": 1, "pdf_status": "missing", "md_status": "available"},
          {"id": 2, "pdf_status": "missing", "md_status": "available"}]

CDP_DONE = {"batch_id": 12, "state": "done", "total": 1, "done": 1, "current": None,
            "items": {"2": "downloaded"}, "skipped": [], "unsupported_seen": {}, "cancelled": False}


def _posts(fake: FakeApi, path: str | None = None) -> list:
    return [body for method, p, body in fake.calls if method == "POST" and (path is None or p == path)]


def test_acquires_run_the_chosen_chain_then_fall_back_to_the_next_one(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [
        {"batch_id": 11, "state": "running", "done": 1, "total": 2, "current": 2,
         "items": {"1": "downloaded", "2": "fetching"}, "sources": {"1": "openalex"}},
        {"batch_id": 11, "state": "done", "done": 2, "total": 2, "current": None,
         "items": {"1": "downloaded", "2": "no_oa_version: Sci-Hub 已关闭"}, "sources": {"1": "openalex"}},
        {"batch_id": 12, "state": "running", "done": 0, "total": 1, "current": 2, "items": {"2": "queued"}},
        {**CDP_DONE, "sources": {}},
    ])
    monkeypatch.setattr(win, "api", fake)
    seen = []
    real_set = win.progress.set_progress
    monkeypatch.setattr(win.progress, "set_progress", lambda *a, **k: (seen.append(a), real_set(*a, **k)))
    answers.confirm += [True]                            # 将对 2 篇获取全文…继续?
    win.acquire.start([1, 2])
    settle(win)
    assert "将对 2 篇获取全文,依次尝试:「多源下载」 → 「浏览器下载 (CDP)」。继续?" in answers.confirm_log
    assert [b["chain"] for b in _posts(fake, paths.ACQUIRE_BATCH)] == ["multisource"]   # the chosen chain only
    assert [b["paper_ids"] for b in _posts(fake, paths.ACQUIRE_BATCH)] == [[1, 2]]
    assert _posts(fake, paths.CDP_BATCH) == [{"paper_ids": [2]}]     # only what it missed
    assert ("GET", paths.CDP_PROGRESS.format(12), {}) in fake.calls
    assert seen[0] == (1, 2, {"1": "downloaded", "2": "fetching"}, 2, {"1": "openalex"}) # progress, chunk by chunk
    assert toasts[-1] == ("获取全文完成:成功 2 / 2 篇(OpenAlex 1 / 出版商网站 1)", False)
    assert not win.progress.isVisible() and not win.cdp_panel.isVisible()


def test_papers_that_already_have_a_pdf_are_not_fetched_again(gui, toasts):
    win = gui
    win.acquire.start(list(win.checked))                 # nothing ticked
    settle(win)
    assert toasts[-1] == ("请先勾选要获取全文的文献", False)
    win.acquire.start(_ids(win))                         # every paper in the test tree has a PDF
    settle(win)
    assert toasts[-1] == ("所选文献均已有 PDF,无需获取", False)


def test_the_summary_names_what_was_never_tried_and_why(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [
        {"batch_id": 11, "state": "done", "done": 1, "total": 1, "items": {"1": "downloaded"},
         "sources": {"1": "scihub"}},
    ])
    monkeypatch.setattr(win, "api", fake)
    answers.confirm += [True]
    win.acquire.start([1, 9])
    settle(win)
    assert _posts(fake, paths.CDP_BATCH) == [{"paper_ids": [9]}]
    assert toasts[-1] == ("获取全文完成:成功 1 / 2 篇(Sci-Hub 1);未获取 1 篇,其中 1 篇没有尝试:没有 DOI", True)
    assert not win.cdp_panel.isVisible()                 # nothing qualified for CDP: no panel was opened


def test_a_chain_that_is_not_configured_reports_why_and_falls_back(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [                       # 多源下载 takes over, then the browser chain
        {"batch_id": 11, "state": "running", "done": 1, "total": 2, "current": 2,
         "items": {"1": "downloaded", "2": "fetching"}, "sources": {"1": "openalex"}},
        {"batch_id": 11, "state": "done", "done": 2, "total": 2, "items": {"1": "downloaded", "2": "no_oa_version: x"},
         "sources": {"1": "openalex"}},
        {"batch_id": 12, "state": "running", "done": 0, "total": 1, "current": 2, "items": {"2": "queued"}},
        CDP_DONE,
    ])
    monkeypatch.setattr(win, "api", fake)
    win.load_chains_now()                                # what the user sees: the dropdown, with「没配置的链路」
    win.store.set("lh.acquire.chain", "hot")
    win.render_chain_bar()
    assert win.chain == "hot" and win.chain_note.text().startswith("当前链路未配置")
    assert " [未配置]" in win.chain_select.itemText(win.chain_select.currentIndex())
    answers.confirm += [True]
    win.acquire.start([1, 2])
    settle(win)
    assert [b["chain"] for b in _posts(fake, paths.ACQUIRE_BATCH)] == ["hot", "multisource"]
    assert toasts[0] == ("「没配置的链路」没有启动: 获取全文(未配置):这条链路没有配置好(演示)", True)
    assert toasts[-1] == ("获取全文完成:成功 2 / 2 篇(OpenAlex 1 / 出版商网站 1)", False)
    assert not win.progress.isVisible()


def test_without_fallback_only_the_chosen_chain_runs(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [
        {"batch_id": 11, "state": "done", "done": 2, "total": 2, "items": {"1": "downloaded", "2": "no_oa_version: x"},
         "sources": {"1": "openalex"}},
    ])
    monkeypatch.setattr(win, "api", fake)
    win.chain_fallback.setChecked(False)                 # 失败后换下一条: off
    assert win.store.get("lh.acquire.fallback") == "0"
    answers.confirm += [True]
    win.acquire.start([1, 2])
    settle(win)
    assert _posts(fake, paths.CDP_BATCH) == []           # the browser chain was never asked
    assert toasts[-1] == ("获取全文完成:成功 1 / 2 篇(OpenAlex 1);未获取 1 篇", True)


def test_the_ask_dialog_decides_and_its_choice_is_remembered(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [
        {"batch_id": 12, "state": "running", "done": 0, "total": 2, "current": 1, "items": {}},
        {**CDP_DONE, "total": 2, "done": 2, "items": {"1": "downloaded", "2": "downloaded"}},
    ])
    monkeypatch.setattr(win, "api", fake)
    asked = []
    monkeypatch.setattr(ask_chain, "ask", lambda w, n: asked.append(n) or {"chain": "cdp", "fallback": True})
    win.store.set("lh.acquire.ask", "1")                # 每次发起前先问我
    win.render_chain_bar()
    win.acquire.start([1, 2])
    settle(win)
    assert asked == [2]                                  # asked once, with the number of papers to fetch
    assert answers.confirm_log == []                     # …and that question replaces the plain confirm
    assert _posts(fake, paths.ACQUIRE_BATCH) == [] and _posts(fake, paths.CDP_BATCH)
    assert win.store.get("lh.acquire.chain") == "cdp" and win.chain == "cdp"   # remembered for next time
    assert win.store.get("lh.acquire.fallback") == "1"
    assert toasts[-1] == ("获取全文完成:成功 2 / 2 篇(出版商网站 2)", False)


def test_the_stop_button_cancels_the_batch(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [])
    entered, gate = threading.Event(), threading.Event()
    polls = []

    def progress(path, _params):
        polls.append(path)
        if len(polls) == 1:
            entered.set()
            assert gate.wait(10)                         # the first poll waits until the user has pressed 停止
            return {"batch_id": 11, "state": "running", "done": 0, "total": 2, "items": {"1": "fetching", "2": "queued"}}
        return {"batch_id": 11, "state": "done", "done": 2, "total": 2,
                "cancelled": True, "unstarted": 1,
                "items": {"1": "downloaded", "2": "cancelled"}, "sources": {"1": "openalex"}}
    fake.on_get = lambda path, params: (progress(path, params) if path == paths.BATCH_PROGRESS.format(11) else _MISS)
    monkeypatch.setattr(win, "api", fake)
    win.chain_fallback.setChecked(False)
    answers.confirm += [True, True]                      # 开始的确认、停止的确认
    win.acquire.start([1, 2])
    wait_until(entered.is_set)                           # the GUI keeps pumping while the worker waits
    assert win.progress.isVisible() and win.progress.title.text() == "获取全文 · 多源下载"
    assert win.progress.b_stop.isVisible() and "获取全文" in win.tasks.running()
    shot(win.progress, "09-progress-running")
    win.progress.b_stop.click()
    wait_until(lambda: paths.ACQUIRE_BATCH_CANCEL.format(11) in [p for _m, p, _b in fake.calls])
    gate.set()
    settle(win)
    assert toasts[-2] == ("已请求停止:当前这篇处理后结束", False)
    assert toasts[-1] == ("获取已停止，成功 1 / 2 篇，当前链路有 1 篇未开始", True)
    assert not win.progress.isVisible() and not win.progress.b_stop.isVisible()
    assert "停止" in answers.confirm_log[-1]


def test_bulk_convert_reports_what_came_back(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, [
        {"id": 1, "md_status": "available"}, {"id": 2, "md_status": "missing"}, {"id": 3, "md_status": "missing"}], [
        {"batch_id": 11, "state": "running", "done": 1, "total": 2, "items": {"2": "converted", "3": "converting"}},
        {"batch_id": 11, "state": "done", "done": 2, "total": 2,
         "results": [{"paper_id": 2, "status": "converted"}, {"paper_id": 3, "status": "error", "error": "MinerU 拒收"}],
         "items": {"2": "converted", "3": "error: MinerU 拒收"}},
    ])
    monkeypatch.setattr(win, "api", fake)
    win.acquire.start_bulk_convert([1])                  # already has MD: nothing to do
    settle(win)
    assert toasts[-1] == ("所选文献均已有 MD,无需转换", False) and _posts(fake) == []
    answers.confirm += [False]
    win.acquire.start_bulk_convert([1, 2, 3])
    settle(win)
    assert "将对 2 篇逐篇调用 MinerU" in answers.confirm_log[-1] and _posts(fake) == []
    answers.confirm += [True]
    win.acquire.start_bulk_convert([1, 2, 3])
    settle(win)
    assert _posts(fake, paths.CONVERT_BATCH) == [{"paper_ids": [2, 3]}]
    assert toasts[-1] == ("批量转MD完成: 成功 1/2, 失败 1", False) and not win.progress.isVisible()


def test_the_legacy_path_when_the_backend_has_no_chains(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi([], NO_PDF, [
        {"batch_id": 11, "state": "done", "done": 2, "total": 2, "items": {"1": "downloaded", "2": "error"}},
    ])
    monkeypatch.setattr(win, "api", fake)
    answers.confirm += [True]
    win.acquire.start([1, 2])
    settle(win)
    assert "将对 2 篇批量获取全文(OA 优先,失败转 CDP" in answers.confirm_log[-1]
    assert _posts(fake, paths.ACQUIRE_BATCH) == [{"paper_ids": [1, 2]}]   # no chain: the old API, as before
    assert not win.cdp_panel.isVisible() and not win.progress.isVisible()
    assert not win.chainbar.isVisible()                  # nothing to choose from: the bar is hidden


# ================================================================ CDP panel

PEND = {"paper_id": 5, "kind": "human_verify", "stage": "human_verify:cloudflare", "attempts": 2,
        "actions": ["continue", "retry", "skip_paper", "cancel"], "title": "激波边界层干扰", "doi": "10.1/x",
        "publisher": "Elsevier", "host": "sciencedirect.com",
        "page": {"url": "https://www.sciencedirect.com/science/article/pii/x", "title": "Just a moment..."},
        "known_skip": None}
RUNNING = {"batch_id": 12, "state": "running", "total": 3, "done": 1, "current": 5,
           "items": {"4": "downloaded", "5": "human_verify:cloudflare"}, "skipped": [], "unsupported_seen": {}}


def test_the_cdp_panel_shows_the_current_paper_and_offers_the_backend_s_actions(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [])
    monkeypatch.setattr(win, "api", fake)
    panel = win.cdp_panel
    panel.start(12, 3)
    assert panel.isVisible() and not panel.chip.isVisible() and panel.count.text() == "0 / 3"
    assert panel.b_stop.isEnabled() and "准备下一篇" in panel.current.findChild(QtWidgets.QLabel).text()

    panel.update_panel({**RUNNING, "pending": PEND})
    card = panel.current.findChild(QtWidgets.QFrame, "card")
    assert [b.text() for b in card.findChildren(QtWidgets.QPushButton)] == [
        "环境没问题,继续本篇", "我在窗口里处理好了,重试本篇", "跳过本篇", "结束整批"]   # as many as the backend offers
    assert panel.count.text() == "1 / 3（正在处理 #5）" and panel.bar.value() == 1
    live = panel.current.findChild(QtWidgets.QLabel, "cdpLive")
    assert live.text() == "⏳ 等待你在弹窗里确认(超时会只跳过本篇) · 已尝试 2 次"
    texts = [l.text() for l in card.findChildren(QtWidgets.QLabel)]
    assert "激波边界层干扰" in texts and "Elsevier (sciencedirect.com)" in texts
    assert "https://www.sciencedirect.com/science/article/pii/x" in texts and "Just a moment..." in texts
    assert not panel.remember.isChecked() and panel.remember_kind.currentData() == "needs_payment"
    listing = panel.items.toPlainText()
    assert "✅ #4" in listing and "⏳ #5" in listing and "等待你在弹窗里确认" in listing
    settle(win)                                          # the panel grows for the card on the next round
    assert panel.current.height() >= 240                 # the card has room: it is never squeezed to a strip
    shot(win, "10-cdp-panel")

    panel.remember.setChecked(True)
    panel.remember_kind.setCurrentIndex(panel.remember_kind.findData("needs_login"))
    skip = _button(card, "跳过本篇")
    skip.click()
    settle(win)
    assert fake.calls[-1] == ("POST", paths.CDP_DECIDE.format(12),
                              {"paper_id": 5, "action": "skip_paper", "remember": True, "kind": "needs_login"})
    assert not skip.isEnabled()

    # same paper, same buttons: only the live line changes (the card - and its ticked box - is not rebuilt)
    panel.update_panel({**RUNNING, "pending": {**PEND, "attempts": 3}, "items": {"4": "downloaded", "5": "human_verify:imperva"}})
    assert panel.current.findChild(QtWidgets.QFrame, "card") is card
    assert live.text() == "⏳ 等待你在弹窗里确认(超时会只跳过本篇) · 已尝试 3 次"
    assert panel.remember.isChecked()

    # the other buttons, one by one
    for text, act in (("环境没问题,继续本篇", "continue"), ("我在窗口里处理好了,重试本篇", "retry")):
        panel.update_panel({**RUNNING, "pending": {**PEND, "paper_id": PEND["paper_id"] + 1, "known_skip": None,
                                                   "actions": [act]}, "current": 6, "done": 0})
        _button(panel.current, text).click()
        settle(win)
        assert fake.calls[-1] == ("POST", paths.CDP_DECIDE.format(12),
                                  {"paper_id": 6, "action": act, "remember": False, "kind": "needs_payment"})
    assert panel.count.text() == "0 / 3（正在处理 #6）"

    # a remembered paper shows why, and offers to undo
    panel.update_panel({**RUNNING, "current": 7, "pending": {
        **PEND, "paper_id": 7, "attempts": 1, "known_skip": {"kind": "needs_payment", "reason": "Buy Article"}}})
    assert panel.remember is None and panel.remember_kind is None
    assert any(l.text().startswith("已记住「这篇文献」= 需要另行付费 (Buy Article)") for l in panel.current.findChildren(QtWidgets.QLabel))
    answers.confirm += [False]
    _button(panel.current, "撤销记住").click()
    settle(win)
    assert [c for c in fake.calls if c[0] == "DELETE"] == []
    answers.confirm += [True]
    _button(panel.current, "撤销记住").click()
    settle(win)
    assert fake.calls[-1] == ("DELETE", paths.PAPER_SKIP.format(7), {}) and toasts[-1] == ("已撤销这篇文献的记住", False)

    # collapsed: a floating button that says where things stand, right away
    panel.collapse(True)
    assert not panel.isVisible() and panel.chip.isVisible()
    assert panel.chip.text() == "CDP 1/3 · 需要你确认(点击展开)"
    panel.chip.click()
    assert panel.isVisible() and not panel.chip.isVisible()

    panel.update_panel({**RUNNING, "pending": None, "done": 3, "current": None, "skipped": [{"paper_id": 5}],
                        "unsupported_seen": {"example.com": "10.1/y"}})
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)   # the old card is gone
    assert panel.current.findChild(QtWidgets.QFrame, "card") is None
    assert "准备下一篇" in panel.current.findChild(QtWidgets.QLabel).text()
    assert panel.note.text() == ("已跳过 1 篇(归入「不可获取-无权限/需付费」)。未收录出版商 1 家: example.com。")

    # an error keeps the panel open: the explanation is what there is to read
    panel.mark_error({"detail": "前端页面已过期(旧版 JS),无法弹出确认面板:本批次已中止。"})
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)   # the old line is gone
    assert "前端页面已过期" in panel.current.findChild(QtWidgets.QLabel).text() and not panel.b_stop.isEnabled()
    panel.hide_panel()
    assert not panel.isVisible() and not panel.chip.isVisible() and panel._bid is None


def test_the_whole_cdp_batch_from_the_toolbar_button(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [
        {**RUNNING, "total": 1},
        {**CDP_DONE, "skipped": [{"paper_id": 7}], "unsupported_seen": {"example.com": "10.1/y"}},
    ])
    monkeypatch.setattr(win, "api", fake)
    answers.confirm += [True]
    win.acquire.start_cdp([2, 9])
    settle(win)
    assert "CDP 批量下载 2 篇?" in answers.confirm_log[-1]
    assert _posts(fake, paths.CDP_BATCH) == [{"paper_ids": [2, 9]}]
    assert toasts[0] == ("1 篇不符合条件(非文献类/已有PDF/无DOI),已跳过", False)
    assert toasts[-1] == ("CDP 批量完成: 下载 1 篇 / 共 1 篇;跳过 1 篇(已归入「不可获取-无权限/需付费」);"
                          "未收录出版商 1 家: example.com(含 DOI 示例的完整清单已写入 "
                          "data/unsupported_publishers.md,可让 AI 按清单逐个开发下载器)", True)
    assert not win.cdp_panel.isVisible() and not win.cdp_panel.chip.isVisible()


def test_a_409_from_the_service_is_shown_as_it_says(gui, monkeypatch, answers, toasts):
    win = gui
    def refuse(path, body=None, **_):
        raise ApiError("上一个 CDP 批次仍在收尾,请稍候几秒重试", 409, code="conflict")
    fake = FakeApi(CHAINS, NO_PDF, [])
    monkeypatch.setattr(fake, "post", refuse)
    monkeypatch.setattr(win, "api", fake)
    answers.confirm += [True]
    win.acquire.start_cdp([2])
    settle(win)
    assert "CDP 批量启动失败: 上一个 CDP 批次仍在收尾" in toasts[-1][0] and toasts[-1][1]


def test_cancelling_the_cdp_button_starts_nothing(gui, monkeypatch, answers):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [])
    monkeypatch.setattr(win, "api", fake)
    win.acquire.start_cdp([2])
    settle(win)
    assert "CDP 批量下载 1 篇?" in answers.confirm_log[-1] and _posts(fake) == []
    assert not win.cdp_panel.isVisible()


def test_ending_the_whole_batch_asks_and_sends_cancel(gui, monkeypatch, answers, toasts):
    win = gui
    fake = FakeApi(CHAINS, NO_PDF, [])
    monkeypatch.setattr(win, "api", fake)
    panel = win.cdp_panel
    panel.start(12, 3)
    panel.update_panel({**RUNNING, "pending": PEND})
    panel.b_stop.click()
    settle(win)
    assert "结束整批?" in answers.confirm_log[-1] and _posts(fake) == []
    answers.confirm += [True]
    panel.b_stop.click()
    settle(win)
    assert fake.calls[-1] == ("POST", paths.CDP_DECIDE.format(12), {"action": "cancel", "paper_id": 5})
    assert toasts[-1] == ("已请求结束整批", False)


# ================================================================ the progress window

def test_the_progress_window_counts_and_can_be_closed_while_the_task_goes_on(gui):
    win = gui
    p = win.progress
    p.show_progress("获取全文 · 多源下载", 3)
    assert p.isVisible() and p.title.text() == "获取全文 · 多源下载" and p.count.text() == "0 / 3"
    assert not p.b_stop.isVisible()
    p.set_progress(2, 3, {"1": "downloaded", "2": "no_oa_version: Sci-Hub 已关闭", "3": "fetching"},
                   current=3, sources={"1": "openalex"})
    assert p.count.text() == "2 / 3（正在处理 #3）" and p.bar.value() == 2
    listing = p.items.toPlainText()
    assert "✅ #1 已获取 · OpenAlex" in listing and "⚠️ #2" in listing
    assert "Sci-Hub 已关闭" in listing and "⏳ #3 正在获取" in listing
    stops = []
    p.set_stop(lambda: stops.append(1))
    assert p.b_stop.isVisible()
    shot(p, "11-progress")
    p.toggle_body()
    assert not p.body.isVisible() and p.b_min.text() == "□"
    p.toggle_body()
    assert p.body.isVisible() and p.b_min.text() == "—"
    p.b_close.click()
    assert not p.isVisible()                       # closed: the background task is not touched
    p.set_stop(None)
    assert not p.b_stop.isVisible()


# ================================================================ the other dialogs

def test_the_dialogs_open_and_say_what_the_service_says(gui, toasts):
    win = gui
    win.open_review()
    settle(win)
    rv = win._dialogs["review"]
    assert rv.isVisible() and "待确认" in rv.note.text() and "API 用量" in rv.note.text()
    assert {b.text() for b in rv.findChildren(QtWidgets.QPushButton)} >= {
        "整篇确认本页全部", "按来源采纳(filename)", "批量补全DOI(≤10次/分)", "在线补全此篇", "保存本篇决定",
        "✓确认", "✎修改", "✗拒绝"}
    shot(rv, "12-review")
    rv.close()

    win.open_dups()
    settle(win)
    dp = win._dialogs["dups"]
    assert dp.isVisible() and dp.note.text().startswith("疑似同文 0 对")
    assert {b.text() for b in dp.findChildren(QtWidgets.QPushButton)} >= {
        "按建议批量合并(仅同DOI对)", "同哈希:自动标记副本", "回滚全部副本标记"}
    assert "同哈希文件组" in "".join(l.text() for l in dp.findChildren(QtWidgets.QLabel))
    shot(dp, "13-dups")
    dp.close()

    win.open_kb()
    settle(win)
    kb = win._dialogs["kb"]
    assert kb.isVisible() and "AI 未配置" in kb.note.text()     # the model status line, as the service gives it
    kb.question.setText("zzz-no-such-word")
    kb.ask()
    settle(win)
    assert "未命中任何文献" in kb.answer.toPlainText() and toasts == []   # nothing found: said in the box
    kb.question.setText("catalyst")                               # hits the local Markdown, then needs the model
    kb.ask()
    settle(win)
    assert toasts[-1][0].startswith("知识库问答(未配置):") and toasts[-1][1] and kb.answer.toPlainText() == ""
    shot(kb, "14-kb")
    kb.close()

    win.open_elsevier()
    settle(win)
    es = win._dialogs["elsevier"]
    assert es.isVisible() and "2000 次/周" in es.note.text() and not es.b_import.isEnabled()
    es.query.setText("TITLE-ABS-KEY(survey sampling)")
    es.search(False)
    settle(win)
    assert toasts[-1][0].startswith("Scopus 搜索不可用(未配置):") and es.note.text() == ""
    shot(es, "15-elsevier")
    es.close()


def test_a_dialog_closed_while_loading_ignores_the_late_answer_and_reopens(gui):
    win = gui
    win.open_elsevier()
    es = win._dialogs["elsevier"]
    es.close()                                          # closed before the first answer arrives
    settle(win)
    assert not es.isVisible()
    win.open_elsevier()
    settle(win)
    assert es.isVisible() and win._dialogs["elsevier"] is es     # the same box, re-used


def test_scopus_results_can_be_ticked_chosen_and_imported(gui, client, monkeypatch, toasts):
    """Scopus itself needs a key: the search and the import are answered by a recorder here,
    so the whole 搜 → 勾选 → 选分组 → 入库 path runs without touching Elsevier."""
    win = gui
    g = client.post("/api/v1/groups", json={"name": "目标分组", "kind": "manual"}).json()
    entry = {"title": "A survey of surveys", "doi": "10.1/survey", "year": "2024", "journal": "Surveys", "citedby": 3}
    calls = []

    def post(path, body=None, **_params):
        calls.append((path, body))
        if path == paths.SEARCH_EXTERNAL:
            return {"entries": [entry] * (10 if body["start"] == 0 else 3), "total": 13}
        if path == paths.IMPORT_ELSEVIER:
            return {"imported": [{"doi": "10.1/survey"}], "skipped": [], "errors": []}
        if path == paths.SEARCH_GROUP_MOVE.format(0):
            return {"moved": 1}
        raise AssertionError(path)

    monkeypatch.setattr(win.api, "post", post)           # Scopus itself is never called: everything is answered here
    win.open_elsevier()
    settle(win)
    es = win._dialogs["elsevier"]
    es.query.setText("TITLE(survey)")
    es.search(False)
    settle(win)
    assert calls[0] == (paths.SEARCH_EXTERNAL, {"query": "TITLE(survey)", "start": 0, "count": 10})
    assert es.note.text() == "共 13 条,已加载 10 条" and len(es._checks) == 10
    assert es.b_import.text() == "入库所选 (10)" and es.b_more.isVisible()
    shot(es, "16-elsevier-results")
    es._checks[0][0].setChecked(False)                      # untick the first
    assert es.b_import.text() == "入库所选 (9)"
    es.b_more.click()                                   # 加载更多
    settle(win)
    assert calls[-1] == (paths.SEARCH_EXTERNAL, {"query": "TITLE(survey)", "start": 10, "count": 10})
    assert es.note.text() == "共 13 条,已加载 13 条" and es.b_more.isVisible()   # a page is 10: there may be more
    es.group.setCurrentIndex(es.group.findData(g["id"]))
    es.import_selected()
    settle(win)
    assert calls[-2] == (paths.IMPORT_ELSEVIER, {"entries": [entry] * 13, "fetch_abstract": True})
    assert calls[-1] == (paths.SEARCH_GROUP_MOVE.format(0), {"target_group_id": g["id"], "dois": ["10.1/survey"], "move": False})
    assert toasts[0][0].startswith("入库 1 篇; 跳过 0 篇; 摘要错误 0") and toasts[1] == ("已将 1 篇加入分组", False)
    assert not es.isVisible()


def test_review_decisions_are_saved_with_manual_provenance(gui, client, answers, toasts):
    win = gui
    win.open_review()
    settle(win)
    rv = win._dialogs["review"]
    queue = client.get("/api/v1/review/queue?max_conf=0.75&limit=100").json()
    assert queue["count"] >= 1
    item = queue["items"][0]
    pid, weak = item["paper_id"], item["weak_fields"][0]["field"]
    save = rv._save_buttons[pid]
    frame = save.parentWidget()
    assert not save.isEnabled()
    _button(frame, "✗拒绝").click()                      # 拒绝 the first weak field
    assert rv.decisions[pid][weak] == {"action": "reject", "value": None} and save.isEnabled()
    assert _button(frame, "✓确认").isEnabled()           # a weak field can be confirmed; a missing one cannot
    missing_rows = [b for b in frame.findChildren(QtWidgets.QPushButton) if b.text() == "✓确认" and not b.isEnabled()]
    assert len(missing_rows) == len(item.get("missing_fields") or [])
    _button(frame, "✓确认").click()                      # changed the mind: 确认 wins (one mark per field)
    assert rv.decisions[pid][weak]["action"] == "confirm"
    shot(rv, "17-review-decision")
    save.click()
    settle(win)
    after = client.get("/api/v1/review/queue?max_conf=0.75&limit=100").json()
    me = next((it for it in after["items"] if it["paper_id"] == pid), None)
    assert me is None or weak not in [w["field"] for w in me["weak_fields"]]
    paper = client.get(f"/api/v1/papers/{pid}").json()
    assert {p["field"]: p["source"] for p in paper["provenance"]}[weak] == "manual"
    assert frame.isVisible() is False


def test_review_edit_asks_for_the_new_value_and_cancelling_keeps_the_decision(gui, client, answers):
    win = gui
    win.open_review()
    settle(win)
    rv = win._dialogs["review"]
    item = client.get("/api/v1/review/queue?max_conf=0.75&limit=100").json()["items"][0]
    pid = item["paper_id"]
    before = len(answers.prompt_log)
    _button(rv._save_buttons[pid].parentWidget(), "✎修改").click()
    answers.prompt += [None]                             # cancelled the input box
    _button(rv._save_buttons[pid].parentWidget(), "✎修改").click()
    assert len(answers.prompt_log) == before + 2 and pid not in rv.decisions
    answers.prompt += ["改过的值"]
    _button(rv._save_buttons[pid].parentWidget(), "✎修改").click()
    field = item["weak_fields"][0]["field"]
    assert rv.decisions[pid] == {field: {"action": "edit", "value": "改过的值"}}
    rv._save_buttons[pid].click()
    settle(win)
    assert "改过的值" in json.dumps(client.get(f"/api/v1/papers/{pid}").json()[field], ensure_ascii=False)


def test_review_batch_buttons_ask_first_and_report_what_came_back(gui, client, monkeypatch, answers, toasts):
    win = gui
    win.open_review()
    settle(win)
    rv = win._dialogs["review"]
    calls = []
    real_post = win.api.post

    def post(path, body=None, **params):
        calls.append((path, body))
        if path == paths.REVIEW_BATCH and body["mode"] == "papers":
            return {"fields_confirmed": 4, "papers_touched": [1, 2]}
        if path == paths.REVIEW_BATCH:
            return {"fields_confirmed": 3, "papers_touched": [1]}
        if path == paths.ENRICH_BATCH:
            return {"attempted": 5, "new_dois": 2, "remaining_unprocessed": 0}
        return real_post(path, body, **params)
    monkeypatch.setattr(win.api, "post", post)           # 批量补全DOI would call Crossref: answered here instead
    queue_ids = list(rv._ids)
    assert queue_ids                                    # the three imported papers all have something to confirm
    _button(rv, "整篇确认本页全部").click()                # answered 取消
    settle(win)
    assert calls == []
    answers.confirm += [True]
    _button(rv, "整篇确认本页全部").click()
    settle(win)
    mode, body = calls[-1]
    assert (mode, body["mode"]) == (paths.REVIEW_BATCH, "papers") and body["paper_ids"] == queue_ids
    assert toasts[-1] == ("批量确认 4 个字段,涉及 2 篇", False)
    assert rv.note.text().startswith("API 用量")                # the queue was re-read afterwards
    answers.confirm += [True]
    _button(rv, "按来源采纳(filename)").click()
    settle(win)
    assert calls[-1] == (paths.REVIEW_BATCH, {"mode": "source", "sources": ["filename"]})
    assert toasts[-1] == ("按来源确认 3 个字段,涉及 1 篇", False)
    answers.prompt += ["abc"]                            # not a number: the page's `+n || 10`
    _button(rv, "批量补全DOI(≤10次/分)").click()
    settle(win)
    assert calls[-1] == (paths.ENRICH_BATCH, {"limit": 10})
    assert toasts[-1] == ("批量补全完成: 尝试 5,新增 DOI 2,剩余未处理 0", False)
    _button(rv, "批量补全DOI(≤10次/分)").isEnabled()


def test_dups_merge_ask_and_can_be_undone(gui, client, monkeypatch, answers, toasts):
    win = gui
    win.open_dups()
    settle(win)
    dp = win._dialogs["dups"]
    calls = []
    real_get = win.api.get
    real_post = win.api.post

    def get(path, **params):
        if path == paths.DUP_PAPERS:
            return {"count": 1, "items": [{"id": 1, "score": 0.93, "same_doi": True,
                                           "a": {"id": 11, "title": "甲", "folder": "f/a", "year": 2020, "doi": "10.1/x"},
                                           "b": {"id": 12, "title": "乙", "folder": "f/b", "year": 2021, "doi": "10.1/x"},
                                           "suggestion": {"keep": "a", "reasons": ["more files"]}}]}
        if path == paths.MERGES:
            return [{"id": 3, "kept_folder": "f/a", "dropped_folder": "f/b", "undone": False}]
        return real_get(path, **params)

    def post(path, body=None, **params):
        calls.append((path, body))
        if path == paths.MERGE.format(11, 12):
            return {"files_moved": 2, "files_skipped_same_sha": 1, "fields_filled": ["doi"], "merge_log_id": 3}
        if path == paths.MERGE_UNDO.format(3):
            return {"restored_folder": "f/b", "restored_paper_id": 12}
        if path == paths.FILE_STATUS.format(7):
            return {}
        return real_post(path, body, **params)
    monkeypatch.setattr(win.api, "get", get)
    monkeypatch.setattr(win.api, "post", post)
    dp.load_pairs()
    settle(win)
    assert dp.note.text().startswith("疑似同文 1 对")
    keep = _button(dp, "保留此篇")
    assert keep.styleSheet()                             # the suggestion is highlighted, as on the page
    answers.confirm += [False]
    keep.click()
    settle(win)
    assert calls == []
    answers.confirm += [True]
    keep.click()
    settle(win)
    assert calls[-1] == (paths.MERGE.format(11, 12), None)
    assert toasts[-1] == ("合并完成:并入文件 2 个(同哈希跳过 1),补字段 1 个(merge_log#3,可撤销)", False)
    undo = _button(dp, "撤销")
    answers.confirm += [True]
    undo.click()
    settle(win)
    assert calls[-1] == (paths.MERGE_UNDO.format(3), None)
    assert toasts[-1] == ("已恢复独立文献:f/b(新 id 12)", False)
    shot(dp, "18-dups")


def test_dups_file_buttons_toggle_the_mark_without_touching_files(gui, client, monkeypatch):
    win = gui
    win.open_dups()
    settle(win)
    dp = win._dialogs["dups"]
    calls = []
    real_get, real_post = win.api.get, win.api.post
    state = {"status": "indexed"}

    def get(path, **params):
        if path == paths.DUP_FILES:
            return {"count": 1, "items": [{"size": 2048, "files": [{"id": 7, "folder": "f/a", "rel_path": "paper.pdf",
                                                                     "status": state["status"], "sha256": "ab"}]}]}
        return real_get(path, **params)

    def post(path, body=None, **params):
        calls.append((path, body))
        state["status"] = body["status"]
        return {}
    monkeypatch.setattr(win.api, "get", get)
    monkeypatch.setattr(win.api, "post", post)
    dp.load_pairs()
    settle(win)
    btn = _button(dp, "标副本#7")
    btn.click()                                          # 标副本: pure bookkeeping, no confirm
    settle(win)
    assert calls == [(paths.FILE_STATUS.format(7), {"status": "duplicate"})]
    _button(dp, "✓已标副本#7").click()                   # and back
    settle(win)
    assert calls[-1] == (paths.FILE_STATUS.format(7), {"status": "indexed"})
    assert _button(dp, "标副本#7")


# ================================================================ connection / stop / close

def test_when_the_service_cannot_be_reached_it_says_so(gui, monkeypatch, toasts):
    win = gui

    def gone(*_a, **_k):
        raise ApiError("ConnectError: [WinError 10061] 由于目标计算机积极拒绝,无法连接", None)
    with monkeypatch.context() as offline:
        offline.setattr(win.api, "get", gone)
        win.refresh_stats()
        settle(win)
        assert toasts[-1][0].startswith("读取统计:网络不可达") and toasts[-1][1]
        assert "服务不可达" in win.conn.text()
    win.refresh_stats()                                  # back again: the lamp goes green once more
    settle(win)
    assert "已连接" in win.conn.text()


def test_closing_with_a_task_running_asks_first(gui, monkeypatch, answers):
    win = gui
    with monkeypatch.context() as busy:                   # undone before the window is cleaned up
        busy.setattr(win.tasks, "running", lambda: ["获取全文", "批量转MD"])
        win.close()
        assert win.isVisible() and "有 2 个任务还在进行:批量转MD, 获取全文" in answers.confirm_log[-1]
        assert "关窗口后它们的结果不会再显示" in answers.confirm_log[-1]       # attached: the service is not ours
        answers.confirm += [True]
        win.close()
        assert not win.isVisible()


def test_background_close_preserves_workers_and_window_can_be_restored(gui, monkeypatch):
    win = gui
    with monkeypatch.context() as busy:
        busy.setattr(win, "_close_with_tasks", lambda names: "background")
        busy.setattr(win.tasks, "running", lambda: ["获取全文"])
        win.close()
    assert not win.isVisible()
    assert not win.closing and not win.shutdown_sent
    win._restore_from_tray()
    assert win.isVisible()


def test_closing_our_own_service_also_counts_the_browsers_batches_and_sends_the_shutdown_request(gui, monkeypatch,
                                                                                                 answers):
    """owning the service: close = POST /api/v1/shutdown. The real endpoint would os._exit the test
    process - so the call is intercepted here and only checked."""
    win = gui
    sent = []
    # the same signature as the real Client.post: `timeout` is the HTTP timeout, never a query parameter
    monkeypatch.setattr(win.api, "post",
                        lambda path, body=None, timeout=None, **params: sent.append((path, body, params, timeout)))
    monkeypatch.setattr(win, "owns_service", True)
    monkeypatch.setattr(win, "_server_running_jobs", lambda: ["cdp #4"])
    win.close()
    assert sent == [] and win.isVisible()
    assert "关窗口会结束程序并停止后台服务" in answers.confirm_log[-1] and "cdp #4" in answers.confirm_log[-1]
    answers.confirm += [True]
    monkeypatch.setattr(win, "_server_running_jobs", lambda: [])
    win.close()
    assert [s[0] for s in sent] == [paths.SHUTDOWN] and sent[0][1] == {}
    assert sent[0][2] == {} and sent[0][3] == 4.0          # a 4 s limit, in the request - not `?timeout=4.0`
    assert win.shutdown_sent and not win.isVisible()
    win.close()                                          # already stopping: just closes


def test_the_stop_button_and_the_stopped_page(gui, monkeypatch, answers, toasts):
    win = gui
    answers.confirm += [False]
    sent = []
    monkeypatch.setattr(win.api, "post", lambda path, body=None, **k: sent.append(path))
    win.b_shutdown.click()
    assert sent == []
    answers.confirm += [True]
    win.b_shutdown.click()
    settle(win)
    assert sent == [paths.SHUTDOWN]
    labels = [l.text() for l in win.centralWidget().findChildren(QtWidgets.QLabel)]
    assert labels[0] == "服务已停止" and any("start.bat" in t for t in labels)
    assert "服务不可达" in win.conn.text()                 # the lamp no longer claims「已连接」
    assert win.closing is False and win.isVisible()
    shot(win, "19-stopped")


def test_a_failed_shutdown_still_stops_the_page(gui, monkeypatch, answers):
    """The service exits mid-answer - that IS the success path (the page treats it the same)."""
    win = gui
    def cut(*_a, **_k):
        raise ApiError("RemoteProtocolError: 服务器断开", None)   # what httpx raises when the server exits mid-answer
    monkeypatch.setattr(win.api, "post", cut)
    monkeypatch.setattr(win.api, "get", cut)
    answers.confirm += [True]
    win.shutdown_service()
    settle(win)
    assert win._stopping and "服务已停止" in "".join(l.text() for l in win.centralWidget().findChildren(QtWidgets.QLabel))


def test_rejected_shutdown_keeps_the_window_online(gui, monkeypatch, answers, toasts):
    def deny(*_a, **_k):
        raise ApiError("拒绝关闭", 403)
    monkeypatch.setattr(gui.api, "post", deny)
    answers.confirm += [True]
    gui.shutdown_service()
    settle(gui)
    assert not gui._stopping and gui.centralWidget().isVisible()


# ================================================================ the real entry functions
# 2026-12-08: a misspelt Qt name inside gui.run_app kept the window from ever opening on the real
# desktop - while every window test was green, because each of them built MainWindow itself and none
# ran the entry function. The two below do, one with the test transport and one with a real server.

def _show_then_close_when_idle(deadline):
    """In place of MainWindow.show: show it and, once its start-up work is over, close it - what a
    user does who has just had a look. (Hold of the real show is taken here, before it is replaced.)"""
    real_show = MainWindow.show

    def show(self):
        real_show(self)

        def when_idle():
            if not self.tasks.running():                 # the workers are done, their results are
                QtCore.QTimer.singleShot(60, self.close)  # still in the queue: one more round for them
            elif time.time() > deadline:
                self.close()
            else:
                QtCore.QTimer.singleShot(30, when_idle)
        QtCore.QTimer.singleShot(30, when_idle)
    return show


def _forget_look(app):
    """What run_app's theme.apply changes on the one QApplication the tests share (put back after)."""
    font = app.font()
    return app.styleSheet(), font.family(), font.pointSize(), app.style().objectName()


def _restore_look(app, look) -> None:
    style_sheet, family, size, style = look
    app.setStyleSheet(style_sheet)
    font = app.font()
    font.setFamily(family)
    font.setPointSize(size)
    app.setFont(font)
    app.setStyle(style)


def _port_open(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _destroy(windows) -> None:
    """Windows the entry function made: client shut, widget really deleted, the workers' bridge open
    again for the fixture's own window - nothing left behind between tests (a transport's portal
    thread is not a daemon)."""
    from lithub.app.ui import workers
    for win in windows:
        win.closing = True
        try:
            win.api.close()
        except Exception:
            pass                # run_app already shut it on the normal path
        win.deleteLater()
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtWidgets.QApplication.instance().processEvents()
    workers.reopen_bridge()


def test_the_real_entry_opens_the_window_and_returns_when_it_closes(gui, monkeypatch):
    """gui.run_app - what lithub.desktop calls: Qt application, theme, main window, event loop, and
    the exit code once the window is closed."""
    import lithub.main as m
    from lithub.app import gui
    from lithub.app.ui import main_window as main_window_module, theme
    app = QtWidgets.QApplication.instance()
    look, made = _forget_look(app), []
    transport = SyncAsgi(m.app)

    from lithub.core.bootstrap import current_context
    tok = current_context().owner.token("desktop_owner")

    def build(base, owns_service=False, token=None, root=None):   # run_app asks for a window that owns the service;
        made.append((base, owns_service, token))        # this one runs on the test transport instead of HTTP
        win = MainWindow(base, owns_service=False, transport=transport,
                         store=store_mod.MemoryKV(), poll_interval=0.01, token=token)
        made.append(win)
        return win
    monkeypatch.setattr(main_window_module, "MainWindow", build)   # run_app imports it from there
    monkeypatch.setattr(MainWindow, "show", _show_then_close_when_idle(time.time() + 20))
    try:
        result = gui.run_app("http://testserver", owns_service=True, token=tok)
        looked = (app.styleSheet() == theme.STYLE,                    # the page's palette, applied once here
                  QtGui.QGuiApplication.highDpiScaleFactorRoundingPolicy()
                  == QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        win = made[1]
        assert made[0] == ("http://testserver", True, tok) and result == (0, False)
        assert win.conn.text().startswith("● 已连接")                       # it talked to the service
        assert not win.isVisible() and all(looked), looked
    finally:
        _restore_look(app, look)
        _destroy(made[1:])


def test_app_mode_start_up_serves_in_a_thread_and_opens_the_window(gui, tmp_path, monkeypatch):
    """`python -m lithub.desktop` with the app window, start to finish, the way a user runs it: a
    throw-away data folder, a REAL uvicorn server on a free loopback port (started in a background
    thread by lithub.desktop itself), the real gui.run_app, a real window talking to that server
    over HTTP - and closing the window ends main() cleanly, port released.
    POST /api/v1/shutdown is never called in here: it would end the pytest process, and sweep every
    dedicated Chrome window on the machine."""
    import socket
    from lithub import config, desktop
    from lithub.app.ui import main_window as main_window_module, theme
    root = tmp_path / "desktop run"             # a data folder of its own: the fixture's library
    (root / "config").mkdir(parents=True)       # keeps its config next door
    monkeypatch.chdir(tmp_path)                 # main() chdirs into root: this is what gets restored
    monkeypatch.setattr(config, "default_root", lambda: root)
    with socket.socket() as s:                  # never the configured port: a real service may own it
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (root / "config" / "config.local.json").write_text(
        json.dumps({"app": {"port": port}}), encoding="utf-8")
    base = f"http://127.0.0.1:{port}"
    app = QtWidgets.QApplication.instance()
    look, made = _forget_look(app), []

    def build(url, owns_service=False, token=None, root=None):
        made.append((url, owns_service))
        win = MainWindow(url, owns_service=False,     # on purpose: owning it means POST /api/v1/shutdown
                         store=store_mod.MemoryKV(), poll_interval=0.01, token=token)
        made.append(win)
        return win
    monkeypatch.setattr(main_window_module, "MainWindow", build)   # run_app imports it from there
    monkeypatch.setattr(MainWindow, "show", _show_then_close_when_idle(time.time() + 25))
    try:
        code = desktop.main([])
        themed = app.styleSheet() == theme.STYLE
        win = made[1]
        assert made[0] == (base, True) and code == 0 and themed
        assert win.conn.text() == f"● 已连接 {base}" and win.stat_chip.text() != "…"
        assert not _port_open(port)                        # the server thread lithub.desktop started is gone
        assert (root / "data" / "library.db").is_file()   # bootstrap() made the (empty) database here
    finally:
        _restore_look(app, look)
        _destroy(made[1:])


def test_the_columns_fill_the_list_to_the_pixel_at_any_width(gui):
    """The list never needs a horizontal scroll bar: the four text columns share exactly the width
    of the viewport, at any window width and wherever the dividers are. (2026-12-08, real desktop at
    150 %: the splitter's last layout pass narrowed the viewport after the table's resize event had
    been delivered, the columns kept the old width and a scroll bar appeared.)"""
    table = gui.table
    table.set_compact(True)
    app = QtWidgets.QApplication.instance()

    def fits():
        app.processEvents()
        widths = [table.columnWidth(c) for c in range(table.model_.columnCount())]
        return (sum(widths) == table.viewport().width()
                and table.horizontalScrollBar().maximum() == 0), widths
    for size in ((1440, 880), (900, 640), (1300, 800), (760, 560), (1440, 880)):
        gui.resize(*size)
        ok, widths = fits()
        assert ok, (gui.size(), table.viewport().width(), widths)
    for sizes in ([300, 300, 300], [150, 760, 150]):       # what a user does with the dividers
        gui.split.setSizes(sizes)
        ok, widths = fits()
        assert ok, (sizes, table.viewport().width(), widths)
