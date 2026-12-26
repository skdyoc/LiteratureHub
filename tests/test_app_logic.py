"""app 的纯逻辑部分(不依赖 Qt,不开窗口):文案与状态规则、筛选参数、链路顺序与汇总、设置草稿、
批次轮询、HTTP 客户端的错误文案与统一错误体解析。"""
from __future__ import annotations

import json

import httpx
import pytest

from lithub.app.api import ApiError, Client, friendly_error
from lithub.app.logic import chains, filters, settings_draft, texts
from lithub.app.logic import polling

# ================================================================ texts

def test_chunk_list_splits_in_fifties():
    assert texts.BATCH_CHUNK == 50
    assert texts.chunk_list(list(range(120))) == [list(range(0, 50)), list(range(50, 100)), list(range(100, 120))]
    assert texts.chunk_list([]) == []
    assert texts.chunk_list([1]) == [[1]]
    assert texts.chunk_list([1, 2, 3], 2) == [[1, 2], [3]]


def test_base_of_splits_the_reason_code_off():
    assert texts.base_of("no_oa_version: Sci-Hub 已关闭") == "no_oa_version"
    assert texts.base_of("downloaded") == "downloaded"
    assert texts.base_of(None) == "None"


def test_reject_text_translates_what_the_backend_sends():
    assert texts.reject_text("no doi") == "没有 DOI"
    assert texts.reject_text("pdf already available") == "已有 PDF"
    assert texts.reject_text("kind=thesis not in allowed kinds") == "文献类型「thesis」不在可下载范围"
    assert texts.reject_text("something new from a future backend") == "something new from a future backend"
    assert texts.reject_text(42) == "42"


def test_list_title_falls_back_to_the_folder_name():
    assert texts.basename("a/b/c") == "c"
    assert texts.list_title({"title": "T", "folder": "a/b"}) == "T"
    assert texts.list_title({"folder": "a/b/c"}) == "c"
    assert texts.list_title({}) == "" and texts.basename(None) == ""


def test_status_strings_become_one_line_each():
    # CDP panel: icon + #id + what to do
    assert texts.cdp_item_line(4, "downloaded") == "✅ #4 downloaded"      # no hint for a plain success
    for st in ("skipped_by_user", "unsupported_publisher", "publisher_blocked", "cancelled"):
        assert texts.cdp_item_line(4, st).startswith("⏭ #4 ")
    for st in ("no_pdf_link", "no_access"):
        assert texts.cdp_item_line(4, st).startswith("⚠️ #4 ")
    for st in ("delivery_rejected", "wrong_document"):
        assert texts.cdp_item_line(4, st).startswith("🚫 #4 ")
    assert texts.cdp_item_line(4, "site_unreachable").startswith("🌐 #4 ")
    assert texts.cdp_item_line(4, "human_verify:cloudflare").startswith("⏳ #4 ")
    for st in ("opening", "queued"):
        assert texts.cdp_item_line(4, st).startswith("⏸ #4 ")
    assert texts.cdp_item_line(4, "fetching").startswith("⏳ #4 ")
    # an unknown status is shown as it is, never swallowed
    assert texts.cdp_item_line(4, "brand_new_status") == "⏳ #4 brand_new_status"

    # progress window: (icon, text, the concrete reason after the colon)
    assert texts.progress_item_line(1, "downloaded", {1: "openalex"}) == ("✅", "已获取 · OpenAlex", "")
    assert texts.progress_item_line(1, "downloaded", {"1": "scihub"}) == ("✅", "已获取 · Sci-Hub", "")
    assert texts.progress_item_line(1, "downloaded", None) == ("✅", "downloaded", "")
    icon, text, detail = texts.progress_item_line(2, "no_oa_version: Sci-Hub 已关闭", {})
    assert icon == "⚠️" and text.startswith("没拿到开放获取版本") and detail == "Sci-Hub 已关闭"
    assert texts.progress_item_line(3, "error: MinerU 拒收") == ("❌", "error: MinerU 拒收", "")
    assert texts.progress_item_line(3, "fetching") == ("⏳", "正在获取…", "")
    assert texts.progress_item_line(3, "not_configured: 缺 token")[0] == "⚙️"
    assert texts.progress_item_line(3, "incomplete_pdf")[0] == "⚠️"
    assert texts.progress_item_line(3, "skipped_by_user")[0] == "⏭"
    assert texts.progress_item_line(3, "converted")[0] == "✅" and texts.progress_item_line(3, "done")[0] == "✅"
    assert texts.progress_item_line(3, "converting")[0] == "⏳" and texts.progress_item_line(3, "opening")[0] == "⏳"
    assert texts.progress_item_line(3, "delivery_rejected")[0] == "🚫"
    assert texts.progress_item_line(3, "site_unreachable")[0] == "🌐"
    assert texts.progress_item_line(3, "paused") == ("⏸", "paused", "")


def test_quick_select_hits_by_status():
    assert texts.quick_hit({"pdf_status": "available"}, "pdf", "available")
    assert not texts.quick_hit({"pdf_status": "missing"}, "pdf", "available")
    assert texts.quick_hit({"md_status": "missing"}, "md", "missing")
    assert texts.quick_hit({}, "md", "missing")                # no status at all = not available
    assert [t for _f, _w, t in texts.QUICK_SELECTS] == ["PDF未收录", "PDF已收录", "MD未收录", "MD已收录"]


def test_the_cdp_done_message_counts_what_needs_attention():
    assert texts.cdp_done_message({"total": 3}, 2) == ("CDP 批量完成: 下载 2 篇 / 共 3 篇", False)
    msg, warn = texts.cdp_done_message({"total": 3, "skipped": [{"paper_id": 1}],
                                        "unsupported_seen": {"a.com": "10.1/a", "b.org": "10.1/b"}}, 1)
    assert msg == ("CDP 批量完成: 下载 1 篇 / 共 3 篇;跳过 1 篇(已归入「不可获取-无权限/需付费」);"
                   "未收录出版商 2 家: a.com, b.org(含 DOI 示例的完整清单已写入 data/unsupported_publishers.md,"
                   "可让 AI 按清单逐个开发下载器)")
    assert warn is True
    assert texts.cdp_done_message({"total": 1}, 1)[1] is False


def test_the_fixed_vocabularies():
    assert set(texts.PANEL_ACTION_TEXT) == {"continue", "retry", "skip_paper", "cancel"}
    assert texts.PANEL_ACTION_TEXT["skip_paper"] == "跳过本篇"
    assert texts.VERDICT_TEXT["needs_payment"] == "需要另行付费"
    assert texts.VERDICT_TEXT["other"] == "无法自动获取"            # what a remembered card shows
    assert dict(texts.REMEMBER_KINDS)["other"] == "其他(无法自动获取)"   # what the dropdown offers
    assert texts.VIA_LABEL["publisher"] == "出版商网站"
    assert list(texts.FIELD_LABELS) == ["title", "authors", "year", "journal", "volume", "issue", "pages",
                                        "doi", "keywords", "notes"]
    # the review queue shows every form field except 笔记, plus 摘要
    assert set(texts.FIELD_NAMES) == (set(texts.FIELD_LABELS) - {"notes"}) | {"abstract"}
    assert [v for v, _t in texts.SORT_OPTIONS] == ["updated_desc", "year_desc", "year_asc", "title_asc"]


# ================================================================ filters

def test_the_view_title_follows_the_navigation():
    assert filters.Filter().title == "全部文献"
    assert filters.for_year(2023).title == "2023 年"
    assert filters.for_tag("open access").title == "标签: open access"
    assert filters.Filter(group="nopdf", nopdf=True).title == "无 PDF"
    assert filters.Filter(group="nomd", nomd=True).title == "无 MD"
    assert filters.for_group(3, "风能").title == "分组:风能"


def test_list_params_match_what_the_page_sends():
    assert filters.list_params("", filters.Filter(), "updated_desc") == {"sort": "updated_desc"}
    assert filters.list_params("激波", filters.Filter(), "year_desc") == {
        "query": "激波", "mode": "substring", "sort": "year_desc"}       # Chinese → substring search
    assert filters.list_params("shock wave", filters.Filter(), "year_desc") == {
        "query": "shock wave", "sort": "year_desc"}                       # a word query stays a word query
    assert filters.list_params("激波a", filters.Filter(), "x")["mode"] == "substring"   # any CJK character
    assert filters.list_params("", filters.Filter(group="nopdf", nopdf=True), "x") == {"has_pdf": "false", "sort": "x"}
    assert filters.list_params("", filters.Filter(group="nomd", nomd=True), "x") == {"has_md": "false", "sort": "x"}
    assert filters.list_params("", filters.for_year(2023), "x") == {"year": 2023, "sort": "x"}
    assert filters.list_params("", filters.for_tag("t"), "x") == {"tag": "t", "sort": "x"}
    assert filters.list_params("", filters.for_group(7, "g"), "x") == {"group_id": 7, "sort": "x"}


# ================================================================ chains

MS = {"name": "multisource", "label": "多源下载", "configured": True, "built_in": True}
CDP = {"name": "cdp", "label": "浏览器下载 (CDP)", "configured": True, "built_in": True}
HOT = {"name": "hot", "label": "热插拔的", "configured": False, "built_in": False,
       "note": "缺 token", "summary": "演示用"}
ALL = [MS, CDP, HOT]


def test_the_dropdown_stops_at_the_remembered_chain_or_falls_back():
    assert chains.current_chain(ALL, "cdp", "multisource") == "cdp"          # remembered
    assert chains.current_chain(ALL, "gone", "multisource") == "multisource"  # remembered one was removed
    assert chains.current_chain(ALL, None, "cdp") == "cdp"                     # the service's default
    assert chains.current_chain(ALL, None, "nothing") == "multisource"         # the first one
    assert chains.current_chain([], "cdp", "multisource") is None               # nothing to choose from


def test_chain_texts():
    assert chains.chain_option_text(MS) == "多源下载"
    assert chains.chain_option_text(HOT) == "热插拔的 [未配置]"
    assert chains.chain_tip(HOT) == "热插拔的(热插拔链路)  演示用\n  未配置:缺 token"
    note = {**MS, "note": "检测不到代理时会自动启动 …"}
    assert chains.chain_tip(note).endswith("\n  提示:检测不到代理时会自动启动 …")
    assert chains.chain_bar_tip([MS, CDP]).count("\n\n") == 1
    assert chains.chain_note(None) == ""
    assert chains.chain_note(HOT) == "当前链路未配置:缺 token"
    assert chains.chain_note({**HOT, "note": ""}) == "当前链路未配置:见下拉框说明"
    assert chains.chain_note(MS) == "" and chains.chain_note(note) == "检测不到代理时会自动启动 …"
    assert chains.download_button_tip(None, True) == "获取这篇文献的 PDF"
    assert chains.download_button_tip(MS, True) == "按顶栏「获取链路」的选择来取(当前:多源下载,失败后换下一条)"
    assert chains.download_button_tip(MS, False) == "按顶栏「获取链路」的选择来取(当前:多源下载)"
    assert chains.CHAIN_STORE == {"chain": "lh.acquire.chain", "fallback": "lh.acquire.fallback",
                                  "ask": "lh.acquire.ask"}          # the page's three localStorage keys


def test_the_chain_order_is_the_pick_plus_the_configured_rest_only_on_fallback():
    pick = {"chain": "multisource", "fallback": True}
    assert [c["name"] for c in chains.chain_order(ALL, pick)] == ["multisource", "cdp"]     # unconfigured: never
    assert [c["name"] for c in chains.chain_order(ALL, {**pick, "fallback": False})] == ["multisource"]
    # chosen on purpose: it runs even though it is not configured (the service then says why)
    assert [c["name"] for c in chains.chain_order(ALL, {"chain": "hot", "fallback": True})] == [
        "hot", "multisource", "cdp"]
    # a name nobody has is dropped, the rest stays (exactly the page's chainOrder)
    assert [c["name"] for c in chains.chain_order(ALL, {"chain": "ghost", "fallback": True})] == [
        "multisource", "cdp"]
    assert chains.chain_order(ALL, {"chain": "ghost", "fallback": False}) == []
    assert chains.chain_order([], {"chain": "x", "fallback": True}) == []


def test_chain_load_errors_are_reported_once_per_fingerprint():
    errs = [{"file": "a.py", "error": "boom"}, {"file": "b.py", "error": "bad"}]
    assert chains.error_key(errs) == "a.py|boom\nb.py|bad"
    assert chains.error_key([]) == "" and chains.error_text([]) == ""
    assert chains.error_text(errs) == "a.py — boom | b.py — bad"


def test_the_summary_counts_what_came_back_and_names_what_was_never_tried():
    got = {1: "openalex", 2: "publisher"}
    assert chains.acquire_summary(got, 2, {}, {1, 2}) == ("获取全文完成:成功 2 / 2 篇(OpenAlex 1 / 出版商网站 1)", False)
    assert chains.acquire_summary({1: "openalex"}, 2, {}, {1, 2}) == (
        "获取全文完成:成功 1 / 2 篇(OpenAlex 1);未获取 1 篇", True)
    # never tried: the reason is given, once per distinct reason, in order
    rejected = {9: "no doi", 8: "no doi", 7: "kind=thesis not in allowed kinds", 6: "pdf already available"}
    assert chains.acquire_summary({1: "scihub"}, 5, rejected, {1, 2}) == (
        "获取全文完成:成功 1 / 5 篇(Sci-Hub 1);未获取 4 篇,其中 4 篇没有尝试:没有 DOI;"
        "文献类型「thesis」不在可下载范围;已有 PDF", True)
    # a paper that was tried and failed is NOT listed as「没有尝试」
    assert chains.acquire_summary({}, 2, {1: "no doi"}, {2}) == (
        "获取全文完成:成功 0 / 2 篇;未获取 2 篇,其中 1 篇没有尝试:没有 DOI", True)
    # a source the app does not know yet is shown as it is
    assert chains.acquire_summary({1: "brand_new_source"}, 1, {}, {1}) == (
        "获取全文完成:成功 1 / 1 篇(brand_new_source 1)", False)
    assert chains.acquire_summary({}, 0, {}, set()) == ("获取全文完成:成功 0 / 0 篇", False)


# ================================================================ settings draft

def switch(key, value, default, kind="bool", **extra):
    return {"key": key, "label": key, "kind": kind, "value": value, "default": default, **extra}


def test_st_same_follows_the_pages_rules():
    assert settings_draft.st_same(1, 1) and settings_draft.st_same("a", "a") and settings_draft.st_same(None, None)
    assert settings_draft.st_same("90", 90)                 # what a text box reads back vs. the stored number
    assert settings_draft.st_same(1.0, 1)                   # 1.0 === 1
    assert not settings_draft.st_same("1.0", 1)             # String(1.0) is "1" in JavaScript too
    assert settings_draft.st_same([1, 2], [1, 2]) and settings_draft.st_same({"a": 1}, {"a": 1})
    # a boolean is its own type in JavaScript: never equal to a number (in Python False == 0!)
    assert not settings_draft.st_same(False, 0) and not settings_draft.st_same(True, 1)
    assert not settings_draft.st_same(0, False) and not settings_draft.st_same("true", True)
    assert settings_draft.st_same(True, True) and not settings_draft.st_same(True, False)
    assert not settings_draft.st_same(None, "") and not settings_draft.st_same("", 0) and not settings_draft.st_same(0, None)
    assert not settings_draft.st_same([1], [1, 2]) and not settings_draft.st_same({"a": 1}, {"a": 2})
    assert not settings_draft.st_same("a", ["a"]) and not settings_draft.st_same({}, [])


def test_the_default_tag_is_computed_from_the_default():
    assert settings_draft.default_text(switch("k", True, True)) == "开"
    assert settings_draft.default_text(switch("k", True, False)) == "关"
    choice = switch("k", "rect", "circle", "choice", choices=[{"value": "rect", "label": "方形"},
                                                              {"value": "circle", "label": "圆形"}])
    assert settings_draft.default_text(choice) == "圆形"                # the option's label, not its value
    assert settings_draft.default_text({**choice, "default": "zzz"}) == "zzz"
    assert settings_draft.default_text(switch("k", 1, 90, "int")) == "90"
    assert settings_draft.default_text(switch("k", 1, 1.5, "float")) == "1.5"
    assert settings_draft.default_text(switch("k", "", "abc", "str")) == "abc"
    assert settings_draft.default_text(switch("k", "", "", "str")) == "不设置"
    assert settings_draft.default_text(switch("k", "", None, "str")) == "不设置"
    assert settings_draft.default_text(switch("k", [], ["a", "b"], "list")) == "2 项"
    assert settings_draft.default_text(switch("k", [], [], "list")) == "空"
    assert settings_draft.default_text(switch("k", {}, {"a": 1}, "json")) == '{"a": 1}'
    assert settings_draft.default_text(switch("k", {}, {}, "json")) == "空"
    long = "x" * 70
    assert settings_draft.default_text(switch("k", "", long, "str")) == "x" * 60 + "…"


def test_secret_text_never_shows_the_key_itself():
    s = {"masked": "ab***(共 12 个字符)"}
    assert settings_draft.secret_state_text({**s, "set": True}, "") == "已保存:ab***(共 12 个字符)"
    assert settings_draft.secret_state_text({**s, "set": False}, "") == "尚未保存"
    assert settings_draft.secret_state_text(s, "new-key") == "应用后将保存为新值"
    assert settings_draft.secret_state_text(s, None) == "应用后将清除已保存的密钥(文件改名留底,不直接删)"


def test_the_draft_model():
    data = {"groups": [
        {"name": "G1", "switches": [switch("a.b", True, True), switch("c.d", 90, 60, "int"),
                                    switch("e.f", "x", "x", "str")]},
        {"name": "G2", "switches": [{"key": "g.h", "kind": "secret", "value": "", "default": None, "set": True}]},
    ], "errors": []}
    d = settings_draft.SettingsDraft(data)
    assert [g["name"] for g in d.groups] == ["G1", "G2"] and set(d.by_key) == {"a.b", "c.d", "e.f", "g.h"}
    assert d.orig == {"a.b": True, "c.d": 90, "e.f": "x", "g.h": ""}      # a secret's baseline is always empty
    assert d.changed() == [] and d.val("c.d") == 90

    d.set_from_control("c.d", 120)                  # an edit
    assert d.changed() == ["c.d"] and d.val("c.d") == 120
    assert d.pending_values() == {"c.d": 120}
    assert d.dirty_count(data["groups"][0], {"c.d"}) == 1 and d.dirty_count(data["groups"][1], {"c.d"}) == 0
    d.set_from_control("c.d", "90")                 # typed back as text: the same value, not a change
    assert d.changed() == []
    d.set_from_control("e.f", "")                   # cleared
    assert d.changed() == ["e.f"]

    assert d.can_reset(d.by_key["c.d"], 120) and not d.can_reset(d.by_key["c.d"], 60)
    d.reset_key("c.d")                              # 恢复默认: a draft like any other
    assert d.val("c.d") == 60 and "c.d" in d.changed()
    assert d.can_reset(d.by_key["g.h"], "") and not d.can_reset(d.by_key["g.h"], None)
    d.reset_key("g.h")
    assert d.val("g.h") is None and d.pending_values()["g.h"] is None

    assert d.pick_group("G2") == "G2" and d.pick_group("G") == "G1"    # a name or its prefix
    assert d.pick_group("界面") == "G1" and d.pick_group(None) == "G1"   # unknown / none → the first group
    assert settings_draft.SettingsDraft().groups == [] and settings_draft.SettingsDraft().pick_group("x") is None

    # the service answers with the full picture: that is the new baseline, the drafts stay on top
    d.adopt({"groups": [{"name": "G1", "switches": [switch("c.d", 90, 60, "int")]}]})
    assert d.val("c.d") == 60 and d.changed() == ["c.d"]            # draft 60 vs. the new baseline 90
    before = dict(d.draft)
    d.adopt({"groups": [{"name": "G1", "switches": [switch("c.d", 60, 60, "int")]}]})
    d.keep_after_failure(before)                                    # nothing was written: give the drafts back
    assert d.draft == before and d.changed() == []


def test_reading_the_controls():
    assert settings_draft.read_list("  a \n\n b\nc  ") == ["a", "b", "c"]
    assert settings_draft.read_json("") is None and settings_draft.read_json("   ") is None
    assert settings_draft.read_json('{"a": 1}') == {"a": 1}
    assert settings_draft.read_json("{not json") == "{not json"        # handed to the service, so IT says why
    assert settings_draft.read_number("") == "" and settings_draft.read_number(" 3 ") == 3
    assert settings_draft.read_number("2.5") == 2.5 and settings_draft.read_number("abc") == "abc"
    assert settings_draft._js_number(2.0) == "2" and settings_draft._js_number(2.5) == "2.5"


# ================================================================ polling

class _Api:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def get(self, path, **params):
        self.calls.append((path, params))
        out = self.answers.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _no_sleep(_seconds):
    pass


def test_poll_batch_stops_at_done_and_reports_each_round():
    api = _Api([{"state": "running", "done": 1}, {"state": "running", "done": 2}, {"state": "done", "done": 3}])
    seen = []
    assert polling.poll_batch(api, 11, on_update=seen.append, interval=0, sleep=_no_sleep) == {"state": "done", "done": 3}
    assert [p["done"] for p in seen] == [1, 2, 3] and len(api.calls) == 3
    assert api.calls[0] == ("/api/v1/batch-progress/11", {})


def test_poll_batch_gives_up_only_when_the_batch_is_gone():
    gone = _Api([ApiError("not found", 404)])
    assert polling.poll_batch(gone, 5, interval=0, sleep=_no_sleep) is None     # the service was restarted
    flaky = _Api([ApiError("boom", 500), {"state": "done"}])                    # anything else: ask again
    assert polling.poll_batch(flaky, 5, interval=0, sleep=_no_sleep) == {"state": "done"}
    assert len(flaky.calls) == 2
    dead = _Api([ApiError("down", None), {"state": "done"}])                    # network down for one round
    assert polling.poll_batch(dead, 5, interval=0, sleep=_no_sleep) == {"state": "done"}


def test_poll_until_waits_for_the_final_state_and_keeps_its_parameters():
    api = _Api([{"state": "running"}, ApiError("blip", 502), {"state": "error", "detail": "x"}])
    seen = []
    final = polling.poll_until(api, "/api/cdp/batch/12/progress",
                               is_final=lambda x: x.get("state") in ("done", "error"),
                               on_update=seen.append, interval=0, sleep=_no_sleep, params={"since": 5})
    assert final == {"state": "error", "detail": "x"} and len(seen) == 2
    assert api.calls == [("/api/cdp/batch/12/progress", {"since": 5})] * 3
    assert polling.poll_until(_Api([ApiError("x", None), {"state": "done"}]), "/p", lambda x: x == {"state": "done"},
                              interval=0, sleep=_no_sleep) == {"state": "done"}


# ================================================================ the client

def test_friendly_error_tells_network_apart_from_422_and_501():
    assert friendly_error(ApiError("x", None), "读取统计") == (
        "读取统计:网络不可达——无法连接本地服务,请确认服务已启动(start.bat)且端口正确")
    assert friendly_error(ApiError("bad", 422), "保存") == "保存:参数错误(422),请检查输入内容的格式"
    assert friendly_error(ApiError("AI 未配置", 501), "AI") == "AI(未配置):AI 未配置"
    assert friendly_error(ApiError("oops", 500), "读取列表") == "读取列表 (500): oops"


def test_api_error_keeps_the_status_and_the_services_words():
    e = ApiError({"detail": "nope"}, 404)
    assert e.status == 404 and e.message == '{"detail": "nope"}' and str(e) == e.message
    assert ApiError("plain").status is None


def _client(handler) -> Client:
    return Client("http://testserver/", transport=httpx.MockTransport(handler))


def test_the_client_ignores_the_environment_proxy_and_drops_empty_parameters(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")     # a shell that exports Clash's port
    client = _client(handler)
    assert client.base == "http://testserver"
    assert client._c._trust_env is False                         # never routed through it
    assert client._c.timeout.connect == 5.0 and client._c.timeout.read is None   # fail fast, then wait as long as it takes
    client.get("/api/papers", query=None, tag="", year=2023, mode="substring", has_pdf=False)
    assert seen[-1].url.params == httpx.QueryParams({"year": "2023", "mode": "substring", "has_pdf": "false"})
    client.close()


def test_timeout_is_the_http_timeout_never_a_query_parameter(monkeypatch):
    """``timeout=`` used to fall into ``**params`` and ride along as ``?timeout=4.0`` - so the request
    had NO limit at all (2026-12-08: seen in the real service's log right after the window was closed,
    on the one request that must never hang). No backend route takes a ``timeout`` parameter."""
    seen, sent = [], []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True})
    client = _client(handler)
    real = client._c.request

    def spy(method, url, **kwargs):            # what reaches httpx: the per-request limit lives here
        seen.append(kwargs)
        return real(method, url, **kwargs)
    monkeypatch.setattr(client._c, "request", spy)
    client.get("/api/jobs", limit=50, timeout=2.0)
    client.post("/api/shutdown", {}, timeout=4.0)
    client.patch("/api/papers/1", {"title": "t"}, timeout=3.0)
    client.delete("/api/papers/1/tags", name="x", timeout=3.0)
    client.upload("/api/import/pdf", [("a.pdf", b"%PDF-1.4 aaa")], enrich="false", timeout=9.0)
    client.get_bytes("/api/papers/1/pdf", timeout=7.5)
    assert [k["timeout"] for k in seen] == [2.0, 4.0, 3.0, 3.0, 9.0, 7.5]
    assert seen[0]["params"] == {"limit": 50} and not seen[1]["params"]     # an empty set is dropped
    assert all("timeout" not in r.url.params for r in sent), [str(r.url) for r in sent]
    client.get("/api/stats")                   # and no limit at all unless one is asked for
    assert seen[-1]["timeout"] is None
    client.close()


def test_the_client_raises_the_services_error_envelope_with_the_status():
    def handler(request):
        if request.url.path == "/api/x":
            return httpx.Response(501, json={"error": {
                "code": "not_configured", "message": "AI 未配置", "details": None}})
        if request.url.path == "/api/legacy":
            return httpx.Response(400, json={"detail": "legacy detail"})     # old shape tolerated
        if request.url.path == "/api/txt":
            return httpx.Response(418, text="plain words")
        raise httpx.ConnectError("[WinError 10061] 由于目标计算机积极拒绝,无法连接", request=request)
    client = _client(handler)
    with pytest.raises(ApiError) as caught:
        client.post("/api/x", {"a": 1})
    assert caught.value.status == 501 and caught.value.message == "AI 未配置"
    assert caught.value.code == "not_configured"
    with pytest.raises(ApiError) as caught:
        client.get("/api/legacy")
    assert caught.value.status == 400 and caught.value.message == "legacy detail"
    with pytest.raises(ApiError) as caught:
        client.get("/api/txt")
    assert caught.value.status == 418 and caught.value.message == "plain words"
    with pytest.raises(ApiError) as caught:
        client.get("/api/down")
    assert caught.value.status is None and caught.value.message.startswith("ConnectError:")


def test_bearer_token_is_only_sent_to_the_local_base_origin():
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"ok": True})
    client = Client("http://testserver/", transport=httpx.MockTransport(handler),
                    token="lh_" + "x" * 32)
    client.get("/api/papers")
    client.get("http://testserver/api/papers")
    client.get_bytes("https://elsewhere.example/image.jpg")
    assert seen[0][1] == seen[1][1] == "Bearer lh_" + "x" * 32
    assert seen[2][1] is None, "token must never leak to an external absolute URL"


def test_upload_sends_multipart_with_the_right_field_and_type():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"results": []})
    client = _client(handler)
    client.upload("/api/import/pdf", [("a.pdf", b"%PDF-1.4 aaa"), ("b.pdf", b"%PDF-1.4 bbb")], enrich="true")
    sent = requests[0]
    assert sent.method == "POST" and sent.url.params == httpx.QueryParams({"enrich": "true"})   # as the page does
    assert sent.headers.get("content-type").startswith("multipart/form-data;")
    assert sent.content.count(b'name="files"') == 2 and sent.content.count(b"Content-Type: application/pdf") == 2
    assert b'filename="a.pdf"' in sent.content and b'filename="b.pdf"' in sent.content
    assert b"%PDF-1.4 aaa" in sent.content and b"%PDF-1.4 bbb" in sent.content
    assert client.post("/api/papers/delete-batch", {"paper_ids": [1, 2]}) == {"results": []}
    assert requests[-1].headers.get("content-type") == "application/json"
    assert json.loads(requests[-1].content) == {"paper_ids": [1, 2]}
    client.patch("/api/papers/1", {"title": "t"})
    assert requests[-1].method == "PATCH"
    client.delete("/api/papers/1/tags", name="x")
    assert requests[-1].method == "DELETE" and requests[-1].url.params["name"] == "x"


def test_binary_and_setting_helpers():
    def handler(request):
        path = request.url.path
        if path == "/api/papers/1/pdf":
            return httpx.Response(200, content=b"%PDF-bytes", headers={"content-type": "application/pdf"})
        if path == "/api/v1/settings":
            return httpx.Response(200, json={"groups": [
                {"switches": [{"key": "a.b", "value": 1}, {"key": "c.d", "value": False}]},
                {"switches": [{"key": "e.f", "value": "x"}]}]})
        return httpx.Response(404, json={"error": {
            "code": "not_found", "message": "nope", "details": None}})
    client = _client(handler)
    assert client.get_bytes("/api/papers/1/pdf") == b"%PDF-bytes"
    assert client.get_bytes("http://testserver/api/papers/1/pdf") == b"%PDF-bytes"   # an absolute address works too
    assert client.setting("c.d") is False and client.setting("e.f") == "x" and client.setting("nope") is None
    with pytest.raises(ApiError) as caught:
        client.get("/api/missing")
    assert caught.value.status == 404 and caught.value.message == "nope"
    assert caught.value.code == "not_found"
