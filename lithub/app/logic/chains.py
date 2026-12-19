"""获取链路:可插拔的取 PDF 方式(lithub/acquire/)在界面上的那一半。

取 PDF 的方式叫「获取链路」,可以有多条。选中的先走;勾了「失败后换下一条」后,没拿到的
文献自动交给其余**已配置**的链路。顺序只在界面这一侧排,后端每次只跑一条——每条链路自己的
批次语义(CDP 的单飞、任务面板、跳过 / 记住)因此原封不动。

选择记在本地(``CHAIN_STORE``,页面上是 localStorage 的三个键),不进配置文件:它是这台机器上
这个人的使用习惯,不是项目设置。
"""
from __future__ import annotations

from typing import Any

from .texts import VIA_LABEL, reject_text

#: 页面 localStorage 的三个键;app 里存在数据根下的 data/app-ui.ini(见 ui.store)
CHAIN_STORE = {"chain": "lh.acquire.chain", "fallback": "lh.acquire.fallback",
               "ask": "lh.acquire.ask"}


def current_chain(chains: list[dict], saved: Any, default_chain: str | None) -> str | None:
    """下拉框该停在哪一条:记住的那条 > 后端的默认 > 第一条。
    记住的链路被删了(热插拔文件拿走)就退回默认值,不让下拉框停在空选项上。"""
    names = {c.get("name") for c in chains}
    if saved in names:
        return saved                      # type: ignore[return-value]
    if default_chain in names:
        return default_chain
    return chains[0]["name"] if chains else None


def chain_option_text(c: dict) -> str:
    return f"{c.get('label', '')}{'' if c.get('configured') else ' [未配置]'}"


def chain_tip(c: dict) -> str:
    """One chain's tooltip: label, (热插拔链路), summary, and what its note means."""
    lines = [f"{c.get('label', '')}{'' if c.get('built_in') else '(热插拔链路)'}  {c.get('summary') or ''}".rstrip()]
    if not c.get("configured"):
        lines.append(f"  未配置:{c.get('note') or ''}")
    elif c.get("note"):
        lines.append(f"  提示:{c['note']}")
    return "\n".join(lines)


def chain_bar_tip(chains: list[dict]) -> str:
    return "\n\n".join(chain_tip(c) for c in chains)


def chain_note(cur: dict | None) -> str:
    """The line next to the dropdown (the page's #chain-note)."""
    if not cur:
        return ""
    if not cur.get("configured"):
        return f"当前链路未配置:{cur.get('note') or '见下拉框说明'}"
    return cur.get("note") or ""


def download_button_tip(cur: dict | None, fallback: bool) -> str:
    """文献页的「获取PDF」走的就是这里选中的链路,悬停时说清楚是哪一条。"""
    if not cur:
        return "获取这篇文献的 PDF"
    return (f"按顶栏「获取链路」的选择来取(当前:{cur.get('label', '')}"
            f"{',失败后换下一条' if fallback else ''})")


def chain_order(chains: list[dict], pick: dict) -> list[dict]:
    """选中的链路 +(勾了回退 ? 其余链路按列出顺序)。"""
    order = [pick["chain"]]
    if pick.get("fallback"):
        # 回退只走配置好的链路:没配置的点了也只会得到一条 501
        order += [c["name"] for c in chains if c["name"] != pick["chain"] and c.get("configured")]
    by_name = {c["name"]: c for c in chains}
    return [by_name[n] for n in order if n in by_name]


def error_key(errors: list[dict] | None) -> str:
    """链路加载错误的指纹:同样的错误不反复弹。"""
    return "\n".join(f"{e.get('file')}|{e.get('error')}" for e in errors or [])


def error_text(errors: list[dict] | None) -> str:
    return " | ".join(f"{e.get('file')} — {e.get('error')}" for e in errors or [])


def acquire_summary(got: dict, todo_len: int, rejected: dict, tried: set) -> tuple[str, bool]:
    """整轮获取结束时的一句话汇总 → (文字, 是否当作提醒)。

    ``got``: pid -> via(来源);``rejected``: pid -> 不合格的原因;``tried``: 至少交给过某条链路的。
    哪些是任何链路都没尝试的(无 DOI、已归档、被记住…),原因在此一并给出;
    尝试过但没拿到的,逐篇原因在「任务」列表里。"""
    via_count: dict[str, int] = {}
    for via in got.values():
        via_count[via] = via_count.get(via, 0) + 1
    via_text = " / ".join(f"{VIA_LABEL.get(v, v)} {n}" for v, n in via_count.items())
    msg = f"获取全文完成:成功 {len(got)} / {todo_len} 篇" + (f"({via_text})" if via_text else "")
    miss = todo_len - len(got)
    if miss:
        msg += f";未获取 {miss} 篇"
        not_tried = [pid for pid in rejected if pid not in got and pid not in tried]
        if not_tried:
            reasons: list[str] = []
            for pid in not_tried:
                why = reject_text(rejected[pid])
                if why not in reasons:
                    reasons.append(why)
            msg += f",其中 {len(not_tried)} 篇没有尝试:" + ";".join(reasons)
    return msg, miss > 0
