"""页面(web/)↔ app 窗口(lithub/app/)的对等护栏——「页面上的每一个功能都出现在 app 里」靠它守。

三件事:
1. **接口对等**:从 ``web/app.js`` / ``web/index.html`` 自动抽出页面调用的每一个接口路径(去掉查询串,
   变量段与数字段归一成 ``{}``),与 ``lithub/app/paths.py`` 比对,两边必须相等。页面以后新接了一个接口而
   app 没跟上,这里立刻红。
2. **白名单只留给真正的死代码**:页面里有、app 没有的接口必须逐个写明原因,而且测试会去确认它所在的
   函数在页面上确实没有任何调用方——哪天页面把它接上了,这里也会红。
3. **功能登记**:``lithub/app/features.py`` 把页面上的每个功能对到 app 里的实现;逐项解析得到,并且在包里
   确实被别处用到(登记了却没接线的等于没有)。
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

from lithub.app import features, paths

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
APP = ROOT / "lithub" / "app"

#: 页面里有、app 没有的接口 → (它所在的函数名, 为什么不搬)
DEAD_ON_PAGE = {
    "/api/download/{}": ("download", "页面上的 download() 没有任何调用方(死代码);后端路由原样保留,不删"),
}


def page_endpoints() -> set[str]:
    """Each /api/ literal wrapped in quotes or backticks, as a template: no query string,
    variable segments and numeric segments written as {}."""
    text = "\n".join((WEB / name).read_text("utf-8") for name in ("app.js", "index.html"))
    out = set()
    for m in re.finditer(r"""["'`](/api/[^"'`\s]+)""", text):
        path = m.group(1).split("?", 1)[0]
        segs = []
        for seg in path.split("/"):
            if seg.startswith("${"):
                segs.append("{}")
            elif seg.isdigit():
                segs.append("{}")
            else:
                segs.append(seg.split("${", 1)[0])      # `progress${q}`: the variable is a query suffix
        out.add("/".join(segs).rstrip("/") or "/api/")
    return out


def covers(app_template: str, page_template: str) -> bool:
    """Does the app's template match the page's? Segment by segment; ``{}`` matches anything
    (the page also writes parameters out literally, e.g. `/api/ai/${id}/tags`)."""
    app, page = app_template.split("/"), page_template.split("/")
    return len(app) == len(page) and all(a == p or a == "{}" for a, p in zip(app, page))


# ================================================================ endpoints

def test_the_app_talks_to_exactly_the_endpoints_the_page_talks_to():
    page = page_endpoints()
    assert len(page) >= 50, "从 web/app.js 抽到的接口太少——抽取规则失效了"
    missing = sorted(t for t in page if t not in DEAD_ON_PAGE
                     and not any(covers(a, t) for a in paths.ENDPOINTS))
    assert not missing, f"页面在用、app 没有的接口(漏搬了): {missing}"
    extra = sorted(a for a in paths.ENDPOINTS if not any(covers(a, t) for t in page))
    assert not extra, f"app 里有、页面没有的接口: {extra}"


def test_whitelisted_page_endpoints_are_really_dead():
    js = (WEB / "app.js").read_text("utf-8")
    for endpoint, (function, why) in DEAD_ON_PAGE.items():
        hits = list(re.finditer(rf"\b{function}\s*\(", js))
        assert len(hits) == 1, f"{function}() 现在有了调用方:app 也得搬这个接口({why})"
        assert js[max(0, hits[0].start() - 9):hits[0].start()] == "function ", why


def test_every_path_constant_is_accounted_for():
    constants = {v for k, v in vars(paths).items()
                 if k.isupper() and isinstance(v, str) and v.startswith("/api/")}
    assert constants == set(paths.ENDPOINTS) | set(paths.EXTRA)
    assert not set(paths.EXTRA) & set(paths.ENDPOINTS)
    assert not set(paths.EXTRA) & page_endpoints(), "EXTRA 是「页面没有直接调」的接口"


def test_every_page_endpoint_is_a_route_of_the_service(client):
    """两边对上了还不够:这些路径必须真的存在于后端。后端把 `/api/ai/{id}/{kind}` 拆成了
    summarize / keypoints / tags 三条路由,所以按「段与段相容」比对:相等,或任一方是占位符。"""
    import lithub.main as m

    def segments(pattern: str) -> list[str]:
        return [s if s.startswith("{") else s for s in pattern.split("/")]

    def compatible(app_template: str, route: str) -> bool:
        a, r = segments(app_template), segments(route)
        return len(a) == len(r) and all(x == y or x == "{}" or y.startswith("{") for x, y in zip(a, r))

    routes = [getattr(r, "path", "") for r in m.app.routes if getattr(r, "path", "").startswith("/api/")]
    missing = [t for t in sorted(set(paths.ENDPOINTS) | set(paths.EXTRA))
               if not any(compatible(t, route) for route in routes)]
    assert not missing, f"paths.py 里有、后端没有的路由: {missing}"


# ================================================================ features

def _resolve(target: str):
    module_name, _, attr = target.partition(":")
    obj = importlib.import_module(module_name)
    for part in attr.split("."):
        obj = getattr(obj, part)          # AttributeError = 这一项功能被弄丢了
    return obj


def test_every_registered_feature_exists_and_is_wired():
    # where the implementations live: the app package, plus desktop.py (the interface switch lives there)
    sources = [p.read_text("utf-8") for p in APP.rglob("*.py") if p.name != "features.py"]
    sources.append((ROOT / "lithub" / "desktop.py").read_text("utf-8"))
    assert len(features.FEATURES) >= 80
    for name, target in features.FEATURES.items():
        assert target.startswith("lithub.") and ":" in target, (name, target)
        obj = _resolve(target)
        assert callable(obj) or isinstance(obj, (dict, property, tuple)), f"{name}: {target} 不是一个实现"
        leaf = target.split(":")[1].split(".")[-1]
        uses = sum(len(re.findall(rf"\b{re.escape(leaf)}\b", src)) for src in sources)
        assert uses >= 2, f"{name}: {target} 登记了却没人用(定义一次,至少还要有一处调用)"


def test_the_feature_names_are_unique():
    names = list(features.FEATURES)
    assert len(names) == len(set(names))
    assert all(n.strip() for n in names)
