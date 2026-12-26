"""界面上的文案与状态 → 文字 / 图标的规则。

状态串是后端给的固定英文(可能是 ``原因码:具体说明`` 的形式),这里只负责翻成给用户看的话;
一条都不要在这里改写后端给的 ``原因码``——它们在 main.py 与 lithub/acquire 里定义。
"""
from __future__ import annotations

import re
from typing import Any

#: 详情面板的表单字段(顺序 = 界面顺序)
FIELD_LABELS = {
    "title": "标题", "authors": "作者", "year": "年份", "journal": "期刊",
    "volume": "卷", "issue": "期", "pages": "页码", "doi": "DOI", "keywords": "关键词",
    "notes": "笔记",
}
#: 审核队列里的字段名(多一个「摘要」)
FIELD_NAMES = {
    "title": "标题", "authors": "作者", "year": "年份", "journal": "期刊",
    "volume": "卷", "issue": "期", "pages": "页码", "doi": "DOI", "keywords": "关键词",
    "abstract": "摘要",
}

#: 获取全文时「经哪条来源拿到的」
VIA_LABEL = {"unpaywall": "Unpaywall", "openalex": "OpenAlex", "scihub": "Sci-Hub",
             "mdpi": "MDPI", "publisher": "出版商网站"}

#: 批次资格过滤的原因:后端给的是固定的英文串,汇总里换成中文
REJECT_LABEL = {
    "not_found": "记录已不存在",
    "pdf already available": "已有 PDF",
    "no doi": "没有 DOI",
}

SORT_OPTIONS = (("updated_desc", "最近更新"), ("year_desc", "年份 ↓"),
                ("year_asc", "年份 ↑"), ("title_asc", "标题 A-Z"))

#: 快捷选:(字段, 想要的状态, 按钮文字) —— 在当前列表里按 PDF / MD 状态加入已选
QUICK_SELECTS = (("pdf", "missing", "PDF未收录"), ("pdf", "available", "PDF已收录"),
                 ("md", "missing", "MD未收录"), ("md", "available", "MD已收录"))

#: 后端对批次请求体有 50 篇的上限(防御性的):前端分块发,进度条跨块连续
BATCH_CHUNK = 50

#: 「记住这篇文献」的原因
REMEMBER_KINDS = (("needs_payment", "需要另行付费"), ("needs_login", "需要登录/注册"),
                  ("no_access", "机构无权限"), ("other", "其他(无法自动获取)"))
VERDICT_TEXT = dict(REMEMBER_KINDS)
VERDICT_TEXT["other"] = "无法自动获取"       # 已记住的卡片上显示的原因文字

#: CDP 任务面板上,后端 pending.actions 给出的动作
PANEL_ACTION_TEXT = {
    "continue": "环境没问题,继续本篇",
    "retry": "我在窗口里处理好了,重试本篇",
    "skip_paper": "跳过本篇",
    "cancel": "结束整批",
}

#: CDP batch item status -> user-facing hint (unsupported needs a DEV action,
#: not a retry: add a publisher strategy file - see cdp_publishers/).
CDP_STATUS_HINT = {
    "unsupported_publisher": "⏭ 出版商未收录, 已跳过(不存在通用CDP)。如需支持: 让 AI 解析该站 HTML, 按模板新增 cdp_publishers/<名称>.py 并实测集成",
    "publisher_blocked": "⛔ 已人工标记为不可获取(connectors.cdp.unobtainable_domains), 批次不再尝试",
    "verification_required": "⏳ 需要人机验证/注册墙: 请在 Chrome 窗口里处理, 然后重试本篇",
    "no_pdf_link": "⚠️ 页面上没有 PDF 入口(可能需登录或另行付费) — 请在弹窗里判断",
    "no_access": "🔒 机构无权限(页面只给 Purchase/Rent, 没有 PDF 入口) — 重试无用",
    "delivery_rejected": "🚫 出版商拒绝投递(Elsevier CPE00002): 已重签一次仍被拒 — 不是缺插件, 也不是无权限, 稍后重试本篇",
    "wrong_document": "🚫 下载到的是另一篇文章(出版商“文章不存在”页上的推荐文献), 已拦截未入库 — 请在 Chrome 里确认这篇还能不能拿到",
    "site_unreachable": "🌐 浏览器没打开出版商站点(网络/DNS/超时, 落地页是 Chrome 错误页) — 重试或稍后再试, 不需要写插件",
    "cancelled": "⏭ 已结束批次(未处理)",
    "Human_verify": "⏳ 等待你在弹窗里确认",
    "human_verify": "⏳ 等待你在弹窗里确认(超时会只跳过本篇)",
    "interrupted": "⛔ 任务被中断(worker 失联/租约过期): 现场已保留,需人工检查后显式重试,不会自动重跑",
    "inspection_required": "🛑 需要人工检查(浏览器/登录态/临时文件已保留): 不会自动重跑",
    "worker_died": "⛔ worker 异常终止: 现场已保留,不会自动重跑",
    "skipped_by_user": "⏭ 已跳过(人工/已记录判定) — 已归入「不可获取-无权限/需付费」",
    # 纯 HTTP 获取链路(lithub/acquire/)的状态。冒号后面的具体原因由
    # progress_item_line 追加显示,所以这里只写"该怎么办"。
    "no_oa_version": "没拿到开放获取版本 — 勾了「失败后换下一条」会自动用其余链路再试,否则可换「浏览器下载 (CDP)」用机构权限再试",
    "not_configured": "⚙️ 这条链路没配置好 — 按后面的提示补齐再试",
    "incomplete_pdf": "⚠️ 下载到的 PDF 不完整(传输被中断),已丢弃未入库 — 重试这一篇",
    "fetching": "正在获取…",       # 图标由 progress_item_line 加,这里不再带
    "already_available": "✓ 已有 PDF,无需获取",
}


def chunk_list(items: list, size: int = BATCH_CHUNK) -> list[list]:
    return [list(items[i:i + size]) for i in range(0, len(items), size)]


def base_of(status: Any) -> str:
    """``原因码:具体说明`` → ``原因码``。"""
    return str(status).split(":")[0]


def reject_text(why: Any) -> str:
    kind = re.search(r"^kind=(\S+) not in ", str(why))
    if kind:
        return f"文献类型「{kind.group(1)}」不在可下载范围"
    return REJECT_LABEL.get(why, why) if isinstance(why, str) else str(why)


def basename(folder: Any) -> str:
    """The page's basename(): the last `/`-separated piece of the recorded folder."""
    return str(folder or "").split("/").pop()


def list_title(row: dict) -> str:
    return row.get("title") or basename(row.get("folder"))


def cdp_item_line(pid: Any, st: Any) -> str:
    """CDP 任务面板「逐篇状态」的一行:图标 + #id + 提示语。"""
    base = base_of(st)
    icon = ("✅" if st == "downloaded" else
            "❌" if base == "error" else
            "⏭" if base in ("skipped_by_user", "unsupported_publisher",
                             "publisher_blocked", "cancelled") else
            "⚠️" if base in ("no_pdf_link", "no_access") else
            "🚫" if base in ("delivery_rejected", "wrong_document") else
            "🌐" if base == "site_unreachable" else
            "⏳" if base == "human_verify" else
            "⏸" if base in ("opening", "queued") else "⏳")
    return f"{icon} #{pid} {CDP_STATUS_HINT.get(base) or st}"


def progress_item_line(pid: Any, st: Any, sources: dict | None = None) -> tuple[str, str, str]:
    """进度窗里的一行 → (图标, 文字, 具体原因)。

    冒号后面是具体原因(「Sci-Hub 已关闭」之类的),有提示语时一并显示;
    拿到了的文献标出是经哪条来源拿到的。"""
    st = str(st)
    base = st.split(":")[0]
    hint = CDP_STATUS_HINT.get(base)
    if base == "site_unreachable":
        hint = "下载站点连接失败，请检查网络和代理"
    elif base == "verification_required":
        hint = "下载站点要求人机验证，当前链路未取得 PDF"
    detail = (st[st.index(":") + 1:].strip()
              if hint and base != "error" and ":" in st else "")
    src = (sources or {}).get(pid) or (sources or {}).get(str(pid))
    icon = ("✅" if st in ("converted", "done", "downloaded") else
            "❌" if base == "error" else
            "⏭" if base in ("skipped_by_user", "unsupported_publisher",
                             "publisher_blocked", "cancelled") else
            "⚠️" if base in ("no_pdf_link", "no_access", "incomplete_pdf",
                             "no_oa_version") else
            "🚫" if base in ("delivery_rejected", "wrong_document") else
            "🌐" if base == "site_unreachable" else
            "⚙️" if base == "not_configured" else
            "⏳" if base in ("converting", "opening", "fetching") else "⏸")
    if st == "downloaded" and src:
        text = f"已获取 · {VIA_LABEL.get(src, src)}"
    else:
        text = hint or st
    return icon, text, detail


def quick_hit(row: dict, field: str, want: str) -> bool:
    """快捷选:pdf|md × missing|available。"""
    status = row.get(f"{field}_status")
    return status == "available" if want == "available" else status != "available"


def cdp_done_message(p: dict, ok: int) -> tuple[str, bool]:
    """CDP 批次顺利结束时的那句汇总 → (文字, 是否当作提醒)。"""
    skipped = len(p.get("skipped") or [])
    hosts = list((p.get("unsupported_seen") or {}).keys())
    msg = f"CDP 批量完成: 下载 {ok} 篇 / 共 {p.get('total', 0)} 篇"
    if skipped:
        msg += ";跳过 %d 篇(已归入「不可获取-无权限/需付费」)" % skipped
    if hosts:
        msg += (";未收录出版商 %d 家: %s(含 DOI 示例的完整清单已写入 data/unsupported_publishers.md,"
                "可让 AI 按清单逐个开发下载器)" % (len(hosts), ", ".join(hosts)))
    return msg, len(hosts) > 0 or skipped > 0
