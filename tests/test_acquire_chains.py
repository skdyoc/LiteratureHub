"""获取链路(lithub/acquire/):注册表、过闸、多源链路、API。

这些用例全部不联网 —— HTTP 取件、OpenAlex 查询、Sci-Hub 下载器、代理进程都用假的。
它们是给以后改链路框架(或照模板新增链路)的人看的护栏:

- 不论哪条链路取回的文件,过不了闸就不入库(半截件、下错的论文、工作目录外的文件);
- 链路没配置好就如实拒绝启动,不发一个注定失败的批次;
- CDP 的无权限分组和跳过记录不限制 HTTP 链路;
- 多源链路的顺序是 Unpaywall → OpenAlex → Sci-Hub,每一步记一行账;
- **启用 / 禁用一律由用户决定**:链路里没有写死的取舍,每个会影响行为的开关都登记在
  SWITCHES 里、出现在页面「设置」窗口里;默认值保持原模块 / 原有行为
  (tests/test_settings.py 测登记处与设置接口本身)。
"""
import json
import threading
import time
from pathlib import Path

import pytest

from lithub import acquire
from lithub.acquire import registry, runner
from lithub.acquire.base import AcquireChain, NO_PDF
from lithub.connectors import proxy as proxy_mod
from lithub.connectors.base import NotConfigured

DOI = "10.9999/acq-test-1"
TITLE = "Acquisition chain verification study"
WRONG_TEXT = ("Completely unrelated report about zebra migration patterns "
              "across the savannah and their seasonal variation")


# --------------------------------------------------------------- helpers

def _lines(text: str) -> list[str]:
    """Wrap text into lines a pdf page can hold (insert_text does not wrap)."""
    words, out, line = text.split(), [], ""
    for w in words:
        if len(line) + len(w) + 1 > 85:
            out.append(line)
            line = w
        else:
            line = f"{line} {w}".strip()
    if line:
        out.append(line)
    return out


def _make_pdf(path: Path, text: str) -> Path:
    """A real one-page pdf with `text` printed on it (needs pymupdf, which
    requirements.txt lists). Padded past pdfcheck.MIN_SIZE on purpose."""
    pymupdf = pytest.importorskip("pymupdf")
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in _lines(text + " " + ("reference material for the automated "
                                     "check " * 40)):
        page.insert_text((72, y), line)
        y += 14
        if y > 760:
            break
    doc.save(str(path))
    doc.close()
    return path


def _paper(m, doi=DOI, title=TITLE, name="chain/one"):
    pid, _ = m.db.upsert_paper(name, import_root="test")
    m.db.set_field(pid, "kind", "article", "manual", 1.0)
    m.db.set_field(pid, "doi", doi, "manual", 1.0)
    m.db.set_field(pid, "title", title, "manual", 1.0)
    return pid


def _wait_done(client, batch_id, timeout=30.0):
    deadline = time.time() + timeout
    p = {"state": "running"}
    while time.time() < deadline:
        p = client.get(f"/api/batch-progress/{batch_id}").json()
        if p.get("state") == "done":
            return p
        time.sleep(0.05)
    raise AssertionError(f"batch {batch_id} never finished: {p}")


def _usage(m, service: str) -> int:
    return m.db._conn.execute(
        "SELECT COUNT(*) FROM api_usage WHERE service=?", (service,)).fetchone()[0]


@pytest.fixture()
def fresh_registry():
    """Each test starts from an empty registry cache and leaves it empty."""
    registry.reset()
    yield registry
    registry.reset()


def _no_scihub(m):
    # keep the chain honest without needing bs4/lxml or any network.
    # Rebind a COPY: cfg._data's nested dicts can be the very objects held by
    # config.DEFAULTS (Config.load only deep-merges keys the local file has),
    # so assigning into them would change the defaults for every later test.
    conns = m.cfg._data["connectors"]
    m.cfg._data["connectors"] = {
        **conns, "scihub": {**conns.get("scihub", {}), "enabled": False}}


class _Static(AcquireChain):
    """A chain whose fetch() is whatever the test needs."""
    NAME = "test_static"
    LABEL = "测试链路"
    SUMMARY = ""

    def __init__(self, behaviour):
        self.behaviour = behaviour

    def fetch(self, paper, workdir, ctx):
        return self.behaviour(paper, workdir, ctx)


# --------------------------------------------------------------- registry

def test_registry_lists_builtin_chains_in_order(fresh_registry, client, tmp_path):
    import lithub.main as m
    chains, errors = acquire.collect(m.cfg)
    assert errors == []
    assert [c.NAME for c in chains] == [              # _template 不注册
        "multisource", "multisource_module", "cdp"]
    assert [c.EXECUTION for c in chains] == [
        acquire.FRAMEWORK, acquire.FRAMEWORK, acquire.CHAIN]
    info = {c["name"]: c for c in
            (acquire.describe(c, m.cfg) for c in chains)}
    assert info["multisource"]["configured"] is True
    assert "Unpaywall" in info["multisource"]["note"]      # 没配邮箱:如实提示
    assert info["multisource_module"]["configured"] is False       # 没配邮箱:如实说
    assert "Unpaywall 邮箱" in info["multisource_module"]["note"]
    assert info["cdp"]["needs_browser"] and info["cdp"]["human_in_loop"]
    assert info["cdp"]["built_in"] is True
    assert "connectors.scihub.enabled" in info["multisource"]["switches"]
    assert acquire.get("cdp", m.cfg).NAME == "cdp"
    assert acquire.get("no-such-chain", m.cfg) is None


GOOD = '''
from lithub.acquire.base import AcquireChain, NO_PDF

class Chain(AcquireChain):
    NAME = "ext_one"
    LABEL = "外部链路一"
    SUMMARY = "测试用"
    def fetch(self, paper, workdir, ctx):
        return {"status": NO_PDF, "reason": "测试链路不下载"}
'''


def test_external_chain_loads_reloads_and_reports_errors(fresh_registry, client):
    import lithub.main as m
    ext = registry.extensions_dir(m.cfg)
    assert ext == Path(m.cfg.root) / "extensions" / "acquire"
    assert [c.NAME for c in acquire.collect(m.cfg)[0]] == [
        "multisource", "multisource_module", "cdp"]

    ext.mkdir(parents=True)
    f = ext / "ext_one.py"
    f.write_text(GOOD, encoding="utf-8")
    chains, errors = acquire.collect(m.cfg)
    assert errors == []
    assert [c.NAME for c in chains] == [
        "multisource", "multisource_module", "cdp", "ext_one"]
    info = acquire.describe(chains[-1], m.cfg)
    assert info["built_in"] is False and info["label"] == "外部链路一"

    # the file changed -> reloaded without a restart
    f.write_text(GOOD.replace("外部链路一", "外部链路一 v2"), encoding="utf-8")
    assert acquire.collect(m.cfg)[0][-1].LABEL == "外部链路一 v2"

    # a broken file is reported, not silently dropped
    (ext / "broken.py").write_text("this is not python (", encoding="utf-8")
    chains, errors = acquire.collect(m.cfg)
    assert "ext_one" in [c.NAME for c in chains]
    assert any(e["file"] == "broken.py" and "SyntaxError" in e["error"]
               for e in errors)

    # a duplicate NAME is refused - silently overriding would look like it worked.
    # (the later file loses, so the name sorts after ext_one.py)
    (ext / "zz_dup.py").write_text(GOOD, encoding="utf-8")
    chains, errors = acquire.collect(m.cfg)
    assert [c.NAME for c in chains].count("ext_one") == 1
    assert chains[-1].LABEL == "外部链路一 v2"      # 先加载的那个留下
    assert any(e["file"] == "zz_dup.py" and "重名" in e["error"] for e in errors)

    # a file without a Chain class / with a bad NAME is an error too
    (ext / "nochain.py").write_text("x = 1\n", encoding="utf-8")
    (ext / "badname.py").write_text(GOOD.replace('"ext_one"', '"Bad Name"'),
                                    encoding="utf-8")
    errors = acquire.collect(m.cfg)[1]
    assert any(e["file"] == "nochain.py" and "Chain" in e["error"] for e in errors)
    assert any(e["file"] == "badname.py" and "NAME" in e["error"] for e in errors)

    # deleted -> gone
    for name in ("ext_one.py", "broken.py", "zz_dup.py", "nochain.py", "badname.py"):
        (ext / name).unlink()
    chains, errors = acquire.collect(m.cfg)
    assert [c.NAME for c in chains] == [
        "multisource", "multisource_module", "cdp"] and errors == []


def test_external_cache_is_keyed_by_path_not_by_file_name(fresh_registry, client,
                                                          tmp_path, monkeypatch):
    """Two extension dirs holding a same-named file with the same size and
    mtime but different content: switching dirs must not reuse the old chain."""
    import lithub.main as m
    import os
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
    (a / "same.py").write_text(GOOD, encoding="utf-8")
    other = GOOD.replace("外部链路一", "外部链路二")          # 同长度
    assert len(other) == len(GOOD)
    (b / "same.py").write_text(other, encoding="utf-8")
    st = (a / "same.py").stat()
    os.utime(b / "same.py", ns=(st.st_atime_ns, st.st_mtime_ns))

    orig_get = m.cfg.get
    current = {"dir": str(a)}

    def fake_get(self, key, default=None):
        if key == "acquire.extensions_dir":
            return current["dir"]
        return orig_get(key, default)

    monkeypatch.setattr(type(m.cfg), "get", fake_get)
    assert acquire.collect(m.cfg)[0][-1].LABEL == "外部链路一"
    current["dir"] = str(b)
    assert acquire.collect(m.cfg)[0][-1].LABEL == "外部链路二"
    current["dir"] = str(a)
    assert acquire.collect(m.cfg)[0][-1].LABEL == "外部链路一"


def test_an_external_chain_is_never_reported_as_builtin(fresh_registry, client):
    """`built_in` drives the page's 「热插拔」 tag: it must follow WHERE the
    chain was loaded from, not where its class claims to be defined."""
    import lithub.main as m
    ext = registry.extensions_dir(m.cfg)
    ext.mkdir(parents=True)
    f = ext / "disguised.py"
    f.write_text(GOOD.replace('"ext_one"', '"disguised"') +
                 "\nChain.__module__ = 'lithub.acquire.chains'\n",
                 encoding="utf-8")
    try:
        chains, errors = acquire.collect(m.cfg)
        assert errors == []
        info = acquire.describe(chains[-1], m.cfg)
        assert info["name"] == "disguised" and info["built_in"] is False
    finally:
        f.unlink()


def test_endpoint_lists_chains_and_is_not_captured_by_the_param_route(client):
    r = client.get("/api/acquire/chains")
    assert r.status_code == 200, r.text
    body = r.json()
    assert {c["name"] for c in body["chains"]} >= {"multisource", "cdp"}
    assert body["default_chain"] == "multisource" and body["fallback"] is True
    assert body["errors"] == []
    assert body["chains"][0]["summary"]           # the dropdown shows it


# --------------------------------------------------------------- the gate

def test_runner_lands_a_verified_pdf_and_records_the_source(client):
    import lithub.main as m
    pid = _paper(m)

    def ok(paper, workdir, ctx):
        ctx.db.record_api_call("test_service", int(paper["id"]), "download")
        p = _make_pdf(Path(workdir) / "paper.pdf", f"doi {paper['doi']} {TITLE}")
        return {"status": "downloaded", "pdf_path": str(p), "via": "test_source"}

    from lithub import pdfcheck
    r = runner.start(_Static(ok), [pid], cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    assert r["eligible"] == [pid] and r["rejected"] == []
    assert r["total"] == 1 and r["chain"] == "test_static"
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and p["done"] == 1
    assert p["sources"][str(pid)] == "test_source"      # 前端据此显示来源

    row = m.db.paper_row(pid)
    assert row["pdf_status"] == "available"
    files = [dict(x) for x in m.db._conn.execute(
        "SELECT path, rel_path, size FROM files WHERE paper_id=? AND kind='pdf'",
        (pid,))]
    assert len(files) == 1
    final = Path(files[0]["path"])
    assert final.parent == Path(m.cfg.root) / "data" / "library"
    # 2.0: files are content-addressed by asset_id; title is display-only
    from lithub.asset_store import AssetStore
    detail = AssetStore(m.cfg, m.db).paper_files(pid)
    asset_id = next(f["asset_id"] for f in detail if f["kind"] == "pdf")
    assert final.name == f"{asset_id}.pdf" and final.is_file()
    assert TITLE not in final.name
    assert pdfcheck.is_complete(final)
    assert _usage(m, "test_service") == 1
    assert [dict(j)["status"] for j in m.db._conn.execute(
        "SELECT status FROM jobs WHERE paper_id=? AND kind='acquire'", (pid,))] == ["done"]
    assert runner.progress(999999999) is None


@pytest.mark.parametrize("kind, expected", [
    ("truncated", "incomplete_pdf"),
    ("wrong", "wrong_document"),
])
def test_runner_never_lands_a_bad_file(client, kind, expected):
    import lithub.main as m
    pid = _paper(m, name=f"chain/{kind}")

    def behaviour(paper, workdir, ctx):
        p = Path(workdir) / "paper.pdf"
        if kind == "truncated":
            p.write_bytes(b"%PDF-1.4\n" + b"x" * 4000)      # 没有 %%EOF 尾
        else:
            _make_pdf(p, WRONG_TEXT)                       # 是完整 PDF,但不是这篇
        return {"status": "downloaded", "pdf_path": str(p), "via": "x"}

    r = runner.start(_Static(behaviour), [pid], cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)].startswith(expected + ":")
    assert str(pid) not in p["sources"]
    assert m.db.paper_row(pid)["pdf_status"] != "available"
    from lithub.services.tasks import task_temp_root
    workdir = task_temp_root(m.cfg.root, r["task_id"]) / f"p{pid}"
    assert not workdir.exists() or not any(workdir.iterdir())  # 坏文件已清掉,不留残
    assert not (Path(m.cfg.root) / "data" / "library").exists()


def test_runner_ignores_a_file_outside_the_workdir(client, tmp_path):
    import lithub.main as m
    pid = _paper(m)
    elsewhere = _make_pdf(tmp_path / "elsewhere.pdf", f"doi {DOI} {TITLE}")

    def behaviour(paper, workdir, ctx):
        return {"status": "downloaded", "pdf_path": str(elsewhere), "via": "x"}

    r = runner.start(_Static(behaviour), [pid], cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert "不在本次下载目录内" in p["items"][str(pid)]
    assert elsewhere.is_file()                     # 不是链路这次取的,不动它
    assert m.db.paper_row(pid)["pdf_status"] != "available"


def test_cdp_skip_memory_and_archive_do_not_block_http_sources(client):
    import lithub.main as m
    ok_pid = _paper(m, name="chain/ok")
    nodoi = _paper(m, name="chain/nodoi")
    m.db.set_field(nodoi, "doi", "", "manual", 1.0)
    remembered = _paper(m, "10.9999/remembered", name="chain/remembered")
    m.db.set_paper_skip(remembered, "needs_payment")
    archived = _paper(m, "10.9999/archived", name="chain/archived")
    gid = m.db.group_id_by_name(m.SKIP_GROUP, create=True)
    m.db.group_add_papers(gid, [archived])
    seen = []

    r = runner.start(_Static(lambda p, w, c: seen.append(p["id"]) or
                             {"status": "error", "reason": "stop"}),
                     [ok_pid, nodoi, remembered, archived, 424242],
                     cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    assert r["eligible"] == [ok_pid, remembered, archived] and r["total"] == 3
    reasons = {x["paper_id"]: x["reason"] for x in r["rejected"]}
    assert reasons[nodoi] == "no doi"
    assert set(reasons) == {nodoi, 424242}
    assert reasons[424242] == "not_found"
    _wait_done(client, r["batch_id"])
    assert seen == [ok_pid, remembered, archived]
    assert remembered in m.db.skipped_paper_ids()
    assert archived in m.db.group_paper_ids(gid)
    _, rejected = m._cdp_eligible([remembered, archived])
    cdp = {r["paper_id"]: r["reason"] for r in rejected}
    assert "已记住" in cdp[remembered] and "不可获取" in cdp[archived]
    # the same batch answers through the shared progress endpoint
    body = client.get(f"/api/batch-progress/{r['batch_id']}").json()
    assert body["chain"] == "test_static" and len(body["rejected"]) == 2


def test_runner_refuses_an_unconfigured_chain(client):
    import lithub.main as m
    pid = _paper(m)

    class _Off(AcquireChain):
        NAME = "test_off"
        LABEL = "没配置的链路"

        def configured(self, cfg):
            return False, "缺少 secrets/xxx.txt"

        def fetch(self, paper, workdir, ctx):
            raise AssertionError("must not be called")

    before = m.db._conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type='acquire'").fetchone()[0]
    with pytest.raises(NotConfigured) as e:
        runner.start(_Off(), [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    assert "secrets/xxx.txt" in str(e.value)
    after = m.db._conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type='acquire'").fetchone()[0]
    assert after == before


def test_open_batch_failure_is_reported_for_every_paper(client):
    import lithub.main as m
    pids = [_paper(m, f"10.9999/b{i}", name=f"chain/b{i}") for i in range(2)]
    closed = []

    class _Broken(AcquireChain):
        NAME = "test_broken"
        LABEL = "初始化会失败的链路"

        def open_batch(self, ctx):
            raise RuntimeError("boom")

        def close_batch(self, ctx):
            closed.append(ctx.batch_id)

        def fetch(self, paper, workdir, ctx):
            raise AssertionError("must not be called")

    r = runner.start(_Broken(), pids, cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert all(v.startswith("error: 链路初始化失败 RuntimeError: boom")
               for v in p["items"].values())
    assert p["done"] == 2 and closed == [r["batch_id"]]   # close_batch 总会被调


def test_cancel_stops_after_the_current_paper(client):
    import lithub.main as m
    pids = [_paper(m, f"10.9999/c{i}", name=f"chain/c{i}") for i in range(3)]

    def behaviour(paper, workdir, ctx):
        runner.cancel_all()
        return {"status": "error", "reason": "stopped"}

    r = runner.start(_Static(behaviour), pids, cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pids[0])].startswith("error: stopped")
    assert p["items"][str(pids[1])] == "cancelled"
    assert p["items"][str(pids[2])] == "cancelled" and p["done"] == 3
    assert p["unstarted"] == 2


def test_failed_batch_preserves_log_and_finalizes_even_if_close_fails(client):
    import lithub.main as m
    pid = _paper(m)
    for _ in range(3):
        m.db.create_job("test", None, "done", "")
    logs = []

    def close(ctx):
        raise RuntimeError("cleanup failed")

    chain = _Static(lambda *args: {"status": "error", "reason": "timeout"})
    chain.close_batch = close
    bid = runner.start(chain, [pid], cfg=m.cfg, db=m.db,
                       skip_group=m.SKIP_GROUP, log=logs.append)["batch_id"]
    runner.wait_all()
    p = runner.progress(bid)
    assert p["state"] == "done" and p["current"] is None
    assert "cleanup failed" in p["error"]
    assert any(f"batch #{bid}" in line and "timeout" in line for line in logs)
    row = m.db._conn.execute("SELECT * FROM jobs WHERE id=?", (bid,)).fetchone()
    assert row["status"] == "error" and "cleanup failed" in row["detail"]


def test_cancel_endpoint_stops_a_running_batch(client):
    import lithub.main as m
    pids = [_paper(m, f"10.9999/k{i}", name=f"chain/k{i}") for i in range(3)]
    entered, release = threading.Event(), threading.Event()

    def behaviour(paper, workdir, ctx):
        entered.set()
        release.wait(10)                     # 卡在第一篇,等测试发完取消请求
        return {"status": "error", "reason": "slow"}

    r = runner.start(_Static(behaviour), pids, cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    bid = r["batch_id"]
    assert entered.wait(10)
    # 交出去的进度是副本:调用方改它不会改到批次的真实状态(DB 持久化)
    handout = runner.progress(bid)
    handout["items"]["999"] = "tampered"
    assert "999" not in runner.progress(bid)["items"]
    assert "999" not in (m.db._conn.execute(
        "SELECT state_json FROM tasks WHERE id=?",
        (r["task_id"],)).fetchone()[0])

    assert client.post(f"/api/acquire/batch/{bid}/cancel").status_code == 200
    release.set()
    p = _wait_done(client, bid)
    assert p["items"][str(pids[0])].startswith("error: slow")    # 当前这篇做完
    assert [p["items"][str(x)] for x in pids[1:]] == ["cancelled"] * 2
    assert p["cancelled"] is True
    # 已经结束的 / 不存在的批次:如实 404,不假装停了什么
    assert client.post(f"/api/acquire/batch/{bid}/cancel").status_code == 404
    assert client.post("/api/acquire/batch/999999999/cancel").status_code == 404


def test_progress_is_database_backed_and_old_memory_state_is_gone(client):
    """2.0-b2: batch state is a persistent task row; module-level in-memory
    batch dictionaries are gone and progress stays readable after the worker
    thread finishes."""
    import lithub.main as m
    from lithub.services import tasks as ts
    pid = _paper(m, "10.9999/persist", name="chain/persist")
    r = runner.start(_Static(lambda p, w, c: {"status": "error", "reason": "x"}),
                     [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    _wait_done(client, r["batch_id"])
    assert not hasattr(runner, "_RUNS") and not hasattr(runner, "_THREADS")
    assert not hasattr(m, "_batch_progress") and not hasattr(m, "_batch_threads")
    assert not hasattr(m, "_cdp_batches")
    p = runner.progress(r["batch_id"])
    assert p["task_id"] == r["task_id"]
    assert p["items"][str(pid)] == "error: x"
    task = ts.get_task(m.db, r["task_id"])
    assert task["status"] == "failed" and task["legacy_job_id"] == r["batch_id"]
    # clearing all runtime handles never loses progress (it is in SQLite)
    m._task_manager()._threads.clear()
    m._task_manager()._active_ids.clear()
    assert runner.progress(r["batch_id"])["items"][str(pid)] == "error: x"


def test_runner_accepts_a_file_name_relative_to_the_workdir(client):
    import lithub.main as m
    pid = _paper(m)

    def behaviour(paper, workdir, ctx):
        p = _make_pdf(Path(workdir) / "paper.pdf", f"doi {DOI} {TITLE}")
        return {"status": "downloaded", "pdf_path": p.name, "via": "x"}

    r = runner.start(_Static(behaviour), [pid], cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded"
    assert m.db.paper_row(pid)["pdf_status"] == "available"


def test_runner_converts_new_pdfs_but_not_ones_that_already_have_markdown(client):
    import lithub.main as m
    fresh = _paper(m, "10.9999/fresh", "Fresh paper without markdown",
                   name="chain/fresh")
    has_md = _paper(m, "10.9999/hasmd", "Paper that already has markdown",
                    name="chain/hasmd")
    m.db.set_status(has_md, md_status="available")
    hooked = []

    def behaviour(paper, workdir, ctx):
        p = _make_pdf(Path(workdir) / "paper.pdf",
                      f"doi {paper['doi']} {paper['title']}")
        return {"status": "downloaded", "pdf_path": str(p), "via": "x"}

    r = runner.start(_Static(behaviour), [fresh, has_md], cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP, convert_hook=hooked.append)
    p = _wait_done(client, r["batch_id"])
    assert p["done"] == 2 and hooked == [fresh]


# --------------------------------------------------------------- multisource
# 凡会走到 Sci-Hub 那一步的用例都先用 _fake_vpn():原模块的下载器默认会「自动检测
# 本机代理,检测不到就启动 Mihomo」——那是用户要的默认行为,测试里必须换成假的。

def _opt(m, key: str, value):
    """在测试配置里改一个开关的取值(相当于在页面「设置」里保存之后的 cfg)。
    只重新绑定路径上的那一串字典:cfg._data 里没写进本地文件的嵌套字典与
    config.DEFAULTS 是同一个对象,就地改会污染后面的所有测试。"""
    parts = key.split(".")
    data = dict(m.cfg._data)
    node = data
    for part in parts[:-1]:
        nxt = node.get(part)
        node[part] = dict(nxt) if isinstance(nxt, dict) else {}
        node = node[part]
    node[parts[-1]] = value
    m.cfg._data = data


def _fake_vpn(monkeypatch, found=None):
    """把 Sci-Hub 下载器的「自动检测本机代理」换成假检测器:记录调用了什么、永远
    返回 found(默认 None = 没检测到)。绝不探测、绝不启动进程。"""
    from lithub.connectors.literature_downloader import scihub_downloader as sd
    calls = []

    class _Detector:
        def __init__(self, trust_env=None):
            calls.append(("new", trust_env))

        def detect(self):
            calls.append("detect")
            return found

        def ensure_proxy_running(self):
            calls.append("ensure")
            return found

    monkeypatch.setattr(sd.SciHubDownloader, "_vpn_detector",
                        staticmethod(lambda trust_env: _Detector(trust_env)))
    return calls


def _fake_openalex(monkeypatch, result):
    from lithub.connectors import openalex
    calls = []
    monkeypatch.setattr(openalex, "get_by_doi",
                        lambda doi, mailto=None: calls.append("openalex") or result)
    return calls


def _fake_fetch(monkeypatch, calls, text=None, refuse=False):
    """OA pdf urls 'download' a real pdf whose text matches the paper. Returns a
    dict collecting the trust_env flag of every call (the 「开放获取直链下载沿用
    环境代理」 switch)."""
    from lithub.connectors.cdp import CdpDownloader
    seen = {"trust_env": []}

    def fake(url, download_dir, trust_env=False):
        calls.append(f"fetch:{url}")
        seen["trust_env"].append(trust_env)
        if refuse:
            return None, "HTTPError: 403 Client Error: Forbidden for url: " + url
        p = _make_pdf(Path(download_dir) / "oa.pdf",
                      text or f"doi {DOI} {TITLE}")
        return p, ""

    monkeypatch.setattr(CdpDownloader, "_http_fetch_pdf", staticmethod(fake))
    return seen


def _fake_scihub(monkeypatch, calls, ok=True):
    """SciHubDownloader.download() 的替身。构造器仍然是真的,所以下载器对象上的
    属性就是各开关落到下载器上的结果——用 seen["d"] / seen["kw"] 来核对。"""
    from lithub.connectors.literature_downloader import (DownloadResult,
                                                         SciHubDownloader)
    seen = {"kw": []}

    def fake(self, doi, output_dir=None, filename=None, **kw):
        calls.append("scihub")
        seen["d"] = self
        seen["kw"].append(kw)
        seen["proxies"] = dict(self.session.proxies)
        if not ok:
            return DownloadResult(doi, False, None, "所有镜像都失败", "scihub")
        p = _make_pdf(Path(output_dir) / filename, f"doi {doi} {TITLE}")
        return DownloadResult(doi, True, str(p), None, "scihub")

    monkeypatch.setattr(SciHubDownloader, "download", fake)
    return seen


def test_multisource_prefers_open_access_and_books_every_call(client, monkeypatch):
    import lithub.main as m
    pid = _paper(m)
    calls = _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/x.pdf"]})
    _fake_fetch(monkeypatch, calls)
    _fake_scihub(monkeypatch, calls)          # 不该被调到

    chain = acquire.get("multisource", m.cfg)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded"
    assert p["sources"][str(pid)] == "openalex"
    assert calls == ["openalex", "fetch:https://oa.example/x.pdf"]
    assert _usage(m, "openalex") == 1
    assert _usage(m, "scihub") == 0 and _usage(m, "unpaywall") == 0   # 没配邮箱


@pytest.mark.parametrize("detected", [True, False])
def test_batch_real_downloader_uses_detected_route(client, monkeypatch, detected):
    import requests
    import types
    import lithub.main as m
    from lithub.connectors.literature_downloader.proxy_manager import ProxyManager
    url = "http://127.0.0.1:10809"
    _fake_vpn(monkeypatch, types.SimpleNamespace(proxy_url=url) if detected else None)
    _fake_openalex(monkeypatch, None)
    _opt(m, "acquire.options.multisource.scihub_mirrors", ["https://mirror.invalid"])
    _opt(m, "acquire.options.multisource.env_proxy", detected)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setattr(ProxyManager, "select_best_proxy",
                        lambda self: next(iter(self.proxies), None))
    routes = []

    def offline(self, request, **kwargs):
        routes.append(kwargs["proxies"].get("https"))
        raise requests.ConnectionError("offline DNS")

    monkeypatch.setattr(requests.Session, "send", offline)
    pid = _paper(m)
    bid = client.post("/api/acquire/batch", json={
        "chain": "multisource", "paper_ids": [pid]}).json()["batch_id"]
    p = _wait_done(client, bid)
    assert routes == [url if detected else None] * 2
    assert p["items"][str(pid)].startswith("site_unreachable:")
    assert f"batch #{bid}" in (m.cfg.root / "data/cdp_batch_errors.log").read_text("utf-8")


def test_real_scihub_download_through_batch_api(client, tmp_path, monkeypatch):
    import requests
    import types
    import lithub.main as m
    from lithub.connectors.literature_downloader.proxy_manager import ProxyManager
    url = "http://127.0.0.1:10809"
    _fake_vpn(monkeypatch, types.SimpleNamespace(proxy_url=url))
    _fake_openalex(monkeypatch, None)
    _opt(m, "acquire.options.multisource.scihub_mirrors", ["https://mirror.invalid"])
    monkeypatch.setattr(ProxyManager, "select_best_proxy", lambda self: None)
    pdf = _make_pdf(tmp_path / "download.pdf", f"doi {DOI} {TITLE}").read_bytes()
    seen = []

    def offline(self, request, **kwargs):
        seen.append((request.url, kwargs["proxies"]["https"]))
        response = requests.Response()
        response.status_code = 200
        response._content = pdf
        return response

    monkeypatch.setattr(requests.Session, "send", offline)
    pid = _paper(m)
    bid = client.post("/api/acquire/batch", json={
        "chain": "multisource", "paper_ids": [pid]}).json()["batch_id"]
    p = _wait_done(client, bid)
    assert seen == [(f"https://mirror.invalid/{DOI}", url)]
    assert p["sources"] == {str(pid): "scihub"}
    assert m.db.paper_row(pid)["pdf_status"] == "available"
    assert Path(m.db.get_file(pid, "pdf")["path"]).read_bytes() == pdf


def test_startup_proxy_only_reaches_opted_in_sessions(monkeypatch):
    import os
    import requests
    from lithub import desktop, proxy_env
    from lithub.acquire.download_session import DownloadSession
    monkeypatch.setattr(proxy_env, "_saved", {})
    url = "https://mirror.invalid"
    proxy = "http://127.0.0.1:10809"
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("NO_PROXY", "localhost")
    desktop._drop_proxy_env()
    for trust in (True, False):
        with DownloadSession(requests.Session(), trust) as session:
            actual = session.merge_environment_settings(url, {}, None, None, None)
            assert actual["proxies"].get("https") == (proxy if trust else None)
    assert proxy_env.startup_proxies("http://localhost/") == {}
    assert "HTTPS_PROXY" not in os.environ


def test_multisource_falls_back_to_scihub(client, monkeypatch):
    import lithub.main as m
    _fake_vpn(monkeypatch)
    pid = _paper(m)
    calls = _fake_openalex(monkeypatch, None)          # OpenAlex 查不到
    _fake_fetch(monkeypatch, calls)
    seen = _fake_scihub(monkeypatch, calls)

    chain = acquire.get("multisource", m.cfg)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and p["sources"][str(pid)] == "scihub"
    assert calls == ["openalex", "scihub"]
    assert _usage(m, "scihub") == 1
    # 没有代理就是直连;会话保持 requests 的默认设置(原模块行为:会读环境代理)
    assert seen["proxies"] == {} and seen["d"].session.trust_env is True
    assert seen["kw"] == [{"max_retries": 2}]        # 原模块 MultiSourceDownloader 的轮数


def test_multisource_distinguishes_not_found_from_found_but_refused(client, monkeypatch):
    """"No OA version" and "found 3 urls, all refused" are different verdicts:
    the second may still be obtainable through a chain that carries the
    institution's access (the browser), so the reason must say who refused."""
    import lithub.main as m
    _no_scihub(m)
    pid = _paper(m)
    chain = acquire.get("multisource", m.cfg)

    _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/a.pdf",
                                              "https://oa.example/b.pdf"]})
    _fake_fetch(monkeypatch, [], refuse=True)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert ("找到 2 个开放获取地址但都没取到"
            "(最后一个 oa.example: HTTPError: 403 Client Error: Forbidden)"
            ";Sci-Hub 已关闭(可在「设置 → 多源下载」里打开)") in p["items"][str(pid)]

    # nothing was found at all: said as much
    _fake_openalex(monkeypatch, None)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == ("no_oa_version: 没有找到开放获取版本;"
                                    "Sci-Hub 已关闭(可在「设置 → 多源下载」里打开)")


def test_multisource_reports_failure_honestly(client, monkeypatch):
    import lithub.main as m
    _fake_vpn(monkeypatch)
    pid = _paper(m)
    calls = _fake_openalex(monkeypatch, None)
    _fake_fetch(monkeypatch, calls)
    _fake_scihub(monkeypatch, calls, ok=False)

    chain = acquire.get("multisource", m.cfg)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)].startswith("no_oa_version: ")
    assert "所有镜像都失败" in p["items"][str(pid)]     # 原因留在状态里
    assert m.db.paper_row(pid)["pdf_status"] != "available"


def test_multisource_skips_scihub_when_disabled(client, monkeypatch):
    import lithub.main as m
    _no_scihub(m)
    pid = _paper(m)
    calls = _fake_openalex(monkeypatch, None)
    _fake_fetch(monkeypatch, calls)
    _fake_scihub(monkeypatch, calls)

    chain = acquire.get("multisource", m.cfg)
    ready, note = chain.configured(m.cfg)
    assert ready is True and "Sci-Hub 已关闭" in note
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert calls == ["openalex"]                      # Sci-Hub 一步没有被碰
    assert "Sci-Hub 已关闭" in p["items"][str(pid)]
    assert _usage(m, "scihub") == 0


def test_multisource_uses_unpaywall_first_when_configured(client, monkeypatch):
    import lithub.main as m
    _no_scihub(m)
    pid = _paper(m)
    (Path(m.cfg.root) / "secrets").mkdir(exist_ok=True)
    (Path(m.cfg.root) / "secrets" / "unpaywall_email.txt").write_text(
        "someone@university.edu\n", encoding="utf-8")
    from lithub.connectors.literature_downloader import (UnpaywallLocation,
                                                         UnpaywallResult,
                                                         UnpaywallClient)
    calls = []
    monkeypatch.setattr(
        UnpaywallClient, "query",
        lambda self, doi: calls.append("unpaywall") or UnpaywallResult(
            doi=doi, is_oa=True, oa_locations=[], best_oa_location=UnpaywallLocation(
                url="https://oa.example/landing", source="repo",
                url_for_pdf="https://oa.example/direct.pdf")))
    _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/other.pdf"]})
    _fake_fetch(monkeypatch, calls)

    chain = acquire.get("multisource", m.cfg)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert calls == ["unpaywall", "fetch:https://oa.example/direct.pdf"]
    assert p["sources"][str(pid)] == "unpaywall"       # 直链优先,拿到就不再问 OpenAlex
    assert _usage(m, "unpaywall") == 1 and _usage(m, "openalex") == 0


def test_each_source_switch_really_turns_that_source_off(client, monkeypatch):
    """来源是一个一个的开关(页面「设置 → 多源下载 · 来源」):关掉哪个,哪一步就不发请求。"""
    import lithub.main as m
    _no_scihub(m)
    (Path(m.cfg.root) / "secrets").mkdir(exist_ok=True)
    (Path(m.cfg.root) / "secrets" / "unpaywall_email.txt").write_text(
        "someone@university.edu\n", encoding="utf-8")
    from lithub.connectors.literature_downloader import UnpaywallClient
    queried = []
    monkeypatch.setattr(UnpaywallClient, "query",
                        lambda self, doi: queried.append(doi) or None)
    chain = acquire.get("multisource", m.cfg)

    _opt(m, "acquire.options.multisource.unpaywall", False)
    pid = _paper(m, "10.9999/src-1", name="chain/src-1")
    calls = _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/x.pdf"]})
    _fake_fetch(monkeypatch, calls, text=f"doi 10.9999/src-1 {TITLE}")
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    _wait_done(client, r["batch_id"])
    assert queried == [] and calls[0] == "openalex"    # 邮箱配了也不问 Unpaywall

    _opt(m, "acquire.options.multisource.unpaywall", True)
    _opt(m, "acquire.options.multisource.openalex", False)
    pid2 = _paper(m, "10.9999/src-2", name="chain/src-2")
    calls2 = []
    _fake_fetch(monkeypatch, calls2)
    r = runner.start(chain, [pid2], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert queried == ["10.9999/src-2"] and calls2 == []            # 只问了 Unpaywall
    assert p["items"][str(pid2)].startswith("no_oa_version: ")


def test_env_proxy_is_a_switch_that_defaults_to_the_module_behaviour(client, monkeypatch):
    """原模块的请求读环境代理(requests 的默认设置)——默认保持不变;用户在「设置」里
    关掉之后,Sci-Hub / Unpaywall 的请求一律直连。"""
    import lithub.main as m
    from lithub.connectors.literature_downloader import UnpaywallClient
    _fake_vpn(monkeypatch)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:7890")
    (Path(m.cfg.root) / "secrets").mkdir(exist_ok=True)
    (Path(m.cfg.root) / "secrets" / "unpaywall_email.txt").write_text(
        "someone@university.edu\n", encoding="utf-8")
    clients = []
    monkeypatch.setattr(UnpaywallClient, "query",
                        lambda self, doi: clients.append(self) or None)
    chain = acquire.get("multisource", m.cfg)

    def run(tag):
        pid = _paper(m, f"10.9999/env-{tag}", name=f"chain/env-{tag}")
        calls = _fake_openalex(monkeypatch, None)
        _fake_fetch(monkeypatch, calls)
        seen = _fake_scihub(monkeypatch, calls)
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])
        return seen

    env = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    d = run("default")["d"]
    assert d.session.trust_env is True                       # 原模块行为:不动 requests 的默认值
    assert d.session.merge_environment_settings("https://x.example", {}, None, None,
                                                None)["proxies"] == env
    assert clients[-1].session.merge_environment_settings(
        "https://x.example", {}, None, None, None)["proxies"] == env

    _opt(m, "acquire.options.multisource.env_proxy", False)
    d = run("off")["d"]
    assert d.session.trust_env is False                      # 直连,不读
    assert d.session.merge_environment_settings("https://x.example", {}, None, None,
                                                None)["proxies"] == {}
    assert clients[-1].session.trust_env is False


def test_oa_downloads_ignore_the_env_proxy_unless_the_user_says_otherwise(client, monkeypatch):
    """原「批量获取全文」不读环境代理(2026-11-08 J-STAGE 的教训):默认保持不变。"""
    import lithub.main as m
    _no_scihub(m)
    chain = acquire.get("multisource", m.cfg)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:7890")

    pid = _paper(m, "10.9999/oa-1", name="chain/oa-1")
    _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/a.pdf"]})
    seen = _fake_fetch(monkeypatch, [], text=f"doi 10.9999/oa-1 {TITLE}")
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    _wait_done(client, r["batch_id"])
    assert seen["trust_env"] == [False]

    _opt(m, "acquire.options.multisource.oa_env_proxy", True)
    pid2 = _paper(m, "10.9999/oa-2", name="chain/oa-2")
    _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/b.pdf"]})
    seen = _fake_fetch(monkeypatch, [], text=f"doi 10.9999/oa-2 {TITLE}")
    r = runner.start(chain, [pid2], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    _wait_done(client, r["batch_id"])
    assert seen["trust_env"] == [True]


def test_vpn_detection_and_autostart_follow_the_users_switches(client, monkeypatch):
    """原模块:启动时自动检测本机代理,检测不到就启动 Mihomo。默认就是它;用户可以在
    「设置」里只检测不启动,或者干脆不检测。"""
    import lithub.main as m
    vpn = _fake_vpn(monkeypatch)
    chain = acquire.get("multisource", m.cfg)
    _fake_openalex(monkeypatch, None)
    _fake_fetch(monkeypatch, [])
    _fake_scihub(monkeypatch, [])

    def run(tag):
        pid = _paper(m, f"10.9999/vpn-{tag}", name=f"chain/vpn-{tag}")
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])

    run("1")
    assert vpn == [("new", None), "ensure"]        # 原模块行为:ensure_proxy_running

    vpn.clear()
    _opt(m, "acquire.options.multisource.vpn_autostart", False)
    run("2")
    assert vpn == [("new", None), "detect"]        # 只检测,不启动

    vpn.clear()
    _opt(m, "acquire.options.multisource.vpn_detect", False)
    run("3")
    assert vpn == []                               # 不检测:直接连接


def test_the_chain_bar_warns_that_mihomo_may_be_launched(client, monkeypatch, tmp_path):
    """「检测不到代理时会自动启动 Mihomo」是唯一一个会在用户机器上启动进程的行为:
    开着的时候链路栏的提示里要说一声;关掉之后不提。"""
    import lithub.main as m
    chain = acquire.get("multisource", m.cfg)
    from lithub.connectors.literature_downloader.vpn_detector import VPNDetector
    exe = tmp_path / "mihomo.exe"
    exe.write_bytes(b"MZ")
    # VPN_CONFIGS 在模块导入时就按环境变量定了型,所以这里直接改它
    monkeypatch.setitem(VPNDetector.VPN_CONFIGS["mihomo"], "executable", str(exe))
    assert str(exe) in chain.configured(m.cfg)[1]
    _opt(m, "acquire.options.multisource.vpn_autostart", False)
    assert "自动启动" not in chain.configured(m.cfg)[1]
    _opt(m, "acquire.options.multisource.vpn_autostart", True)
    _opt(m, "acquire.options.multisource.proxy_url", "http://127.0.0.1:7890")
    assert "自动启动" not in chain.configured(m.cfg)[1]     # 填了固定代理:不走自动检测


def test_project_proxy_is_used_only_when_the_user_turns_it_on(client, monkeypatch):
    import lithub.main as m
    chain = acquire.get("multisource", m.cfg)
    _fake_vpn(monkeypatch)
    asked, released = [], []

    class _Handle:
        url, ready, note, port, started_by_us = "http://127.0.0.1:7899", True, "", 7899, False

    monkeypatch.setattr(proxy_mod, "ensure_proxy",
                        lambda cfg, report=None: asked.append("ensure") or _Handle())
    monkeypatch.setattr(proxy_mod, "release_proxy",
                        lambda handle, report=None: released.append(handle))

    def run(tag):
        pid = _paper(m, f"10.9999/pp-{tag}", name=f"chain/pp-{tag}")
        _fake_openalex(monkeypatch, None)
        _fake_fetch(monkeypatch, [])
        seen = _fake_scihub(monkeypatch, [])
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])
        return seen

    seen = run("default")
    assert asked == [] and released == []          # 默认关:不碰项目里配置的代理

    _opt(m, "acquire.options.multisource.project_proxy", True)
    seen = run("on")
    assert asked == ["ensure"] and len(released) == 1    # 批次结束时交还句柄
    assert [p.proxy_url for p in seen["d"].proxy_manager.proxies] == ["http://127.0.0.1:7899"]


def test_proxy_url_and_proxy_yaml_switches_feed_the_module_downloader(client, monkeypatch):
    """原模块的 proxy_url 参数与 ProxyManager.from_yaml 都是开关:填了就不再自动检测。"""
    import lithub.main as m
    chain = acquire.get("multisource", m.cfg)
    vpn = _fake_vpn(monkeypatch)

    def run(tag):
        pid = _paper(m, f"10.9999/px-{tag}", name=f"chain/px-{tag}")
        _fake_openalex(monkeypatch, None)
        _fake_fetch(monkeypatch, [])
        seen = _fake_scihub(monkeypatch, [])
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])
        return seen

    _opt(m, "acquire.options.multisource.proxy_url", "http://127.0.0.1:7999")
    seen = run("url")
    # 与原模块 CLI 一致:地址成为代理管理器里的一项(下载时由模块测延迟、选用)
    assert [(p.name, p.host, p.port) for p in seen["d"].proxy_manager.proxies] == [
        ("proxy", "127.0.0.1", 7999)]
    assert vpn == []

    yml = Path(m.cfg.root) / "proxies.yaml"
    yml.write_text("proxies:\n  - name: a\n    server: 127.0.0.1\n    port: 7998\n"
                   "  - name: b\n    server: 127.0.0.1\n    port: 7997\n", encoding="utf-8")
    _opt(m, "acquire.options.multisource.proxy_yaml", str(yml))     # 文件优先于固定地址
    seen = run("yaml")
    assert [(p.name, p.port) for p in seen["d"].proxy_manager.proxies] == [
        ("a", 7998), ("b", 7997)]
    assert seen["proxies"] == {}                  # 下载时才从中选最快的
    assert vpn == []


def test_scihub_tuning_switches_reach_the_downloader(client, monkeypatch):
    """Sci-Hub 的轮数、超时、冷却、未找到即停……都是开关,一个一个落到下载器上;
    新加的那几项默认关(= 原模块的行为)。"""
    import lithub.main as m
    import types
    from lithub.connectors.literature_downloader import SciHubDownloader
    chain = acquire.get("multisource", m.cfg)
    # 假检测器「找到了」一个代理:开了「必须有代理」之后,原模块在检测不到时代时会直接报错
    _fake_vpn(monkeypatch, found=types.SimpleNamespace(proxy_url="http://127.0.0.1:7890"))

    def run(tag):
        pid = _paper(m, f"10.9999/tune-{tag}", name=f"chain/tune-{tag}")
        _fake_openalex(monkeypatch, None)
        _fake_fetch(monkeypatch, [])
        seen = _fake_scihub(monkeypatch, [])
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])
        return seen

    d = run("default")["d"]
    assert (d.timeout, d.connect_timeout, d.proxy_switch_interval) == (60, None, 10)
    assert (d.mirror_cooldown, d.stop_on_not_found, d.direct_single_round) == (False, False, False)
    assert d.require_proxy is False
    assert d._mirror_order == list(SciHubDownloader.SCIHUB_MIRRORS)
    assert d.output_dir is None                     # 不在进程工作目录下建 pdfs/all

    for key, val in (("connectors.scihub.max_retries", 4),
                     ("acquire.options.multisource.scihub_timeout", 61),
                     ("acquire.options.multisource.scihub_connect_timeout", 7),
                     ("acquire.options.multisource.scihub_switch_interval", 3),
                     ("acquire.options.multisource.scihub_cooldown", True),
                     ("acquire.options.multisource.scihub_stop_not_found", True),
                     ("acquire.options.multisource.scihub_single_round", True),
                     ("acquire.options.multisource.require_proxy", True),
                     ("acquire.options.multisource.scihub_mirrors", ["https://m.test"])):
        _opt(m, key, val)
    seen = run("tuned")
    d = seen["d"]
    assert (d.timeout, d.connect_timeout, d.proxy_switch_interval) == (61, 7.0, 3)
    assert (d.mirror_cooldown, d.stop_on_not_found, d.direct_single_round) == (True, True, True)
    assert d.require_proxy is True and d._mirror_order == ["https://m.test"]
    assert d._request_timeout() == (7.0, 61)
    assert seen["kw"] == [{"max_retries": 4}]


def test_scihub_request_interval_is_a_switch(client, monkeypatch):
    """原模块两次请求之间没有间隔;用户设了「最小间隔」才按它来。"""
    import lithub.main as m
    from lithub.acquire.chains import multisource
    chain = acquire.get("multisource", m.cfg)
    _fake_vpn(monkeypatch)
    paced = []
    monkeypatch.setattr(multisource, "_pace", lambda seconds: paced.append(seconds))

    def run(tag):
        pid = _paper(m, f"10.9999/pace-{tag}", name=f"chain/pace-{tag}")
        _fake_openalex(monkeypatch, None)
        _fake_fetch(monkeypatch, [])
        _fake_scihub(monkeypatch, [])
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])

    run("default")
    assert paced == [0.0]                           # 默认 0 = 不限(_pace 立刻返回)
    _opt(m, "acquire.options.multisource.scihub_interval", 1.5)
    run("paced")
    assert paced == [0.0, 1.5]


def test_multisource_tries_the_mdpi_site_adapter_only_for_mdpi_dois(client, monkeypatch):
    """与原「批量获取全文」一致:MDPI 的 DOI(10.3390/)在正文页旁边试 /pdf。"""
    import lithub.main as m
    import requests
    _no_scihub(m)
    landed = []

    class _Landing:
        url = "https://www.mdpi.com/1996-1073/9/1/123"

        def close(self):
            pass

    def fake_get(self, url, **kw):
        landed.append((url, kw["timeout"], self.trust_env))
        return _Landing()

    monkeypatch.setattr(requests.Session, "get", fake_get)
    mdpi = _paper(m, "10.3390/en9010123", name="chain/mdpi")
    calls = _fake_openalex(monkeypatch, None)       # OpenAlex 什么都没给
    _fake_fetch(monkeypatch, calls, text="doi 10.3390/en9010123 Acquisition chain "
               "verification study")
    chain = acquire.get("multisource", m.cfg)
    r = runner.start(chain, [mdpi], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(mdpi)] == "downloaded" and p["sources"][str(mdpi)] == "mdpi"
    assert landed == [("https://doi.org/10.3390/en9010123", (10, 20), False)]
    assert calls == ["openalex", "fetch:https://www.mdpi.com/1996-1073/9/1/123/pdf"]
    assert _usage(m, "doi.org") == 1

    # 别的出版商:不多发这一次请求
    elsevier = _paper(m, "10.1016/j.nima.2026.00001", name="chain/elsevier")
    calls2 = _fake_openalex(monkeypatch, None)
    _fake_fetch(monkeypatch, calls2)
    r = runner.start(chain, [elsevier], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(elsevier)].startswith("no_oa_version: ")
    assert landed == [("https://doi.org/10.3390/en9010123", (10, 20), False)]
    assert _usage(m, "doi.org") == 1

    # MDPI 适配也是一个开关:关掉之后即使是 MDPI 的 DOI 也不试
    _opt(m, "acquire.options.multisource.mdpi", False)
    mdpi2 = _paper(m, "10.3390/en9010456", name="chain/mdpi-2")
    _fake_openalex(monkeypatch, None)
    _fake_fetch(monkeypatch, [])
    r = runner.start(chain, [mdpi2], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(mdpi2)].startswith("no_oa_version: ")
    assert _usage(m, "doi.org") == 1


def test_multisource_clears_a_stale_file_before_asking_scihub(client, monkeypatch):
    """A leftover in the workdir would be handed back as a 'cache hit' by the
    downloader, so the chain removes the target first."""
    import lithub.main as m
    from lithub.acquire.chains import multisource
    _fake_vpn(monkeypatch)
    pid = _paper(m)
    from lithub.services.tasks import task_temp_root
    next_id = int(m.db._conn.execute(
        "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name='tasks'),0)+1"
    ).fetchone()[0])
    workdir = task_temp_root(m.cfg.root, next_id) / f"p{pid}"
    workdir.mkdir(parents=True, exist_ok=True)
    stale = workdir / (multisource._safe_name(DOI) + ".pdf")
    stale.write_bytes(b"%PDF-1.4 stale copy that failed the gate earlier")
    calls = _fake_openalex(monkeypatch, None)
    _fake_fetch(monkeypatch, calls)
    seen = _fake_scihub(monkeypatch, calls)

    def guarded(self, doi, output_dir=None, filename=None, **kw):
        assert not (Path(output_dir) / filename).exists(), "stale file survived"
        return original(self, doi, output_dir=output_dir, filename=filename, **kw)

    from lithub.connectors.literature_downloader import SciHubDownloader
    original = SciHubDownloader.download
    monkeypatch.setattr(SciHubDownloader, "download", guarded)

    chain = acquire.get("multisource", m.cfg)
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and p["sources"][str(pid)] == "scihub"
    assert _usage(m, "scihub") == 1 and seen["proxies"] == {}


def test_scihub_requests_are_spaced_even_across_batches(monkeypatch):
    """One pace for the whole process: two concurrent batches must not double
    the request rate against the mirrors. 0 (the default) means no pacing."""
    from lithub.acquire.chains import multisource
    start = time.time()
    multisource._pace(0)
    multisource._pace(0)
    assert time.time() - start < 0.05                    # 不限:立刻返回
    monkeypatch.setattr(multisource, "_last_scihub", 0.0)
    threads = [threading.Thread(target=multisource._pace, args=(0.08,)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 三个并发调用:第二个、第三个分别排在 +1、+2 个间隔之后
    assert time.time() - start >= 2 * 0.08 * 0.9


# ------------------------------------------------- 原模块链路(multisource_module)

def _unpaywall_email(m, email="someone@university.edu"):
    (Path(m.cfg.root) / "secrets").mkdir(exist_ok=True)
    (Path(m.cfg.root) / "secrets" / "unpaywall_email.txt").write_text(
        email + "\n", encoding="utf-8")


def test_module_chain_needs_the_unpaywall_email(client):
    import lithub.main as m
    chain = acquire.get("multisource_module", m.cfg)
    assert chain.configured(m.cfg)[0] is False          # 原模块要求邮箱
    _unpaywall_email(m)
    ready, note = chain.configured(m.cfg)
    assert ready is True and note == ""
    _opt(m, "acquire.options.multisource.vpn_detect", False)
    ready, note = chain.configured(m.cfg)
    assert ready is True and "只用 Unpaywall" in note     # 没有代理:Sci-Hub 通道不启用


def test_module_chain_runs_the_vendored_multi_source_downloader(client, monkeypatch):
    """整段原样调用原模块的 MultiSourceDownloader:Unpaywall 查到就拿;文件从模块的
    输出目录挪进这一篇的工作目录,再过闸。"""
    import lithub.main as m
    from lithub.connectors.literature_downloader import (UnpaywallLocation,
                                                         UnpaywallResult,
                                                         UnpaywallClient)
    _unpaywall_email(m)
    vpn = _fake_vpn(monkeypatch)                         # 没检测到代理:只用 Unpaywall
    content = _make_pdf(Path(m.cfg.root) / "payload.pdf",
                        f"doi 10.9999/mod-1 {TITLE}").read_bytes()
    asked = []

    def query(self, doi):
        asked.append(doi)
        return UnpaywallResult(doi=doi, is_oa=True, oa_locations=[], best_oa_location=(
            UnpaywallLocation(url="https://oa.example/landing", source="repo",
                              url_for_pdf="https://oa.example/x.pdf")))

    monkeypatch.setattr(UnpaywallClient, "query", query)
    monkeypatch.setattr(UnpaywallClient, "download_pdf",
                        lambda self, url, timeout=60: asked.append(url) or content)
    chain = acquire.get("multisource_module", m.cfg)

    pid = _paper(m, "10.9999/mod-1", name="chain/mod-1")
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and p["sources"][str(pid)] == "unpaywall"
    assert asked == ["10.9999/mod-1", "https://oa.example/x.pdf"]
    assert _usage(m, "unpaywall") == 1 and _usage(m, "scihub") == 0
    assert not (Path(m.cfg.root) / "data" / "downloads" / f"msmodule-{r['batch_id']}").exists()
    assert vpn == [("new", None), "ensure"]             # 检测过(原模块 CLI 的做法)

    # Unpaywall 没有:原模块只在给了代理时才用 Sci-Hub,这里没有代理,所以如实报告
    monkeypatch.setattr(UnpaywallClient, "query", lambda self, doi: None)
    pid2 = _paper(m, "10.9999/mod-2", name="chain/mod-2")
    r = runner.start(chain, [pid2], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid2)] == ("no_oa_version: Unpaywall 没有开放获取版本;"
                                     "Sci-Hub 未启用(原模块只在给了代理时才用 Sci-Hub);"
                                     "未检测到本机代理:原模块只在给了代理时才用 Sci-Hub,"
                                     "这次只用 Unpaywall")


def test_module_chain_offers_scihub_once_a_proxy_is_found(client, monkeypatch):
    import types
    import lithub.main as m
    from lithub.connectors.literature_downloader import (DownloadResult,
                                                         SciHubDownloader,
                                                         UnpaywallClient)
    _unpaywall_email(m)
    found = types.SimpleNamespace(proxy_url="http://127.0.0.1:7890", proxy_type="mihomo")
    vpn = _fake_vpn(monkeypatch, found=found)
    monkeypatch.setattr(UnpaywallClient, "query", lambda self, doi: None)
    asked = []

    def fake(self, doi, output_dir=None, filename=None, **kw):
        # 代理在原模块的 download() 里才被选进会话,这里看的是管理器里的那一项
        asked.append((kw, self.require_proxy,
                      [p.proxy_url for p in self.proxy_manager.proxies]))
        p = _make_pdf(Path(self.output_dir) / filename, f"doi {doi} {TITLE}")
        return DownloadResult(doi, True, str(p), None, "scihub")

    monkeypatch.setattr(SciHubDownloader, "download", fake)
    chain = acquire.get("multisource_module", m.cfg)

    pid = _paper(m, "10.9999/mod-3", name="chain/mod-3")
    r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and p["sources"][str(pid)] == "scihub"
    assert vpn == [("new", None), "ensure"]
    assert asked[0][0] == {"max_retries": 2}            # 开关:Sci-Hub 重试轮数
    assert asked[0][1] is True                          # 原模块:require_proxy=True
    assert asked[0][2] == ["http://127.0.0.1:7890"]          # 检测到的代理交给了 Sci-Hub
    assert _usage(m, "scihub") == 1

    # 「检测不到时自动启动 Mihomo」关掉:只检测
    vpn.clear()
    _opt(m, "acquire.options.multisource.vpn_autostart", False)
    pid2 = _paper(m, "10.9999/mod-4", name="chain/mod-4")
    r = runner.start(chain, [pid2], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    _wait_done(client, r["batch_id"])
    assert vpn == [("new", None), "detect"]

    # Sci-Hub 这个开关对它同样有效(与「多源下载」链路共用同一个控件)
    _no_scihub(m)
    pid3 = _paper(m, "10.9999/mod-5", name="chain/mod-5")
    r = runner.start(chain, [pid3], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
    p = _wait_done(client, r["batch_id"])
    assert len(asked) == 2 and "Sci-Hub 已关闭" in p["items"][str(pid3)]   # 没有再问 Sci-Hub


def test_module_chain_honours_the_env_proxy_switch(client, monkeypatch):
    import lithub.main as m
    from lithub.connectors.literature_downloader import UnpaywallClient
    _unpaywall_email(m)
    _no_scihub(m)
    _fake_vpn(monkeypatch)
    clients = []
    monkeypatch.setattr(UnpaywallClient, "query",
                        lambda self, doi: clients.append(self) or None)
    chain = acquire.get("multisource_module", m.cfg)
    _opt(m, "acquire.options.multisource.vpn_detect", False)

    def run(tag):
        pid = _paper(m, f"10.9999/menv-{tag}", name=f"chain/menv-{tag}")
        r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
        _wait_done(client, r["batch_id"])

    run("default")
    assert clients[-1].session.trust_env is True        # 原模块:requests 的默认设置
    _opt(m, "acquire.options.multisource.env_proxy", False)
    run("off")
    assert clients[-1].session.trust_env is False       # 用户关了:直连


# ------------------------------------------------- 开关声明与 ctx.option

def test_a_chain_can_only_read_switches_it_declared(client):
    import lithub.main as m
    chain = acquire.get("multisource", m.cfg)
    ctx = acquire.ChainContext(m.cfg, m.db, 1, chain=chain)
    assert ctx.option("scihub") is True                      # 短名
    assert ctx.option("connectors.scihub.enabled") is True   # 或完整配置键
    with pytest.raises(KeyError):                            # 没声明的读不到
        ctx.option("domain_gate")
    with pytest.raises(KeyError):
        ctx.option("nope")
    assert chain.describe()["switches"] == [sw.key for sw in chain.SWITCHES]


def test_a_chain_with_a_bad_switch_declaration_is_reported(fresh_registry, client):
    import lithub.main as m
    ext = registry.extensions_dir(m.cfg)
    ext.mkdir(parents=True)
    base = GOOD.replace("from lithub.acquire.base import AcquireChain, NO_PDF",
                        "from lithub.acquire.base import AcquireChain, NO_PDF, Switch")
    files = {
        "badswitch.py": base.replace('"ext_one"', '"badswitch"')
                          + "\n    SWITCHES = ('not a switch',)\n",
        "dupswitch.py": base.replace('"ext_one"', '"dupswitch"')
                          + "\n    SWITCHES = (Switch('a.b', 'A'), Switch('a.b', 'B'))\n",
    }
    try:
        for name, text in files.items():
            (ext / name).write_text(text, encoding="utf-8")
        chains, errors = acquire.collect(m.cfg)
        assert not {"badswitch", "dupswitch"} & {c.NAME for c in chains}
        assert any(e["file"] == "badswitch.py" and "Switch" in e["error"] for e in errors)
        assert any(e["file"] == "dupswitch.py" and "重复" in e["error"] for e in errors)
    finally:
        for name in files:
            (ext / name).unlink()


SWITCH_CHAIN = '''
from lithub.acquire.base import AcquireChain, Switch

class Chain(AcquireChain):
    NAME = "ext_opt"
    LABEL = "带开关的外部链路"
    SUMMARY = "测试用"
    SEEN = []
    SWITCHES = (
        Switch("acquire.options.ext_opt.loud", "大声模式", False, group="外部链路"),
    )
    def fetch(self, paper, workdir, ctx):
        self.SEEN.append(ctx.option("loud"))
        return {"status": "error", "reason": "x"}
'''


def test_an_external_chain_switch_shows_up_in_settings_and_takes_effect(client, fresh_registry):
    """热插拔链路声明一个开关 → 页面「设置」里多出一组 → 保存后链路读到的就是新值。"""
    import lithub.main as m
    ext = registry.extensions_dir(m.cfg)
    ext.mkdir(parents=True)
    f = ext / "ext_opt.py"
    f.write_text(SWITCH_CHAIN, encoding="utf-8")
    try:
        r = client.get("/api/settings")
        assert r.status_code == 200, r.text
        groups = {g["name"]: g["switches"] for g in r.json()["groups"]}
        assert [s["key"] for s in groups["外部链路"]] == ["acquire.options.ext_opt.loud"]
        assert groups["外部链路"][0]["built_in"] is False
        assert groups["外部链路"][0]["chain"] == "带开关的外部链路"

        def loud_value():
            pid = _paper(m)
            chain = acquire.get("ext_opt", m.cfg)
            r = runner.start(chain, [pid], cfg=m.cfg, db=m.db, skip_group=m.SKIP_GROUP)
            _wait_done(client, r["batch_id"])
            return chain.SEEN[-1]

        assert loud_value() is False                    # 声明的默认值
        r = client.post("/api/settings",
                        json={"values": {"acquire.options.ext_opt.loud": True}})
        assert r.status_code == 200 and r.json()["applied"] == ["acquire.options.ext_opt.loud"]
        assert loud_value() is True                     # 页面上保存之后,链路读到的就是新值
    finally:
        f.unlink()
        registry.reset()


# --------------------------------------------------------------- API wiring

def test_batch_endpoint_runs_the_named_chain(client, monkeypatch):
    import lithub.main as m
    _no_scihub(m)
    pid = _paper(m)
    calls = _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/x.pdf"]})
    _fake_fetch(monkeypatch, calls)

    r = client.post("/api/acquire/batch",
                    json={"paper_ids": [pid], "chain": "multisource"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["chain"] == "multisource" and body["eligible"] == [pid]
    p = _wait_done(client, body["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and p["chain"] == "multisource"
    assert m.db.paper_row(pid)["pdf_status"] == "available"
    assert _usage(m, "openalex") == 1


def test_acquire_batch_idempotency_reuses_task_and_conflicts_on_changed_params(
        client, monkeypatch):
    import lithub.main as m
    _no_scihub(m)
    pid = _paper(m)
    calls = _fake_openalex(monkeypatch, {"pdf_urls": ["https://oa.example/x.pdf"]})
    _fake_fetch(monkeypatch, calls)
    body = {"paper_ids": [pid], "chain": "multisource",
            "idempotency_key": "acq-idem-1"}
    r1 = client.post("/api/acquire/batch", json=body)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    _wait_done(client, b1["batch_id"])
    calls_before = len(calls)

    # same key + same params after completion: existing task reused, no new fetch
    r2 = client.post("/api/acquire/batch", json=body)
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["task_id"] == b1["task_id"] and b2["batch_id"] == b1["batch_id"]
    assert b2["reused"] is True
    assert len(calls) == calls_before
    rows = [t for t in client.get(
        "/api/v1/tasks?task_type=acquire").json()["tasks"]
        if t.get("idempotency_key") == "acq-idem-1"]
    assert len(rows) == 1

    # same key + different params -> 409 TASK_IDEMPOTENCY_CONFLICT
    pid2 = _paper(m, doi="10.9999/acq-test-2",
                  title="Second acquisition idempotency paper",
                  name="chain/two")
    r3 = client.post("/api/acquire/batch", json={
        "paper_ids": [pid2], "chain": "multisource",
        "idempotency_key": "acq-idem-1"})
    assert r3.status_code == 409, r3.text
    assert r3.json()["error"]["code"] == "TASK_IDEMPOTENCY_CONFLICT"


def test_batch_endpoint_rejects_unknown_and_unconfigured_chains(client):
    import lithub.main as m
    pid = _paper(m)
    r = client.post("/api/acquire/batch",
                    json={"paper_ids": [pid], "chain": "no-such-chain"})
    assert r.status_code == 404 and "no-such-chain" in r.json()["error"]["message"]

    class _Off(AcquireChain):
        NAME = "test_api_off"
        LABEL = "没配置"

        def configured(self, cfg):
            return False, "缺少 secrets/xxx.txt"

        def fetch(self, paper, workdir, ctx):
            raise AssertionError("must not be called")

    monkey_chain = _Off()
    monkey = pytest.MonkeyPatch()
    monkey.setitem(registry.__dict__, "_builtins",
                   [acquire.get("multisource", m.cfg), monkey_chain])
    try:
        r = client.post("/api/acquire/batch",
                        json={"paper_ids": [pid], "chain": "test_api_off"})
    finally:
        monkey.undo()
        registry.reset()
    assert r.status_code == 501
    assert "secrets/xxx.txt" in r.json()["error"]["message"]
    assert m.db.paper_row(pid)["pdf_status"] != "available"


def test_batch_endpoint_without_chain_keeps_the_legacy_path(client, monkeypatch):
    import lithub.main as m
    pid = _paper(m)
    monkeypatch.setattr(m, "_try_acquire",
                        lambda p, doi, row: {"status": "downloaded", "via": "open_access"})
    r = client.post("/api/acquire/batch", json={"paper_ids": [pid]})
    assert r.status_code == 200 and "chain" not in r.json()
    p = _wait_done(client, r.json()["batch_id"])
    assert p["items"][str(pid)] == "downloaded" and "chain" not in p


def test_legacy_acquire_batch_worker_is_registered_for_wait_all(
        client, monkeypatch):
    """The legacy (no-chain) batch thread must be tracked by _batch_threads
    so wait_all_batches() joins it before tests close the shared DB."""
    import lithub.main as m
    pid = _paper(m)
    entered = threading.Event()
    release = threading.Event()

    def slow_acquire(p, doi, row):
        entered.set()
        release.wait(5)
        return {"status": "downloaded", "via": "open_access"}

    monkeypatch.setattr(m, "_try_acquire", slow_acquire)
    r = client.post("/api/acquire/batch", json={"paper_ids": [pid]})
    assert r.status_code == 200
    body = r.json()
    bid = body["batch_id"]
    assert body.get("task_id")
    assert entered.wait(5), "legacy batch worker did not start"
    # the legacy worker is tracked by the TaskManager (no module-level list)
    assert body["task_id"] in m._task_manager().local_active_task_ids()
    waited = []
    waiter = threading.Thread(
        target=lambda: (m.wait_all_batches(10), waited.append(True)),
        daemon=True)
    waiter.start()
    try:
        time.sleep(0.2)
        assert waiter.is_alive(), (
            "wait_all_batches returned while the legacy batch worker ran")
    finally:
        release.set()
    waiter.join(10)
    assert waited
    p = _wait_done(client, bid)
    assert p["items"][str(pid)] == "downloaded"


def test_cdp_chain_is_a_thin_adapter(client, monkeypatch):
    import lithub.main as m
    chain = acquire.get("cdp", m.cfg)
    asked = []
    monkeypatch.setattr(m, "_start_cdp_batch",
                        lambda ids: asked.append(ids) or
                        {"batch_id": 7, "eligible": ids, "rejected": [],
                         "progress": "x"})
    out = chain.run_batch([3, 4])
    assert asked == [[3, 4]] and out["batch_id"] == 7

    # not configured -> said up front, with the reason (a config without any key)
    bare = type("Bare", (), {"get": lambda self, key, default=None: default})()
    ready, note = chain.configured(bare)
    assert ready is False and "chrome_path" in note


def test_cdp_chain_reports_browser_autodetect_honestly(client, monkeypatch, tmp_path):
    """CdpDownloader._resolve_chrome falls back to the usual install paths
    when the configured chrome_path is missing; the chain must not call that
    'not configured'."""
    import lithub.main as m
    from lithub.connectors.cdp import CdpDownloader
    chain = acquire.get("cdp", m.cfg)

    class _Cfg:
        def __init__(self, path):
            self.path = path

        def get(self, key, default=None):
            return self.path if key == "connectors.cdp.chrome_path" else default

    missing = str(tmp_path / "no-such-browser.exe")
    monkeypatch.setattr(CdpDownloader, "_FALLBACK_CHROMES", [])
    ready, note = chain.configured(_Cfg(missing))
    assert ready is False and "也没找到" in note

    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"MZ")
    monkeypatch.setattr(CdpDownloader, "_FALLBACK_CHROMES", [str(edge)])
    ready, note = chain.configured(_Cfg(missing))
    assert ready is True and str(edge) in note          # 可用,但说明用的是哪个

    assert chain.configured(_Cfg(str(edge))) == (True, "")


def test_cdp_batch_with_nothing_eligible_starts_nothing(client, monkeypatch):
    """An empty CDP request must not launch Chrome (it used to: the worker
    called downloader.start() before looping over zero papers, flashing a
    window and rewriting the login profile - seen live 2026-12-07 when the
    page's chain sequencing fell through to CDP), must not leave a job row,
    and must not cancel a batch that is running right now."""
    import lithub.main as m
    from lithub.connectors.cdp import CdpDownloader

    def boom(self):
        raise AssertionError("an empty batch must not start Chrome")

    monkeypatch.setattr(CdpDownloader, "start", boom)
    has_pdf = _paper(m, "10.9999/has-pdf", name="chain/has-pdf")
    from conftest import attach_readable_pdf
    attach_readable_pdf(m, has_pdf)
    from lithub.services import tasks as ts
    running, _ = ts.create_task(
        m.db, task_type="cdp_batch", params={"paper_ids": [987654]},
        items=[{"item_key": "987654", "item_type": "paper"}],
        requires_inspection=True)
    ts.start_task(m.db, running["id"], m._task_manager().boot_id)
    try:
        r = client.post("/api/cdp/batch",
                        json={"paper_ids": [has_pdf, 424242]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["eligible"] == [] and body["batch_id"] is None
        assert body["progress"] is None
        assert [x["reason"] for x in body["rejected"]] == [
            "pdf already available", "not_found"]
        row = ts.get_task(m.db, running["id"])
        assert row["status"] == "running" and row["cancel_requested"] is False
        assert m.db._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='batch_cdp'").fetchone()[0] == 0
    finally:
        ts.finish_task(m.db, running["id"], "cancelled", cancelled=True)


def test_runner_with_nothing_eligible_records_nothing(client):
    import lithub.main as m
    pid = _paper(m)
    from conftest import attach_readable_pdf
    attach_readable_pdf(m, pid)
    before = m.db._conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type='acquire'").fetchone()[0]
    r = runner.start(_Static(lambda *a: {}), [pid], cfg=m.cfg, db=m.db,
                     skip_group=m.SKIP_GROUP)
    assert r == {"batch_id": None, "total": 0, "eligible": [],
                 "rejected": [{"paper_id": pid,
                               "reason": "pdf already available"}],
                 "chain": "test_static", "progress": None}
    assert m.db._conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type='acquire'"
    ).fetchone()[0] == before
    assert m.db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='batch_acquire'"
    ).fetchone()[0] == 0


def test_config_declares_the_chain_settings_in_all_three_places():
    from lithub import config as config_mod
    d = config_mod.DEFAULTS
    assert d["acquire"]["default_chain"] == "multisource"
    assert d["acquire"]["fallback"] is True
    assert d["acquire"]["extensions_dir"] == "extensions/acquire"
    assert d["connectors"]["scihub"]["enabled"] is True
    example = json.loads((config_mod.PACKAGE_ROOT / "config" /
                          "config.example.json").read_text(encoding="utf-8"))
    for key in ("default_chain", "fallback", "extensions_dir"):
        assert example["acquire"][key] == d["acquire"][key]
    assert example["connectors"]["scihub"]["enabled"] is True
