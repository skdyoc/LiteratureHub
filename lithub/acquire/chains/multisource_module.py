"""多源下载(原模块 MultiSourceDownloader):literature_downloader 的推荐入口,原样调用。

用户自己的模块里,「多源下载」的推荐入口就是 ``MultiSourceDownloader``:Unpaywall
优先,拿不到再 Sci-Hub,并且**Sci-Hub 只在给了代理管理器时才可用**(模块自己的规则)。
这条链路把它整段拿来用,不拆开、不改写——想在页面上用原模块原本的多源策略,选这一条。

与「多源下载」链路(multisource)的区别:那一条把各步骤拆开逐个来源下载、多了 OpenAlex
与 MDPI 适配,并给 Sci-Hub 加了若干可选的提速开关;这一条就是模块原本的样子。

这里同样没有任何写死的取舍:用不用 Unpaywall / Sci-Hub、代理从哪来、要不要自动检测
或启动本机 VPN,都是开关(与 multisource 共用同一批 Switch,「设置」里只有一个控件)。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from ..base import DOWNLOADED, NO_OA_VERSION, AcquireChain
from ...settings import value as _value
from .multisource import (PRIVATE_VPN, SKIP_VERIFICATION, VPN_START_TIMEOUT,
                          EMAIL, ENV_PROXY, PROXY_URL, PROXY_YAML, RETRIES, SCIHUB,
                          UNPAYWALL, VPN_AUTOSTART, VPN_DETECT, _deps_ok, _proxy_entry,
                          _resolve, _safe_name, _trust, _vpn_deps_ok, email_for)

_DIR_PREFIX = "msmodule-"


class Chain(AcquireChain):
    NAME = "multisource_module"
    LABEL = "多源下载(原模块 MultiSourceDownloader)"
    SUMMARY = ("literature_downloader 原模块的推荐入口,原样调用:Unpaywall 优先,"
               "拿不到再 Sci-Hub(Sci-Hub 需要检测到本机代理或填了代理地址)")
    ORDER = 15                # 排在「多源下载」之后

    SWITCHES = (UNPAYWALL, EMAIL, SCIHUB, RETRIES,
                ENV_PROXY, VPN_DETECT, VPN_AUTOSTART, PROXY_URL, PROXY_YAML,
                PRIVATE_VPN, VPN_START_TIMEOUT, SKIP_VERIFICATION)

    def configured(self, cfg) -> tuple[bool, str]:
        o = lambda name: _value(cfg, self.switch(name))   # noqa: E731
        if not email_for(cfg):
            return False, ("原模块 MultiSourceDownloader 要求 Unpaywall 邮箱:"
                           "在「设置 → 多源下载 · 来源」里填,或设环境变量 UNPAYWALL_EMAIL")
        notes = []
        has_proxy = bool(o("private_vpn") or o("proxy_url") or o("proxy_yaml"))
        if o("scihub"):
            if not _deps_ok():
                return False, ("缺少依赖 beautifulsoup4 / lxml(Sci-Hub 页面解析用):"
                               "请在项目目录执行 pip install -r requirements.txt,"
                               "或在「设置」里关掉 Sci-Hub")
            if o("vpn_detect") and not _vpn_deps_ok() and not has_proxy:
                return False, ("自动检测本机代理需要 PyYAML 和 psutil:请在项目目录执行 "
                               "pip install -r requirements.txt,或在「设置」里关掉"
                               "「自动检测本机代理」")
            if not o("vpn_detect") and not has_proxy:
                notes.append("Sci-Hub 需要代理:自动检测已关、也没填代理地址,"
                             "这条链路将只用 Unpaywall")
        else:
            notes.append("Sci-Hub 已关闭(可在「设置 → 多源下载」里打开)")
        if not o("unpaywall"):
            notes.append("Unpaywall 已关闭:这条链路只剩 Sci-Hub")
        return True, ";".join(notes)

    # ------------------------------------------------------------ batch hooks

    def open_batch(self, ctx) -> None:
        """整批一个下载器(代理切换、成功率统计都按模块原本的方式)。代理管理器按
        用户的选择来:代理列表文件 > 固定代理地址 > 原模块的自动检测(检测不到时,
        用户没关的话,自动启动 Mihomo)> 都没有则不给代理 = 模块自己只走 Unpaywall。"""
        from ...connectors.base import NotConfigured
        from ...connectors.literature_downloader import MultiSourceDownloader
        from ...connectors.literature_downloader.proxy_manager import ProxyManager
        o = ctx.option
        note = ""
        try:
            trust = _trust(ctx)
            pm = None
            yaml_path = (o("proxy_yaml") or "").strip()
            url = (o("proxy_url") or "").strip()
            if o("private_vpn") or yaml_path:
                from ..private_proxy import manager
                pm = manager(ctx, ctx.slot(self.NAME), _resolve(ctx.cfg, yaml_path), trust)
            elif url:
                pm = ProxyManager(default_proxies=[_proxy_entry(url)], trust_env=trust)
            elif o("vpn_detect"):
                # 原模块 CLI 的做法:VPNDetector 找到代理就交给 ProxyManager
                from ...connectors.literature_downloader.scihub_downloader import (
                    SciHubDownloader)
                detector = SciHubDownloader._vpn_detector(trust)   # 缺依赖时带安装提示
                found = (detector.ensure_proxy_running() if o("vpn_autostart")
                         else detector.detect())
                if found:
                    entry = _proxy_entry(found.proxy_url)
                    entry["name"] = found.proxy_type
                    pm = ProxyManager(default_proxies=[entry], trust_env=trust)
                else:
                    note = ("未检测到本机代理:原模块只在给了代理时才用 Sci-Hub,"
                            "这次只用 Unpaywall")
            else:
                note = ("自动检测本机代理已关、也没填代理地址:原模块只在给了代理时"
                        "才用 Sci-Hub,这次只用 Unpaywall")
        except RuntimeError as e:          # 缺 PyYAML / psutil 等
            raise NotConfigured(self.NAME, str(e)) from e

        slot = ctx.slot(self.NAME)
        # 原模块把文件下载到它的 output_dir;这里给一个本批次专用的短目录
        # (2.0-b2: inside the task's own temp root when the framework provides one),
        # 取到之后由 fetch() 挪进这一篇的工作目录(过闸要求文件在那里)
        base = (Path(ctx.temp_root) if getattr(ctx, "temp_root", None)
                else Path(ctx.cfg.root) / "data" / "downloads")
        slot["dir"] = base / f"{_DIR_PREFIX}{ctx.batch_id}"
        dl = MultiSourceDownloader(
            email=email_for(ctx.cfg), proxy_manager=pm, output_dir=str(slot["dir"]),
            prefer_unpaywall=bool(o("unpaywall")))
        from ..download_session import DownloadSession, configure_scihub
        dl.unpaywall.session = DownloadSession(dl.unpaywall.session, trust)
        if dl.scihub is not None:
            if "owned_mihomo" in slot:
                dl.scihub.require_proxy = True
            configure_scihub(dl.scihub, trust)
            dl.scihub.skip_verification = bool(o("skip_verification"))
        slot["dl"] = dl
        slot["note"] = note

    def close_batch(self, ctx) -> None:
        slot = ctx.slot(self.NAME)
        from ..private_proxy import close
        close(slot)
        d = slot.get("dir")
        if d is not None:
            # 只清本链路自己建的那个批次目录(名字带前缀、且确实在任务临时根/下载目录下)
            base = (Path(ctx.temp_root) if getattr(ctx, "temp_root", None)
                    else Path(ctx.cfg.root) / "data" / "downloads").resolve()
            try:
                if d.resolve().parent == base and d.name.startswith(_DIR_PREFIX):
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
        slot.clear()

    # ------------------------------------------------------------ per paper

    def fetch(self, paper: dict, workdir: Path, ctx) -> dict:
        doi = (paper.get("doi") or "").strip()
        pid = int(paper["id"])
        if ctx.cancelled():
            return {"status": "cancelled", "reason": "批次已停止"}
        slot = ctx.slot(self.NAME)
        dl = slot["dl"]
        target = workdir / (_safe_name(doi) + ".pdf")
        use_unpaywall = bool(ctx.option("unpaywall"))
        try_scihub = bool(ctx.option("scihub")) and dl.scihub is not None

        if use_unpaywall:
            ctx.db.record_api_call("unpaywall", pid, "query")
        if try_scihub:
            dl.scihub.session.begin(lambda detail: ctx.report(pid, f"fetching: {detail}"))
        # 原模块把「同名文件已存在」当作缓存命中;这一篇既然还缺 PDF,清掉免得充数
        target.unlink(missing_ok=True)
        result = dl.download(doi, filename=target.name, try_scihub=try_scihub,
                             max_retries=int(ctx.option("scihub_max_retries")))
        if try_scihub and (dl.scihub.session.attempts or result.source.value == "scihub"):
            ctx.db.record_api_call("scihub", pid, "download")
        if result.success and result.pdf_path:
            src = Path(result.pdf_path)
            if src.resolve() != target.resolve():
                shutil.move(str(src), str(target))
            return {"status": DOWNLOADED, "pdf_path": str(target),
                    "via": result.source.value}
        parts = []
        if use_unpaywall:
            parts.append("Unpaywall 没有开放获取版本" if not result.unpaywall_available
                         else "Unpaywall 有开放获取版本但没下载成功")
        if not ctx.option("scihub"):
            parts.append("Sci-Hub 已关闭(可在「设置 → 多源下载」里打开)")
        elif try_scihub:
            if dl.scihub.verification_hosts:
                return {"status": "verification_required", "reason":
                        "Sci-Hub 部分镜像要求人机验证：" + ", ".join(sorted(dl.scihub.verification_hosts))}
            failure = dl.scihub.session.connection_failure()
            if failure:
                return {"status": "site_unreachable", "reason": failure}
            parts.append("Sci-Hub 未取到")
        else:
            parts.append("Sci-Hub 未启用(原模块只在给了代理时才用 Sci-Hub)")
        note = slot.get("note")
        if note:
            parts.append(note)
        return {"status": NO_OA_VERSION, "reason": ";".join(parts)}
