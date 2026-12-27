"""获取全文的编排。顺序只在界面这一侧排,后端每次只跑一条链路。

整个编排在**一个工作线程**里顺序执行(每次接口调用都是阻塞的);
要用到界面(确认框、询问弹窗、进度窗、通知)时经 ``ui_call`` 转到主线程。
``win.run`` 把它登记为「在跑的任务」,关窗口时据此问一句。
"""
from __future__ import annotations

from typing import Any, Callable

from .. import paths
from ..api import ApiError, friendly_error
from ..logic import chains as chain_logic
from ..logic import texts
from ..logic.polling import poll_batch, poll_until
from . import ask_chain, progress
from .workers import ui_call
from .widgets import confirm

_IDLE = {"downloaded": [], "rejected": [], "eligible": [], "cancelled": False, "started": False}


class AcquireController:
    def __init__(self, win) -> None:
        self.win = win

    # ---- short helpers (always on the worker thread) -----------------------------
    def _toast(self, msg: str, is_err: bool = False) -> None:
        ui_call(self.win.toast, msg, is_err)

    def _confirm(self, text: str) -> bool:
        return bool(ui_call(confirm, self.win, text))

    def _ask(self, count: int) -> dict | None:
        return ui_call(ask_chain.ask, self.win, count)

    @property
    def _progress(self) -> progress.ProgressDialog:
        return self.win.progress

    def _show_progress(self, title: str, total: int) -> None:
        ui_call(self._progress.show_progress, title, total)

    def _set_progress(self, done: int, total: int, items: dict, current=None, sources=None) -> None:
        ui_call(self._progress.set_progress, done, total, items, current, sources)

    def _hide_progress(self) -> None:
        ui_call(self._progress.hide_view)

    def _set_stop(self, on_stop: Callable[[], None] | None) -> None:
        ui_call(self._progress.set_stop, on_stop)

    # ---- entries -------------------------------------------------------------------
    def start(self, ids) -> None:
        """「批量获取全文」与文献页的「获取PDF」:同一个入口,同一套顺序。"""
        self.win.run("获取全文", self._acquire_with_chains, list(ids))

    def _bar_state(self) -> tuple[dict, bool]:
        """(GUI thread) What the chain bar says right now - the three controls the page
        reads after its rescan. A worker never touches a widget, not even to read one."""
        return ({"chain": self.win.chain, "fallback": self.win.chain_fallback.isChecked()},
                self.win.chain_ask.isChecked())

    def start_cdp(self, ids) -> None:
        """顶栏的「CDP批量下载」:直接走 CDP 批次(任务面板全程开着)。"""
        ids = list(ids)
        self.win.run("CDP 批量下载", self._cdp_button, ids)

    def start_bulk_convert(self, ids) -> None:
        self.win.run("批量转MD", self._bulk_convert, list(ids))

    # ---- 批量转 MD --------------------------------------------------------------------
    def _bulk_convert(self, ids: list) -> None:
        api, win = self.win.api, self.win
        rows = api.get(paths.PAPERS)
        md_status = {r["id"]: r.get("md_status") for r in rows}
        todo = [i for i in ids if md_status.get(i) != "available"]
        if not todo:
            self._toast("所选文献均已有 MD,无需转换")
            return
        chunks = texts.chunk_list(todo)
        split_note = f",将分 {len(chunks)} 批转换" if len(chunks) > 1 else ""
        if not self._confirm(f"将对 {len(todo)} 篇逐篇调用 MinerU(并发 1,每篇约 1-3 分钟{split_note})。继续?"):
            return
        self._show_progress("批量转 MD", len(todo))
        if len(chunks) > 1:
            self._toast(f"共 {len(todo)} 篇,将分 {len(chunks)} 批转换(每批 ≤{texts.BATCH_CHUNK})")
        ok_n = err_n = 0
        for c, chunk in enumerate(chunks):        # one chunk at a time; a failed chunk never blocks the next
            base = c * texts.BATCH_CHUNK         # continuous progress across chunks
            try:
                resp = api.post(paths.CONVERT_BATCH, {"paper_ids": chunk})

                def on_update(p: dict, _base=base, _total=len(todo)) -> None:
                    self._set_progress(_base + (p.get("done") or 0), _total, p.get("items") or {})
                p = poll_batch(api, resp["batch_id"], on_update=on_update, interval=win.poll_interval)
                results = (p or {}).get("results") or []
                ok = sum(1 for r in results if r.get("status") != "error")
                ok_n += ok
                err_n += len(results) - ok
            except ApiError as e:
                self._toast(f"第 {c + 1} 批失败(不影响后续批次): {e}", True)
                err_n += len(chunk)
        self._hide_progress()
        self._toast(f"批量转MD完成: 成功 {ok_n}/{len(todo)}" + (f", 失败 {err_n}" if err_n else ""))
        ui_call(win.refresh_stats)
        ui_call(win.refresh_papers)

    # ---- 入口:按选中的顺序逐条跑链路 ----------------------------------------------------
    def _acquire_with_chains(self, ids: list) -> None:
        win = self.win
        if not ids:
            self._toast("请先勾选要获取全文的文献")
            return
        # 发起前重扫一遍链路(只是读本地目录):热插拔目录里新放的链路马上可选,被拿走的也不会再被选中
        win.load_chains_now()
        if any(c.get("server_plan") for c in win.chains):
            todo = []
            unchecked = 0
            selected = list(dict.fromkeys(ids))
            for start in range(0, len(selected), 500):
                check = win.api.post("/api/v1/acquire/preflight/check",
                                     {"paper_ids": selected[start:start + 500]})
                todo.extend(check["eligible"])
                unchecked += len(check.get("unchecked", []))
            if unchecked:
                self._toast(f"{unchecked} 篇已有附件暂时无法核验，请先进行文献库体检", True)
                if not todo:
                    return
        else:
            status = {r["id"]: r.get("pdf_status") for r in win.api.get(paths.PAPERS)}
            todo = [i for i in ids if status.get(i) != "available"]
        if not todo:
            self._toast("所选文献均已有 PDF,无需获取")
            return
        pick, ask_checked = ui_call(self._bar_state)       # 重扫之后再读,同一顺序
        if not win.chains:                       # 老后端:保持原行为
            return self._legacy_acquire(todo)

        asked = False
        if ask_checked:
            chosen = self._ask(len(todo))
            if chosen is None:                   # 用户点了取消
                return
            pick = chosen
            asked = True
            ui_call(win.remember_chain_pick, pick)   # 这次的选择同样记住:下次下拉框默认就是它
        order = chain_logic.chain_order(win.chains, pick)
        if not order:
            return self._legacy_acquire(todo)
        # 单篇(文献页的「获取PDF」)直接开始,与原来的「下载PDF」一致;多篇才确认一次
        if not asked and len(todo) > 1 and not self._confirm(
                f"将对 {len(todo)} 篇获取全文,依次尝试:"
                + " → ".join(f"「{c.get('label')}」" for c in order) + "。继续?"):
            return

        if order[0].get("server_plan"):
            from uuid import uuid4
            from .workers import ui_post
            result = win.api.post("/api/v1/tasks", {
                "task_type": "acquire", "idempotency_key": uuid4().hex,
                "params": {"paper_ids": todo, "chains": [c["name"] for c in order]}})
            self._toast(f"已提交任务 #{result['id']}，共 {len(todo)} 篇")
            ui_post(win.open_task_center)
            return

        got: dict[int, str] = {}                 # pid -> via(来源)
        rejected: dict[int, str] = {}            # pid -> 原因(不合格的文献)
        tried: set[int] = set()                  # 至少交给过某条链路的文献
        summary = []
        for chain in order:
            remaining = [i for i in todo if i not in got]
            if not remaining:
                break
            runner = self._run_panel_chain if chain.get("execution") == "chain" else self._run_framework_chain
            r = runner(chain, remaining)
            for pid, via in r["downloaded"].items():
                got[pid] = via
            for x in r["rejected"]:
                rejected[x["paper_id"]] = x["reason"]
            tried.update(r["eligible"])
            summary.extend(r.get("errors", []))
            if r["stopped"]:
                msg = f"获取已停止，成功 {len(got)} / {len(todo)} 篇"
                if r.get("unstarted"):
                    msg += f"，当前链路有 {r['unstarted']} 篇未开始"
                self._toast("。".join([msg, *summary]), True)
                ui_call(win.refresh_after_acquire, ids)
                return

        msg, is_err = chain_logic.acquire_summary(got, len(todo), rejected, tried)
        self._toast("。".join([msg, *summary]), is_err or bool(summary))
        ui_call(win.refresh_after_acquire, ids)

    # ---- 一条纯 HTTP 链路:后端逐篇取、过闸、入库,这里只管进度条 --------------------------
    def _run_framework_chain(self, chain: dict, ids: list) -> dict:
        win, api = self.win, self.win.api
        got: dict[int, str] = {}
        rejected: list = []
        eligible: list = []
        chunks = texts.chunk_list(ids)
        shown = False
        unstarted = 0
        errors = []
        state = {"stopped": False, "lost": False, "bid": None}

        def on_stop() -> None:                   # runs on the GUI thread
            if not self._confirm(f"停止「{chain.get('label')}」这一批?\n正在处理的一篇会做完,其余不再获取。"):
                return
            state["stopped"] = True
            bid = state["bid"]

            def job() -> dict:
                return api.post(paths.ACQUIRE_BATCH_CANCEL.format(bid))

            win.run("停止获取", job, done=lambda _r: self.win.toast("已请求停止:当前这篇处理后结束"),
                    fail=lambda e: self._toast(f"停止失败: {e}", True))

        for c, chunk in enumerate(chunks):
            if state["stopped"]:                 # 用户在上一段点了「停止」:后面的分块不再发
                break
            base = c * texts.BATCH_CHUNK
            try:
                resp = api.post(paths.ACQUIRE_BATCH, {"paper_ids": chunk, "chain": chain["name"]})
            except ApiError as e:
                self._hide_progress()
                self._set_stop(None)
                # 501 = 这条链路没配置好(原因在消息里);不是临时故障,后面的分块不必再试
                self._toast(f"「{chain.get('label')}」没有启动: {friendly_error(e, '获取全文')}", True)
                break
            rejected.extend(resp.get("rejected") or [])
            eligible.extend(resp.get("eligible") or [])
            total = resp.get("total") or 0
            if not total:
                continue
            state["bid"] = resp["batch_id"]
            # 分块时用总数;单块时用真正合格的篇数(被排除的不该让进度条到不了头)
            grand = len(ids) if len(chunks) > 1 else total
            if not shown:
                shown = True
                self._show_progress(f"获取全文 · {chain.get('label')}", grand)
            self._set_stop(on_stop)

            def on_update(p: dict, _base=base, _grand=grand) -> None:
                self._set_progress(_base + (p.get("done") or 0), _grand, p.get("items") or {},
                                   p.get("current"), p.get("sources") or {})
            # 批次状态没了(服务重启过):等不出结果
            p = poll_batch(api, resp["batch_id"], on_update=on_update, interval=win.poll_interval)
            if p is None:
                state["lost"] = True
                break
            sources = p.get("sources") or {}
            if p.get("error"):
                errors.append(p["error"])
            if p.get("cancelled"):
                state["stopped"] = True
            if state["stopped"]:
                unstarted = p.get("unstarted", 0) + len(ids) - base - len(chunk)
            for pid, st in (p.get("items") or {}).items():
                if st == "downloaded":
                    got[int(pid)] = sources.get(pid) or chain["name"]
        self._set_stop(None)
        self._hide_progress()
        if state["lost"]:
            self._toast("批次的进度查不到了(后台服务可能重启过),这一段不再等待", True)
        return {"downloaded": got, "rejected": rejected, "eligible": eligible,
                "stopped": state["stopped"], "unstarted": unstarted, "errors": errors}

    # ---- 一条自带任务面板的链路(CDP):整批交给 start_cdp_batch,等它结束 --------------------
    def _run_panel_chain(self, chain: dict, ids: list) -> dict:
        r = self._start_cdp_batch(ids, orchestrated=True)
        return {"downloaded": {pid: "publisher" for pid in r["downloaded"]},
                "rejected": r["rejected"], "eligible": r["eligible"], "stopped": bool(r["cancelled"])}

    def _cdp_button(self, ids: list) -> None:
        if not self._confirm(f"CDP 批量下载 {len(ids)} 篇?\n\n"
                             "· 仅处理文献类(article/thesis/conference)且无 PDF 的条目\n"
                             "· 将打开可见 Chrome 窗口逐篇访问出版商页面\n"
                             "· 任务面板全程开着:显示当前篇状态,\"跳过本篇\"随时可按"):
            return
        self._start_cdp_batch(ids)

    def _start_cdp_batch(self, ids: list, orchestrated: bool = False) -> dict:
        """批次结束时返回 {downloaded, rejected, eligible, cancelled, started} —— 编排靠它知道
        哪些文献拿到了、用户有没有点「结束整批」。直接点「CDP批量下载」时没有人读这个返回值。"""
        win, api = self.win, self.win.api
        try:
            resp = api.post(paths.CDP_BATCH, {"paper_ids": ids})
        except ApiError as e:
            self._toast("CDP 批量启动失败: " + e.message, True)
            return dict(_IDLE)
        rejected = resp.get("rejected") or []
        eligible = resp.get("eligible") or []
        if rejected and not orchestrated:
            # 被编排时不必报:最后的汇总会把「没有尝试的」连同原因一并列出
            self._toast(f"{len(rejected)} 篇不符合条件(非文献类/已有PDF/无DOI),已跳过")
        if not eligible:
            if not orchestrated:
                self._toast("没有符合条件的文献")
            return {"downloaded": [], "rejected": rejected, "eligible": [],
                    "cancelled": False, "started": False}
        bid = resp["batch_id"]
        ui_call(win.cdp_panel.start, bid, len(eligible))

        def on_update(p: dict) -> None:
            ui_call(win.cdp_panel.update_panel, p)

        p = poll_until(api, paths.CDP_PROGRESS.format(bid),
                       is_final=lambda x: (x.get("state") in
                                           ("done", "error", "interrupted")
                                           or bool(x.get("interrupted"))),
                       on_update=on_update, interval=win.poll_interval)
        # 篇数从 items 数:progress 里的 results 只带最后 20 条(后端截断)
        items = p.get("items") or {}
        ok = sum(1 for st in items.values() if st == "downloaded")
        interrupted = bool(p.get("interrupted")
                           or p.get("state") == "interrupted"
                           or p.get("inspection_required"))
        if p.get("state") == "done" and not interrupted:
            ui_call(win.cdp_panel.hide_panel)
            msg, warn = texts.cdp_done_message(p, ok)
            # 被别的链路编排时总汇由编排方给;这里只报 CDP 自己值得注意的事
            skipped = len(p.get("skipped") or [])
            hosts = list((p.get("unsupported_seen") or {}).keys())
            if not orchestrated or skipped or hosts:
                self._toast(msg, warn)
        else:
            # 出错/中断时面板【不关】:里面的说明就是要读的东西(中断需人工检查,
            # 不自动重跑,也不进入下一条回退链路)
            if interrupted and not p.get("detail"):
                p = {**p, "detail": texts.CDP_STATUS_HINT["interrupted"]}
            ui_call(win.cdp_panel.mark_error, p)
        ui_call(win.refresh_after_cdp)
        return {"downloaded": [int(pid) for pid, st in items.items() if st == "downloaded"],
                "rejected": rejected, "eligible": eligible,
                # 用户点了「结束整批」、批次出错或中断:编排方据此停下,不再回退到别的链路
                "cancelled": (bool(p.get("cancelled"))
                              or p.get("state") == "error" or interrupted),
                "started": True}

    # ---- 老行为(后端没有链路接口时的退路):一次批量请求,OA 优先、失败转 CDP --------------
    def _legacy_acquire(self, todo: list) -> None:
        api, win = self.win.api, self.win
        chunks = texts.chunk_list(todo)
        split_note = f",将分 {len(chunks)} 批获取" if len(chunks) > 1 else ""
        if not self._confirm(f"将对 {len(todo)} 篇批量获取全文(OA 优先,失败转 CDP;后台执行,"
                             f"每篇约 10-120 秒{split_note})。继续?"):
            return
        self._show_progress("批量获取全文", len(todo))
        # sequential chunks: one background batch at a time (API-friendlier)
        for c, chunk in enumerate(chunks):
            base = c * texts.BATCH_CHUNK
            try:
                resp = api.post(paths.ACQUIRE_BATCH, {"paper_ids": chunk})

                def on_update(p: dict, _base=base, _total=len(todo)) -> None:
                    self._set_progress(_base + (p.get("done") or 0), _total, p.get("items") or {})
                poll_batch(api, resp["batch_id"], on_update=on_update, interval=win.poll_interval)
            except ApiError as e:
                self._toast(f"第 {c + 1} 批启动失败(不影响后续批次): {e}", True)
        self._hide_progress()
        ui_call(win.refresh_stats)
        ui_call(win.refresh_papers)
