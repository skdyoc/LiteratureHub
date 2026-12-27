"""多源下载链路:开放获取(Unpaywall → OpenAlex → MDPI)优先,拿不到再走 Sci-Hub。

纯 HTTP,不需要浏览器,也不需要人在旁边点确认,所以适合排在最前面。每一步都
如实记账(api_usage),每一步的失败原因都留在最终状态里,不假装成功。

**这里没有任何写死的取舍**(项目纪律,用户 2026-12-07):用哪些来源、Sci-Hub 的
超时与重试、读不读环境代理、要不要自动检测 / 启动本机 VPN——全部是下面声明的
开关,由用户在页面「设置」里决定,链路只照着做。默认值的来历逐个写在 origin 里:

- 原模块 ``literature_downloader``(用户自己的模块,Apache-2.0)原本的行为 → 默认不变:
  沿用环境代理、自动检测本机代理、检测不到时自动启动 Mihomo、60 秒超时;
- 原「批量获取全文」原有的行为 → 默认不变:Unpaywall / OpenAlex / MDPI 适配都开,
  开放获取直链下载不读环境代理(J-STAGE 2026-11-08 的教训);
- 用户 2026-12-07 当面定的 → Sci-Hub 接入、默认开启;
- 这次新加的可选能力(镜像冷却、未找到即停、请求间隔等)→ 默认关,由用户打开。

开放获取的 PDF 下载复用 ``CdpDownloader._http_fetch_pdf``(只认 %PDF 开头、截断件
不落盘);Unpaywall 查询与 Sci-Hub 下载用收进来的原模块。
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from ..base import DOWNLOADED, NOT_CONFIGURED, NO_OA_VERSION, AcquireChain, Switch
from ...settings import value as _value

#: 两次 Sci-Hub 请求之间的节奏(用户开了「最小间隔」才用)。全进程共用一个节奏——
#: 同时跑着两个批次时也不会翻倍
_SCIHUB_GATE = threading.Lock()
_last_scihub = 0.0

#: MDPI 的 DOI 前缀:它的正文页旁边就是 /pdf
_MDPI_PREFIX = "10.3390/"

_OPT = "acquire.options.multisource"
G_SRC = "多源下载 · 来源"
G_SH = "多源下载 · Sci-Hub"
G_PROXY = "多源下载 · 代理与 VPN"

# ------------------------------------------------------------------ 开关
# 两条多源链路(本链路与 multisource_module)共用下面这些 Switch 对象;同一个键在
# 「设置」窗口里只有一个控件。

EMAIL = Switch(
    "connectors.unpaywall.email_file", "Unpaywall 邮箱", group=G_SRC, kind="secret",
    name="unpaywall_email", origin="原有配置项",
    placeholder="you@university.edu",
    hint="Unpaywall 强制要求真实邮箱(不接受 example.com)。写进 secrets/ 下的密钥文件,"
         "不进配置;不填则 Unpaywall 这一步跳过。环境变量 UNPAYWALL_EMAIL(原模块的"
         "读法)同样有效,以文件优先")
UNPAYWALL = Switch(
    f"{_OPT}.unpaywall", "Unpaywall(开放获取)", True, group=G_SRC, quick=True,
    origin="原模块的优先通道;原「批量获取全文」也开",
    hint="查开放获取版本并下载;需要上面的邮箱")
OPENALEX = Switch(
    f"{_OPT}.openalex", "OpenAlex(开放获取,免密钥)", True, group=G_SRC, quick=True,
    origin="原有行为(原「批量获取全文」就开)",
    hint="Unpaywall 没找到(或没配邮箱)时,查 OpenAlex 的开放获取地址;不需要密钥")
MDPI = Switch(
    f"{_OPT}.mdpi", "MDPI 站点适配(DOI 10.3390/)", True, group=G_SRC,
    origin="原有行为(原「批量获取全文」的站点适配)",
    hint="MDPI 的论文在正文页旁边就有 /pdf;只对 10.3390/ 开头的 DOI 多试这一步")
SCIHUB = Switch(
    "connectors.scihub.enabled", "Sci-Hub(开放获取拿不到时的兜底)", True,
    group=G_SRC, quick=True, name="scihub",
    origin="用户 2026-12-07 决定:接入,默认开启",
    hint="Sci-Hub 上的文献多为未经出版方授权的版本,在部分地区有版权风险——"
         "是否使用由你判断并自行承担。关掉后如实报告「Sci-Hub 已关闭」,不影响前面几步")

RETRIES = Switch(
    "connectors.scihub.max_retries", "Sci-Hub 重试轮数", 2, group=G_SH, kind="int",
    min=0, max=20, name="scihub_max_retries",
    origin="原模块行为(MultiSourceDownloader 传的值)",
    hint="全部镜像都失败算一轮;每轮之后会重新测一次代理延迟")
TIMEOUT = Switch(
    f"{_OPT}.scihub_timeout", "Sci-Hub 请求超时(秒)", 60, group=G_SH, kind="int",
    min=1, max=3600, origin="原模块行为",
    hint="原模块链路用的是模块里写死的 60 秒,这一项只对本链路生效")
INTERVAL = Switch(
    f"{_OPT}.scihub_interval", "两次 Sci-Hub 请求的最小间隔(秒)", 0.0, group=G_SH,
    kind="float", min=0.0, max=600.0, step=0.5, origin="新加的可选项(原模块没有这个间隔)",
    hint="对镜像站客气一点;原模块没有这个间隔")
CONNECT_TIMEOUT = Switch(
    f"{_OPT}.scihub_connect_timeout", "Sci-Hub 连接超时(秒)", 0, group=G_SH, kind="int",
    min=0, max=3600, origin="新加的可选项",
    hint="连不上的镜像早一点放弃,读超时仍然是上面的秒数")
COOLDOWN = Switch(
    f"{_OPT}.scihub_cooldown", "连不上的镜像冷却 10 分钟", False, group=G_SH,
    origin="新加的可选项",
    hint="同一镜像连续 2 篇连不上就先歇 10 分钟,后面的文献不再白等它;全部冷却时立即"
         "报告「近期都连不上」。原模块每篇都会把全部镜像重试一遍")
STOP_NOT_FOUND = Switch(
    f"{_OPT}.scihub_stop_not_found", "镜像答「没有这篇」就不再试其余镜像", False,
    group=G_SH, origin="新加的可选项",
    hint="按镜像页面上的文字判断(英 / 俄文,未经联网核实);只在取不到 PDF 链接之后才看,"
         "判错也不会把文件当成成功")
SINGLE_ROUND = Switch(
    f"{_OPT}.scihub_single_round", "直连时只试一轮", False, group=G_SH,
    origin="新加的可选项",
    hint="没有代理可换时,再来一轮只是把同样的镜像再等一遍;有代理时仍然是上面的轮数")
SWITCH_INTERVAL = Switch(
    f"{_OPT}.scihub_switch_interval", "每下载多少篇重新测一次代理延迟", 10, group=G_SH,
    kind="int", min=1, max=1000, origin="原模块行为",
    hint="原模块链路用的是模块里写死的 10 篇,这一项只对本链路生效")
MIRRORS = Switch(
    f"{_OPT}.scihub_mirrors", "Sci-Hub 镜像列表", [], group=G_SH, kind="list",
    origin="原模块行为(留空使用模块内置的镜像列表)",
    placeholder="https://sci-hub.se",
    hint="每行一个地址,按顺序尝试;留空用模块内置的镜像列表。只对本链路生效")

ENV_PROXY = Switch(
    f"{_OPT}.env_proxy", "Sci-Hub / Unpaywall 请求沿用系统与环境变量里的代理", True,
    group=G_PROXY, origin="原模块行为(requests 默认会读)",
    hint="开 = 与原模块一致,读 HTTP(S)_PROXY 环境变量和 Windows 系统代理设置;"
         "关 = 这些请求一律直连。显式指定的代理(下面几项)不受影响")
OA_ENV_PROXY = Switch(
    f"{_OPT}.oa_env_proxy", "开放获取直链下载沿用系统与环境变量里的代理", False,
    group=G_PROXY, origin="原有行为(不读;2026-11-08 J-STAGE 经代理只拿到 3KB 残件)",
    hint="开 = 开放获取的 PDF 下载也读系统与环境代理;只对本链路生效")
VPN_DETECT = Switch(
    f"{_OPT}.vpn_detect", "自动检测本机代理(Mihomo / 系统代理 / 常见端口)", True,
    group=G_PROXY, origin="原模块行为",
    hint="Sci-Hub 下载器启动时先找本机正在运行的代理并使用它;关 = 不检测,直接连接")
VPN_AUTOSTART = Switch(
    f"{_OPT}.vpn_autostart", "检测不到代理时自动启动 Mihomo", True, group=G_PROXY,
    quick=True, origin="原模块行为",
    hint="用 D:\\mihomo\\mihomo.exe 和你的订阅配置启动(可用环境变量 MIHOMO_EXE / "
         "MIHOMO_CONFIG / MIHOMO_PROFILE_DIR 改),启动后不会自动关闭。关 = 只检测、不启动")
REQUIRE_PROXY = Switch(
    f"{_OPT}.require_proxy", "必须有代理,否则 Sci-Hub 直接判失败", False, group=G_PROXY,
    origin="原模块行为",
    hint="开了之后检测不到代理就不再直连硬试,直接报告「需要代理」。只对本链路生效")
PROXY_URL = Switch(
    f"{_OPT}.proxy_url", "固定代理地址", "", group=G_PROXY, kind="str",
    placeholder="http://127.0.0.1:7890",
    origin="原模块的 proxy_url 参数",
    hint="填了就不再自动检测,Sci-Hub 请求走这个地址(按原模块的方式先测一次延迟);"
         "留空 = 按上面两项自动检测")
PRIVATE_VPN = Switch(
    f"{_OPT}.private_vpn", "使用本机加密订阅", False, group=G_PROXY,
    origin="新加的可选项", hint="优先使用当前 Windows 账户导入的订阅，需要允许自动启动 Mihomo。仅作用于 Sci-Hub，不改变系统代理。")
VPN_START_TIMEOUT = Switch(
    f"{_OPT}.vpn_start_timeout", "订阅代理启动超时（秒）", 25, group=G_PROXY, kind="int",
    min=1, max=300, origin="新加的可选项", hint="等待本程序启动的代理内核监听本机端口。")
SKIP_VERIFICATION = Switch(
    f"{_OPT}.skip_verification", "本批次跳过已要求验证的镜像", False, group=G_SH,
    origin="新加的可选项", hint="不同 DOI 可能返回不同结果。开启后，只要一篇遇到验证，本组其余论文将不再尝试该镜像，可能漏下可用的 PDF。")
PROXY_YAML = Switch(
    f"{_OPT}.proxy_yaml", "代理列表 YAML 文件", "", group=G_PROXY, kind="str",
    placeholder="config/proxies.yaml",
    origin="原模块的 ProxyManager.from_yaml",
    hint="填了就从文件读代理列表(proxies: 每项 name / server / port),测延迟选最快的;"
         "相对路径按库根目录算。优先于「固定代理地址」")
PROJECT_PROXY = Switch(
    f"{_OPT}.project_proxy", "使用项目里配置的代理", False, group=G_PROXY,
    origin="新加的可选项",
    hint="即「浏览器下载 (CDP)」那一组里的「浏览器下载用的代理地址」。开了之后本链路"
         "的 Sci-Hub 请求用它(没配则直连);按需自动启动的代理内核由本项目在批次结束时关闭")


def _pace(seconds: float) -> None:
    """睡到距上一次 Sci-Hub 请求满 ``seconds`` 为止(0 = 不限)。"""
    if seconds <= 0:
        return
    global _last_scihub
    with _SCIHUB_GATE:
        wait = seconds - (time.time() - _last_scihub)
        # 先把这一次的时刻记下再去睡:后到的请求因此排成一队,
        # 而不是各自睡完又挤到同一刻发出去
        _last_scihub = time.time() + max(0.0, wait)
    if wait > 0:
        time.sleep(wait)


def _deps_ok() -> bool:
    """Sci-Hub 页面解析要用的依赖。"""
    try:
        import bs4      # noqa: F401
        import lxml     # noqa: F401
    except ImportError:
        return False
    return True


def _vpn_deps_ok() -> bool:
    """原模块的 VPNDetector 要用的依赖。"""
    try:
        import yaml     # noqa: F401
        import psutil  # noqa: F401
    except ImportError:
        return False
    return True


def _email_file(cfg) -> Path:
    rel = cfg.get("connectors.unpaywall.email_file") or "secrets/unpaywall_email.txt"
    return _resolve(cfg, rel)


def _resolve(cfg, p) -> Path:
    if hasattr(cfg, "resolve_data_path"):
        return Path(cfg.resolve_data_path(p))
    return Path(p)


def email_for(cfg) -> str:
    """Unpaywall 邮箱:先看项目的密钥文件(页面「设置」里填的那个),没有再看环境变量
    UNPAYWALL_EMAIL(原模块的读法)。两处都没有返回空串。"""
    path = _email_file(cfg)
    if path.is_file():
        try:
            from ...connectors.unpaywall import _email_from_file
            return _email_from_file(path)
        except Exception:
            pass                    # 空文件 / 非法邮箱:如实落到环境变量
    return (os.environ.get("UNPAYWALL_EMAIL") or "").strip()


def _trust(ctx) -> bool | None:
    """交给原模块各个客户端的 trust_env:None = 原模块行为(读环境代理),False = 不读。"""
    return None if ctx.option("env_proxy") else False


def _safe_name(doi: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", doi)[:80] or "paper"


def _proxy_entry(url: str) -> dict:
    """代理地址 → ProxyManager 要的 {"name","host","port"}(与原模块 CLI 的写法一致)。"""
    parsed = urlparse(url if "://" in url else f"http://{url}")
    return {"name": "proxy", "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 7890}


def _mihomo_exe() -> str:
    """原模块 VPNDetector 默认的 Mihomo 路径(含它自己的环境变量覆盖)。"""
    try:
        from ...connectors.literature_downloader.vpn_detector import VPNDetector
        return str(VPNDetector.VPN_CONFIGS["mihomo"]["executable"])
    except Exception:
        return ""


def _autostart_note(cfg, chain) -> str:
    """「检测不到代理时会自动启动 Mihomo」这件事在链路栏里说一声——它是唯一一个
    会在用户机器上启动进程的行为,不该悄悄发生。"""
    if chain.switch("private_vpn") and _value(cfg, chain.switch("private_vpn")):
        from ..private_proxy import load
        try:
            count = len(load()["proxies"])
        except RuntimeError as exc:
            return str(exc)
        return f"本机加密订阅 · {count} 个节点，按需启动独立 Mihomo"
    if not chain.switch("vpn_autostart") or not _value(cfg, chain.switch("vpn_autostart")):
        return ""
    if any(_value(cfg, chain.switch(n)) for n in ("proxy_url", "proxy_yaml", "project_proxy")):
        return ""
    exe = _mihomo_exe()
    return f"检测不到代理时会自动启动 {exe}" if exe else ""


class Chain(AcquireChain):
    NAME = "multisource"
    LABEL = "多源下载 (Unpaywall → Sci-Hub)"
    SUMMARY = ("纯 HTTP,不占浏览器:先找开放获取版本(Unpaywall / OpenAlex),"
               "没有再试 Sci-Hub;来源、代理、重试都可以在「设置」里改")
    ORDER = 10                # 默认排在最前面

    SWITCHES = (
        UNPAYWALL, OPENALEX, MDPI, EMAIL, SCIHUB,
        RETRIES, TIMEOUT, INTERVAL, CONNECT_TIMEOUT, COOLDOWN, STOP_NOT_FOUND,
        SINGLE_ROUND, SWITCH_INTERVAL, MIRRORS,
        ENV_PROXY, OA_ENV_PROXY, VPN_DETECT, VPN_AUTOSTART, REQUIRE_PROXY,
        PROXY_URL, PROXY_YAML, PROJECT_PROXY, PRIVATE_VPN, VPN_START_TIMEOUT, SKIP_VERIFICATION,
    )

    def configured(self, cfg) -> tuple[bool, str]:
        o = lambda name: _value(cfg, self.switch(name))   # noqa: E731
        on = [n for n in ("unpaywall", "openalex", "mdpi") if o(n)]
        if o("scihub"):
            if not _deps_ok():
                return False, ("缺少依赖 beautifulsoup4 / lxml(Sci-Hub 页面解析用):"
                               "请在项目目录执行 pip install -r requirements.txt,"
                               "或在「设置」里关掉 Sci-Hub")
            if (o("vpn_detect") and not _vpn_deps_ok()
                    and not (o("proxy_url") or o("proxy_yaml") or o("project_proxy"))):
                return False, ("自动检测本机代理需要 PyYAML 和 psutil:请在项目目录执行 "
                               "pip install -r requirements.txt,或在「设置」里关掉"
                               "「自动检测本机代理」")
        if not on and not o("scihub"):
            return False, "所有来源都关着:请在「设置 → 多源下载」里至少打开一个"
        notes = []
        if not o("scihub"):
            notes.append("Sci-Hub 已关闭(可在「设置 → 多源下载」里打开)")
        if "unpaywall" in on and not email_for(cfg):
            notes.append("Unpaywall 未配置邮箱(可在「设置 → 多源下载 · 来源」里填),该步跳过")
        if o("scihub"):
            note = _autostart_note(cfg, self)
            if note:
                notes.append(note)
        return True, ";".join(notes)

    # ------------------------------------------------------------ batch hooks

    def open_batch(self, ctx) -> None:
        slot = ctx.slot(self.NAME)
        # 「使用项目里配置的代理」是用户打开才走的路:按项目的所有权原则拿句柄——
        # 没配代理 → url=None,全程直连;是我们拉起来的 → close_batch 里关掉
        if (ctx.option("project_proxy") and not ctx.option("private_vpn")
                and not (ctx.option("proxy_yaml") or "").strip()
                and not (ctx.option("proxy_url") or "").strip()):
            from ...connectors import proxy as proxy_mod
            slot["proxy_handle"] = proxy_mod.ensure_proxy(ctx.cfg)

    def close_batch(self, ctx) -> None:
        slot = ctx.slot(self.NAME)
        from ..private_proxy import close
        close(slot)
        handle = slot.get("proxy_handle")
        if handle is not None:
            from ...connectors import proxy as proxy_mod
            proxy_mod.release_proxy(handle)
        slot.clear()

    # ------------------------------------------------------------ per paper

    def fetch(self, paper: dict, workdir: Path, ctx) -> dict:
        doi = (paper.get("doi") or "").strip()
        pid = int(paper["id"])
        if ctx.cancelled():
            return {"status": "cancelled", "reason": "批次已停止"}
        seen: set[str] = set()

        # ---- 1) 开放获取:Unpaywall(需要邮箱)→ OpenAlex(免密钥)→ MDPI ----
        tried, last_why = 0, ""
        for via, url in self._oa_candidates(doi, pid, ctx):
            if ctx.cancelled():
                return {"status": "cancelled", "reason": "批次已停止"}
            if url in seen:
                continue
            seen.add(url)
            host = urlparse(url).hostname or via
            ctx.report(pid, f"fetching: {via} · 获取全文 · {host} · 连接超时 15 秒 / 读取超时 180 秒")
            if ctx.cancelled():
                return {"status": "cancelled", "reason": "批次已停止"}
            path, why = _fetch(url, workdir, ctx.option("oa_env_proxy"))
            if path is not None:
                return {"status": DOWNLOADED, "pdf_path": str(path), "via": via}
            tried += 1
            # requests errors may include signed URLs and proxy credentials.
            message = why.split(" for url:")[0]
            if not re.fullmatch(r"HTTPError: [0-9]{3} (Client|Server) Error: [A-Za-z ]+", message):
                message = message.split(":", 1)[0].split(" (", 1)[0]
                if not re.fullmatch(r"[A-Za-z-]+", message):
                    message = "下载失败"
            last_why = f"{host}: {message[:70]}"

        # 「没找到」和「找到了但都没取到」是两回事:后者换个链路(带机构权限的
        # 浏览器)可能就拿得到,原因里要说清楚是谁、为什么拒的
        oa_note = ("未启用开放获取来源" if not any(ctx.option(k) for k in ("unpaywall", "openalex", "mdpi")) else
                   "没有找到开放获取版本" if not tried else
                   f"找到 {tried} 个开放获取地址但都没取到(最后一个 {last_why})")

        # ---- 2) Sci-Hub ----
        if ctx.cancelled():
            return {"status": "cancelled", "reason": "批次已停止"}
        if not ctx.option("scihub"):
            return {"status": NO_OA_VERSION,
                    "reason": f"{oa_note};Sci-Hub 已关闭(可在「设置 → 多源下载」里打开)"}
        ctx.report(pid, "fetching: Sci-Hub · 准备代理")
        if ctx.cancelled():
            return {"status": "cancelled", "reason": "批次已停止"}
        downloader = self._scihub(ctx)
        if downloader is None:
            return {"status": NOT_CONFIGURED,
                    "reason": ctx.slot(self.NAME).get("init_error", "Sci-Hub 下载器初始化失败")}
        slot = ctx.slot(self.NAME)
        _pace(float(ctx.option("scihub_interval") or 0))
        if ctx.cancelled():
            return {"status": "cancelled", "reason": "批次已停止"}
        ctx.db.record_api_call("scihub", pid, "download")
        target = workdir / (_safe_name(doi) + ".pdf")
        # 下载器把「同名文件以 %PDF 开头」当作缓存命中。工作目录里若有上次留下的
        # 文件,它既然没过闸(这篇仍缺 PDF)就不会再过:清掉,免得每次拿它充数
        target.unlink(missing_ok=True)
        session = downloader.session
        session.begin(lambda detail: ctx.report(pid, f"fetching: {detail}"), cancelled=ctx.cancelled)
        ctx.report(pid, "fetching: Sci-Hub · 选择代理并连接")
        result = downloader.download(
            doi, output_dir=str(workdir), filename=target.name,
            max_retries=int(ctx.option("scihub_max_retries")))
        if ctx.cancelled():
            target.unlink(missing_ok=True)
            return {"status": "cancelled", "reason": "批次已停止"}
        if result.success and result.pdf_path:
            return {"status": DOWNLOADED, "pdf_path": result.pdf_path, "via": "scihub"}
        if downloader.verification_hosts:
            return {"status": "verification_required", "reason": (
                "Sci-Hub 部分镜像要求人机验证，未启动浏览器：" + ", ".join(sorted(downloader.verification_hosts))
                + f"。本篇有 {session.network_errors} 次连接失败，最后请求使用{session.route}")}
        if downloader.skipped_verification_hosts and not session.attempts:
            return {"status": "verification_required", "reason":
                    "本批次已跳过此前要求验证的镜像：" + ", ".join(sorted(downloader.skipped_verification_hosts))}
        failure = session.connection_failure()
        if failure:
            return {"status": "site_unreachable", "reason": f"{failure}。{oa_note}"}
        if session.network_errors:
            return {"status": "error", "reason": (
                f"Sci-Hub 未取到，{session.attempts} 次请求中有 {session.network_errors} 次连接失败"
                f"（{session.last_error}），最后请求使用{session.route}。{oa_note}。{result.error or ''}")}
        reason = f"{oa_note};Sci-Hub 未取到({result.error or '未知原因'})"
        note = slot.get("proxy_note")
        if note:
            reason += f";{note}"
        return {"status": NO_OA_VERSION, "reason": reason}

    # ------------------------------------------------------------ helpers

    def _oa_candidates(self, doi: str, pid: int, ctx):
        """依次给出 (来源, url),只走用户打开的那几步:Unpaywall 的全部位置、
        OpenAlex 的 pdf 直链、MDPI 的站点适配。"""
        from ...connectors import openalex

        if ctx.option("unpaywall"):
            client = self._unpaywall(ctx)
            if client is not None:
                ctx.report(pid, f"fetching: Unpaywall · 查询开放版本 · 超时 {getattr(client, 'timeout', 30)} 秒")
                if ctx.cancelled():
                    return
                ctx.db.record_api_call("unpaywall", pid, "query")
                try:
                    from ...connectors.literature_downloader.unpaywall_client import (
                        candidate_urls)
                    info = client.query(doi)
                    urls = candidate_urls(info) if info else []
                except Exception:
                    urls = []
                for url in urls:
                    yield "unpaywall", url

        if ctx.cancelled():
            return
        if ctx.option("openalex"):
            ctx.report(pid, "fetching: OpenAlex · 查询开放版本 · 超时 25 秒")
            if ctx.cancelled():
                return
            ctx.db.record_api_call("openalex", pid, "get_by_doi")
            try:
                cand = openalex.get_by_doi(
                    doi, mailto=ctx.cfg.get("connectors.openalex.mailto"))
            except Exception:
                cand = None        # 查不到/网络错:如实落到下一步,不中断整批
            urls = list((cand or {}).get("pdf_urls") or [])
            if cand and cand.get("oa_url") and cand["oa_url"] not in urls:
                urls.append(cand["oa_url"])       # 最后的指望:落地页
            for url in urls:
                yield "openalex", url

        if ctx.cancelled() or not ctx.option("mdpi"):
            return
        if not doi.lower().startswith(_MDPI_PREFIX):
            return
        ctx.report(pid, "fetching: MDPI · 查找 PDF 地址 · 连接超时 10 秒 / 读取超时 20 秒")
        if ctx.cancelled():
            return
        guess = _mdpi_pdf(doi, ctx, pid)
        if guess:
            yield "mdpi", guess

    def _unpaywall(self, ctx):
        """本批次共用的 Unpaywall 客户端;没配邮箱(或邮箱非法)就是 None。"""
        slot = ctx.slot(self.NAME)
        if "unpaywall" not in slot:
            slot["unpaywall"] = None
            try:
                from ...connectors.literature_downloader.unpaywall_client import (
                    UnpaywallClient)
                email = email_for(ctx.cfg)
                if email:
                    from ..download_session import DownloadSession
                    client = UnpaywallClient(email, trust_env=_trust(ctx))
                    client.session = DownloadSession(client.session, _trust(ctx))
                    slot["unpaywall"] = client
            except Exception as e:       # 占位邮箱等:如实记下并跳过这一步
                ctx.db.create_job("acquire", None, "error",
                                  f"Unpaywall 未启用: {type(e).__name__}: {e}"[:200])
        return slot["unpaywall"]

    def _scihub(self, ctx):
        """本批次共用的 Sci-Hub 下载器(第一次用到时才建)。构造参数全部来自开关;
        代理从哪来按用户填的为准:代理列表文件 > 固定代理地址 > 项目配置的代理 >
        原模块的自动检测(含「检测不到时自动启动 Mihomo」)。"""
        slot = ctx.slot(self.NAME)
        if "scihub" not in slot:
            slot["scihub"] = None
            o = ctx.option
            try:
                from ...connectors.literature_downloader.scihub_downloader import (
                    SciHubDownloader)
                from ...connectors.literature_downloader.proxy_manager import ProxyManager
                trust = _trust(ctx)
                # output_dir=None:不在进程工作目录下建模块默认的 pdfs/all,
                # 文件由 download() 指定放到这一篇的工作目录
                kw = dict(
                    output_dir=None,
                    timeout=int(o("scihub_timeout")),
                    proxy_switch_interval=int(o("scihub_switch_interval")),
                    trust_env=trust,
                    connect_timeout=float(o("scihub_connect_timeout") or 0) or None,
                    mirror_cooldown=bool(o("scihub_cooldown")),
                    stop_on_not_found=bool(o("scihub_stop_not_found")),
                    direct_single_round=bool(o("scihub_single_round")),
                    require_proxy=bool(o("require_proxy")),
                    mirrors=list(o("scihub_mirrors") or []) or None)
                yaml_path = (o("proxy_yaml") or "").strip()
                url = (o("proxy_url") or "").strip()
                if o("private_vpn") or yaml_path:
                    from ..private_proxy import manager
                    pm = manager(ctx, slot, _resolve(ctx.cfg, yaml_path), trust)
                    if "owned_mihomo" in slot:
                        kw["require_proxy"] = True
                elif url:
                    # 与原模块 CLI 的 build_proxy_manager 一致:把地址变成代理管理器里的一项。
                    # (模块的 proxy_url= 参数已弃用:它不看地址,固定用默认的 127.0.0.1:7890)
                    pm = ProxyManager(default_proxies=[_proxy_entry(url)], trust_env=trust)
                elif o("project_proxy"):
                    handle = slot.get("proxy_handle")
                    proxies = []
                    if handle is not None and handle.url and handle.ready:
                        proxies = [_proxy_entry(handle.url)]
                    elif handle is not None and handle.url:
                        slot["proxy_note"] = f"项目配置的代理不可用({handle.note})"
                    pm = ProxyManager(default_proxies=proxies, trust_env=trust)
                else:
                    # 原模块的默认路径:自动检测本机代理,检测不到时(用户没关的话)
                    # 自动启动 Mihomo;都没有就直连
                    proxies = []
                    if o("vpn_detect"):
                        detector = SciHubDownloader._vpn_detector(trust)
                        found = (detector.ensure_proxy_running() if o("vpn_autostart")
                                 else detector.detect())
                        if found:
                            proxies.append(_proxy_entry(found.proxy_url))
                    pm = ProxyManager(default_proxies=proxies, trust_env=trust)
                if kw["require_proxy"] and not pm.proxies:
                    raise RuntimeError("已要求使用代理，但没有可用的代理地址")
                from ..download_session import configure_scihub
                dl = SciHubDownloader(proxy_manager=pm, **kw)
                configure_scihub(dl, trust)
                dl.skip_verification = bool(o("skip_verification"))
                slot["scihub"] = dl
            except Exception as e:
                slot["init_error"] = f"Sci-Hub 下载器初始化失败: {type(e).__name__}: {e}"[:200]
                ctx.db.create_job("acquire", None, "error", slot["init_error"])
        return slot["scihub"]


def _fetch(url: str, workdir: Path, env_proxy: bool = False):
    """开放获取地址 → 本地文件。复用 CDP 的 HTTP 取件实现(只认 %PDF 开头、截断件
    删除),返回 (path|None, 失败原因)。读不读环境代理由用户在「设置」里定。"""
    from ...connectors.cdp import CdpDownloader
    return CdpDownloader._http_fetch_pdf(url, workdir, trust_env=bool(env_proxy))


def _mdpi_pdf(doi: str, ctx, pid: int) -> str | None:
    """MDPI 的 DOI → 正文页地址后面加 /pdf(OpenAlex 有时只给正文页)。
    只对 ``10.3390/`` 前缀的 DOI 做,别的出版商不多发这一次请求。"""
    import requests
    ctx.db.record_api_call("doi.org", pid, "resolve_landing")
    try:
        sess = requests.Session()
        sess.trust_env = bool(ctx.option("oa_env_proxy"))
        if sess.trust_env:
            from ...proxy_env import startup_proxies
            sess.proxies.update(startup_proxies(f"https://doi.org/{doi}"))
        r = sess.get(f"https://doi.org/{doi}", timeout=(10, 20), allow_redirects=True,
                     stream=True, headers={"User-Agent": "Mozilla/5.0 (LiteratureHub)"})
        try:
            landing = r.url
        finally:
            r.close()
    except Exception:
        return None                # 解析不出来:如实落到下一步
    if "mdpi.com" not in (urlparse(landing).netloc or "").lower():
        return None
    return landing.rstrip("/") + "/pdf"
