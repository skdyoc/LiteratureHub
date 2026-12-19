"""列表的筛选与排序 → ``/api/papers`` 的查询参数(与页面的 ``currentParams()`` 相同)。

含中文的检索词自动切到 trigram 子串模式——中文没有词边界,词检索搜不到句子中间的片段。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_CJK = re.compile(r"[\u4e00-\u9fff]")


@dataclass
class Filter:
    """左栏当前选中的是什么。一次只有一个视图:全部 / 某一年 / 某个标签 / 无PDF / 无MD / 某个分组。"""
    group: str = "all"
    year: int | None = None
    tag: str | None = None
    nopdf: bool = False
    nomd: bool = False
    group_id: int | None = None
    group_label: str = ""

    @property
    def title(self) -> str:
        """The list pane's heading (the page's #list-title)."""
        if self.group == "year" and self.year is not None:
            return f"{self.year} 年"
        if self.group == "tags" and self.tag is not None:
            return f"标签: {self.tag}"
        if self.group == "nopdf":
            return "无 PDF"
        if self.group == "nomd":
            return "无 MD"
        if self.group == "groups" and self.group_id is not None:
            return f"分组:{self.group_label}"
        return "全部文献"


def for_year(year: int) -> Filter:
    return Filter(group="year", year=year)


def for_tag(tag: str) -> Filter:
    return Filter(group="tags", tag=tag)


def for_group(gid: int, label: str) -> Filter:
    return Filter(group="groups", group_id=gid, group_label=label)


def list_params(query: str, flt: Filter, sort: str) -> dict:
    p: dict = {}
    if query:
        p["query"] = query
        if _CJK.search(query):            # CJK query -> trigram substring mode automatically
            p["mode"] = "substring"
    if flt.year:
        p["year"] = flt.year
    if flt.tag:
        p["tag"] = flt.tag
    if flt.nopdf:
        p["has_pdf"] = "false"
    if flt.nomd:
        p["has_md"] = "false"
    if flt.group_id:
        p["group_id"] = flt.group_id
    p["sort"] = sort
    return p
