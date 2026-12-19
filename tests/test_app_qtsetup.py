"""lithub.app.qtsetup:导入 PySide6 之前必须先摆平的两件事(都是在这台机器的真机上踩出来的)。

- 旧 ICU 抢在系统那份前面(2026-12-07,Qt 根本导入不了);
- 旧版 VC++ 运行库先一步进进程(2026-12-08,导入 Qt 时访问冲突)。

「PyMuPDF 先于 Qt、进程直接崩」的那个顺序要在**新进程**里才复现得出来,
在 ``tests/test_desktop.py`` 的 selftest 用例里。
"""
from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from lithub.app import qtsetup

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows DLL search order")


@pytest.fixture()
def pyside():
    folder = qtsetup.pyside_dir()
    if folder is None:
        pytest.skip("PySide6 is not installed")
    return folder


def test_importing_lithub_puts_pysides_own_runtime_in_the_process_first(pyside):
    """`import lithub` 就把 PySide6 自带的那几个运行库按完整路径加载进来——那一定早于项目里
    任何会按名字加载到旧版的模块(``import pymupdf`` 就够把旧版带进来)。"""
    loaded = qtsetup.preload_runtime()            # already done by `import lithub`; idempotent
    assert loaded == [n for n in qtsetup._VC_RUNTIME if (pyside / n).is_file()]
    assert loaded, "PySide6 ships its VC++ runtime next to the Qt libraries"
    assert qtsetup._shadowed_runtime == []        # nothing of the same name got in before it
    assert qtsetup.unloaded_runtime() == []       # and nothing failed to load
    for name in loaded:                           # and each one really is THAT file
        assert os.path.samefile(qtsetup.loaded_path(name), pyside / name), name


def test_preload_runtime_loads_nothing_twice(monkeypatch):
    first = qtsetup.preload_runtime()             # settled now, one way or the other

    def refuse(*_a, **_k):
        raise AssertionError("运行库已经加载过:第二次调用不该再加载任何东西")
    monkeypatch.setattr(qtsetup.ctypes, "WinDLL", refuse)
    assert qtsetup.preload_runtime() == first == qtsetup.runtime_preloaded()


def test_ensure_does_not_probe_the_icu_again_once_qt_is_in(monkeypatch):
    """已经导入过之后再调:什么也不做。再按名字探测一次,只会把旧 ICU 又加载进来一遍。"""
    try:
        first = qtsetup.ensure()
    except ImportError as e:
        pytest.skip(f"Qt cannot be imported here: {e}")
    assert "PySide6.QtCore" in sys.modules

    def refuse():
        raise AssertionError("Qt 已经在进程里:不该再探测 ICU")
    monkeypatch.setattr(qtsetup, "_shadowed", refuse)
    monkeypatch.setattr(qtsetup, "_preload_system_icu", refuse)
    monkeypatch.setattr(qtsetup.ctypes, "WinDLL", refuse)
    assert qtsetup.ensure() == first == qtsetup.preloaded()


def test_preload_asks_by_name_what_got_in_first(tmp_path, monkeypatch, pyside):
    """预加载之前先按**模块名**查进程里已有的那一份。不能靠「加载完再核对路径」:旧版先进了进程,
    再按完整路径加载一份得到的是第二个同名模块(路径当然是对的),而 Qt 之后按名字绑定的仍是
    先加载的旧版——2026-12-08 那一版检测就是这样不触发、照样崩的。"""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "msvcp140.dll").write_bytes(b"MZ")
    _fresh_state(monkeypatch)
    by_name = {name: None for name in qtsetup._VC_RUNTIME}
    by_name["msvcp140.dll"] = str(elsewhere / "msvcp140.dll")        # somebody else's copy, already in
    by_name["msvcp140_1.dll"] = str(pyside / "msvcp140_1.dll")       # ours, already in
    monkeypatch.setattr(qtsetup, "loaded_path", lambda name: by_name.get(name))
    calls = []

    def fake_windll(path, winmode=0):
        calls.append(Path(path).name)
        by_name[Path(path).name] = path            # loaded by full path: now that is what the name means
        return types.SimpleNamespace(_handle=0)
    monkeypatch.setattr(qtsetup.ctypes, "WinDLL", fake_windll)
    monkeypatch.setattr(qtsetup, "_file_version", lambda path: None)   # the fake DLLs have no version
    shipped = [n for n in qtsetup._VC_RUNTIME if (pyside / n).is_file()]
    fresh = [n for n in shipped if n not in ("msvcp140.dll", "msvcp140_1.dll")]     # not in the process yet
    mine = qtsetup.preload_runtime()
    assert calls == fresh
    assert mine == [n for n in shipped if n != "msvcp140.dll"]       # ours in place - never loaded twice
    assert qtsetup._shadowed_runtime == [("msvcp140.dll", str(elsewhere / "msvcp140.dll"))]
    assert qtsetup._stale_runtime() == []            # its version cannot be read: no reason to block
    assert qtsetup.preload_runtime() == mine and calls == fresh      # again: nothing loaded


def test_an_older_runtime_that_got_in_first_is_refused_with_a_reason(tmp_path, monkeypatch, pyside):
    """预加载时同名文件已经在进程里,而且比 PySide6 自带的旧:拒绝导入 Qt,并说明是哪一份、在哪、
    多旧——而不是带着它去导入,然后让进程无声无息地崩掉(2026-12-08 退出码 0xC0000005)。"""
    old = tmp_path / "msvcp140.dll"
    old.write_bytes(b"MZ")
    ours = (14, 44, 35211, 0)
    monkeypatch.setattr(qtsetup, "_shadowed_runtime", [("msvcp140.dll", str(old))])

    def versions(path, theirs):
        return theirs if str(path) == str(old) else ours
    monkeypatch.setattr(qtsetup, "_file_version", lambda p: versions(p, (14, 27, 29016, 0)))
    stale = qtsetup._stale_runtime()
    assert [s[:2] for s in stale] == [("msvcp140.dll", str(old))]
    text = qtsetup._stale_runtime_text(stale)
    for part in ("msvcp140.dll", str(old), "14.27.29016.0", "14.44.35211.0", "PyMuPDF"):
        assert part in text, part

    for theirs in ((14, 51, 36247, 0), ours, None):     # newer, the same, unknown: no reason to block
        monkeypatch.setattr(qtsetup, "_file_version", lambda p, t=theirs: versions(p, t))
        assert qtsetup._stale_runtime() == [], theirs


def _fresh_state(monkeypatch) -> None:
    """As if none of the runtime files had been handled yet (in the pytest process they all were,
    long before this file runs)."""
    monkeypatch.setattr(qtsetup, "_runtime", [])
    monkeypatch.setattr(qtsetup, "_shadowed_runtime", [])
    monkeypatch.setattr(qtsetup, "_settled", set())
    monkeypatch.setattr(qtsetup, "_unloaded_runtime", [])


def test_a_runtime_file_that_will_not_load_is_named_never_skipped(tmp_path, monkeypatch, pyside):
    """放不进去的带着原因记在 ``unloaded_runtime()`` 里,自检照实列出;其余的照放。
    2026-12-08 之前这里是一个无声的 ``continue``:打进包里的程序自检说「先加载了 2 个」,而 PySide6 的
    目录里有 4 个文件——对不上,却看不出是哪两个、为什么(冻结包里的依赖比源码安装的少)。"""
    _fresh_state(monkeypatch)
    by_name = {name: None for name in qtsetup._VC_RUNTIME}

    def refuse_the_first_c_plus_plus_file(path, winmode=0):
        if Path(path).name == "msvcp140.dll":
            raise OSError(126, "找不到指定的模块。", None, 126)     # as a failed LoadLibrary reports it
        by_name[Path(path).name] = str(path)            # loaded: the name now means this file
        return types.SimpleNamespace(_handle=0)
    monkeypatch.setattr(qtsetup, "loaded_path", lambda name: by_name.get(name))
    monkeypatch.setattr(qtsetup.ctypes, "WinDLL", refuse_the_first_c_plus_plus_file)
    shipped = [n for n in qtsetup._VC_RUNTIME if (pyside / n).is_file()]
    assert qtsetup.preload_runtime() == [n for n in shipped if n != "msvcp140.dll"]
    assert qtsetup.unloaded_runtime() == [("msvcp140.dll", "[WinError 126] 找不到指定的模块。")]
    assert qtsetup.preload_runtime() == [n for n in shipped if n != "msvcp140.dll"]   # not retried, not doubled
    assert len(qtsetup.unloaded_runtime()) == 1


def test_a_preload_interrupted_halfway_is_finished_by_the_next_call(tmp_path, monkeypatch, pyside):
    """预加载中途被异常打断(``lithub/__init__.py`` 会吞掉它、保住 import):再调时**接着放后面的**。
    2026-12-08 之前这里是「列表非空就直接返回」——出过事的那一次永远停在半路,剩下的文件再也没人放,
    而且没有任何迹象。"""
    _fresh_state(monkeypatch)
    by_name = {name: None for name in qtsetup._VC_RUNTIME}
    shipped = [n for n in qtsetup._VC_RUNTIME if (pyside / n).is_file()]
    asked = []                                     # how often the third file's name was looked up

    def load(path, winmode=0):
        by_name[Path(path).name] = str(path)
        return types.SimpleNamespace(_handle=0)

    def lookup(name):
        if name == shipped[2]:
            asked.append(name)
            if len(asked) == 2:                    # right after it was loaded: something goes wrong
                raise FileNotFoundError(2, "系统找不到指定的文件。", None, 2)
        return by_name.get(name)
    monkeypatch.setattr(qtsetup, "loaded_path", lookup)
    monkeypatch.setattr(qtsetup.ctypes, "WinDLL", load)
    with pytest.raises(FileNotFoundError):
        qtsetup.preload_runtime()
    assert qtsetup.runtime_preloaded() == shipped[:2]        # the first two are in the process
    assert qtsetup.preload_runtime() == shipped              # the call after that finishes the job ...
    assert qtsetup.preload_runtime() == shipped and len(asked) == 3     # ... and does it only once
    assert qtsetup.unloaded_runtime() == [] and qtsetup._shadowed_runtime == []


def test_prepare_puts_things_right_without_importing_qt(monkeypatch):
    """qtsetup.prepare():只摆平前置条件,不导入 Qt——别的进程(打包时 PyInstaller 的隔离子进程)用它。"""
    qt_modules = lambda: {m for m in sys.modules if m.startswith(("PySide6", "shiboken6"))}  # noqa: E731
    before = qt_modules()
    monkeypatch.setattr(qtsetup, "_prepared", False)
    monkeypatch.setattr(qtsetup, "_shadowed", lambda: False)     # the ICU probe is not this test's business
    qtsetup.prepare()
    assert qtsetup._prepared is True and qt_modules() == before
    stale = qtsetup._stale_runtime
    monkeypatch.setattr(qtsetup, "_prepared", False)
    monkeypatch.setattr(qtsetup, "_stale_runtime",
                        lambda: [("msvcp140.dll", "elsewhere", (1, 0, 0, 0), (2, 0, 0, 0))])
    with pytest.raises(ImportError):
        qtsetup.prepare()
    assert qtsetup._prepared is False             # not done: the next call says so again
    monkeypatch.setattr(qtsetup, "_stale_runtime", stale)


def test_the_build_site_hook_lets_any_process_import_qt_directly(tmp_path):
    """PyInstaller 的 PySide6 钩子在它自己的隔离子进程里直接 ``import PySide6.QtCore``,不经过
    lithub.app.qtsetup。build.bat 把 packaging/build-site 放进 PYTHONPATH,那里的 sitecustomize
    在每个进程启动时把 Qt 的前置条件摆平(``qtsetup.prepare``,不导入 Qt)。少了它:钩子读不到
    Qt 的库信息,PyInstaller 只警告一声,打出一个没有任何 Qt 库的包(2026-12-08)。"""
    from lithub import config
    build_site = config.PACKAGE_ROOT / "packaging" / "build-site"
    assert (build_site / "sitecustomize.py").is_file()
    plain = {k: v for k, v in os.environ.items()
             if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
             and k.upper() != "PYTHONPATH"}
    # the worst order on this machine: PyMuPDF first (it brings the old VC++ runtime in), then Qt
    code = ("import pymupdf\n"
            "from PySide6 import QtCore, QtWidgets\n"
            "print('Qt', QtCore.qVersion(), QtWidgets.QApplication.staticMetaObject.className())\n")
    hooked = dict(plain, PYTHONPATH=str(build_site))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, env=hooked,
                       cwd=str(tmp_path), timeout=180)
    assert r.returncode == 0 and b"Qt 6." in r.stdout, (r.returncode, r.stdout[-800:], r.stderr[-1500:])
    assert b"lithub build" not in r.stderr                      # prepare() had nothing to complain about

    if qtsetup._stale_runtime():
        # only assert the no-hook failure when this Python build really has an old runtime loaded
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, env=plain,
                           cwd=str(tmp_path), timeout=180)
        assert r.returncode != 0, r.stdout[-800:]


def test_file_version_reads_the_version_resource(tmp_path):
    notepad = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "notepad.exe"
    if notepad.is_file():
        version = qtsetup._file_version(str(notepad))
        assert version and len(version) == 4 and all(isinstance(p, int) for p in version)
    plain = tmp_path / "plain.txt"
    plain.write_text("no resource here", encoding="utf-8")
    assert qtsetup._file_version(str(plain)) is None
    broken = tmp_path / "broken.dll"
    broken.write_bytes(b"MZ" + b"\x00" * 64)
    assert qtsetup._file_version(str(broken)) is None
    assert qtsetup._file_version(str(tmp_path / "not-there.dll")) is None


def test_runtime_copies_next_to_the_python_report_only_what_exists(pyside):
    """解释器目录里有同名文件时如实列出来(版本是读出来的,不是猜的);没有就是空。"""
    copies = qtsetup.runtime_copies_next_to_python()
    for name, path, version in copies:
        assert name in qtsetup._VC_RUNTIME and Path(path).is_file() and Path(path).name == name
        assert version == qtsetup._version_text(qtsetup._file_version(path))
