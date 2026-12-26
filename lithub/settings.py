"""开关登记处 —— 项目里每一个「启用 / 禁用 / 取值」类的可调项都在这里声明一次。

设计纪律(用户 2026-12-07 明确):**启用还是禁用,由用户决定,程序不替用户决定。**
凡是会影响行为的取舍,都在这里登记成一个 ``Switch``;app 的「⚙ 设置」窗口
照登记处自动生成控件,由用户自己勾。新增功能时:只要它
有一个「做 / 不做」或「取哪个值」的选择,就登记一个开关,**不要在代码里写死**,
更不要因为「不推荐」就默认关掉——把选择权交给用户,把后果在 hint 里写清楚。

每个开关都要写明默认值的来历(``origin``),界面上会显示出来。来历用下面几种说法,
**不要把数值写进来**(界面上另有算出来的「默认 …」,手写的数值一旦默认值变了就说谎了):

- ``原模块行为`` —— literature_downloader 独立版本原本就这么做,默认保持不变;
- ``原有行为``   —— 这次改造之前项目就在这么跑;
- ``原有配置项`` —— 改造之前就有的配置键,默认值是 ``config.DEFAULTS`` 里那个;
- ``用户 YYYY-MM-DD 决定`` —— 用户当面定下的;
- ``新加的可选项`` —— 这次新加的能力,不打开就不起作用;
- ``AI 工具…`` —— 2.0-b2 新加的 AI 工具层开关(默认关闭 / 保守 / 最保守人工确认)。

拿不准默认值时,选「保持原样」的那一个:原有行为不改,新能力默认不启用。

取值优先级:``config/config.local.json`` 里写了的 > ``config.DEFAULTS`` > ``Switch.default``。
界面上「应用 / 保存」= 把改动的键写进 ``config.local.json``(先留一份备份
``config.local.json.bak-ui-<时间>``,原子写入),然后立刻重新加载配置——不用重启服务。
值等于默认值时,键会从本地配置里删掉(本地配置只留与默认不同的项)。

密钥类(``kind="secret"``)的值**不进配置**:配置键里存的只是密钥文件的路径
(``secrets/…``),「设置」窗口写的是那个文件的内容,读回来时只给打码后的样子。

链路也可以声明开关:``AcquireChain.SWITCHES``,用 ``ctx.option(名字)`` 读。
``all_switches()`` 把项目级的与各条链路的合在一起(按键去重),一起交给「设置」窗口。
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BOOL = "bool"        # 开 / 关
INT = "int"          # 整数
FLOAT = "float"      # 小数
STR = "str"          # 一行文本(空串 = 不设置)
CHOICE = "choice"    # 多选一(choices)
LIST = "list"        # 每行一项的列表
JSON = "json"        # JSON 对象 / 数组(原样写入)
SECRET = "secret"    # 密钥文件的内容(见模块 docstring)
KINDS = (BOOL, INT, FLOAT, STR, CHOICE, LIST, JSON, SECRET)

#: 界面「应用 / 保存」时留下的配置备份,最多留这么多份(只清本程序自己建的 .bak-ui-*)
KEEP_BACKUPS = 10


@dataclass(frozen=True)
class Switch:
    """一个可由用户在界面上决定的开关。字段就是界面上的样子。"""

    key: str                      # 完整的配置键(点分),也是接口里的标识
    label: str                    # 界面上的名字
    default: Any = None           # 没有这个键时的取值 = 原有行为
    hint: str = ""                # 一两句说明:开了会怎样、关了会怎样
    group: str = "通用"           # 「设置」窗口里的分组
    kind: str = BOOL
    choices: tuple = ()           # kind=choice:((值, 界面文字), ...)
    quick: bool = False           # 发起获取前的弹窗里显示快捷开关
    restart: bool = False         # 改了要重启服务才生效
    origin: str = ""              # 默认值的来历(界面上显示,见模块 docstring)
    min: float | None = None      # 数值范围
    max: float | None = None
    step: float | None = None
    placeholder: str = ""         # 文本框里的提示
    name: str = ""                # 链路里 ctx.option(名字) 用的短名;默认取键的最后一段

    @property
    def short(self) -> str:
        return self.name or self.key.rsplit(".", 1)[-1]

    def coerce(self, value: Any) -> Any:
        """按 kind 校验并转换;不合法就抛 ValueError(中文说明,界面原样显示)。"""
        what = f"「{self.label}」"
        if self.kind == BOOL:
            if isinstance(value, bool):
                return value
            if isinstance(value, int) and value in (0, 1):
                return bool(value)
            if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
                return value.strip().lower() in ("true", "1")
            raise ValueError(f"{what}需要 true 或 false(现在是 {value!r})")
        if self.kind in (INT, FLOAT):
            if isinstance(value, bool):
                raise ValueError(f"{what}需要数字(现在是 {value!r})")
            if isinstance(value, int):
                out = value
            elif isinstance(value, float) and (self.kind == FLOAT or value.is_integer()):
                out = value
            elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+(\.\d+)?", value.strip()):
                out = float(value) if "." in value else int(value)
            else:
                raise ValueError(f"{what}需要{'整数' if self.kind == INT else '数字'}(现在是 {value!r})")
            out = int(out) if self.kind == INT else float(out)
            if self.min is not None and out < self.min or self.max is not None and out > self.max:
                raise ValueError(f"{what}需要在 {self.min} 到 {self.max} 之间(现在是 {out})")
            return out
        if self.kind == STR:
            if value is None:
                return ""               # 配置里的 null = 没有设置
            if not isinstance(value, str):
                raise ValueError(f"{what}需要文本(现在是 {value!r})")
            return value.strip()
        if self.kind == CHOICE:
            values = [c for c, _ in self.choices]
            if value in values:
                return value
            for c in values:          # 表单里的一切都是字符串:按文字再对一次
                if str(c) == str(value):
                    return c
            raise ValueError(f"{what}只能是:{' / '.join(str(c) for c in values)}(现在是 {value!r})")
        if self.kind == LIST:
            if isinstance(value, str):
                items = value.splitlines()
            elif isinstance(value, (list, tuple)):
                items = list(value)
            else:
                raise ValueError(f"{what}需要列表(每行一项;现在是 {value!r})")
            out = []
            for it in items:
                if isinstance(it, str):
                    it = it.strip()
                    if it:
                        out.append(it)
                elif isinstance(it, (int, float)) and not isinstance(it, bool):
                    out.append(it)
                else:
                    raise ValueError(f"{what}的每一项都要是文本(现在是 {it!r})")
            return out
        if self.kind == JSON:
            if value is None or isinstance(value, (dict, list)):
                return value
            if isinstance(value, str):  # 文本框里改的 JSON
                try:
                    out = json.loads(value)
                except json.JSONDecodeError as e:
                    raise ValueError(f"{what}不是合法的 JSON:{e}")
                if out is None or isinstance(out, (dict, list)):
                    return out
                raise ValueError(f"{what}需要 JSON 对象或数组(现在是 {out!r})")
            raise ValueError(f"{what}需要 JSON 对象或数组(现在是 {value!r})")
        if self.kind == SECRET:
            raise ValueError(f"{what}是密钥文件,不走配置值(见 settings.save_secret)")
        raise ValueError(f"{what}的 kind 不认识:{self.kind!r}")


# ---------------------------------------------------------------- 项目级开关
# 顺序就是「设置」窗口里的顺序(链路自己声明的开关排在这些前面)。

BUILTIN: tuple[Switch, ...] = (
    Switch("acquire.fallback_window", "每处理多少篇就切换到下一来源", 0,
           group="批量获取全文", kind=INT, min=0, max=50, origin="新加的可选项",
           hint="仅对自动换源生效。填 1 可逐篇交给下一来源，填 0 则等全部文献处理完再换源。"
                "分组较小时代理启动次数可能增加。"),
    # ---- 浏览器下载 (CDP) ----
    Switch("connectors.cdp.domain_gate", "首次进入每个出版商域名时暂停等确认", True,
           group="浏览器下载 (CDP)", origin="原有配置项",
           hint="开 = 每个出版商第一次遇到时停下来等你确认;关 = 不拦首访,"
                "只在检测到 Cloudflare / Imperva / hCaptcha 等人机验证时暂停"),
    Switch("connectors.cdp.unobtainable_domains", "拿不到 PDF 的出版商黑名单", [],
           group="浏览器下载 (CDP)", kind=LIST, origin="原有配置项",
           hint="每行一个域名,按后缀匹配。命中后不下载、不报「不支持的出版商」,"
                "批次里记为 publisher_blocked。这是人工决定,不是自动识别付费墙"),
    Switch("connectors.cdp.doi_url_overrides", "DOI 前缀 → 站点地址模板", {},
           group="浏览器下载 (CDP)", kind=JSON, origin="原有配置项",
           placeholder='{"10.7527/": "https://hkxb.buaa.edu.cn/CN/{doi}"}',
           hint="doi.org 记录损坏、但期刊自家站点能打开时用;{doi} 会替换成完整 DOI"),
    Switch("connectors.cdp.chrome_path", "浏览器程序路径(Chrome 或 Edge)", None,
           group="浏览器下载 (CDP)", kind=STR, origin="原有配置项",
           placeholder=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
           hint="填写的路径在本机不存在时,程序会到几个常见安装位置里找;"
                "留空 = 浏览器下载如实报未配置,不会自己找"),
    Switch("connectors.cdp.proxy", "浏览器下载用的代理地址", "",
           group="浏览器下载 (CDP)", kind=STR, origin="原有配置项",
           placeholder="http://127.0.0.1:7890",
           hint="留空 = 全部直连。填了之后浏览器走本服务提供的 PAC:只有下面"
                "「走代理的域名」里的经过代理,其余仍然直连——机构订阅多按 IP 授权,"
                "整段流量走代理反而会丢权限"),
    Switch("connectors.cdp.proxy_domains", "走上面代理的域名", [],
           group="浏览器下载 (CDP)", kind=LIST, origin="原有配置项",
           placeholder="iopscience.iop.org",
           hint="每行一个域名,按后缀匹配;留空 = 全部直连,填 * = 全部走代理"),
    Switch("connectors.cdp.proxy_autostart", "按需自动启动代理内核", None,
           group="浏览器下载 (CDP)", kind=JSON, origin="原有配置项",
           placeholder='{"exe": "tools/mihomo/mihomo-windows-amd64.exe", "args": ["-d", "tools/mihomo", "-f", "tools/mihomo/config.yaml"], "port": 7890, "health_url": "https://www.google.com", "start_timeout": 25}',
           hint="JSON 对象,留空 = 不自动启动(代理没开就如实记在日志里)。"
                "端口已在监听时只复用、绝不动它;只有本项目自己启动的内核才会在任务结束时关闭"),

    # ---- AI 助手 ----
    Switch("connectors.ai.provider", "AI 服务商", "openai",
           group="AI 助手", kind=CHOICE, origin="原有配置项",
           choices=(("openai", "OpenAI 兼容接口(智谱等)"),
                    ("ollama", "Ollama(本地,免密钥)"),
                    ("deepseek", "DeepSeek")),
           hint="deepseek 走 Anthropic 风格的 /v1/messages,其余走 /chat/completions"),
    Switch("connectors.ai.base_url", "AI 接口地址", "https://open.bigmodel.cn/api/paas/v4",
           group="AI 助手", kind=STR, origin="原有配置项",
           placeholder="https://api.deepseek.com/anthropic"),
    Switch("connectors.ai.model", "AI 模型名", "glm-4-flash",
           group="AI 助手", kind=STR, origin="原有配置项",
           placeholder="deepseek-v4-flash"),
    Switch("connectors.ai.confidence", "AI 写入字段时记的置信度", 0.6,
           group="AI 助手", kind=FLOAT, min=0.0, max=1.0, step=0.05, origin="原有配置项",
           hint="AI 生成的摘要写回文献时按这个置信度记入 metadata_provenance;"
                "手动修改(1.0)与更高置信度的来源不会被它覆盖"),
    Switch("connectors.ai.api_key_file", "AI 服务密钥", "",
           group="AI 助手", kind=SECRET, name="ai_key", origin="原有配置项",
           hint="写进 secrets/ 下的密钥文件(路径见配置 connectors.ai.api_key_file),不进配置、不进代码"),

    # ---- AI 工具 ----
    Switch("ai_tools.allow_batch_actions", "允许 AI 工具批量操作", False,
           group="AI 工具", origin="AI 工具新能力，默认关闭",
           hint="开 = AI 工具/CLI 可一次处理多篇文献(受「AI 工具批量最多篇数」限制);"
                "关 = 批量请求直接拒绝(batch_disabled)"),
    Switch("ai_tools.batch_max_items", "AI 工具批量最多篇数", 50,
           group="AI 工具", kind=INT, min=1, max=1000,
           origin="AI 工具初始保守默认值，用户可调整",
           hint="AI 工具一次批量请求允许的最大条目数;超出会拒绝(batch_too_large)"),
    Switch("ai_tools.confirmation_mode", "AI 工具确认方式", "human",
           group="AI 工具", kind=CHOICE,
           origin="AI 工具新能力，默认最保守的人工确认",
           choices=(("human", "人工确认(桌面 UI 会话 / CLI 真实终端)"),
                    ("headless", "无头模式(具 tools:write + tools:confirm 的已认证客户端自行确认)"),
                    ("always_preview", "总是先预览再按模式确认")),
           hint="human = 写操作必须由人在桌面界面或真实终端确认;headless = 已认证外部客户端"
                "可自行确认;always_preview = 所有工具(含只读)都先预览"),

    # ---- 在线服务 ----
    Switch("connectors.openalex.mailto", "OpenAlex 联系邮箱", "",
           group="在线服务", kind=STR, name="openalex_mailto", origin="原有配置项",
           hint="填邮箱可进 polite pool(更快更稳);留空也能用"),
    Switch("connectors.crossref.mailto", "Crossref 联系邮箱", "",
           group="在线服务", kind=STR, name="crossref_mailto", origin="原有配置项",
           hint="元数据补全用;留空也能用"),
    Switch("connectors.mineru.endpoint", "MinerU 接口地址", "https://mineru.net/api/v4",
           group="在线服务", kind=STR, origin="原有配置项"),
    Switch("connectors.mineru.token_file", "MinerU Token", "",
           group="在线服务", kind=SECRET, name="mineru_token", origin="原有配置项",
           hint="申请:https://mineru.net → API Keys。写进 secrets/ 下的密钥文件,不进配置"),
    Switch("connectors.elsevier.api_key_file", "Elsevier / Scopus API Key", "",
           group="在线服务", kind=SECRET, name="elsevier_key", origin="原有配置项",
           hint="申请:https://dev.elsevier.com(免费 2000 次/周)。写进 secrets/ 下的密钥文件"),

    # ---- 导入与启动 ----
    Switch("import_defaults.enrich", "导入时自动联网补全元数据", True,
           group="导入与启动", origin="原有配置项",
           hint="Crossref / OpenAlex,免费无密钥;关 = 导入时不联网,只用本地提取的元数据"),
    Switch("app.open_last_library", "下次启动直接进入此库", False,
           group="导入与启动", origin="新加的可选项，启动页默认列出本机文献库",
           hint="此库为安装版当前选择时跳过列表。仍可在「库管理」中切换，或用 --choose-library 显示列表。"),
    Switch("app.manage_files", "导入时如何处理文件", "copy",
           group="导入与启动", kind=CHOICE, origin="原有配置项",
           choices=(("copy", "复制进 data/library(原文件不动)"),
                    ("reference", "只建索引,不复制")),
           hint="copy = 托管副本,PDF / MD 由本系统提供;reference = 只记路径,原目录搬走后打不开"),
    # HTML 前端已移除 (2.0-b1):界面只有 app 窗口,「用哪个界面」不再是可选项
    # —— --ui 只在启动时选 app|none(不打开界面只起服务),没有对应配置开关。
    # tests/test_settings.py 的 _live_readers 护栏继续守住「不放拨了没用的开关」。

    # ---- 界面 ----
    Switch("app.pdf_reader", "点「打开PDF」时用什么看", "builtin",
           group="界面", kind=CHOICE, origin="原有行为",
           choices=(("builtin", "app 内置阅读器(翻页、缩放)"),
                    ("system", "交给系统默认程序(通常是浏览器)")),
           hint="app 窗口点「打开PDF」:内置阅读器用 PyMuPDF 渲染(翻页、缩放);"
                "没装 PyMuPDF 时自动改用系统默认程序并提示"),
)


def builtin(key: str) -> Switch | None:
    """项目级开关里键为 key 的那一个(不经过链路;给启动这种不该去加载链路文件的场合用)。"""
    for sw in BUILTIN:
        if sw.key == key:
            return sw
    return None


# ---------------------------------------------------------------- 读

def value(cfg, sw: Switch) -> Any:
    """开关的当前取值:本地配置 > DEFAULTS > 声明的默认值。
    配置里写了不合法的值时退回默认值,不让一个坏值把功能弄崩。"""
    if sw.kind == SECRET:
        return None                      # 密钥不进配置;看 secret_state()
    raw = cfg.get(sw.key)
    if raw is None:
        raw = sw.default
    try:
        return sw.coerce(raw)
    except ValueError:
        try:
            return sw.coerce(sw.default)
        except ValueError:
            return sw.default


def _in(data: dict, key: str) -> bool:
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _get(data: dict, key: str) -> Any:
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _set(data: dict, key: str, val: Any) -> None:
    parts = key.split(".")
    node = data
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[parts[-1]] = val


def _del(data: dict, key: str) -> None:
    """删掉一个键;叶子删掉后空出来的中间层一并清掉(空对象没有语义,也不留垃圾)。
    唯一的副作用:某一节原本只有这一类开关、后来全被恢复默认时,这一节会从文件里
    消失,以后再改到它时排到所在对象的末尾——取值不受影响。"""
    parts = key.split(".")
    trail: list[tuple[dict, str]] = []      # 途经的 (父节点, 键)
    node: Any = data
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return                          # 本来就没有这个键
        trail.append((node, part))
        node = node[part]
    parent, leaf = trail[-1]
    if isinstance(parent, dict):
        parent.pop(leaf, None)
    for i in range(len(trail) - 2, -1, -1):
        parent, part = trail[i]
        child = parent.get(part)
        if isinstance(child, dict) and not child:
            del parent[part]
        else:
            break


def default_of(sw: Switch) -> Any:
    """「恢复默认」会回到的值:DEFAULTS 里有就以它为准,否则是声明里的 default。"""
    from . import config as config_mod
    raw = _get(config_mod.DEFAULTS, sw.key)
    if raw is None:
        raw = sw.default
    try:
        return sw.coerce(raw)
    except ValueError:
        return raw


def local_path(cfg) -> Path:
    from .core.libraries import profile
    return profile(cfg.root) / "config" / "config.local.json"


def _read_local(cfg) -> tuple[dict, str]:
    """(本地配置对象, 原文)。文件不存在 → ({}, "")。不是合法 JSON 就如实报错。
    原文按字节原样读(newline=""):写回时要照它的缩进与换行风格(CRLF / LF)。"""
    path = local_path(cfg)
    if not path.is_file():
        return {}, ""
    with open(path, encoding="utf-8-sig", newline="") as f:
        text = f.read()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} 不是合法的 JSON({e});请先手工修好,再在界面里改设置") from e
    if not isinstance(obj, dict):
        raise ValueError(f"{path} 的内容不是 JSON 对象,界面上无法修改")
    return obj, text


def _dumps_like(obj: dict, text: str) -> str:
    """按原文件的缩进与换行风格输出(原文为空时用 2 空格 + LF)。"""
    m = re.search(r'\n([ \t]+)"', text)
    indent: Any = 2
    if m:
        indent = "\t" if m.group(1).startswith("\t") else len(m.group(1))
    out = json.dumps(obj, ensure_ascii=False, indent=indent)
    out = ("\r\n" if "\r\n" in text else "\n").join(out.split("\n")) + \
          ("\r\n" if "\r\n" in text else "\n")
    return out


def _stamp() -> str:
    """备份文件名里的时间戳(单独成函数,测试里可以替身)。"""
    return time.strftime("%Y%m%d-%H%M%S")


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)


def _backup(path: Path) -> None:
    """改之前留一份;只保留最近 KEEP_BACKUPS 份本程序自己建的备份。"""
    if not path.is_file():
        return
    stamp = _stamp()
    shutil.copy2(path, path.with_name(f"{path.name}.bak-ui-{stamp}"))
    ours = sorted(path.parent.glob(f"{path.name}.bak-ui-*"))
    for old in ours[:-KEEP_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 密钥文件

def secret_path(cfg, sw: Switch) -> Path | None:
    rel = cfg.get(sw.key) or sw.default
    if not rel:
        return None
    return Path(cfg.resolve_data_path(rel))


def _mask(text: str) -> str:
    t = text.strip()
    if not t:
        return ""
    if "@" in t:
        name, _, dom = t.partition("@")
        return (name[:1] + "***@" + dom) if name else "***@" + dom
    return t[:2] + f"***(共 {len(t)} 个字符)"


def secret_state(cfg, sw: Switch) -> dict:
    """{set: 是否已配置, masked: 打码后的样子}。原文永远不离开服务端。"""
    path = secret_path(cfg, sw)
    if path is not None and path.is_file():
        try:
            text = path.read_text(encoding="utf-8-sig").strip()
        except OSError:
            text = ""
        return {"set": bool(text), "masked": _mask(text)}
    return {"set": False, "masked": ""}


# ---------------------------------------------------------------- 登记表的合并

def all_switches(cfg=None) -> tuple[list[dict], list[dict]]:
    """(条目, 错误)。条目 = {"switch": Switch, "chain": 声明它的链路或 None}。
    先列各条链路自己声明的开关,再列项目级的;同一个键只留先出现的那一个
    (两条链路共用一个开关时,谁先登记归谁,界面上只有一个控件)。
    链路加载失败不影响「设置」窗口:错误单独返回,窗口里如实显示。"""
    from . import acquire

    entries: list[dict] = []
    errors: list[dict] = []
    seen: set[str] = set()
    try:
        chains, errors = acquire.collect(cfg)
    except Exception as e:              # 链路子系统整体出错:项目级开关照常给出
        chains, errors = [], [{"file": "lithub/acquire",
                               "error": f"{type(e).__name__}: {e}"}]
    for chain in chains:
        for sw in getattr(chain, "SWITCHES", ()) or ():
            if sw.key in seen:
                continue
            seen.add(sw.key)
            entries.append({"switch": sw, "chain": chain})
    for sw in BUILTIN:
        if sw.key not in seen:
            seen.add(sw.key)
            entries.append({"switch": sw, "chain": None})
    return entries, errors


def find(key: str, cfg=None) -> Switch | None:
    for e in all_switches(cfg)[0]:
        if e["switch"].key == key:
            return e["switch"]
    return None


# ---------------------------------------------------------------- 给界面的全貌

def _public(sw: Switch, cfg, local: dict, chain) -> dict:
    item = {
        "key": sw.key, "name": sw.short, "label": sw.label, "hint": sw.hint,
        "kind": sw.kind, "group": sw.group, "quick": bool(sw.quick),
        "restart": bool(sw.restart), "origin": sw.origin,
        "chain": getattr(chain, "LABEL", "") if chain is not None else "",
        "built_in": (not getattr(chain, "_lithub_external", False)) if chain is not None else True,
        "placeholder": sw.placeholder,
        "min": sw.min, "max": sw.max, "step": sw.step,
        "choices": [{"value": c, "label": str(t)} for c, t in sw.choices],
    }
    if sw.kind == SECRET:
        state = secret_state(cfg, sw)
        item.update(state)
        # 密钥:以文件里有没有内容为准(配置里写了密钥文件的路径不算「已修改」)
        item["explicit"] = bool(state["set"])
        item["value"] = ""            # 原文不下发;value 永远是空的
        item["default"] = ""
    else:
        item["value"] = cur = value(cfg, sw)
        item["default"] = dflt = default_of(sw)
        # 「已修改」= 本地配置里写了这个键,而且写的值与默认值不同。键在、值一样
        # 不算修改:全新安装的本地配置是从示例文件整份复制来的,几乎每个键都在,
        # 只看「键在不在」会让整页都挂着「已修改」
        item["explicit"] = _in(local, sw.key) and not _same(cur, dflt)
    return item


def _same(a: Any, b: Any) -> bool:
    """两个取值是否相同(bool / 数字 / 文本 / 列表 / 对象;None 与空串视为一样)。"""
    if a is None or a == "":
        return b is None or b == ""
    if b is None or b == "":
        return False
    return a == b


def snapshot(cfg) -> dict:
    """GET /api/settings 的内容:按分组装好的全部开关。"""
    entries, errors = all_switches(cfg)
    try:
        local, _ = _read_local(cfg)
    except ValueError as e:
        local = {}
        errors = list(errors) + [{"file": "config/config.local.json", "error": str(e)}]
    groups: dict[str, list] = {}
    for e in entries:
        groups.setdefault(e["switch"].group, []).append(
            _public(e["switch"], cfg, local, e["chain"]))
    return {"groups": [{"name": g, "switches": items} for g, items in groups.items()],
            "errors": errors,
            "config_file": "config/config.local.json"}


# ---------------------------------------------------------------- 写

_LOCK = threading.RLock()


def _reload(cfg) -> None:
    if hasattr(cfg, "reload"):
        cfg.reload()
        return                         # 测试里的替身配置:按同样的规则重算
    from .config import Config
    cfg._data = Config.load(Path(cfg.root))._data


def apply(cfg, values: dict) -> dict:
    """把用户在「设置」窗口里改的项写进 config.local.json(或密钥文件),立即生效。

    先整体校验:有任何一项不合法就一项都不写,原因逐项返回(errors);全部合法才落盘。
    返回 {ok: [键], errors: {键: 原因}}。没登记过的键一律拒绝——界面上没有的东西
    不能从这里悄悄写进配置。
    """
    ok: list[str] = []
    errors: dict[str, str] = {}
    with _LOCK:
        entries, _ = all_switches(cfg)
        known = {e["switch"].key: e["switch"] for e in entries}
        changes: list[tuple[Switch, Any, bool]] = []   # (开关, 新值, 是否等于默认值)
        secrets: list[tuple[Switch, Any]] = []
        for key, raw in (values or {}).items():
            sw = known.get(key)
            if sw is None:
                errors[key] = f"没有登记过的设置项:{key}(界面上没有它,不能从这里写入)"
                continue
            if sw.kind == SECRET:
                if raw is None or (isinstance(raw, str) and raw.strip()):
                    secrets.append((sw, raw))       # 空串 = 没改
                elif raw != "":
                    errors[key] = f"「{sw.label}」需要文本"
                continue
            try:
                new = sw.coerce(raw)
            except ValueError as e:
                errors[key] = str(e)
                continue
            if new == value(cfg, sw):
                continue                  # 没变化的不写,也不留备份
            changes.append((sw, new, new == default_of(sw)))

        if errors:
            return {"ok": [], "errors": errors}    # 有一项不合法就一项都不写
        if not changes and not secrets:
            return {"ok": [], "errors": {}}      # 没有要写的:不落盘、不留备份

        if changes:
            local, text = _read_local(cfg)
            for sw, new, is_default in changes:
                if is_default:
                    _del(local, sw.key)      # 等于默认值:本地配置里不留这个键
                else:
                    _set(local, sw.key, new)
            path = local_path(cfg)
            _backup(path)
            _write_atomic(path, _dumps_like(local, text))
        for sw, raw in secrets:
            save_secret(cfg, sw, raw)
        _reload(cfg)
        ok = [sw.key for sw, _, _ in changes] + [sw.key for sw, _ in secrets]
    return {"ok": ok, "errors": {}}


def reset(cfg, keys: list[str]) -> dict:
    """「恢复默认」:把这些键从本地配置里删掉(密钥文件则移走),回到默认行为。"""
    ok: list[str] = []
    errors: dict[str, str] = {}
    with _LOCK:
        entries, _ = all_switches(cfg)
        known = {e["switch"].key: e["switch"] for e in entries}
        local: dict | None = None
        text = ""
        touched = False
        for key in keys or []:
            sw = known.get(key)
            if sw is None:
                errors[key] = f"没有登记过的设置项:{key}"
                continue
            if sw.kind == SECRET:
                save_secret(cfg, sw, None)
                ok.append(key)
                continue
            if local is None:
                local, text = _read_local(cfg)
            if _in(local, sw.key):
                _del(local, sw.key)
                touched = True
            ok.append(key)
        if touched:
            path = local_path(cfg)
            _backup(path)
            _write_atomic(path, _dumps_like(local, text))
            _reload(cfg)
    return {"ok": ok, "errors": errors}


def save_secret(cfg, sw: Switch, raw) -> None:
    """写密钥文件:非空文本 → 覆盖(原文留一份 .bak-ui-* 在 secrets/ 里);
    None → 「恢复默认」= 把文件挪成 .removed-*(不直接删,免得手误丢了密钥)。"""
    path = secret_path(cfg, sw)
    if path is None:
        raise ValueError(f"「{sw.label}」没有配置密钥文件路径({sw.key})")
    if raw is None:
        if path.is_file():
            stamp = _stamp()
            path.replace(path.with_name(f"{path.name}.removed-{stamp}"))
        return
    text = str(raw).strip()
    if not text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        stamp = _stamp()
        shutil.copy2(path, path.with_name(f"{path.name}.bak-ui-{stamp}"))
    _write_atomic(path, text + "\n")
