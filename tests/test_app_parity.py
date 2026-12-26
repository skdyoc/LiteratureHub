"""app 窗口的接口 / 功能护栏(HTML 页面已移除,不再有页面↔app 对等检查)。

这里只守 app 这一侧:
1. ``lithub/app/paths.py`` 的每个接口模板都对应后端真实路由(后端 2.0-b1 起规范前缀
   是 ``/api/v1``,``/api`` 是兼容别名;app 使用 ``/api/v1``);
2. 每个路径常量都在 ``ENDPOINTS`` / ``EXTRA`` 里登记,不多不少;
3. ``lithub/app/features.py`` 的每一项功能都能解析到真实实现,并且在 app 代码里被用到。
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

from lithub.app import features, paths

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "lithub" / "app"


def _segments(template: str) -> list[str]:
    return [s for s in template.split("/") if s]


def _compatible(app_template: str, route_template: str) -> bool:
    """Segment-wise match; ``{}`` in paths.py matches any parameter segment."""
    a = _segments(app_template.removeprefix("/api/v1"))
    r = _segments(route_template.replace("/api/v1", "", 1).replace("/api", "", 1))
    if len(a) != len(r):
        return False
    for x, y in zip(a, r):
        if x == y:
            continue
        if x == "{}":
            continue                 # wildcard: matches param or literal segment (ai/{id}/summarize)
        if y.startswith("{") and x.startswith("{"):
            continue
        return False
    return True


def test_every_app_path_constant_is_accounted_for():
    constants = {v for k, v in vars(paths).items()
                 if k.isupper() and isinstance(v, str) and v.startswith("/api/")}
    assert constants == set(paths.ENDPOINTS) | set(paths.EXTRA)
    assert not set(paths.EXTRA) & set(paths.ENDPOINTS)
    assert len(constants) >= 50, "app 接口清单太短,抽取规则可能失效"


def test_every_app_endpoint_is_a_real_v1_route(client):
    import lithub.main as m
    v1_paths = list(m.app.openapi()["paths"].keys())
    assert v1_paths and all(p.startswith("/api/v1/") for p in v1_paths)
    cases = sorted(set(paths.ENDPOINTS) | set(paths.EXTRA))
    missing = [t for t in cases
               if not any(_compatible(t, route) for route in v1_paths)]
    assert not missing, f"paths.py 里有、后端没有的路由: {missing}"


def test_the_removed_html_frontend_is_gone(client):
    import lithub.main as m
    assert not (ROOT / "web").exists()
    # only API routes + the public /proxy.pac remain; no static mount / HTML page
    schema_paths = m.app.openapi()["paths"]
    assert all(p.startswith("/api/v1/") for p in schema_paths)
    assert client.get("/").status_code == 404
    assert client.get("/static/missing.js").status_code == 404
    assert not (ROOT / "lithub" / "app" / "ui" / "web.py").exists()


# ================================================================ features

def _resolve(target: str):
    module_name, _, attr = target.partition(":")
    obj = importlib.import_module(module_name)
    for part in attr.split("."):
        obj = getattr(obj, part)          # AttributeError = 这一项功能被弄丢了
    return obj


def test_every_registered_feature_exists_and_is_wired():
    sources = [p.read_text(encoding="utf-8") for p in APP.rglob("*.py")
               if p.name != "features.py"]
    assert len(features.FEATURES) >= 70
    for name, target in features.FEATURES.items():
        assert target.startswith("lithub.") and ":" in target, (name, target)
        obj = _resolve(target)
        assert callable(obj) or isinstance(obj, (dict, property, tuple)), \
            f"{name}: {target} 不是一个实现"
        leaf = target.split(":")[1].split(".")[-1]
        uses = sum(len(re.findall(rf"\b{re.escape(leaf)}\b", src)) for src in sources)
        assert uses >= 2, f"{name}: {target} 登记了却没人用(定义一次,至少还要有一处调用)"


def test_the_feature_names_are_unique():
    names = list(features.FEATURES)
    assert len(names) == len(set(names))
    assert all(n.strip() for n in names)
