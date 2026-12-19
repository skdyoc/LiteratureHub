"""开关登记处(lithub/settings.py)与「设置」接口:项目里每一个启用 / 禁用都由用户在页面上决定。

纪律(用户 2026-12-07):程序不替用户决定启用还是禁用。这里守住它的几条底线:

- 每个开关都写了默认值的来历,且「原模块 / 原有行为」的默认值不许被悄悄改掉
  (逐个写死在 ``ORIGINAL`` 里);
- 「应用」先整体校验,一项不合法一项都不写;等于默认值的键从本地配置里删掉;
  照原文件的缩进与换行写回,改之前留备份;写完立刻生效,不用重启;
- 没登记的键一律拒绝;密钥不进配置、原文不下发;
- Config.reload 整个换掉 _data,不污染全局 DEFAULTS。
"""
import functools
import json
from pathlib import Path

import pytest

from lithub import config as config_mod
from lithub import settings

#: 默认值 =「保持原样」的那一份,逐个写死。改了其中任何一个都意味着替用户改了主意。
ORIGINAL = {
    # literature_downloader 原模块的行为
    "acquire.options.multisource.env_proxy": True,
    "acquire.options.multisource.vpn_detect": True,
    "acquire.options.multisource.vpn_autostart": True,
    "acquire.options.multisource.require_proxy": False,
    "acquire.options.multisource.proxy_url": "",
    "acquire.options.multisource.proxy_yaml": "",
    "connectors.scihub.max_retries": 2,
    "acquire.options.multisource.scihub_timeout": 60,
    "acquire.options.multisource.scihub_switch_interval": 10,
    "acquire.options.multisource.scihub_mirrors": [],
    # 原「批量获取全文」原有的行为
    "acquire.options.multisource.unpaywall": True,
    "acquire.options.multisource.openalex": True,
    "acquire.options.multisource.mdpi": True,
    "acquire.options.multisource.oa_env_proxy": False,
    # 用户 2026-12-07 当面定的
    "connectors.scihub.enabled": True,
    "app.ui": "app",             # 用桌面 app 窗口替代浏览器页面,默认 app 窗口
    # 原有的行为
    "app.pdf_reader": "builtin",  # 原页面在浏览器自带的阅读器里看 PDF → app 里是内置阅读器
    # 这次新加的可选能力:默认关
    "acquire.options.multisource.scihub_interval": 0.0,
    "acquire.options.multisource.scihub_connect_timeout": 0,
    "acquire.options.multisource.scihub_cooldown": False,
    "acquire.options.multisource.scihub_stop_not_found": False,
    "acquire.options.multisource.scihub_single_round": False,
    "acquire.options.multisource.project_proxy": False,
    # 项目原有的配置项
    "connectors.cdp.domain_gate": True,
    "connectors.cdp.unobtainable_domains": [],
    "connectors.cdp.doi_url_overrides": {},
    "connectors.cdp.proxy": "",
    "connectors.cdp.proxy_domains": [],
    "connectors.cdp.proxy_autostart": None,
    "import_defaults.enrich": True,
    "app.manage_files": "copy",
}

QUICK = {"acquire.options.multisource.unpaywall",
         "acquire.options.multisource.openalex",
         "connectors.scihub.enabled",
         "acquire.options.multisource.vpn_autostart"}


def _cfg(tmp_path: Path, text: str = "{}") -> config_mod.Config:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "config.local.json").write_bytes(text.encode("utf-8"))
    return config_mod.Config.load(tmp_path)


def _post(client, values):
    r = client.post("/api/settings", json={"values": values})
    assert r.status_code == 200, r.text
    return r.json()


def _item(body: dict, key: str) -> dict:
    for g in body["groups"]:
        for s in g["switches"]:
            if s["key"] == key:
                return s
    raise AssertionError(f"{key} is not in the settings window")


# ------------------------------------------------ 默认值:保持原样

def test_a_fresh_config_gives_exactly_the_original_behaviour(tmp_path):
    cfg = _cfg(tmp_path)
    for key, expected in ORIGINAL.items():
        sw = settings.find(key, cfg)
        assert sw is not None, f"{key} 没有登记成开关"
        assert settings.value(cfg, sw) == expected, key
        assert type(settings.value(cfg, sw)) is type(expected), key


def test_the_original_defaults_are_declared_not_hardcoded_elsewhere():
    """上面那张表就是「不许被悄悄改掉」的清单:登记处里的默认值必须与它逐项相同。"""
    entries, errors = settings.all_switches(None)
    assert errors == []
    by_key = {e["switch"].key: e["switch"] for e in entries}
    for key, expected in ORIGINAL.items():
        assert key in by_key, f"{key} 没有登记"
        assert by_key[key].coerce(by_key[key].default) == expected, key
    assert ORIGINAL.keys() <= by_key.keys()


def test_builtin_switches_agree_with_config_defaults():
    """键在 config.DEFAULTS 里的,声明的默认值必须与代码默认值一致(三处同步的那条纪律)。"""
    for sw in settings.BUILTIN:
        raw = settings._get(config_mod.DEFAULTS, sw.key)
        if raw is not None and sw.kind != settings.SECRET:
            assert sw.coerce(sw.default) == sw.coerce(raw), sw.key
            assert settings.default_of(sw) == sw.coerce(raw), sw.key


@pytest.mark.parametrize("sw", settings.BUILTIN, ids=lambda s: s.key)
def test_every_switch_says_where_its_default_comes_from(sw):
    """界面上每个开关都标着默认值的来历——不写来历的开关没法让用户判断。"""
    assert sw.label and sw.origin and sw.group
    assert sw.kind in settings.KINDS
    if sw.kind == settings.SECRET:
        assert sw.default == ""                                  # 密钥的默认 = 尚未配置
    else:
        assert sw.coerce(sw.default) == sw.coerce(sw.default)   # 自己的默认值是合法的
    if sw.kind == "choice":
        assert sw.choices and sw.default in [c for c, _ in sw.choices]


def test_chain_switches_are_well_formed_and_carry_their_origin(client):
    import lithub.main as m
    entries, _ = settings.all_switches(m.cfg)
    chains = [e for e in entries if e["chain"] is not None]
    assert chains, "没有链路声明开关"
    for e in chains:
        sw = e["switch"]
        assert sw.label and sw.origin and sw.group and sw.kind in settings.KINDS
        assert e["chain"].switch(sw.short) is sw        # 链路自己读得到


@functools.lru_cache(maxsize=None)
def _code_index():
    """(各源文件的语法树, 整个代码库里被引用过的名字)。

    「被引用」按语法树算:真实的变量名 / 属性名(``fn(...)``、``obj.fn``、``target=fn``),
    字符串里的不算——配置键 ``"app.open_browser"`` 里恰好带着死函数 ``open_browser``
    的名字,按文本搜会把它当成活的。"""
    import ast
    root = Path(__file__).resolve().parent.parent
    trees, referenced = {}, set()
    for path in sorted((root / "lithub").rglob("*.py")):
        if path.name == "settings.py":
            continue
        trees[path] = ast.parse(path.read_text("utf-8-sig"), filename=str(path))
        for node in ast.walk(trees[path]):
            if isinstance(node, ast.Name):
                referenced.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced.add(node.attr)
    return trees, referenced


def _live_readers(key: str) -> list[str]:
    """代码里读取这个键、而且「活着」的位置。

    只数「键出现在几行里」不算核对(2026-12-07 就这样把一个没人读的键放进了设置窗口):
    读取处所在的函数得是接口处理函数(带路由装饰器)、在别处被引用过、或是模块层 /
    双下划线方法;定义了但没人调用的函数里的读取不算。"""
    import ast
    root = Path(__file__).resolve().parent.parent
    trees, referenced = _code_index()

    def enclosing(tree, lineno):
        best = None
        for node in ast.walk(tree):
            if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.lineno <= lineno <= node.end_lineno
                    and (best is None or node.lineno > best.lineno)):
                best = node
        return best

    def live(fn) -> bool:
        if fn is None:                                  # 模块层:import 时就执行
            return True
        if fn.name.startswith("__") and fn.name.endswith("__"):
            return True
        if any(isinstance(d, (ast.Call, ast.Attribute)) for d in fn.decorator_list):
            return True                                 # @app.get(...) 这类接口处理函数
        return fn.name in referenced                    # 别处调用过 / 被传出去 / 被当成属性取

    found = []
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == key and live(enclosing(tree, node.lineno)):
                found.append(f"{path.relative_to(root)}:{node.lineno}")
    return found


@pytest.mark.parametrize("sw", settings.BUILTIN, ids=lambda s: s.key)
def test_a_switch_in_the_window_is_actually_read_by_the_code(sw):
    """设置窗口里不放拨了没用的开关:每个项目级开关都得有活的读取处。"""
    assert _live_readers(sw.key), (
        f"「{sw.label}」({sw.key})在代码里没有活的读取处——拨了没有作用,不该出现在设置窗口里")


def test_the_dead_switch_guard_spots_a_key_nobody_reads():
    """护栏本身要灵。``app.open_browser`` 是现成的反例:代码里只有 main.open_browser()
    这一个读取处,而那个函数没有任何调用方(start.bat 开浏览器是 desktop.py 自己做的)
    ——所以它不在设置窗口里。哪天有人把它真正接上了,这条会提醒:那时可以把它加回去。"""
    assert _live_readers("app.not_a_real_key") == []
    assert _live_readers("app.open_browser") == []
    assert "app.open_browser" not in {s.key for s in settings.BUILTIN}


# ------------------------------------------------ 取值与校验

@pytest.mark.parametrize("kind, good, bad", [
    (settings.BOOL, [True, False, 1, 0, "true", "false", " True "], [2, "yes", None, []]),
    (settings.INT, [3, 3.0, "7", " -2 "], [True, 2.5, "x", None]),
    (settings.FLOAT, [0.5, 1, "0.25"], [True, "x", None]),
    (settings.STR, ["", "  a b  ", None], [5, []]),
    (settings.CHOICE, ["copy", "reference"], ["move", "", None]),
    (settings.LIST, [["a", " b ", ""], "a\n\nb\n", ("x", "y"), []], [[{"a": 1}], [True], 5]),
    (settings.JSON, [None, {}, {"a": [1]}, [1, 2], '{"k": "v"}', "[1]"],
     [5, "true", '"text"', "{not json"]),
])
def test_each_kind_accepts_and_rejects_the_right_values(kind, good, bad):
    sw = settings.Switch("a.b", "测试", None, kind=kind,
                         choices=(("copy", "复制"), ("reference", "索引")))
    for v in good:
        sw.coerce(v)                                 # 不抛
    for v in bad:
        with pytest.raises(ValueError):
            sw.coerce(v)


def test_text_areas_become_clean_values():
    ls = settings.Switch("a.l", "列表", [], kind=settings.LIST)
    assert ls.coerce(["a", " b ", ""]) == ["a", "b"]
    assert ls.coerce("a\n\nb\r\n") == ["a", "b"]
    assert ls.coerce(("x", "y")) == ["x", "y"]
    assert ls.coerce("") == []
    assert settings.Switch("a.s", "文本", "", kind=settings.STR).coerce("  a b  ") == "a b"
    assert settings.Switch("a.i", "整数", 0, kind=settings.INT).coerce(" 7 ") == 7
    assert settings.Switch("a.f", "小数", 0.0, kind=settings.FLOAT).coerce("0.25") == 0.25


def test_numbers_respect_the_declared_range():
    sw = settings.Switch("a.n", "轮数", 2, kind=settings.INT, min=0, max=20)
    assert sw.coerce(20) == 20
    for v in (-1, 21):
        with pytest.raises(ValueError):
            sw.coerce(v)


def test_a_bad_value_in_the_config_falls_back_to_the_default(tmp_path):
    cfg = _cfg(tmp_path, json.dumps({"connectors": {"scihub": {"max_retries": "很多"}}}))
    sw = settings.find("connectors.scihub.max_retries", cfg)
    assert settings.value(cfg, sw) == 2


def test_quick_switches_are_the_ones_shown_before_a_batch(client):
    r = client.get("/api/settings")
    quick = {s["key"] for g in r.json()["groups"] for s in g["switches"] if s["quick"]}
    assert quick == QUICK


# ------------------------------------------------ 接口:读取

def test_the_endpoint_lists_every_switch_by_group(client):
    import lithub.main as m
    r = client.get("/api/settings")
    assert r.status_code == 200, r.text
    body = r.json()
    names = [g["name"] for g in body["groups"]]
    assert names[0].startswith("多源下载")              # 下载相关排在最前(最常改)
    assert {"浏览器下载 (CDP)", "AI 助手", "在线服务", "导入与启动"} <= set(names)
    keys = [s["key"] for g in body["groups"] for s in g["switches"]]
    assert len(keys) == len(set(keys))                 # 两条链路共用的开关只有一个控件
    assert ORIGINAL.keys() <= set(keys)
    item = _item(body, "acquire.options.multisource.vpn_autostart")
    assert item["value"] is True and item["default"] is True
    assert "原模块" in item["origin"] and "mihomo" in item["hint"].lower()
    assert item["explicit"] is False                   # 本地配置里没写 = 用的是默认值
    assert _item(body, "connectors.cdp.domain_gate")["explicit"] is False


def test_a_key_that_sits_in_the_file_with_its_default_value_is_not_marked_modified(client):
    """全新安装的本地配置是从示例文件整份复制来的:键几乎都在,但值等于默认——
    不算「已修改」,否则整页每一项都挂着「已修改」。"""
    import lithub.main as m
    key = "connectors.cdp.domain_gate"
    path = Path(m.cfg.root) / "config" / "config.local.json"
    data = json.loads(path.read_text("utf-8"))
    data.setdefault("connectors", {}).setdefault("cdp", {})["domain_gate"] = True   # 键在,值 = 默认
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    m.cfg.reload()
    assert "domain_gate" in path.read_text("utf-8")
    assert _item(client.get("/api/settings").json(), key)["explicit"] is False
    _post(client, {key: False})
    assert _item(client.get("/api/settings").json(), key)["explicit"] is True


def test_origins_use_the_shared_vocabulary(client):
    """来历只有几种说法(settings.py 开头的 docstring);数值与开 / 关由界面按 default 现算。"""
    vocab = ("原模块", "原有行为", "原有配置项", "用户 ", "新加的可选项")
    for g in client.get("/api/settings").json()["groups"]:
        for s in g["switches"]:
            assert s["origin"].startswith(vocab), (s["key"], s["origin"])


def test_the_settings_endpoint_survives_a_broken_chain_subsystem(client, monkeypatch):
    import lithub.main as m
    def boom(cfg=None):
        raise RuntimeError("chains are down")
    import lithub.acquire as acquire_mod
    monkeypatch.setattr(acquire_mod, "collect", boom)
    r = client.get("/api/settings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "connectors.cdp.domain_gate" in {
        s["key"] for g in body["groups"] for s in g["switches"]}
    assert any("chains are down" in e["error"] for e in body["errors"])


def test_a_broken_config_file_is_reported_in_the_window(client):
    import lithub.main as m
    path = Path(m.cfg.root) / "config" / "config.local.json"
    path.write_text("{ not json", encoding="utf-8")
    r = client.get("/api/settings")
    assert r.status_code == 200, r.text
    assert any("不是合法的 JSON" in e["error"] for e in r.json()["errors"])


# ------------------------------------------------ 接口:应用 / 恢复默认

def test_apply_takes_effect_at_once_without_a_restart(client):
    import lithub.main as m
    key = "connectors.cdp.domain_gate"
    assert m.cfg.get(key) is True                      # 代码默认值
    body = _post(client, {key: False, "acquire.options.multisource.scihub_cooldown": True})
    assert sorted(body["applied"]) == sorted([key, "acquire.options.multisource.scihub_cooldown"])
    assert body["rejected"] == {}
    assert m.cfg.get(key) is False                     # 立刻生效:同一个 cfg 对象
    assert m.cfg.get("acquire.options.multisource.scihub_cooldown") is True
    assert _item(body, key)["value"] is False and _item(body, key)["explicit"] is True
    assert _item(body, key)["default"] is True         # 界面据此显示「恢复默认」
    local = json.loads((Path(m.cfg.root) / "config" / "config.local.json").read_text("utf-8"))
    assert local["connectors"]["cdp"]["domain_gate"] is False


def test_the_file_keeps_its_line_endings_indent_and_other_keys(client):
    import lithub.main as m
    path = Path(m.cfg.root) / "config" / "config.local.json"
    db_path = json.loads(path.read_text("utf-8"))["database"]["path"]   # 库路径保持不动
    original = ('{\r\n  "database": {\r\n    "path": ' + json.dumps(db_path) + '\r\n  },\r\n'
                '  "_note": "用户的备注,一个字都不能丢",\r\n  "connectors": {\r\n'
                '    "scihub": {\r\n      "enabled": false\r\n    }\r\n  }\r\n}\r\n')
    path.write_bytes(original.encode("utf-8"))
    m.cfg.reload()
    _post(client, {"acquire.options.multisource.scihub_timeout": 90})
    out = path.read_bytes().decode("utf-8")
    assert "\r\n" in out and "\n" not in out.replace("\r\n", "")   # CRLF 原样
    assert "  \"" in out and "    \"" in out                          # 2 空格缩进原样
    data = json.loads(out)
    assert data["_note"] == "用户的备注,一个字都不能丢"
    assert data["database"] == {"path": db_path}
    assert data["connectors"]["scihub"] == {"enabled": False}        # 别的键原样
    assert data["acquire"]["options"]["multisource"]["scihub_timeout"] == 90
    assert list(data) == ["database", "_note", "connectors", "acquire"]   # 原有的键不挪位


def test_turning_a_switch_back_to_its_default_removes_the_key(client):
    import lithub.main as m
    key = "acquire.options.multisource.scihub_cooldown"
    _post(client, {key: True})
    path = Path(m.cfg.root) / "config" / "config.local.json"
    assert "scihub_cooldown" in path.read_text("utf-8")
    body = _post(client, {key: False})
    assert body["applied"] == [key]
    assert "scihub_cooldown" not in path.read_text("utf-8")     # 等于默认:本地配置里不留
    assert "acquire" not in path.read_text("utf-8")             # 空出来的节一并清掉
    assert settings.value(m.cfg, settings.find(key, m.cfg)) is False
    assert _item(body, key)["explicit"] is False


def test_one_invalid_value_blocks_the_whole_batch(client):
    import lithub.main as m
    path = Path(m.cfg.root) / "config" / "config.local.json"
    before = path.read_bytes()
    body = _post(client, {"connectors.cdp.domain_gate": False,
                          "connectors.scihub.max_retries": "abc",
                          "connectors.cdp.proxy_autostart": "{not json"})
    assert body["applied"] == []
    assert set(body["rejected"]) == {"connectors.scihub.max_retries",
                                   "connectors.cdp.proxy_autostart"}
    assert "整数" in body["rejected"]["connectors.scihub.max_retries"]
    assert "JSON" in body["rejected"]["connectors.cdp.proxy_autostart"]
    assert path.read_bytes() == before                     # 一项都没写
    assert m.cfg.get("connectors.cdp.domain_gate") is True
    assert not list(path.parent.glob("*.bak-ui-*"))        # 也没留备份


def test_unknown_keys_are_refused(client):
    import lithub.main as m
    path = Path(m.cfg.root) / "config" / "config.local.json"
    before = path.read_bytes()
    body = _post(client, {"app.port": 9999, "database.path": "elsewhere.db",
                          "no.such.key": 1})
    assert body["applied"] == [] and len(body["rejected"]) == 3
    assert all("没有登记" in v for v in body["rejected"].values())
    assert path.read_bytes() == before and not list(path.parent.glob("*.bak-ui-*"))
    assert m.cfg.get("app.port") != 9999 and "elsewhere" not in str(m.cfg.db_path())


def test_unchanged_values_are_not_written(client):
    import lithub.main as m
    path = Path(m.cfg.root) / "config" / "config.local.json"
    before = path.read_bytes()
    body = _post(client, {"connectors.cdp.domain_gate": True,       # 就是当前值
                          "connectors.ai.model": "glm-4-flash"})
    assert body["applied"] == [] and body["rejected"] == {}
    assert path.read_bytes() == before
    assert not list(path.parent.glob("*.bak-ui-*"))


def test_reset_removes_the_key_and_restores_the_default(client):
    import lithub.main as m
    key = "connectors.scihub.enabled"
    _post(client, {key: False})
    assert m.cfg.get(key) is False
    r = client.post("/api/settings/reset", json={"keys": [key]})
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == [key] and r.json()["rejected"] == {}
    assert m.cfg.get(key) is True                          # 回到代码默认值
    assert _item(r.json(), key)["explicit"] is False
    r = client.post("/api/settings/reset", json={"keys": ["no.such.key"]})
    assert "没有登记" in r.json()["rejected"]["no.such.key"]


def test_backups_are_kept_but_pruned(client, monkeypatch):
    import lithub.main as m
    monkeypatch.setattr(settings, "KEEP_BACKUPS", 3)
    ticks = iter(range(1, 99))
    monkeypatch.setattr(settings, "_stamp", lambda: f"20261207-{next(ticks):06d}")
    for i in range(5):
        _post(client, {"acquire.options.multisource.scihub_timeout": 90 + i})
    backups = sorted(p.name for p in
                     (Path(m.cfg.root) / "config").glob("config.local.json.bak-ui-*"))
    assert len(backups) == 3                              # 只留最近 3 份
    assert backups[-1].endswith("-000005")                 # 最后一次改动之前的那份
    # 第 3 份备份是第 3 次改动之前留的:那时已经写过 90、91
    first = json.loads((Path(m.cfg.root) / "config" / backups[0]).read_text("utf-8"))
    assert first["acquire"]["options"]["multisource"]["scihub_timeout"] == 91


def test_a_broken_config_file_is_never_overwritten(client):
    import lithub.main as m
    path = Path(m.cfg.root) / "config" / "config.local.json"
    path.write_text("{ not json", encoding="utf-8")
    r = client.post("/api/settings", json={"values": {"connectors.cdp.domain_gate": False}})
    assert r.status_code == 400 and "不是合法的 JSON" in r.json()["detail"]
    assert path.read_text("utf-8") == "{ not json"


def test_every_change_leaves_a_line_in_the_job_list(client):
    import lithub.main as m
    _post(client, {"connectors.cdp.domain_gate": False,
                   "connectors.scihub.max_retries": 5})
    rows = [dict(r) for r in m.db._conn.execute(
        "SELECT kind, status, detail FROM jobs WHERE kind='settings'")]
    assert len(rows) == 1 and rows[0]["status"] == "done"
    assert "首次进入每个出版商域名时暂停等确认 = false" in rows[0]["detail"]
    assert "Sci-Hub 重试轮数 = 5" in rows[0]["detail"]


def test_reload_never_pollutes_the_global_defaults(client):
    """Config.load 只对本地配置里出现的键做深合并:其余嵌套字典与 DEFAULTS 是同一个
    对象。页面保存必须整个换掉 _data,否则一次点击会改掉所有 later 测试的默认值。"""
    import lithub.main as m
    frozen = json.dumps(config_mod.DEFAULTS, sort_keys=True, ensure_ascii=False)
    _post(client, {"connectors.cdp.domain_gate": False,
                   "connectors.scihub.enabled": False,
                   "acquire.options.multisource.vpn_autostart": False})
    assert json.dumps(config_mod.DEFAULTS, sort_keys=True, ensure_ascii=False) == frozen
    assert config_mod.DEFAULTS["connectors"]["scihub"]["enabled"] is True
    assert "options" not in config_mod.DEFAULTS["acquire"]


# ------------------------------------------------ 密钥

def test_secrets_never_leave_the_server(client):
    import lithub.main as m
    key = "connectors.unpaywall.email_file"
    item = _item(client.get("/api/settings").json(), key)
    assert item["kind"] == "secret" and item["set"] is False and item["value"] == ""
    assert item["explicit"] is False        # 配置里写了密钥文件的路径,不等于「已修改」
    body = _post(client, {key: "  someone@university.edu\n"})
    assert body["applied"] == [key]
    secret = Path(m.cfg.root) / "secrets" / "unpaywall_email.txt"
    assert secret.read_text("utf-8") == "someone@university.edu\n"
    item = _item(body, key)
    assert item["set"] is True and item["value"] == ""          # 原文不下发
    assert item["explicit"] is True
    assert item["masked"] == "s***@university.edu"
    local = json.loads((Path(m.cfg.root) / "config" / "config.local.json").read_text("utf-8"))
    assert "someone" not in json.dumps(local, ensure_ascii=False)   # 密钥不进配置
    assert "someone" not in json.dumps(body, ensure_ascii=False)
    # 空串 = 没改:文件原样
    body = _post(client, {key: ""})
    assert body["applied"] == [] and secret.read_text("utf-8") == "someone@university.edu\n"
    # 「恢复默认」:文件挪走(不直接删),界面上回到「尚未配置」
    r = client.post("/api/settings/reset", json={"keys": [key]})
    assert not secret.exists() and _item(r.json(), key)["set"] is False
    assert _item(r.json(), key)["explicit"] is False
    assert list(secret.parent.glob("unpaywall_email.txt.removed-*"))   # 留了后手
    # 任务记录里只写「已更新」,不写内容
    detail = m.db._conn.execute(
        "SELECT detail FROM jobs WHERE kind='settings' ORDER BY id").fetchone()[0]
    assert "已更新" in detail and "someone" not in detail


def test_an_api_key_is_masked_and_backed_up_inside_secrets(client, monkeypatch):
    import lithub.main as m
    key = "connectors.ai.api_key_file"
    monkeypatch.setattr(settings, "_stamp", lambda: "20261207-010203")
    _post(client, {key: "sk-first"})
    _post(client, {key: "sk-second"})
    secret = Path(m.cfg.root) / "secrets" / "ai_api_key.txt"
    assert secret.read_text("utf-8") == "sk-second\n"
    assert (secret.parent / "ai_api_key.txt.bak-ui-20261207-010203").read_text("utf-8") == "sk-first\n"
    assert _item(client.get("/api/settings").json(), key)["masked"] == "sk***(共 9 个字符)"


# ------------------------------------------------ 页面

def test_the_page_offers_a_settings_dialog_with_apply_save_cancel(client):
    html = client.get("/").text
    for needle in ('id="btn-settings"', 'id="settings-modal"', 'id="st-nav"',
                   'id="st-content"', 'id="st-apply"', 'id="st-save"', 'id="st-cancel"',
                   'id="chain-options"'):
        assert needle in html, needle
    js = client.get("/static/app.js").text
    for needle in ('api("/api/settings")', "function openSettings", "async function stApply",
                   '"lh:settings"', "ca-quick"):
        assert needle in js, needle
    assert "ca-more" in js and "更多选项…" in js     # 发起前的弹窗里也能进设置
