"""CDP 链路:用专用 Chrome 按出版商插件访问网站,以机构权限取 PDF。

这条链路是现有 CDP 批处理(`main.py` 的 `/api/cdp/batch` 与 `_cdp_batch_run`)的
**适配器**:整批语义(一个浏览器、一块任务面板、首访出版商暂停确认、跳过本篇 /
记住这篇文献)都在那里,这里一行都不改,只是让它出现在链路下拉框里、能被按顺序
编排。所以它是 ``EXECUTION = "chain"``:由链路自己跑整批,框架不逐篇插手。
"""
from __future__ import annotations

from pathlib import Path

from ..base import CHAIN, AcquireChain


class Chain(AcquireChain):
    NAME = "cdp"
    LABEL = "浏览器下载 (CDP 出版商插件)"
    SUMMARY = ("用机构权限访问出版商网站;需要 Chrome,会弹出任务面板,"
               "遇到人机验证时等你处理")
    NEEDS_BROWSER = True
    HUMAN_IN_LOOP = True      # 前端据此改用 CDP 任务面板,而不是进度条
    EXECUTION = CHAIN
    ORDER = 20                # 排在多源下载之后

    def configured(self, cfg) -> tuple[bool, str]:
        # 判据与 CdpDownloader 自己的两处 NotConfigured / _resolve_chrome 一致,
        # 只是提前到「列举链路」就说清楚,而不是等用户点了才失败。
        from ...connectors.cdp import CdpDownloader
        path = (cfg.get("connectors.cdp.chrome_path") or "").strip()
        if not path:
            return False, ("未配置浏览器路径:在 config.local.json 填 "
                           "connectors.cdp.chrome_path(留 null 时程序不会自己找浏览器)")
        try:
            import websocket  # noqa: F401
        except ImportError:
            return False, "缺少依赖 websocket-client:请执行 pip install -r requirements.txt"
        if Path(path).exists():
            return True, ""
        # 配置的路径在本机不存在:CdpDownloader 会到常见安装位置找 Chrome / Edge
        fallback = next((c for c in CdpDownloader._FALLBACK_CHROMES
                         if Path(c).exists()), None)
        if fallback is None:
            return False, (f"浏览器不存在:{path};常见安装位置里也没找到 "
                           "Chrome / Edge,请把 connectors.cdp.chrome_path 改成实际路径")
        return True, f"配置的浏览器路径不存在,将改用 {fallback}"

    def run_batch(self, paper_ids: list[int],
                  idempotency_key: str | None = None,
                  created_by: str = "api") -> dict:
        """启动一个 CDP 批次(整批语义与规则都在 main._start_cdp_batch)。"""
        # 延迟导入:main 在路由里才用到链路注册表,模块顶层互相导入会成环
        from ... import main as m
        ids = [int(p) for p in paper_ids]
        kwargs = {}
        if idempotency_key is not None:
            kwargs["idempotency_key"] = idempotency_key
        if created_by != "api":
            kwargs["created_by"] = created_by
        if not kwargs:
            # 保持旧调用形状:测试/外部适配器常把 _start_cdp_batch 换成单参数函数
            return m._start_cdp_batch(ids)
        return m._start_cdp_batch(ids, **kwargs)
