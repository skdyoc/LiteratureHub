"""导入目录(非破坏性扫描)与导入 PDF(直接入库)。页面用的是 prompt() 和 <input type=file>;
app 里换成系统对话框,同样可以手填路径。"""
from __future__ import annotations

from pathlib import Path

from PySide6 import QtWidgets

from ... import paths
from ...api import ApiError
from .. import theme
from ..workers import ui_call
from ..widgets import confirm

_LAST_ROOT = "lh.import.root"


def import_folder(win) -> None:
    last = win.store.get(_LAST_ROOT) or ""
    dlg = QtWidgets.QDialog(win)
    dlg.setWindowTitle("导入目录")
    dlg.setModal(True)
    dlg.setMinimumWidth(640)
    lay = QtWidgets.QVBoxLayout(dlg)
    lay.addWidget(theme.label("输入要扫描的文献根目录(非破坏性,只读扫描,支持多层嵌套):", wrap=True))
    row = QtWidgets.QHBoxLayout()
    edit = QtWidgets.QLineEdit()
    edit.setObjectName("importRoot")
    edit.setPlaceholderText(r"例如 D:\papers\my-library")
    edit.setText(last)
    edit.returnPressed.connect(dlg.accept)

    def pick() -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(dlg, "选择文献根目录", edit.text() or "")
        if chosen:
            edit.setText(chosen)
    row.addWidget(edit, 1)
    row.addWidget(theme.button("浏览…", slot=pick))
    lay.addLayout(row)
    btns = QtWidgets.QHBoxLayout()
    btns.addStretch(1)
    btns.addWidget(theme.button("导入", "primary", slot=dlg.accept))
    btns.addWidget(theme.button("取消", slot=dlg.reject))
    lay.addLayout(btns)
    if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
        return
    root = edit.text().strip()
    if not root:
        return
    win.store.set(_LAST_ROOT, root)

    def job() -> dict:
        return win.api.post(paths.IMPORT, {"root": root})

    def done(r: dict) -> None:
        papers = r.get("papers") or []
        win.toast(f"导入完成: {len(papers)} 篇; "
                  f"新文件 {sum(x.get('files_new') or 0 for x in papers)} 个; "
                  f"错误 {len(r.get('errors') or [])} 个")
        win.refresh_stats()
        win.refresh_papers()

    def fail(e: Exception) -> None:
        win.toast("导入失败: " + str(e), True)
    win.run("导入目录", job, done=done, fail=fail)


def import_pdf(win) -> None:
    files, _ = QtWidgets.QFileDialog.getOpenFileNames(
        win, "选择要导入的 PDF", win.store.get(_LAST_ROOT) or "",
        "PDF 文件 (*.pdf);;所有文件 (*)")
    if not files:
        return
    win.store.set(_LAST_ROOT, str(Path(files[0]).parent))
    names = [Path(f).name for f in files]

    def job() -> dict:
        parts = [(Path(f).name, Path(f).read_bytes()) for f in files]
        enrich = win.api.setting("import_defaults.enrich")
        return win.api.upload(paths.IMPORT_PDF, parts, enrich=str(enrich if enrich is not None else True).lower())

    def done(j: dict) -> None:
        results = j.get("results") or []
        ok = [r for r in results if r.get("status") == "imported"]
        dup = [r for r in results if r.get("status") == "duplicate_skipped"]
        shown = "、".join(r.get("folder") or "" for r in ok[:3]) + ("…" if len(ok) > 3 else "")
        win.toast(f"PDF 导入:成功 {len(ok)},重复跳过 {len(dup)}" + (f"({shown})" if ok else ""))
        win.refresh_stats()
        win.refresh_papers()
        if ok and confirm(win, f"成功导入 {len(ok)} 篇。立即转 MD(MinerU,每篇约 1-3 分钟)?"):
            win.run("导入后转MD", _convert_imported, win,
                    [(r.get("paper_id"), r.get("folder") or "") for r in ok])

    def fail(e: Exception) -> None:
        win.toast("导入失败: " + str(e), True)
    win.run(f"导入PDF({len(names)} 个)", job, done=done, fail=fail)


def _convert_imported(win, items: list[tuple]) -> None:
    """The follow-up the page offers after a PDF import: convert each new paper."""
    for pid, folder in items:
        ui_call(win.toast, f"转MD中:{folder[:40]}…")
        try:
            win.api.post(paths.CONVERT.format(pid))
        except ApiError as e:
            ui_call(win.toast, f"转MD失败 {folder[:30]}: {e}", True)
    ui_call(win.toast, "导入后的转MD流程结束")
