"""Dynamic membership. One evaluation shares paper rows, searches and inspection."""
from __future__ import annotations

import json
import re

FLAGS = ("has_pdf", "has_md", "missing_doi", "convertible", "review")
QUALITY = ("convertible", "review")


def unpack(criteria):
    if not isinstance(criteria, dict):
        raise ValueError("智能分组需要筛选条件")
    mode = criteria.get("match", "all")
    rules = criteria.get("rules", [criteria])
    if mode not in ("all", "any") or not isinstance(rules, list) or not rules:
        raise ValueError("请添加条件，并选择满足全部或任一条件")
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("筛选条件格式错误")
        by, val = rule.get("by"), rule.get("value")
        if by in FLAGS:
            valid = isinstance(val, bool)
        elif by == "year":
            valid = type(val) is int and 1 <= val <= 9999
        elif by == "group":
            valid = type(val) is int and 0 < val < 2**63
        elif by == "recent":
            valid = isinstance(val, list) and all(type(i) is int for i in val)
        elif by in ("kind", "journal", "tag", "query"):
            valid = isinstance(val, str) and bool(val.strip())
        else:
            valid = False
        if not valid:
            raise ValueError("筛选条件或取值无效，请检查年份、文本和选项")
    return mode, rules


def validate(db, criteria, editing=None):
    """Detect indirect cycles before saving a reference to another group."""
    checked = set()

    def visit(current, ancestors):
        for rule in unpack(current)[1]:
            if rule["by"] != "group":
                continue
            gid = rule["value"]
            if gid in ancestors:
                raise ValueError("分组不能循环引用")
            if gid in checked:
                continue
            group = db.group_row(gid)
            if not group:
                raise ValueError("引用的分组已删除")
            if group["kind"] == "smart":
                visit(json.loads(group["criteria"]), ancestors | {gid})
            checked.add(gid)
    visit(criteria, {editing})


class Evaluation:
    def __init__(self, db, *, sidebar=False):
        self.db = db
        self.sidebar = sidebar
        self.rows = None
        self.members = {}
        self.quality = db.smart_quality if sidebar else None
        self.using_quality = False

    def matches(self, criteria, ancestors=frozenset()):
        mode, rules = unpack(criteria)
        if self.rows is None:
            self.rows = self.db.list_papers(sort="title_asc")
        tests = [self.predicate(r["by"], r["value"], ancestors) for r in rules]
        if any(test is None for test in tests):
            return None  # no inspection yet, keep sidebar refresh free of file I/O
        combine = all if mode == "all" else any
        return [r["id"] for r in self.rows if combine(test(r) for test in tests)]

    def predicate(self, by, val, ancestors):
        if by in ("year", "kind"):
            return lambda r: r.get(by) == val
        if by == "journal":
            return lambda r: (r.get("journal") or "").casefold() == val.strip().casefold()
        if by == "tag":
            return lambda r: val in r["tags"]
        if by in ("has_pdf", "has_md"):
            status = by[4:] + "_status"
            return lambda r: (r[status] == "available") == val
        if by == "missing_doi":
            return lambda r: (not any((r.get(k) or "").strip() for k in ("doi", "doi_normalized"))) == val
        if by in QUALITY:
            self.using_quality = True
            if self.quality is None:
                if self.sidebar:
                    return None
                from .quality import inspect_library
                with self.db.smart_lock:
                    inspect_library(self.db, self.db.smart_cfg, reuse=True)
                    self.quality = self.db.smart_quality
            ids = self.quality[by]
            return lambda r: (r["id"] in ids) == val
        if by == "recent":
            ids = set(val)
            return lambda r: r["id"] in ids
        key = (by, val)
        if key not in self.members:
            if by == "query":
                mode = "substring" if re.search(r"[\u4e00-\u9fff]", val) else "word"
                ids = [p["id"] for p in self.db.list_papers(query=val, mode=mode)]
            else:
                if val in ancestors:
                    raise ValueError("分组不能循环引用")
                group = self.db.group_row(val)
                if group and group["kind"] == "smart":
                    ids = self.matches(json.loads(group["criteria"]), ancestors | {val})
                    if ids is None:
                        return None
                else:
                    ids = self.db.group_paper_ids(val) if group else []
            self.members[key] = set(ids)
        return lambda r: r["id"] in self.members[key]
