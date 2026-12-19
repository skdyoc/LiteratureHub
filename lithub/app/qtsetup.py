r"""导入 PySide6 之前的环境准备——这台机器上 Qt 起先根本导入不了,后来又会在导入时崩溃,两件事都在这里解决。
(原始字符串:说明里有 ``…\shiboken6\`` 这样的路径,反斜杠不该被当成转义。)

一、ICU(2026-12-07):DLL load failed while importing QtCore
--------------------------------------------------------
conda / Anaconda 基座的 Python 会把 ``<base>\Library\bin`` 登记进 DLL 搜索路径,那里有一份
带版本后缀的旧 ICU(导出名形如 ``ucnv_open_64``);而 Qt6Core 按 ``icuuc.dll`` 这个名字导入
**不带后缀**的 ``ucnv_open`` 等 20 个函数——那是 Windows 10 1703 起系统自带的那份。用户目录排在
System32 前面,旧副本先被加载,于是::

    ImportError: DLL load failed while importing QtCore: 找不到指定的程序

(2026-12-07 在 Anaconda 2020 年安装上的 .venv 里实测。定位它花了很多工夫:中途怀疑过
Anaconda 根目录 2020 年的 VC++ 运行库、2018 年的 ``ucrtbase.dll``、以及几个悬空的
``api-ms-win-*`` 转发文件——都不是,真正缺的函数在 ``icuuc.dll``。查这类问题的可靠办法:
用 ``LdrRegisterDllNotification`` 记下真实的加载序列,再对每个二进制的导入表逐条解析到
进程里**实际**绑定到的那个文件。)

解法(不改用户的 Anaconda):先按名字加载一次 ``icuuc.dll``,看它有没有 ``ucnv_open``——

- 有:这台机器没有旧副本抢位(或者根本没有),什么都不做;
- 没有:先把这份旧副本卸掉,再把 System32 的 ICU **按完整路径**加载进来——已加载的同名模块
  优先,之后 Qt 再按名字找 ``icuuc.dll`` 用的就是这一份。

不靠「先导入 Qt、失败了再补救」:那样每次都要先经历一次加载失败。

二、VC++ 运行库(2026-12-08:``--selftest`` 的退出码是 0xC0000005)
------------------------------------------------------------------
PySide6 的目录里自带 ``msvcp140.dll`` / ``vcruntime140_1.dll``(14.44);Anaconda 根目录——也就是这个
解释器的「应用程序目录」——另有同名的一对,是 2020 年的 14.27;System32 里是更新的 14.51。
Windows 解析按名字加载的 DLL 时**先进进程的那一份算数**:谁第一个需要 ``msvcp140.dll``,
整个进程就都用那一份。

- Qt 先加载:拿到自带的新版,之后别的模块也用这一份——pytest 进程与 app 模式的启动顺序都是
  这样,一切正常(测试全绿,真机却出错,原因就在这个顺序差别上);
- PyMuPDF 先加载(``import pymupdf`` 就够,不必调用任何功能):它按名字拿到的是 Anaconda 根目录的
  旧版,之后 ``import PySide6.QtCore`` 直接访问冲突。``--selftest`` 先查 PDF 再查界面,正好踩中:
  界面一项没跑到进程就没了,前面的输出还躺在缓冲区里没刷进管道。

解法:在**任何模块有机会加载旧版之前**,把 PySide6 自带的运行库按完整路径加载进进程
(``preload_runtime``;``lithub/__init__.py`` 一进来就调它,那一定早于项目里的任何 import)。
万一预加载时旧版已经在进程里(有人比 ``import lithub`` 更早导入了 PyMuPDF 之类),那就救不回来了:
按完整路径再加载一份得到的是第二个同名模块,Qt 之后按名字绑定时用的仍是先加载的旧版。所以这种
情况下按模块名查出来、记下它来自哪;它比 PySide6 自带的旧时,``ensure()`` 如实拒绝并说明原因,
而不是带着旧运行库去导入 Qt、让进程无声无息地崩掉。

打进包以后(PyInstaller)顺序又不一样,如实记下(2026-12-08 核对):PyInstaller 给 PySide6 加的运行时
钩子 ``pyi_rth_pyside6`` 跑在入口脚本**之前**,它直接 ``import PySide6.QtCore``,不经本模块。它带进
进程的是 ``_internal\shiboken6\`` 里的那一份运行库(同为 14.44:Python 加载扩展模块时会到它自己所在
的目录找依赖)。随后 ``import lithub`` 预加载时按名字查到 ``vcruntime140_1.dll`` / ``msvcp140.dll``
已经在,记进 ``shadowed_runtime()``——版本不旧,不拦。所以冻结包的自检写的是「先加载了 2 个
(msvcp140_1、msvcp140_2)……同名文件先在进程里:vcruntime140_1.dll、msvcp140.dll ← …\shiboken6\」:
这是对的,不是缺了两个。包的顶层另有一份 Anaconda 的 14.27(`_internal\MSVCP140.dll`、`VCRUNTIME140_1.dll`:
PyInstaller 给 PyMuPDF 解析依赖时从解释器旁边收进来的),PyMuPDF 按名字导入的就是这个名字——没人绑定到旧版,
因为先加载的那一份才算数:钩子放进来的 14.44 在前,本模块的预加载是第二道(钩子不在、或顺序变成 PyMuPDF
在前时,靠的是它)。

查这类问题的可靠办法:对比「做某件事前后」进程里已加载的 DLL 清单(``EnumProcessModules``),
逐个看同名文件各自从哪个目录加载、版本号是多少;冻结进程里没法这样看,就让**它自己的自检**把
每个文件的下场(放进去几个、谁先在、哪个没放进去及原因)如实打印出来(2026-12-08:原先失败只是一声
``continue``,数字对不上却看不出原因,追了很久)。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import importlib.util
import os
import sys
from pathlib import Path

_WIN = sys.platform == "win32"

_ICU = ("icuuc.dll", "icuin.dll")
#: Qt6Core 从 icuuc.dll 导入的不带版本后缀的函数之一:旧副本上没有它
_PROBE = b"ucnv_open"
#: PySide6 随包发行的 VC++ 运行库(2026-12-08 核对 PySide6 6.12.1 的目录);自己的目录里没有的跳过
_VC_RUNTIME = ("vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
               "msvcp140_codecvt_ids.dll")

#: 这次运行里为了绕开旧副本而预加载的系统 ICU(多半是空的;自检里如实显示)
_preloaded: list[str] = []
#: 进程里确实是 PySide6 那一份的运行库
_runtime: list[str] = []
#: (文件名, 它的路径):预加载时同名文件已经先一步在进程里——之后按名字加载到的会是它,不是 PySide6 的
_shadowed_runtime: list[tuple[str, str]] = []
#: 处理过的文件名:放进进程了,或者没放进去、已经带着原因记下了。**逐个记,不整体记**:
#: 中途出异常时,前面的不用重来,后面的也不会被当成「做过了」
_settled: set[str] = set()
#: (文件名, 原因):PySide6 自带的运行库没能放进进程。多半不影响 Qt(按名字还能找到系统里的那一份),
#: 但这是「预加载没有完全做到」的事实,自检里如实列出,不悄悄跳过
_unloaded_runtime: list[tuple[str, str]] = []


def preloaded() -> list[str]:
    return list(_preloaded)


def runtime_preloaded() -> list[str]:
    """已经放进进程的 PySide6 自带运行库(文件名)。"""
    return list(_runtime)


def unloaded_runtime() -> list[tuple[str, str]]:
    """(文件名, 原因):PySide6 自带、却没能放进进程的运行库;都放进去了就是空。"""
    return list(_unloaded_runtime)


def shadowed_runtime() -> list[tuple[str, str]]:
    """(文件名, 路径):同名的运行库在预加载之前就已经在进程里——Qt 之后绑定的是那一份,不是 PySide6 的。
    ``ensure()`` 只在它比 PySide6 自带的**旧**时才拦;留在这里的其余情况是「另一份不旧」,如实可查。"""
    return list(_shadowed_runtime)


def pyside_dir() -> Path | None:
    """PySide6 的安装目录——只看位置,不导入它;没装(或者装坏了找不到)就是 None。"""
    try:
        spec = importlib.util.find_spec("PySide6")
    except Exception:                   # 那是别的模块该报告的事:这里只回答「在哪」
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(next(iter(spec.submodule_search_locations)))


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    k32.GetProcAddress.restype = ctypes.c_void_p
    k32.FreeLibrary.argtypes = [ctypes.c_void_p]
    k32.FreeLibrary.restype = ctypes.c_int
    k32.GetModuleFileNameW.argtypes = [ctypes.c_void_p, wt.LPWSTR, wt.DWORD]
    k32.GetModuleFileNameW.restype = wt.DWORD
    return k32


def loaded_path(name: str) -> str | None:
    """进程里叫这个名字的模块是从哪个文件加载的;没加载过就是 None。
    按名字查——这正是之后任何模块 ``import msvcp140.dll`` 时会绑定的那一份(同名模块加载了
    两份的话,是先加载的那一份)。"""
    k32 = _kernel32()
    k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    k32.GetModuleHandleW.restype = ctypes.c_void_p
    handle = k32.GetModuleHandleW(name)
    if not handle:
        return None
    buf = ctypes.create_unicode_buffer(32768)
    k32.GetModuleFileNameW(handle, buf, len(buf))
    return buf.value


def _file_version(path: str) -> tuple[int, int, int, int] | None:
    """版本资源里的四段版本号;没有版本资源、读不到,都是 None。"""
    ver = ctypes.WinDLL("version")
    ver.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, wt.DWORD]
    ver.GetFileVersionInfoSizeW.restype = wt.DWORD
    ver.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wt.LPCWSTR,
                                   ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT)]
    size = ver.GetFileVersionInfoSizeW(path, 0)
    if not size:
        return None
    data = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, data):
        return None
    out = ctypes.c_void_p()
    used = wt.UINT()
    if (not ver.VerQueryValueW(data, "\\", ctypes.byref(out), ctypes.byref(used))
            or not out.value or used.value < 16):
        return None
    signature, _struct, high, low = ctypes.cast(out, ctypes.POINTER(wt.DWORD * 4)).contents
    if signature != 0xFEEF04BD:         # VS_FIXEDFILEINFO 的签名
        return None
    return high >> 16, high & 0xFFFF, low >> 16, low & 0xFFFF


def _version_text(version) -> str:
    return ".".join(str(part) for part in version) if version else "版本未知"


# ---------------------------------------------------------------- VC++ runtime
def preload_runtime() -> list[str]:
    """把 PySide6 自带的 VC++ 运行库按完整路径先放进进程,赶在任何模块按名字加载到旧版之前
    (见模块开头的「二」)。返回进程里确实是 PySide6 那一份的文件名:没装 PySide6、它的目录里
    没有这些文件、不是 Windows——都是空。重复调用什么也不做。

    先按**模块名**查一遍:同名文件已经在进程里,记下它来自哪(``_shadowed_runtime``)——那才是 Qt
    之后会绑定的那一份。不能靠「加载完再核对路径」:旧版先进了进程之后再按完整路径加载一份,
    得到的是**第二个同名模块**(路径当然是对的),而 Qt 按名字绑定时用的仍是先加载的旧版
    (2026-12-08 实测:靠加载后核对的那一版检测根本不触发,照样崩)。

    进度逐个文件记(``_settled``):放进去了的、带着原因记下没放进去的(``unloaded_runtime()``),
    再调都不重做;没记到的接着做。**不能「列表非空就当作做完了」**——``lithub/__init__.py`` 会吞掉
    这里的异常保住 import,那样一来中途出过事的那一次就永远停在半路,后面的文件再也没人放。"""
    if not _WIN:
        return []
    folder = pyside_dir()
    if folder is None:
        return []
    for name in _VC_RUNTIME:
        if name in _settled:
            continue
        path = folder / name
        if not path.is_file():
            continue                        # 这份 PySide6 没带它(打进包里的比源码安装的少)
        already = loaded_path(name)
        if already is None:                 # ours, loaded by full path, checked by name afterwards
            try:
                ctypes.WinDLL(str(path), winmode=0)
            except Exception as e:          # 记下原因就好:这里不许出事,后面的文件还要继续放
                _unloaded_runtime.append((name, str(e).strip() or type(e).__name__))
                _settled.add(name)
                continue
            already = loaded_path(name)
        if already and os.path.samefile(already, path):
            _runtime.append(name)           # 按名字查到的正是这一份:Qt 之后绑定的就是它
        elif already:
            _shadowed_runtime.append((name, already))    # somebody else's copy got in first
        else:
            _unloaded_runtime.append((name, "加载之后按名字找不到这个模块"))
        _settled.add(name)
    return list(_runtime)


def _stale_runtime() -> list[tuple[str, str, tuple, tuple]]:
    """(文件名, 进程里那一份的路径, 它的版本, PySide6 自带的版本):先一步在进程里的同名运行库
    比 PySide6 自带的**旧**——Qt 用它会崩的那一种。版本读不到的不算:没有理由拦着。"""
    folder = pyside_dir()
    out = []
    for name, loaded in _shadowed_runtime:
        theirs = _file_version(loaded)
        ours = _file_version(str(folder / name)) if folder else None
        if theirs and ours and theirs < ours:
            out.append((name, loaded, theirs, ours))
    return out


def _stale_runtime_text(stale) -> str:
    lines = "".join(
        f"\n    {name}:进程里的是 {loaded}({_version_text(theirs)}),"
        f"PySide6 自带的是 {_version_text(ours)}" for name, loaded, theirs, ours in stale)
    return ("进程里已经先加载了一份比 PySide6 自带版本更旧的 VC++ 运行库,Qt 6 用它会崩溃"
            "(2026-12-08 实测:导入时访问冲突)。" + lines
            + "\n  常见原因:导入 lithub 之前先导入了 PyMuPDF、lxml 这类同样要用这份运行库的库"
              "(Anaconda 根目录里常有一份旧版)。请让 lithub 先导入(先启动 LiteratureHub 也一样),"
              "再导入其它库")


def runtime_copies_next_to_python() -> list[tuple[str, str, str]]:
    """(文件名, 路径, 版本):解释器所在目录里与 PySide6 自带运行库同名的文件。「应用程序目录」排在
    DLL 搜索顺序的最前面,同名文件放在这里就抢得到 PySide6 前面——自检据此如实说明预加载不是多余的。"""
    folder = pyside_dir()
    if folder is None:
        return []
    out = []
    for name in _VC_RUNTIME:
        if not _file_version(str(folder / name)):
            continue
        # venv 里 sys.executable 是那个启动器,真正的进程是基座解释器:应用程序目录是后者
        for base in dict.fromkeys((Path(sys.executable).parent, Path(sys.base_prefix))):
            copy = base / name
            if copy.is_file():
                out.append((name, str(copy), _version_text(_file_version(str(copy)))))
    return out


# ---------------------------------------------------------------- ICU
def _system_icu() -> Path:
    return Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"


def _shadowed() -> bool:
    """Is a suffixed-only ICU first in line for the name ``icuuc.dll``?
    When yes, that copy is unloaded again so the system one can take its place."""
    try:
        mod = ctypes.WinDLL("icuuc.dll")         # 按名字:走与 Qt 的静态导入相同的查找顺序
    except OSError:
        return False                             # 这个名字找不到文件:轮到 Qt 时自然用 System32 的
    k32 = _kernel32()
    if k32.GetProcAddress(mod._handle, _PROBE):
        return False                             # 健康:这正是 Qt 稍后要用的那一份,留着
    k32.FreeLibrary(mod._handle)                 # 旧副本:卸掉(不卸的话同名模块会一直占着位)
    return True


def _preload_system_icu() -> list[str]:
    sys32 = _system_icu()
    done = []
    for name in _ICU:
        path = sys32 / name
        if not path.is_file():
            continue
        try:
            ctypes.WinDLL(str(path), winmode=0)
            done.append(name)
        except OSError:
            pass
    return done


#: 两件事都摆平过了(prepare 只做一遍)
_prepared = False


def prepare() -> None:
    """把导入 PySide6 之前该摆平的都摆平——运行库、ICU——但**不导入 Qt**。给「别的进程也要能导入
    Qt」的场合用:打包时 PyInstaller 的隔离子进程经 sitecustomize 调它(见 ``packaging/build-site``)。
    做一遍就记住;摆不平就抛 ImportError(原因原样带着),而且下次调用还会再报。"""
    global _preloaded, _prepared
    if not _WIN or _prepared:
        return
    preload_runtime()
    stale = _stale_runtime()
    if stale:
        raise ImportError(_stale_runtime_text(stale))
    if _shadowed():
        _preloaded = _preload_system_icu()
        k32 = _kernel32()
        probe = ctypes.WinDLL(str(_system_icu() / "icuuc.dll"), winmode=0)
        if not k32.GetProcAddress(probe._handle, _PROBE):
            _preloaded = []
            raise ImportError("系统自带的 icuuc.dll 也提供不了 ucnv_open:这个环境里 Qt 6 导入不了。"
                              "常见原因:另一个模块已经先加载了一份带版本后缀的旧 ICU(conda 的 "
                              "Library\\bin 里就有)——请把 PySide6 装在不含它的 Python 环境里")
    _prepared = True


def ensure() -> list[str]:
    """保证 ``PySide6.QtCore`` 可以导入;返回为此预加载的系统 ICU 文件(多半是空的)。

    导入不了就抛 ImportError(原因原样带着,由调用方如实显示)。本包里所有 ``import PySide6``
    都必须发生在它之后——``lithub.app.ui`` 一导入就先调它,``gui.run_app`` 也先调它。
    已经导入过之后再调,什么也不做:再按名字探测一次 ICU,只会把旧副本又加载进来一遍。"""
    if not _WIN:
        import PySide6.QtCore  # noqa: F401
        return []
    if "PySide6.QtCore" in sys.modules:
        return preloaded()
    prepare()
    import PySide6.QtCore  # noqa: F401
    return _preloaded
