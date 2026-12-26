"""链路注册表:发现内置链路与热插拔链路,加载失败如实报出来。

写法照 ``connectors/cdp_publishers`` 的 ``collect()``:一个文件一条链路,文件里定义
名为 ``Chain``、继承 ``AcquireChain`` 的类,下划线开头的文件不算。

两处来源:

- 内置:``lithub/acquire/chains/*.py``。只在第一次用到时导入一次,改了要重启服务
  (与出版商插件一样)。
- 热插拔:数据根下的 ``extensions/acquire/*.py``(配置键 ``acquire.extensions_dir``)。
  每次列举都重新扫一遍目录,文件变了(mtime/size)就重载,删了就消失。

热插拔目录里的文件是**会被执行的 Python 代码**:只放自己写的、或审过的 AI 写的文件。
这是本机的单用户程序,那里面的代码和本项目自身代码是同一个信任级别。
"""
from __future__ import annotations

import importlib
import importlib.util
import pkgutil
import re
import sys
import threading
from pathlib import Path
from typing import Any

from .base import CHAIN, FRAMEWORK, AcquireChain

#: NAME 的合法形式:它出现在 API 路径之外的 JSON、配置与界面记忆里
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
DEFAULT_EXTENSIONS_DIR = "extensions/acquire"

_LOCK = threading.RLock()
_builtins: list[AcquireChain] | None = None
_builtin_errors: list[dict[str, str]] = []
#: 文件的完整路径 -> ((mtime_ns, size), 链路)。按路径而不按文件名做键:
#: 换了 extensions_dir 之后,同名文件不能被当成「没变」而沿用旧实例。
_external: dict[str, tuple[tuple, AcquireChain]] = {}


def _err(e: BaseException) -> str:
    return f"{type(e).__name__}: {str(e)[:200]}"


def extensions_dir(cfg=None) -> Path:
    """热插拔链路目录:相对路径按数据根解析(源码运行=项目目录,打包后=exe 所在目录)。"""
    rel = DEFAULT_EXTENSIONS_DIR
    if cfg is not None:
        try:
            rel = cfg.get("acquire.extensions_dir") or DEFAULT_EXTENSIONS_DIR
        except Exception:
            pass
        if hasattr(cfg, "resolve_data_path"):
            return Path(cfg.resolve_data_path(rel))
    p = Path(str(rel))
    if p.is_absolute():
        return p
    from ..config import default_root
    return Path(default_root()) / p


def _chain_from(module: Any, where: str) -> AcquireChain:
    """校验一个链路文件并返回它的链路实例;任何问题都抛异常,由调用方记进 errors。"""
    cls = getattr(module, "Chain", None)
    if not (isinstance(cls, type) and issubclass(cls, AcquireChain)):
        raise TypeError("需要定义一个名为 Chain、继承 lithub.acquire.base.AcquireChain 的类")
    chain = cls()
    name = getattr(chain, "NAME", "")
    if not _NAME_RE.match(name or ""):
        raise ValueError(f"NAME 必须形如 ^[a-z][a-z0-9_]*$(现在是 {name!r})")
    if not (getattr(chain, "LABEL", "") or "").strip():
        raise ValueError("LABEL 不能为空(界面上靠它认出这条链路)")
    if chain.EXECUTION not in (FRAMEWORK, CHAIN):
        raise ValueError(f"EXECUTION 只能是 {FRAMEWORK!r} 或 {CHAIN!r}(现在是 {chain.EXECUTION!r})")
    if chain.EXECUTION == FRAMEWORK and type(chain).fetch is AcquireChain.fetch:
        raise TypeError("framework 型链路必须实现 fetch()")
    if chain.EXECUTION == CHAIN and type(chain).run_batch is AcquireChain.run_batch:
        raise TypeError("chain 型链路必须实现 run_batch()")
    # 开关声明错了要如实报:声明过的开关才会出现在页面「设置」里,一个坏的不能让它
    # 连同其余开关一起从窗口里消失
    from ..settings import Switch
    keys: set[str] = set()
    for sw in getattr(chain, "SWITCHES", ()) or ():
        if not isinstance(sw, Switch):
            raise TypeError("SWITCHES 里只能放 lithub.settings.Switch(或 lithub.acquire.base.Switch)")
        if sw.key in keys:
            raise ValueError(f"SWITCHES 里的配置键重复:{sw.key}")
        keys.add(sw.key)
    return chain


def _load_file(path: Path) -> AcquireChain:
    """把一个 .py 文件当作链路模块加载(不要求它在 sys.path 上)。"""
    mod_name = "lithub_acquire_ext_" + re.sub(r"\W", "_", path.stem)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 {path.name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module      # 重载时直接覆盖旧的
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    chain = _chain_from(module, path.name)
    chain._lithub_external = True       # describe() 据此标「热插拔」,不看类定义在哪
    return chain


def _load_builtins() -> list[AcquireChain]:
    global _builtins, _builtin_errors
    with _LOCK:
        if _builtins is not None:
            return _builtins
        # import_module 而不是 `from . import chains`:包的 __init__ 里若出现
        # 同名对象会遮住子包
        pkg = importlib.import_module(f"{__package__}.chains")
        found: list[AcquireChain] = []
        errors: list[dict[str, str]] = []
        where: dict[int, str] = {}
        for m in pkgutil.iter_modules(pkg.__path__):
            if m.name.startswith("_"):
                continue
            file = f"lithub/acquire/chains/{m.name}.py"
            try:
                mod = importlib.import_module(f"{pkg.__name__}.{m.name}")
                chain = _chain_from(mod, file)
                found.append(chain)
                where[id(chain)] = file
            except Exception as e:       # 一条内置链路坏了,不能拖垮其余链路的列举
                errors.append({"file": file, "error": _err(e)})
        _dedupe(found, errors, where)
        found.sort(key=lambda c: (getattr(c, "ORDER", 100), c.NAME))
        _builtins, _builtin_errors = found, errors
        return _builtins


def _dedupe(chains: list[AcquireChain], errors: list[dict[str, str]],
            where: dict[int, str] | None = None) -> None:
    """同名链路只留第一条,其余记为错误(静默覆盖会让人以为新链路生效了)。"""
    seen: set[str] = set()
    for chain in list(chains):
        if chain.NAME in seen:
            chains.remove(chain)
            errors.append({"file": (where or {}).get(id(chain), chain.NAME),
                           "error": f"NAME {chain.NAME!r} 与已有链路重名,未加载"})
        seen.add(chain.NAME)


def scan_external(directory: Path) -> tuple[list[AcquireChain], list[dict[str, str]]]:
    """列出(必要时重载)目录下的全部链路文件。返回 (链路, 加载错误)。"""
    found: list[AcquireChain] = []
    errors: list[dict[str, str]] = []
    where: dict[int, str] = {}
    with _LOCK:
        present: set[str] = set()
        if Path(directory).is_dir():
            try:
                paths = sorted(Path(directory).glob("*.py"))
            except OSError as e:
                paths = []
                errors.append({"file": str(directory), "error": _err(e)})
            for path in paths:
                if path.name.startswith("_"):
                    continue
                key = str(path)
                present.add(key)
                try:
                    sig = (path.stat().st_mtime_ns, path.stat().st_size)
                except OSError as e:
                    errors.append({"file": path.name, "error": _err(e)})
                    continue
                cached = _external.get(key)
                if cached and cached[0] == sig:
                    found.append(cached[1])
                    where[id(cached[1])] = path.name
                    continue
                try:
                    chain = _load_file(path)
                except BaseException as e:    # SyntaxError 等不是 Exception 的子类
                    _external.pop(key, None)
                    errors.append({"file": path.name, "error": _err(e)})
                    continue
                _external[key] = (sig, chain)
                found.append(chain)
                where[id(chain)] = path.name
        for key in list(_external):     # 文件被删了(或不在当前目录里),链路随之消失
            if key not in present:
                del _external[key]
        _dedupe(found, errors, where)
    return found, errors


def collect(cfg=None) -> tuple[list[AcquireChain], list[dict[str, str]]]:
    """(全部链路, 加载错误)。内置在前(按 ORDER),热插拔在后(按文件名)。"""
    builtin = _load_builtins()
    ext, ext_errors = scan_external(extensions_dir(cfg))
    return list(builtin) + ext, list(_builtin_errors) + ext_errors


def get(name: str, cfg=None) -> AcquireChain | None:
    for chain in collect(cfg)[0]:
        if chain.NAME == name:
            return chain
    return None


def describe(chain: AcquireChain, cfg=None) -> dict[str, Any]:
    """链路的元数据 + 按当前配置求值的 configured(界面下拉框就用它)。"""
    info = chain.describe()
    # 热插拔链路在 _load_file 里打了标记;不看类定义在哪个模块——外部文件
    # 完全可能复用别处的类(例如继承某条内置链路)
    info["built_in"] = not getattr(chain, "_lithub_external", False)
    try:
        ready, note = chain.configured(cfg)
    except Exception as e:
        ready, note = False, f"检查配置时出错: {_err(e)}"
    info["configured"] = bool(ready)
    info["note"] = str(note or "")
    return info


def reset() -> None:
    """清空缓存(测试用):下次列举会重新导入内置链路、重新扫描外部目录。"""
    global _builtins, _builtin_errors
    with _LOCK:
        _builtins = None
        _builtin_errors = []
        _external.clear()
