/* LiteratureHub frontend - vanilla JS, no build step. */
"use strict";

const state = {
  filter: { group: "all", year: null, tag: null, nopdf: false, nomd: false,
            groupId: null, groupLabel: "" },
  query: "",
  sort: "updated_desc",
  selectedId: null,
  checked: new Set(),   // phase-5: multi-select paper ids
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

function toast(msg, isErr = false) {
  const t = document.createElement("div");
  t.className = "toast" + (isErr ? " err" : "");
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), isErr ? 8000 : 4000);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" }, ...opts });
  if (!res.ok) {
    let detail = res.statusText;
    try { const j = await res.json(); detail = j.detail ?? JSON.stringify(j); } catch {}
    const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    err.status = res.status;
    throw err;
  }
  return res.json();
}

/* Distinguish: network unreachable (no status) / 422 param error / 501 not
   configured / other server errors. Used for actionable toasts. */
function friendlyApiError(e, context) {
  if (!e.status) {
    return context + ":网络不可达——无法连接本地服务,请确认服务已启动(start.bat)且端口正确";
  }
  if (e.status === 422) {
    return context + ":参数错误(422),请检查输入内容的格式";
  }
  if (e.status === 501) {
    return context + "(未配置):" + e.message;
  }
  return `${context} (${e.status}): ${e.message}`;
}

/* ------------------------------ list pane ------------------------------ */

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function statusIcon(ok) {
  return ok ? '<span class="st-ok">✓</span>' : '<span class="st-miss">✗</span>';
}

async function loadStats() {
  const s = await api("/api/stats");
  $("#c-all").textContent = s.papers;
  $("#c-nopdf").textContent = s.papers - s.with_pdf;
  $("#c-nomd").textContent = s.papers - s.with_md;
  $("#stat-chip").textContent = `${s.papers} 篇 / ${s.with_pdf} PDF / ${s.with_md} MD / ${s.files} 文件`;
  $("#years").innerHTML = s.years.map((y) =>
    `<div class="nav-group" data-year="${y.year}"><span>${y.year}</span><b class="count">${y.n}</b></div>`
  ).join("");
  $("#tags").innerHTML = s.tags.length
    ? s.tags.map((t) =>
        `<div class="nav-group" data-tag="${esc(t.name)}"><span>${esc(t.name)}</span><b class="count">${t.n}</b></div>`)
    : `<div class="nav-group" style="cursor:default"><span style="color:#aaa">无标签</span></div>`;
  bindNav();
}

function currentParams() {
  const f = state.filter;
  const p = new URLSearchParams();
  if (state.query) {
    p.set("query", state.query);
    // CJK query -> trigram substring mode automatically
    if (/[\u4e00-\u9fff]/.test(state.query)) p.set("mode", "substring");
  }
  if (f.year) p.set("year", f.year);
  if (f.tag) p.set("tag", f.tag);
  if (f.nopdf) p.set("has_pdf", "false");
  if (f.nomd) p.set("has_md", "false");
  if (f.groupId) p.set("group_id", f.groupId);
  p.set("sort", state.sort);
  return p;
}

let _lastRows = [];         // current view's rows (quick-select by status)
let _lastCheckedId = null;  // anchor row for shift-range tick selection

async function loadPapers() {
  const rows = await api("/api/papers?" + currentParams().toString());
  _lastRows = rows;
  _lastCheckedId = null;
  const tb = $("#papers tbody");
  tb.innerHTML = rows.map((r) => `
    <tr data-id="${r.id}" class="${r.id === state.selectedId ? "selected" : ""}">
      <td><input type="checkbox" class="rowchk" data-id="${r.id}"
        ${state.checked.has(r.id) ? "checked" : ""}></td>
      <td>${statusIcon(r.pdf_status === "available")}</td>
      <td>${statusIcon(r.md_status === "available")}</td>
      <td class="title">${esc(r.title || basename(r.folder))}</td>
      <td class="small">${esc((r.authors && r.authors[0]) || "—")}</td>
      <td class="small">${r.year ?? "—"}</td>
      <td class="small">${esc(r.journal || "—")}</td>
      <td class="small">${esc(r.doi || "—")}</td>
    </tr>`).join("");
  $("#empty").hidden = rows.length > 0;
  tb.querySelectorAll("tr").forEach((tr) =>
    tr.addEventListener("click", (e) => {
      if (e.target.classList.contains("rowchk")) return;
      selectPaper(+tr.dataset.id);
    }));
  tb.querySelectorAll(".rowchk").forEach((cb) =>
    cb.addEventListener("click", (e) => {
      const id = +cb.dataset.id;
      if (e.shiftKey && _lastCheckedId !== null) {
        // SHIFT-RANGE: tick every row between the anchor and here
        e.preventDefault();
        const ids = rows.map((r) => r.id);
        const a = ids.indexOf(_lastCheckedId), b = ids.indexOf(id);
        if (a !== -1 && b !== -1) {
          const [lo, hi] = a < b ? [a, b] : [b, a];
          for (let i = lo; i <= hi; i++) {
            state.checked.add(ids[i]);
            const box = tb.querySelector(`.rowchk[data-id="${ids[i]}"]`);
            if (box) box.checked = true;
          }
        }
      } else {
        cb.checked ? state.checked.add(id) : state.checked.delete(id);
      }
      _lastCheckedId = id;
      refreshBulkBar();
    }));
  refreshBulkBar();
}

/* quick-select: tick papers by pdf/md status within the CURRENT view
   (group / filter / search / sort) so bulk buttons operate on exactly the
   papers the user sees */
document.querySelectorAll(".qs").forEach((btn) =>
  btn.addEventListener("click", () => {
    const [field, want] = btn.dataset.qs.split("_");   // pdf|md × missing|available
    let n = 0;
    for (const r of _lastRows) {
      const hit = want === "available"
        ? r[`${field}_status`] === "available"
        : r[`${field}_status`] !== "available";
      if (hit) { state.checked.add(r.id); n++; }
    }
    document.querySelectorAll(".rowchk").forEach(
      (cb) => { cb.checked = state.checked.has(+cb.dataset.id); });
    toast(`已选中当前列表中 ${n} 篇(${btn.textContent})`);
    refreshBulkBar();
  }));

function refreshBulkBar() {
  const n = state.checked.size;
  $("#bulkbar").hidden = n === 0;
  $("#bulk-count").textContent = `已选 ${n}`;
}

$("#sel-all")?.addEventListener("change", (e) => {
  document.querySelectorAll(".rowchk").forEach((cb) => {
    cb.checked = e.target.checked;
    e.target.checked ? state.checked.add(+cb.dataset.id)
                     : state.checked.delete(+cb.dataset.id);
  });
  refreshBulkBar();
});

$("#bk-clear").addEventListener("click", () => {
  state.checked.clear();
  document.querySelectorAll(".rowchk").forEach((c) => (c.checked = false));
  $("#sel-all").checked = false;
  refreshBulkBar();
});

/* ---------------------- phase-5 bulk operations ------------------------- */

/* backend caps batch bodies at 50 ids (defensive) — the frontend chunks
   anything larger and keeps ONE continuous progress bar across chunks */
const BATCH_CHUNK = 50;

function chunkList(list, size = BATCH_CHUNK) {
  const out = [];
  for (let i = 0; i < list.length; i += size) out.push(list.slice(i, i + size));
  return out;
}

$("#bk-md").addEventListener("click", async () => {
  const ids = [...state.checked];
  const rows = await api("/api/papers");
  // note: !== NOT !(...===) — operator precedence fix
  const todo = ids.filter((id) =>
    (rows.find((r) => r.id === id) || {}).md_status !== "available");
  if (!todo.length) { toast("所选文献均已有 MD,无需转换"); return; }
  const chunks = chunkList(todo);
  const splitNote = chunks.length > 1 ? `，将分 ${chunks.length} 批转换` : "";
  if (!confirm(`将对 ${todo.length} 篇逐篇调用 MinerU(并发 1,每篇约 1-3 分钟${splitNote})。继续?`)) return;
  showProgressModal("批量转 MD", todo.length);
  if (chunks.length > 1) {
    toast(`共 ${todo.length} 篇，将分 ${chunks.length} 批转换(每批 ≤${BATCH_CHUNK})`);
  }
  let okN = 0, errN = 0;
  // one chunk at a time; a failed chunk never blocks the next one
  for (let c = 0; c < chunks.length; c++) {
    const base = c * BATCH_CHUNK;   // continuous progress across chunks
    try {
      const resp = await api("/api/convert/batch", {
        method: "POST", body: JSON.stringify({ paper_ids: chunks[c] }) });
      let ok = 0, err = 0;
      await new Promise((resolve) => {
        const timer = setInterval(async () => {
          try {
            const p = await api(`/api/batch-progress/${resp.batch_id}`);
            updateProgressModal(base + p.done, todo.length, p.items || {});
            if (p.state === "done") {
              clearInterval(timer);
              const rs = p.results || [];
              ok = rs.filter(r => r.status !== "error").length;
              err = rs.length - ok;
              resolve();
            }
          } catch (e) { /* batch may finish before first poll */ }
        }, 2000);
      });
      okN += ok; errN += err;
    } catch (e) {
      toast(`第 ${c + 1} 批失败(不影响后续批次): ${e.message}`, true);
      errN += chunks[c].length;
    }
  }
  hideProgressModal();
  toast(`批量转MD完成: 成功 ${okN}/${todo.length}` + (errN ? `, 失败 ${errN}` : ""));
  await loadStats(); await loadPapers();
});

/* ---- phase-8: batch acquire (OA-first) with progress ---- */
$("#bk-acquire")?.addEventListener("click", async () => {
  const ids = [...state.checked];
  const rows = await api("/api/papers");
  const todo = ids.filter((id) =>
    (rows.find((r) => r.id === id) || {}).pdf_status !== "available");
  if (!todo.length) { toast("所选文献均已有 PDF,无需获取"); return; }
  const chunks = chunkList(todo);
  const splitNote = chunks.length > 1 ? `，将分 ${chunks.length} 批获取` : "";
  if (!confirm(`将对 ${todo.length} 篇批量获取全文(OA 优先,失败转 CDP;后台执行,每篇约 10-120 秒${splitNote})。继续?`)) return;
  showProgressModal("批量获取全文", todo.length);
  if (chunks.length > 1) {
    toast(`共 ${todo.length} 篇，将分 ${chunks.length} 批获取(每批 ≤${BATCH_CHUNK})`);
  }
  // sequential chunks: one background batch at a time (API-friendlier)
  for (let c = 0; c < chunks.length; c++) {
    const base = c * BATCH_CHUNK;
    try {
      const resp = await api("/api/acquire/batch", {
        method: "POST", body: JSON.stringify({ paper_ids: chunks[c] }) });
      await new Promise((resolve) => {
        const timer = setInterval(async () => {
          try {
            const p = await api(`/api/batch-progress/${resp.batch_id}`);
            updateProgressModal(base + p.done, todo.length, p.items || {});
            if (p.state === "done") { clearInterval(timer); resolve(); }
          } catch (e) { /* transient */ }
        }, 2000);
      });
    } catch (e) {
      toast(`第 ${c + 1} 批启动失败(不影响后续批次): ${e.message}`, true);
    }
  }
  hideProgressModal();
  loadStats(); loadPapers();
});

/* shared: poll /api/batch-progress/{id} until done */
function pollBatchProgress(batchId, onDone) {
  const timer = setInterval(async () => {
    try {
      const p = await api(`/api/batch-progress/${batchId}`);
      updateProgressModal(p.done, p.total, p.items || {}, p.current);
      if (p.state === "done") {
        clearInterval(timer); hideProgressModal();
        onDone && onDone();
      }
    } catch (e) { /* transient */ }
  }, 2000);
}

/* ---- phase-8 §4: CDP batch download with human-verification gates ---- */

/* Shared by the toolbar batch button and the single-paper "下载PDF (CDP)"
   button - the single path goes through the SAME batch pipeline so it gets
   the per-domain human-verification modal too. */
/* This page's own frontend build, from /api/version. Sent back with every
   progress poll so the backend can tell whether THIS tab can render the
   confirmation panel at all: a tab left open across a code change keeps the
   old JS and would otherwise make a waiting batch look hung. */
// the stamp comes in the HTML (synchronous, cannot race a click); the fetch
// is only a fallback for a page served before that injection existed
let UI_BUILD = (typeof window !== "undefined" && window.__UI_BUILD) || null;
async function ensureUiBuild() {
  if (UI_BUILD) return UI_BUILD;
  try {
    const v = await api("/api/version");
    UI_BUILD = v.ui_build || null;
  } catch (e) { /* older backend */ }
  return UI_BUILD;
}
ensureUiBuild();

function showStaleBanner() {
  if (document.getElementById("stale-banner")) return;
  const b = document.createElement("div");
  b.id = "stale-banner";
  b.style.cssText = "position:fixed;left:0;right:0;top:0;z-index:9999;background:#b91c1c;" +
    "color:#fff;padding:8px 12px;font-size:13px;text-align:center";
  b.innerHTML = "后端代码已更新,当前页面是旧版(确认面板不会显示)。" +
    "请按 <b>Ctrl+F5</b> 刷新页面后再跑批次。";
  b.onclick = () => location.reload();
  document.body.appendChild(b);
}

async function startCdpBatch(ids) {
  let resp;
  const ui = await ensureUiBuild();      // never post "unknown" by accident
  try {
    resp = await api("/api/cdp/batch", {
      method: "POST", body: JSON.stringify({ paper_ids: ids, ui }) });
  } catch (e) {
    // 旧页面会被后端直接拒绝(它显示不出任务面板),这里的提示就是要读的东西
    toast("CDP 批量启动失败: " + e.message, true);
    if (String(e.message || "").includes("Ctrl+F5")) showStaleBanner();
    return;
  }
  if (resp.rejected?.length) {
    toast(`${resp.rejected.length} 篇不符合条件(非文献类/已有PDF/无DOI),已跳过`);
  }
  if (!resp.eligible.length) { toast("没有符合条件的文献"); return; }
  showTaskPanel(resp.batch_id, resp.eligible.length);
  const timer = setInterval(async () => {
    let p;
    const q = UI_BUILD ? `?ui=${encodeURIComponent(UI_BUILD)}` : "";
    try { p = await api(`/api/cdp/batch/${resp.batch_id}/progress${q}`); }
    catch (e) { return; }
    if (p.ui_stale) showStaleBanner();
    updateTaskPanel(p);
    if (p.state === "done" || p.state === "error") {
      clearInterval(timer);
      const rs = p.results || [];
      const ok = rs.filter(r => r.status === "downloaded").length;
      const skipped = (p.skipped || []).length;
      const hosts = Object.keys(p.unsupported_seen || {});
      if (p.state === "done") {
        hideTaskPanel();
        let msg = `CDP 批量完成: 下载 ${ok} 篇 / 共 ${p.total} 篇`;
        if (skipped) {
          msg += `;跳过 ${skipped} 篇(已归入「不可获取-无权限/需付费」)`;
        }
        if (hosts.length) {
          msg += `;未收录出版商 ${hosts.length} 家: ${hosts.join(", ")}` +
                 `(含 DOI 示例的完整清单已写入 data/unsupported_publishers.md,` +
                 `可让 AI 按清单逐个开发下载器)`;
        }
        toast(msg, hosts.length > 0 || skipped > 0);
      } else {
        // 出错时面板【不关】:里面的说明(例如"页面过期请 Ctrl+F5")就是要读的东西
        markTaskPanelError(p);
      }
      loadStats(); loadPapers(); loadGroups();
    }
  }, 2000);
}

$("#bk-cdp")?.addEventListener("click", async () => {
  const ids = [...state.checked];
  if (!confirm(`CDP 批量下载 ${ids.length} 篇?\n\n` +
      `· 仅处理文献类(article/thesis/conference)且无 PDF 的条目\n` +
      `· 将打开可见 Chrome 窗口逐篇访问出版商页面\n` +
      `· 任务面板全程开着:显示当前篇状态,"跳过本篇"随时可按`)) return;
  startCdpBatch(ids);
});

/* ---- CDP 批量任务面板:整个批次只有这一个面板 ----

   它替代了原来的"进度弹窗 + 人机验证确认弹窗"两个东西(用户 2026-09-20:
   面板的生命周期是整个批次,进度与当前篇状态、按钮全部集成在一处),所以
   进度、当前篇状态、浏览器里看到的内容、以及所有按钮永远在一起。
   "跳过本篇"从这篇开始的那一刻起就可用 —— 一篇文献会不会卡住(要钱/要注册)
   得进去才知道,按钮必须当场就在,静默失败因此不成立。

   按钮由后端 pending.actions 决定(继续/重试/跳过本篇/结束整批);
   跳过只作用于当前篇,跨批次跳过该出版商要靠勾选"记住"。 */

const PANEL_ACTION_TEXT = {
  continue: "环境没问题,继续本篇",
  retry: "我在窗口里处理好了,重试本篇",
  skip_paper: "跳过本篇",
  cancel: "结束整批",
};
const PANEL_ACTION_STYLE = {
  continue: "",
  retry: "",
  skip_paper: "background:#9ca3af",
  cancel: "background:#dc2626",
};
const VERDICT_TEXT = {
  needs_payment: "需要另行付费",
  needs_login: "需要登录/注册",
  no_access: "机构无权限",
  other: "无法自动获取",
};

let _taskBid = null, _taskActKey = "", _taskSent = "";

function taskEl() { return document.getElementById("cdp-task-panel"); }

function showTaskPanel(batchId, total) {
  _taskBid = batchId; _taskActKey = ""; _taskSent = "";
  let m = taskEl();
  if (!m) {
    m = document.createElement("div");
    m.id = "cdp-task-panel"; m.className = "modal";
    document.body.appendChild(m);
  }
  m.style.display = "";
  m.innerHTML = `
    <div class="modal-box" style="max-width:820px">
      <div class="modal-head" style="display:flex;align-items:center;gap:10px">
        <b>CDP 批量下载</b>
        <span id="cdp-tp-count" style="color:#555"></span>
        <span style="margin-left:auto;display:flex;gap:6px">
          <button id="cdp-tp-min" class="btn" style="background:#9ca3af">收起</button>
          <button id="cdp-tp-stop" class="btn" style="background:#dc2626">结束整批</button>
        </span>
      </div>
      <div style="padding:14px">
        <div style="height:6px;background:#eee;border-radius:3px;overflow:hidden">
          <div id="cdp-tp-bar" style="height:100%;width:0;background:#2563eb"></div>
        </div>
        <div id="cdp-tp-current" style="margin-top:12px"></div>
        <div style="margin-top:12px;border-top:1px solid #eee;padding-top:8px">
          <div style="font-size:12px;color:#666;margin-bottom:4px">逐篇状态</div>
          <div id="cdp-tp-items" style="max-height:200px;overflow:auto;font-size:12px;line-height:1.7"></div>
        </div>
        <div id="cdp-tp-note" style="font-size:12px;color:#b45309;margin-top:8px"></div>
      </div>
    </div>`;
  m.querySelector("#cdp-tp-min").onclick = () => collapseTaskPanel(true);
  m.querySelector("#cdp-tp-stop").onclick = async () => {
    if (!confirm("结束整批?\n\n· 已完成的不受影响\n· 剩余文献标记为未处理(不是跳过)")) return;
    const pend = taskEl()._pend || null;
    try {
      await api(`/api/cdp/batch/${_taskBid}/decide`, {
        method: "POST",
        body: JSON.stringify({ action: "cancel",
                               paper_id: pend ? pend.paper_id : null }) });
      toast("已请求结束整批");
    } catch (e) { toast("结束失败: " + (e.message || e), true); }
  };
}

function collapseTaskPanel(flag) {
  const m = taskEl();
  if (!m) return;
  m.style.display = flag ? "none" : "";
  let chip = document.getElementById("cdp-task-chip");
  if (flag) {
    if (!chip) {
      chip = document.createElement("div");
      chip.id = "cdp-task-chip";
      chip.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:9998;" +
        "background:#1f2937;color:#fff;padding:8px 14px;border-radius:18px;" +
        "font-size:13px;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.3)";
      chip.onclick = () => collapseTaskPanel(false);
      document.body.appendChild(chip);
    }
  } else if (chip) {
    chip.remove();
  }
}

function hideTaskPanel() {
  taskEl()?.remove();
  document.getElementById("cdp-task-chip")?.remove();
  _taskBid = null; _taskActKey = "";
}

function markTaskPanelError(p) {
  const box = taskEl()?.querySelector("#cdp-tp-current");
  if (box) {
    box.innerHTML = `<div style="background:#fee2e2;color:#991b1b;padding:10px;` +
      `border-radius:4px;font-size:13px">${esc(p.detail || "批次出错")}</div>`;
  }
  const stop = taskEl()?.querySelector("#cdp-tp-stop");
  if (stop) stop.disabled = true;
}

function updateTaskPanel(p) {
  const m = taskEl();
  if (!m) return;
  if (p.batch_id !== undefined && p.batch_id !== null) _taskBid = p.batch_id;
  const d = p.done || 0, t = p.total || 0;
  m.querySelector("#cdp-tp-count").textContent =
    `${d} / ${t}` + (p.current ? `（正在处理 #${p.current}）` : "");
  m.querySelector("#cdp-tp-bar").style.width =
    t ? `${Math.round(d / t * 100)}%` : "0%";

  const pend = p.pending || null;
  m._pend = pend;
  const live = (pend && (p.items || {})[String(pend.paper_id)]) ||
               (pend && pend.stage) || "";
  const box = m.querySelector("#cdp-tp-current");
  const key = pend ? `${pend.paper_id}:${(pend.actions || []).join(",")}:${pend.kind}` : "";
  if (pend && key === _taskActKey) {
    // same card: refresh only the live lines - a rebuild would drop the
    // checkbox the human just ticked
    const st = box.querySelector("#cdp-tp-live");
    if (st) st.innerHTML = currentStatusHtml(live, pend);
  } else if (pend) {
    _taskActKey = key; _taskSent = "";
    box.innerHTML = currentCardHtml(pend, live);
    bindCurrentCard(m, pend);
  } else {
    _taskActKey = "";
    box.innerHTML = `<div style="color:#666;font-size:13px">准备下一篇…(无需操作)</div>`;
  }

  const chip = document.getElementById("cdp-task-chip");
  if (chip) {
    chip.textContent = `CDP ${d}/${t}` +
      (pend && pend.kind !== "running" ? " · 需要你确认(点击展开)" : "");
  }

  m.querySelector("#cdp-tp-items").innerHTML = Object.entries(p.items || {})
    .map(([pid, st]) => {
      const base = String(st).split(":")[0];
      const hint = CDP_STATUS_HINT[base];
      const icon = st === "downloaded" ? "✅" :
                   base === "error" ? "❌" :
                   base === "skipped_by_user" || base === "unsupported_publisher" ||
                   base === "publisher_blocked" || base === "cancelled" ? "⏭" :
                   base === "no_pdf_link" || base === "no_access" ? "⚠️" :
                   base === "delivery_rejected" ? "🚫" :
                   base === "wrong_document" ? "🚫" :
                   base === "site_unreachable" ? "🌐" :
                   base === "human_verify" ? "⏳" :
                   base === "opening" || base === "queued" ? "⏸" : "⏳";
      return `<div>${icon} #${pid} ${esc(hint || st)}</div>`;
    }).join("");

  const skipped = (p.skipped || []).length;
  const hosts = Object.keys(p.unsupported_seen || {});
  m.querySelector("#cdp-tp-note").innerHTML =
    (skipped ? `已跳过 ${skipped} 篇(归入「不可获取-无权限/需付费」)。` : "") +
    (hosts.length ? `未收录出版商 ${hosts.length} 家: ${esc(hosts.join(", "))}。` : "");
}

function currentStatusHtml(live, pend) {
  const base = String(live).split(":")[0];
  const text = CDP_STATUS_HINT[base] || live || "—";
  return `${esc(text)}${pend.attempts > 1 ? ` · 已尝试 ${pend.attempts} 次` : ""}`;
}

function currentCardHtml(pend, live) {
  const page = pend.page || {};
  return `
    <table style="font-size:13px;line-height:1.8;width:100%">
      <tr><td style="color:#666;width:74px">文献</td><td><b>${esc(pend.title || "")}</b></td></tr>
      <tr><td style="color:#666">DOI</td><td>${esc(pend.doi || "—")}</td></tr>
      <tr><td style="color:#666">出版商</td><td>${esc(pend.publisher || "未知")}${pend.host ? " (" + esc(pend.host) + ")" : ""}</td></tr>
      <tr><td style="color:#666">状态</td><td id="cdp-tp-live">${currentStatusHtml(live, pend)}</td></tr>
      <tr><td style="color:#666">浏览器</td><td style="word-break:break-all">${page.url ? esc(page.url) : "—"}</td></tr>
      <tr><td style="color:#666">页面标题</td><td>${esc(page.title || "—")}</td></tr>
    </table>
    <p style="font-size:12px;color:#777;margin-top:8px">
      在 Chrome 窗口里查看该页面:登录 / 过验证 / 购买之后点"重试本篇"让它再来一次;
      "跳过本篇"只影响这一篇(同一出版商的后续文献仍会单独询问)。拿不到全文的
      文献会静默失败,你随时可以点"跳过本篇"兜底。
    </p>
    <div id="cdp-tp-remember"></div>
    <div id="cdp-tp-actions" style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px"></div>`;
}

function bindCurrentCard(m, pend) {
  const actions = pend.actions || ["skip_paper", "cancel"];
  const actBox = m.querySelector("#cdp-tp-actions");
  actBox.innerHTML = actions.map(a =>
    `<button class="btn cdp-act" data-act="${a}" style="${PANEL_ACTION_STYLE[a] || ""}">${PANEL_ACTION_TEXT[a] || a}</button>`
  ).join("");
  const known = pend.known_skip && pend.known_skip.kind;
  const rbox = m.querySelector("#cdp-tp-remember");
  if (known) {
    rbox.innerHTML = `
      <div style="margin-top:8px;font-size:13px;color:#7c2d12;background:#fff7ed;padding:8px;border-radius:4px">
        已记住「这篇文献」= ${VERDICT_TEXT[known] || esc(known)}
        (${esc(pend.known_skip.reason || "")}) — 以后批次不会再尝试它。
        <button id="cdp-forget" style="margin-left:6px;font-size:12px;cursor:pointer">撤销记住</button>
      </div>`;
    rbox.querySelector("#cdp-forget").onclick = async (ev) => {
      ev.preventDefault();
      if (!confirm("撤销这篇文献的记住?以后批次会重新尝试它。")) return;
      try {
        await api(`/api/paper-skips/${pend.paper_id}`, { method: "DELETE" });
        toast("已撤销这篇文献的记住");
        _taskActKey = "";
      } catch (e) { toast("撤销失败: " + (e.message || e), true); }
    };
  } else {
    rbox.innerHTML = `
      <label style="display:block;margin-top:8px;font-size:13px;color:#444">
        <input type="checkbox" id="cdp-remember">
        记住这篇文献
        <select id="cdp-remember-kind" style="font-size:12px">
          <option value="needs_payment">需要另行付费</option>
          <option value="needs_login">需要登录/注册</option>
          <option value="no_access">机构无权限</option>
          <option value="other">其他(无法自动获取)</option>
        </select>
        — 以后批次遇到<strong>这篇文献</strong>直接跳过(不影响同一出版商的其他文献)
      </label>`;
  }
  actBox.querySelectorAll(".cdp-act").forEach(b => {
    b.onclick = async () => {
      const act = b.dataset.act;
      const remember = !!m.querySelector("#cdp-remember")?.checked;
      const kind = m.querySelector("#cdp-remember-kind")?.value || "other";
      b.disabled = true;
      try {
        await api(`/api/cdp/batch/${_taskBid}/decide`, {
          method: "POST",
          body: JSON.stringify({ paper_id: pend.paper_id, action: act,
                                 remember, kind }),
        });
        // the panel does NOT close: the next poll shows this paper's outcome
        // and then the next paper's card
        _taskSent = act;
      } catch (e) {
        b.disabled = false;
        toast("发送失败: " + (e.message || e), true);
      }
    };
  });
}

/* ---- full stop: cancel batches, kill dedicated Chrome, exit server ---- */
$("#app-shutdown")?.addEventListener("click", async () => {
  if (!confirm("关闭后台服务?\n\n· 取消进行中的 CDP 批量下载\n· 关闭专用 Chrome 窗口\n· 退出后端服务并释放数据库锁\n\n之后即可放心关闭本页面。")) return;
  try { await api("/api/shutdown", { method: "POST", body: "{}" }); }
  catch (e) { /* the server exits mid-response; that IS the success path */ }
  document.body.innerHTML =
    `<div style="display:flex;align-items:center;justify-content:center;height:100vh;flex-direction:column;gap:10px;color:#333">
       <h2>服务已停止</h2>
       <p>后台进程与数据库锁已释放,现在可以关闭本页面。</p>
       <p style="color:#888">下次使用:双击 start.bat</p>
     </div>`;
});

/* ---- progress modal ---- */
let _progressTimer = null;
function showProgressModal(title, total) {
  let m = document.getElementById("progress-modal");
  if (!m) {
    m = document.createElement("div");
    m.id = "progress-modal";
    m.className = "modal";
    m.innerHTML = `
      <div class="modal-box" style="max-width:500px">
        <div class="modal-head"><b id="prog-title"></b>
          <span style="flex:1"></span>
          <button id="prog-min" class="btn" style="padding:2px 8px;margin-right:4px" title="最小化(收起列表)">—</button>
          <button id="prog-close" class="btn" style="padding:2px 10px" title="关闭弹窗(后台任务继续,完成后提示)">×</button>
        </div>
        <div id="prog-body" style="padding:16px">
          <div style="margin-bottom:8px">
            <span id="prog-count">0 / ${total}</span>
          </div>
          <div style="background:#e5e7eb;border-radius:6px;height:20px;overflow:hidden">
            <div id="prog-bar" style="background:#2563eb;height:100%;width:0%;transition:width 0.5s"></div>
          </div>
          <div id="prog-items" style="margin-top:12px;font-size:12px;max-height:200px;overflow-y:auto"></div>
        </div></div>
      </div>`;
    m.querySelector("#prog-min").onclick = () => {
      const body = m.querySelector("#prog-body");
      body.hidden = !body.hidden;
      m.querySelector("#prog-min").textContent = body.hidden ? "□" : "—";
    };
    m.querySelector("#prog-close").onclick = () => { m.hidden = true; };
    document.body.appendChild(m);
  }
  m.querySelector("#prog-title").textContent = title;
  m.querySelector("#prog-count").textContent = `0 / ${total}`;
  m.querySelector("#prog-bar").style.width = "0%";
  m.querySelector("#prog-items").innerHTML = "";
  m.hidden = false;
}

/* CDP batch item status -> user-facing hint (unsupported needs a DEV action,
   not a retry: add a publisher strategy file - see cdp_publishers/). */
const CDP_STATUS_HINT = {
  unsupported_publisher: "⏭ 出版商未收录, 已跳过(不存在通用CDP)。如需支持: 让 AI 解析该站 HTML, 按模板新增 cdp_publishers/<名称>.py 并实测集成",
  publisher_blocked: "⛔ 已人工标记为不可获取(connectors.cdp.unobtainable_domains), 批次不再尝试",
  verification_required: "⏳ 需要人机验证/注册墙: 请在 Chrome 窗口里处理, 然后重试本篇",
  no_pdf_link: "⚠️ 页面上没有 PDF 入口(可能需登录或另行付费) — 请在弹窗里判断",
  no_access: "🔒 机构无权限(页面只给 Purchase/Rent, 没有 PDF 入口) — 重试无用",
  delivery_rejected: "🚫 出版商拒绝投递(Elsevier CPE00002): 已重签一次仍被拒 — 不是缺插件, 也不是无权限, 稍后重试本篇",
  wrong_document: "🚫 下载到的是另一篇文章(出版商“文章不存在”页上的推荐文献), 已拦截未入库 — 请在 Chrome 里确认这篇还能不能拿到",
  site_unreachable: "🌐 浏览器没打开出版商站点(网络/DNS/超时, 落地页是 Chrome 错误页) — 重试或稍后再试, 不需要写插件",
  cancelled: "⏭ 已结束批次(未处理)",
  Human_verify: "⏳ 等待你在弹窗里确认",
  human_verify: "⏳ 等待你在弹窗里确认(超时会只跳过本篇)",
  skipped_by_user: "⏭ 已跳过(人工/已记录判定) — 已归入「不可获取-无权限/需付费」",
};

function updateProgressModal(done, total, items, current = null) {
  const m = document.getElementById("progress-modal");
  if (!m) return;
  m.querySelector("#prog-count").textContent =
    current ? `${done} / ${total}（正在处理 #${current}）`
            : `${done} / ${total}`;
  m.querySelector("#prog-bar").style.width =
    total > 0 ? `${Math.round(done / total * 100)}%` : "0%";
  const box = m.querySelector("#prog-items");
  if (items && Object.keys(items).length) {
    box.innerHTML = Object.entries(items).map(([pid, st]) => {
      const base = st.split(":")[0];
      const hint = CDP_STATUS_HINT[base];
      const icon = st === "converted" || st === "done" || st === "downloaded" ? "✅" :
                   base === "error" ? "❌" :
                   base === "skipped_by_user" || base === "unsupported_publisher" ||
                   base === "publisher_blocked" || base === "cancelled" ? "⏭" :
                   base === "no_pdf_link" || base === "no_access" ? "⚠️" :
                   base === "delivery_rejected" ? "🚫" :
                   base === "wrong_document" ? "🚫" :
                   base === "site_unreachable" ? "🌐" :
                   base === "converting" || base === "opening" ? "⏳" : "⏸";
      return `<div>${icon} #${pid} ${esc(hint || st)}</div>`;
    }).join("");
  }
}

function hideProgressModal() {
  const m = document.getElementById("progress-modal");
  if (m) m.hidden = true;
}

$("#bk-remove").addEventListener("click", async () => {
  const ids = [...state.checked];
  const delFiles = confirm(
    `移除 ${ids.length} 篇文献的数据库记录?\n\n` +
    `【同时删除受管库附件?】确定=删除 data/library 内副本(原文件永不触碰);取消=仅移除记录`);
  if (!confirm(`最终确认:移除 ${ids.length} 篇${delFiles ? "(含受管附件)" : "(仅记录)"}。继续?`)) return;
  const r = await api("/api/papers/delete-batch", {
    method: "POST",
    body: JSON.stringify({ paper_ids: ids, delete_managed: delFiles }),
  });
  const okN = r.results.filter((x) => !x.error).length;
  toast(`已移除 ${okN}/${ids.length}(受管附件删除=${delFiles};原文件未动)`);
  state.checked.clear();
  await loadStats(); await loadPapers(); loadGroups();
});

async function bulkGroup(action) {
  const gid = +$("#bk-group").value;
  if (!gid) { toast("请先在下拉框选择一个分组"); return; }
  const r = await api(`/api/groups/${gid}/papers`, {
    method: "POST",
    body: JSON.stringify({ paper_ids: [...state.checked], action }),
  });
  toast(`${action === "add" ? "加入" : "移出"}分组完成(${r.changed} 条变更)`);
  loadGroups();
}

$("#bk-group-add").addEventListener("click", () => bulkGroup("add"));
$("#bk-group-del").addEventListener("click", () => bulkGroup("remove"));

/* ---------------------------- groups panel ------------------------------ */

async function loadGroups() {
  try {
    const gs = await api("/api/groups");
    $("#groups").innerHTML = gs.length ? "" :
      `<div class="grp-row"><span style="color:#aaa">暂无分组</span></div>`;
    gs.forEach((g) => {
      const row = document.createElement("div");
      row.className = "grp-row" +
        (state.filter.groupId === g.id ? " active" : "");
      row.innerHTML = `
        <span class="gname" title="${esc(g.name)}${g.kind === "smart" ? " (智能)" : ""}">
          ${g.kind === "smart" ? '<span class="grp-smart">智能</span>' : ""}${esc(g.name)}</span>
        <span><b class="count">${g.count}</b>
        <button data-rn="${g.id}" title="重命名">✎</button>
        <button data-dl="${g.id}" title="删除分组(仅解绑,不删文献)">✕</button></span>`;
      row.querySelector(".gname").addEventListener("click", () => {
        if (state.filter.groupId === g.id) {
          state.filter.groupId = null;          // click again = clear filter
        } else {
          state.filter.groupId = g.id;
        }
        state.filter.group = "groups";
        $("#list-title").textContent = `分组:${g.name}`;
        document.querySelectorAll("[data-group]").forEach((n) =>
          n.classList.remove("active"));
        loadPapers(); loadGroups();
      });
      row.querySelector("[data-rn]").addEventListener("click", async () => {
        const name = prompt("分组重命名:", g.name);
        if (!name || name === g.name) return;
        await api(`/api/groups/${g.id}`, { method: "PATCH",
          body: JSON.stringify({ name }) });
        loadGroups();
      });
      row.querySelector("[data-dl]").addEventListener("click", async () => {
        if (!confirm(`删除分组「${g.name}」?(仅解绑,文献不受影响)`)) return;
        await api(`/api/groups/${g.id}`, { method: "DELETE" });
        if (state.filter.groupId === g.id) {
          state.filter.groupId = null; loadPapers();
        }
        loadGroups();
      });
      $("#groups").appendChild(row);
    });
    // bulkbar dropdown stays in sync
    const sel = $("#bk-group");
    const cur = sel.value;
    sel.innerHTML = '<option value="">— 选择分组 —</option>' +
      gs.filter((g) => g.kind === "manual")
        .map((g) => `<option value="${g.id}">${esc(g.name)}</option>`).join("");
    if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;
  } catch (e) { /* sidebar best-effort */ }
}

$("#grp-new").addEventListener("click", async () => {
  const name = prompt("新建手动分组名称:");
  if (!name) return;
  const r = await api("/api/groups", { method: "POST",
    body: JSON.stringify({ name, kind: "manual" }) });
  toast(`分组已创建:${name}(勾选文献后用操作条加入)`);
  loadGroups();
});

$("#grp-new-smart").addEventListener("click", async () => {
  const by = prompt("智能分组规则类型:\nyear(按年份) / journal(按期刊名) / tag(按标签) / has_pdf(true|false) / has_md(true|false)", "year");
  if (!by) return;
  let value = null;
  if (["year", "journal", "tag"].includes(by)) {
    value = prompt(`规则值(${by === "year" ? "如 2023" : by === "tag" ? "如 open access" : "期刊全名"}):`);
    if (!value) return;
    if (by === "year") value = +value;
  } else {
    value = prompt("值(true/false):", "true") === "false" ? false : true;
  }
  const name = prompt("智能分组名称:", `${by}=${value}`);
  if (!name) return;
  const r = await api("/api/groups", { method: "POST",
    body: JSON.stringify({ name, kind: "smart",
      criteria: { by, value } }) });
  toast(`智能分组已创建:${name}`);
  loadGroups();
});

/* --------------------------- PDF upload import --------------------------- */

$("#btn-import-pdf").addEventListener("click", () => {
  const inp = document.createElement("input");
  inp.type = "file";
  inp.multiple = true;
  inp.accept = ".pdf";
  inp.addEventListener("change", async () => {
    if (!inp.files.length) return;
    const fd = new FormData();
    [...inp.files].forEach((f) => fd.append("files", f, f.name));
    const res = await fetch("/api/import/pdf?enrich=true", {
      method: "POST", body: fd });
    const j = await res.json().catch(() => ({}));
    if (!res.ok) { toast("导入失败: " + (j.detail || res.status), true); return; }
    const ok = j.results.filter((r) => r.status === "imported");
    const dup = j.results.filter((r) => r.status === "duplicate_skipped");
    toast(`PDF 导入:成功 ${ok.length},重复跳过 ${dup.length}` +
          (ok.length ? `(${ok.map((r) => r.folder).slice(0, 3).join("、")}${ok.length > 3 ? "…" : ""})` : ""));
    if (ok.length && confirm(`成功导入 ${ok.length} 篇。立即转 MD(MinerU,每篇约 1-3 分钟)?`)) {
      for (const r of ok) {
        toast(`转MD中:${r.folder.slice(0, 40)}…`);
        try { await api(`/api/convert/${r.paper_id}`, { method: "POST" }); }
        catch (e) { toast(`转MD失败 ${r.folder.slice(0, 30)}: ${e.message}`, true); }
      }
      toast("导入后的转MD流程结束");
    }
    await loadStats(); await loadPapers();
  });
  inp.click();
});

function basename(folder) {
  return String(folder ?? "").split("/").pop();
}

/* ----------------------------- detail pane ----------------------------- */

const FIELD_LABELS = {
  title: "标题", authors: "作者", year: "年份", journal: "期刊",
  volume: "卷", issue: "期", pages: "页码", doi: "DOI", keywords: "关键词",
  notes: "笔记",
};

async function selectPaper(id) {
  state.selectedId = id;
  $$("#papers tbody tr").forEach((tr) =>
    tr.classList.toggle("selected", +tr.dataset.id === id));
  const d = await api(`/api/papers/${id}`);
  const prov = Object.fromEntries(d.provenance.map(
    (p) => [p.field, `${p.source} (${(+p.confidence).toFixed(2)})`]));

  const inputs = ["title", "year", "journal", "volume", "issue", "pages", "doi"]
    .map((f) => `
      <label>${FIELD_LABELS[f]}</label>
      <input id="f-${f}" value="${esc(d[f] ?? "")}">`).join("") + `
      <label>${FIELD_LABELS.authors}</label>
      <input id="f-authors" value="${esc((d.authors || []).join("; "))}">
      <label>${FIELD_LABELS.keywords}</label>
      <input id="f-keywords" value="${esc((d.keywords || []).join(", "))}">
      <label>${FIELD_LABELS.notes}</label>
      <textarea id="f-notes" rows="2">${esc(d.notes || "")}</textarea>
      <label>标签</label>
      <div class="tagsline">${
        (d.tags || []).map((t) =>
          `<span class="chip">${esc(t)} <a href="#" data-deltag="${esc(t)}">✕</a></span>`).join(" ")
        || "<span style='color:#aaa;font-size:12px'>无</span>"}
      </div>`;

  const pdfFile = (d.files || []).find((f) => f.kind === "pdf");
  const mdFile = (d.files || []).find((f) => f.kind === "md");
  const imgCount = (d.files || []).filter((f) => f.kind === "image").length;

  $("#detail").className = "detail";
  $("#detail").innerHTML = `
    <h2>${esc(d.title || d.folder)}</h2>
    <div class="actions">
      <button id="b-pdf" ${d.pdf_status !== "available" ? "disabled" : ""}>打开PDF</button>
      <button id="b-md">预览MD</button>
      <button id="b-save">保存修改</button>
      <button id="b-enrich">补全元数据</button>
      <button id="b-enrich-smart" title="智能补齐:Elsevier按标题搜索,未命中则读MD用DeepSeek识别">智能补齐</button>
      <button id="b-cite-bib">引用 BibTeX</button>
      <button id="b-cite-gbt">引用 GB/T 7714</button>
      <button id="b-convert">转MD (MinerU)</button>
      <button id="b-download">下载PDF (CDP)</button>
      <button id="b-delrow" title="仅删数据库记录,不动磁盘文件">移出库</button>
    </div>
    <div class="meta-grid">${inputs}</div>
    <div class="prov">字段来源: ${
      Object.keys(FIELD_LABELS).filter((f) => prov[f])
        .map((f) => `${FIELD_LABELS[f]}=<b>${prov[f]}</b>`).join(" · ") || "—"}</div>
    <div class="pathline">PDF: ${esc(pdfFile?.path || "—")}</div>
    <div class="pathline">MD: ${esc(mdFile?.path || "—")} · images×${imgCount}</div>
    <div style="margin-top:10px"><b>摘要</b>
      <div class="abstract">${esc(d.abstract || "(暂无)")}</div>
    </div>
    <div id="aiview">
      <div class="mdtoolbar"><span>AI 助手(模型与调用记录见顶栏知识库问答说明)</span></div>
      <div class="actions">
        <button id="b-ai-sum">AI 摘要</button>
        <button id="b-ai-key">研究要点</button>
        <button id="b-ai-tags">标签建议</button>
        <button id="b-sim">相似文献 Top5</button>
      </div>
      <div class="modal-search" style="padding:6px 0">
        <input id="ai-question" type="search" placeholder="就这篇文献提问…">
        <button id="b-ai-ask">问这篇</button>
      </div>
      <div id="ai-result" class="abstract" hidden></div>
    </div>
    <div id="mdview">
      <div class="mdtoolbar"><span>Markdown 预览(服务端安全渲染)</span>
        <button id="b-mdreload" hidden>刷新</button></div>
      <div id="mdbody" class="mdcontent" style="display:none"></div>
    </div>`;

  $("#b-pdf")?.addEventListener("click", () =>
    window.open(`/api/papers/${id}/pdf`, "_blank"));
  $("#b-md").addEventListener("click", () => loadMd(id));
  $("#b-save").addEventListener("click", () => savePaper(id));
  $("#b-enrich").addEventListener("click", () => enrich(id));
  $("#b-enrich-smart").addEventListener("click", () => smartEnrich(id));
  $("#b-cite-bib").addEventListener("click", () => showCitation(id, "bibtex"));
  $("#b-cite-gbt").addEventListener("click", () => showCitation(id, "gbt7714"));
  $("#b-ai-sum").addEventListener("click", () => runAi(id, "summarize"));
  $("#b-ai-key").addEventListener("click", () => runAi(id, "keypoints"));
  $("#b-ai-tags").addEventListener("click", () => suggestTags(id));
  $("#b-sim").addEventListener("click", () => showSimilar(id));
  $("#b-ai-ask").addEventListener("click", () => {
    const q = $("#ai-question").value.trim();
    if (!q) { toast("请先输入问题"); return; }
    runAi(id, "ask", q);
  });
  $("#ai-question").addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("#b-ai-ask").click();
  });
  $("#b-convert").addEventListener("click", () => convert(id));
  $("#b-download").addEventListener("click", async () => {
    if (!confirm("通过 CDP 下载这篇的 PDF?\n\n打开可见 Chrome 窗口访问出版商页面;首次进入其域名会弹窗,请完成人机验证(如有)后确认。")) return;
    startCdpBatch([id]);
  });
  $("#b-delrow").addEventListener("click", async () => {
    if (!confirm("只删除数据库记录,磁盘文件保持原样。继续?")) return;
    await api(`/api/papers/${id}`, { method: "DELETE" });
    toast("已移出库(文件未动)");
    // 单篇删除与批量移除保持一致:同步刷新统计、列表与分组计数
    await loadStats(); await loadPapers(); loadGroups();
    $("#detail").innerHTML = "← 在列表中选择一篇文献";
  });
  $$("[data-deltag]").forEach((a) => a.addEventListener("click", async (e) => {
    e.preventDefault();
    await api(`/api/papers/${id}/tags?name=${encodeURIComponent(a.dataset.deltag)}`,
      { method: "DELETE" });
    selectPaper(id); loadStats();
  }));
}

async function loadMd(id) {
  const d = await api(`/api/papers/${id}/markdown`);
  const body = $("#mdbody");
  body.style.display = "block";
  body.innerHTML = d.html;  // sanitized server-side (whitelist + relative images only)
}

async function showCitation(id, format) {
  try {
    const r = await api(`/api/papers/${id}/cite?format=${format}`);
    const label = format === "bibtex" ? "BibTeX" : "GB/T 7714";
    const ok = await new Promise((res) => {
      const w = window.open("", "_blank", "width=640,height=320");
      if (!w) { res(false); return; }
      w.document.write(
        `<title>引用 ${label}</title><pre style="white-space:pre-wrap;font:13px/1.5 Consolas,monospace;padding:12px">${r.text.replace(/</g, "&lt;")}</pre>`);
      w.document.close();
      res(true);
    });
    if (ok && navigator.clipboard) {
      navigator.clipboard.writeText(r.text).then(
        () => toast(`${label} 已复制到剪贴板`),
        () => toast(`${label} 已在新窗口显示`));
    } else if (!ok) {
      window.prompt(`${label}(复制使用)`, r.text);
    }
  } catch (e) {
    toast("引用生成失败: " + e.message, true);
  }
}

/* ------------------------------- AI helpers ------------------------------ */

async function runAi(id, kind, question) {
  const box = $("#ai-result");
  box.hidden = false;
  box.textContent = "AI 处理中…(调用将记入 ai_runs / api_usage)";
  try {
    const r = (kind === "ask")
      ? await api(`/api/ai/${id}/ask`, { method: "POST",
          body: JSON.stringify({ question }) })
      : await api(`/api/ai/${id}/${kind}`, { method: "POST" });
    box.textContent = r.content || JSON.stringify(r);
    if (kind === "ask" && Array.isArray(r.snippets) && r.snippets.length) {
      const sec = document.createElement("div");
      sec.className = "prov";
      sec.innerHTML = "<b>引用片段(本地检索自本文):</b><br>" +
        r.snippets.map((s) => "· " + esc(s.replace(/\s+/g, " ").slice(0, 120))).join("<br>");
      box.appendChild(sec);
    }
    toast(`AI 完成(模型 ${r.model},已记账)`);
  } catch (e) {
    box.hidden = true;
    toast(friendlyApiError(e, "AI"), true);
  }
}

async function showSimilar(id) {
  const box = $("#ai-result");
  box.hidden = false;
  box.textContent = "计算相似文献中…";
  try {
    const r = await api(`/api/papers/${id}/similar?top=5`);
    if (!r.items.length) {
      box.textContent = "无相似文献(特征均无重叠)";
      return;
    }
    box.textContent = "";
    const head = document.createElement("div");
    head.innerHTML = `<b>Top ${r.items.length} 相似文献</b> <span class="prov">${esc(r.method)}</span>`;
    box.appendChild(head);
    r.items.forEach((it) => {
      const row = document.createElement("div");
      row.className = "rv-field";
      row.style.cursor = "pointer";
      row.innerHTML = `<span class="chip">相似度 ${it.score}</span>
        <span class="fval"><b>${esc((it.title || "").slice(0, 70))}</b>
        <span class="rv-folder">${it.year ?? "?"} · ${esc(it.journal || "")} · ${esc(it.folder)}</span></span>`;
      row.addEventListener("click", () => selectPaper(it.paper_id));
      box.appendChild(row);
    });
  } catch (e) {
    box.hidden = true;
    toast(friendlyApiError(e, "相似文献"), true);
  }
}

async function suggestTags(id) {
  const box = $("#ai-result");
  box.hidden = false;
  box.textContent = "生成标签建议中…";
  try {
    const r = await api(`/api/ai/${id}/tags`, { method: "POST" });
    const wrap = document.createElement("div");
    r.tags.forEach((t) => {
      const b = document.createElement("button");
      b.textContent = "+" + t;
      b.style.margin = "2px";
      b.addEventListener("click", async () => {
        try {
          await api(`/api/papers/${id}/tags`, { method: "POST",
            body: JSON.stringify({ name: t }) });
          b.disabled = true;
          toast(`已添加标签:${t}`);
        } catch (e) { toast("添加失败: " + e.message, true); }
      });
      wrap.appendChild(b);
    });
    box.textContent = "建议标签(点击应用):";
    box.appendChild(wrap);
  } catch (e) {
    box.hidden = true;
    toast(friendlyApiError(e, "AI 标签"), true);
  }
}

/* --------------------------- knowledge-base QA --------------------------- */

$("#btn-kb").addEventListener("click", async () => {
  $("#kb-modal").hidden = false;
  try {
    const s = await api("/api/ai/status");
    $("#kb-note").textContent = s.configured
      ? `模型 ${s.model} @ ${s.provider_host} · 提示词版本 ${s.prompt_version} · 历史调用 ${s.stats.runs} 次(失败 ${s.stats.errors}) · ${s.note}`
      : s.note;
  } catch (e) {
    $("#kb-note").textContent = "";
    toast(friendlyApiError(e, "AI 状态"), true);
  }
});

$("#btn-kb-close").addEventListener("click", () => {
  $("#kb-modal").hidden = true;
});

$("#kb-ask").addEventListener("click", kbAsk);
$("#kb-question").addEventListener("keydown", (e) => {
  if (e.key === "Enter") kbAsk();
});

async function kbAsk() {
  const q = $("#kb-question").value.trim();
  if (!q) return;
  const answer = $("#kb-answer");
  answer.innerHTML = "<i>检索知识库并生成回答中…</i>";
  try {
    const r = await api("/api/ai/kb/ask", { method: "POST",
      body: JSON.stringify({ question: q }) });
    if (r.status === "no_sources") {
      answer.innerHTML = `<b>${esc(r.detail)}</b>`;
      return;
    }
    const srcs = (r.sources || []).map((s) =>
      `<li>${esc(s.title)} <span class="rv-folder">${esc(s.folder)}</span></li>`).join("");
    answer.innerHTML = `${esc(r.content).replace(/\n/g, "<br>")}
      <hr><b>检索命中来源(FTS top-${r.sources.length}):</b><ul>${srcs}</ul>`;
  } catch (e) {
    answer.innerHTML = "";
    toast(friendlyApiError(e, "知识库问答"), true);
  }
}

async function savePaper(id) {
  const val = (f) => $(f).value.trim();
  const body = {
    title: val("#f-title"), year: val("#f-year"), journal: val("#f-journal"),
    volume: val("#f-volume"), issue: val("#f-issue"), pages: val("#f-pages"),
    doi: val("#f-doi"),
    authors: val("#f-authors").split(";").map((s) => s.trim()).filter(Boolean),
    keywords: val("#f-keywords").split(",").map((s) => s.trim()).filter(Boolean),
    notes: val("#f-notes"),
  };
  const r = await api(`/api/papers/${id}`, {
    method: "PATCH", body: JSON.stringify(body) });
  toast("已保存(标记为 manual,置信度1.0,不会被自动来源覆盖): " +
    (Object.keys(r.changed).join(", ") || "无变化"));
  await loadStats(); await loadPapers();
}

async function enrich(id) {
  toast("正在通过 Crossref / OpenAlex 补全…");
  const res = await api(`/api/enrich/${id}`, { method: "POST" });
  toast("补全结果: " + JSON.stringify(res));
  await selectPaper(id); loadStats(); loadPapers();
}

async function smartEnrich(id) {
  toast("智能补齐中: 先查 Elsevier, 未命中则读 MD 用 DeepSeek 识别…");
  try {
    const res = await api(`/api/enrich/smart/${id}`, { method: "POST" });
    const a = res.elsevier || {}, b = res.deepseek || {};
    const parts = [];
    if (a.hit) parts.push("Elsevier命中:" + (a.filled.join(",") || "无新字段"));
    else parts.push("Elsevier未命中");
    if (b.error) parts.push("DeepSeek:" + b.error);
    else if (b.filled && b.filled.length) parts.push("DeepSeek补:" + b.filled.join(","));
    else parts.push("DeepSeek无新字段");
    toast("智能补齐: " + parts.join(" | ") +
          (res.remaining && res.remaining.length ? " | 仍缺:" + res.remaining.join(",") : " | 全部齐全"));
    await selectPaper(id); loadStats(); loadPapers();
  } catch (e) {
    toast("智能补齐失败: " + e.message, true);
  }
}

async function convert(id) {
  try {
    const r = await api(`/api/convert/${id}`, { method: "POST" });
    toast("MinerU: " + JSON.stringify(r));
  } catch (e) {
    toast("转MD不可用: " + e.message, true);
    loadJobs();
  }
}

async function download(id) {
  try {
    const r = await api(`/api/download/${id}`, { method: "POST" });
    toast("下载: " + JSON.stringify(r));
  } catch (e) {
    toast("下载不可用: " + e.message, true);
    loadJobs();
  }
}

async function loadJobs() {
  try {
    const jobs = await api("/api/jobs?limit=8");
    $("#jobs").innerHTML = jobs.length
      ? jobs.map((j) => `<div>#${j.id} ${esc(j.kind)} → <b>${esc(j.status)}</b></div>`).join("")
      : "<div style='color:#aaa'>暂无任务</div>";
  } catch { /* sidebar only */ }
}

/* ------------------------------- events -------------------------------- */

function bindNav() {
  $$(".nav-group").forEach((el) => {
    el.onclick = () => {
      const g = el.dataset.group;
      if (g === "all" || g === "nopdf" || g === "nomd" || g === "year" || g === "tags" || g === "jobs")
        return;
      if (el.dataset.year) {
        state.filter = { group: "year", year: +el.dataset.year, tag: null,
                         nopdf: false, nomd: false };
        $("#list-title").textContent = `${el.dataset.year} 年`;
      } else if (el.dataset.tag) {
        state.filter = { group: "tags", year: null, tag: el.dataset.tag,
                         nopdf: false, nomd: false };
        $("#list-title").textContent = `标签: ${el.dataset.tag}`;
      }
      $$(".nav-group").forEach((n) => n.classList.remove("active"));
      el.classList.add("active");
      loadPapers();
    };
  });
}

$("#btn-search").addEventListener("click", () => {
  state.query = $("#search").value.trim();
  loadPapers();
});
$("#search").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { state.query = e.target.value.trim(); loadPapers(); }
});
$("#btn-clear").addEventListener("click", () => {
  $("#search").value = ""; state.query = ""; loadPapers();
});
$("#sort").addEventListener("change", (e) => {
  state.sort = e.target.value; loadPapers();
});
document.querySelector('[data-group="all"]').addEventListener("click", () => {
  state.filter = { group: "all", year: null, tag: null, nopdf: false, nomd: false };
  $("#list-title").textContent = "全部文献";
  loadPapers();
});
document.querySelector('[data-group="nopdf"]').addEventListener("click", () => {
  state.filter = { group: "nopdf", year: null, tag: null, nopdf: true, nomd: false };
  $("#list-title").textContent = "无 PDF";
  loadPapers();
});
document.querySelector('[data-group="nomd"]').addEventListener("click", () => {
  state.filter = { group: "nomd", year: null, tag: null, nopdf: false, nomd: true };
  $("#list-title").textContent = "无 MD";
  loadPapers();
});
$("#btn-import").addEventListener("click", async () => {
  const root = prompt("输入要扫描的文献根目录(非破坏性,只读扫描,支持多层嵌套):\n例如 D:\\papers\\my-library", "");
  if (!root) return;
  try {
    const r = await api("/api/import", {
      method: "POST",
      body: JSON.stringify({ root, enrich: true }),
    });
    const p = r.papers || [];
    toast(`导入完成: ${p.length} 篇; 新文件 ${p.reduce((a, x) => a + (x.files_new || 0), 0)} 个; ` +
          `错误 ${r.errors.length} 个`);
    await loadStats(); await loadPapers();
  } catch (e) {
    toast("导入失败: " + e.message, true);
  }
});

/* ------------------------- Elsevier online search ----------------------- */

const esState = { query: "", start: 0, entries: [] };

$("#btn-elsevier").addEventListener("click", () => {
  $("#elsevier-modal").hidden = false;
  $("#es-note").textContent =
    "配额提醒:Elsevier 免费 2000 次/周,仅此人工搜索入口使用,不参与批量补全。";
});

$("#btn-es-close").addEventListener("click", () => {
  $("#elsevier-modal").hidden = true;
});

$("#es-search").addEventListener("click", () => {
  esState.query = $("#es-query").value.trim();
  esState.start = 0;
  $("#es-results").innerHTML = "";
  $("#es-note").textContent = "";
  if (esState.query) esSearch(false);
});

$("#es-query").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("#es-search").click();
});

$("#es-more").addEventListener("click", () => esSearch(true));

async function esSearch(append) {
  $("#es-note").textContent = "搜索中…";
  try {
    const r = await api("/api/search/external", {
      method: "POST",
      body: JSON.stringify({ query: esState.query, start: esState.start, count: 10 }),
    });
    esState.entries = append ? esState.entries.concat(r.entries) : r.entries;
    esState.start += r.entries.length;
    $("#es-note").textContent = `共 ${r.total} 条,已加载 ${esState.entries.length} 条`;
    renderEsResults();
  } catch (e) {
    $("#es-note").textContent = "";
    toast(friendlyApiError(e, "Scopus 搜索不可用"), true);
  }
}

function renderEsResults() {
  const box = $("#es-results");
  box.innerHTML = esState.entries.map((e, i) => `
    <label class="es-item">
      <div><input type="checkbox" data-idx="${i}" checked>
        <span class="t">${esc(e.title || "(无标题)")}</span></div>
      <div class="m">${esc(e.journal || "")} ${e.year ?? ""} · 引用 ${e.citedby ?? 0}
        ${e.doi ? "· " + esc(e.doi) : ""}</div>
    </label>`).join("") + `
    <div style="margin-top:10px;padding:8px;border-top:1px solid var(--line)">
      <b>入库后操作:</b>
      <select id="es-target-group" style="margin-left:8px;padding:4px">
        <option value="">(不分组)</option>
      </select>
      <span style="font-size:11px;color:var(--sub)">入库文献将自动加入所选分组;
        搜索结果同时保存为"在线检索"分组</span>
    </div>`;
  $("#es-more").hidden = esState.entries.length < 10;
  $("#es-import").disabled = esState.entries.length === 0;
  box.querySelectorAll("input[type=checkbox]").forEach((cb) =>
    cb.addEventListener("change", refreshImportBtn));
  refreshImportBtn();
  // populate group dropdown
  loadGroups().then(() => {
    const sel = $("#es-target-group");
    if (sel) {
      api("/api/groups?kind=manual").then(gs => {
        sel.innerHTML = '<option value="">(不分组)</option>' +
          gs.map(g => `<option value="${g.id}">${esc(g.name)}</option>`).join("");
      }).catch(() => {});
    }
  });
}

function refreshImportBtn() {
  const n = $$("#es-results input[type=checkbox]:checked").length;
  $("#es-import").textContent = n ? `入库所选 (${n})` : "入库所选";
  $("#es-import").disabled = n === 0;
}

$("#es-import").addEventListener("click", async () => {
  const picked = [...$$("#es-results input[type=checkbox]:checked")]
    .map((cb) => esState.entries[+cb.dataset.idx]);
  if (!picked.length) return;
  $("#es-import").disabled = true;
  try {
    const r = await api("/api/import/elsevier", {
      method: "POST",
      body: JSON.stringify({ entries: picked, fetch_abstract: true }),
    });
    toast(`入库 ${r.imported.length} 篇; 跳过 ${r.skipped.length} 篇; 摘要错误 ${r.errors.length}`);
    // phase-7b: add imported papers to target group if selected
    const targetGid = $("#es-target-group")?.value;
    if (targetGid && r.imported.length) {
      const dois = r.imported.map(x => x.doi).filter(Boolean);
      if (dois.length) {
        await api("/api/search-group/0/move", {
          method: "POST",
          body: JSON.stringify({ target_group_id: +targetGid, dois,
                                 move: false })
        });
        toast(`已将 ${dois.length} 篇加入分组`);
      }
    }
    $("#elsevier-modal").hidden = true;
    await loadStats(); await loadPapers(); loadGroups();
  } catch (e) {
    toast("入库失败: " + e.message, true);
  }
});

/* --------------------------- review confirm flow ------------------------ */

const FIELD_NAMES = {
  title: "标题", authors: "作者", year: "年份", journal: "期刊",
  volume: "卷", issue: "期", pages: "页码", doi: "DOI", keywords: "关键词",
  abstract: "摘要",
};

$("#btn-review").addEventListener("click", () => {
  $("#review-modal").hidden = false;
  loadReviewQueue();
});

$("#btn-rv-close").addEventListener("click", () => {
  $("#review-modal").hidden = true;
});

/* --------------------------- duplicate handling ------------------------- */

$("#btn-dups").addEventListener("click", () => {
  $("#dups-modal").hidden = false;
  loadDupPairs();
});

$("#btn-dp-close").addEventListener("click", () => {
  $("#dups-modal").hidden = true;
});

function dpHead(p) {
  return `${esc((p.title || "(无标题)").slice(0, 70))}<br>` +
    `<span class="rv-folder">${esc(p.folder)} · ${p.year ?? "?"} · ` +
    `${p.doi ? esc(p.doi) : "无DOI"}</span>`;
}

async function loadDupPairs() {
  const note = $("#dp-note"), box = $("#dp-items");
  note.textContent = "加载疑似重复对…";
  box.innerHTML = "";
  try {
    const [pairs, files, versions, merges] = await Promise.all([
      api("/api/duplicates/papers?min_score=0.65&limit=200"),
      api("/api/duplicates/files?limit=100"),
      api("/api/duplicates/versions"),
      api("/api/merges?limit=20"),
    ]);
    note.textContent =
      `疑似同文 ${pairs.count} 对(同DOI对已给保留建议,可一键批量);"保留"=数据库合并,不动磁盘,可撤销;` +
      `同哈希组 ${files.count};版本差异 ${versions.count} 篇。`;
    // ---- batch actions ----
    const bar = document.createElement("div");
    bar.className = "rv-actions";
    const mkBtn = (label, fn, title) => {
      const b = document.createElement("button");
      b.textContent = label; b.title = title || "";
      b.addEventListener("click", fn);
      bar.appendChild(b);
    };
    mkBtn("按建议批量合并(仅同DOI对)", async (e) => {
      if (!confirm("将按建议批量合并所有同DOI疑似对(可逐条撤销)。继续?")) return;
      e.target.disabled = true;
      try {
        const r = await api("/api/duplicates/auto-merge", { method: "POST" });
        toast(`批量合并完成: ${r.merged} 对(非同DOI跳过 ${r.skipped_non_doi});错误 ${r.errors.length}`);
        loadDupPairs(); await loadStats(); await loadPapers();
      } catch (err) { toast("批量合并失败: " + err.message, true); e.target.disabled = false; }
    }, "仅处理 same_doi 对;每对走既有合并语义并写入 merge_log");
    mkBtn("同哈希:自动标记副本", async (e) => {
      if (!confirm("每组保留一个规范文件,其余标记 duplicate(纯记账,不删文件,可回滚)。继续?")) return;
      e.target.disabled = true;
      try {
        const r = await api("/api/duplicates/files/auto-mark", { method: "POST" });
        toast(`已标记 ${r.files_marked} 个副本文件(保留 ${r.files_kept_indexed} 组规范文件)`);
        loadDupPairs();
      } catch (err) { toast("自动标记失败: " + err.message, true); e.target.disabled = false; }
    });
    mkBtn("回滚全部副本标记", async () => {
      if (!confirm("将所有 duplicate 状态恢复为 indexed。继续?")) return;
      try {
        const r = await api("/api/duplicates/files/rollback", { method: "POST" });
        toast(`已恢复 ${r.files_restored} 个文件状态`);
        loadDupPairs();
      } catch (err) { toast("回滚失败: " + err.message, true); }
    });
    box.appendChild(bar);

    // ---- suspected pairs with suggestions ----
    pairs.items.forEach((it) => {
      const el = document.createElement("div");
      el.className = "rv-item";
      const sug = it.suggestion;
      const sugHtml = sug
        ? `<div class="rv-field"><span class="chip" title="${esc(sug.reasons.join(";"))}">建议保留:${sug.keep === "a" ? "上" : "下"}(${esc(sug.reasons.join(";"))})</span></div>`
        : "";
      el.innerHTML = `
        <div class="rv-field"><span class="fmeta">相似度 ${it.score}${it.same_doi ? " · 同DOI" : ""}</span></div>
        ${sugHtml}
        <div class="rv-field"><div class="fval">${dpHead(it.a)}</div>
          <button data-keep="a" ${sug && sug.keep === "a" ? 'style="border-color:var(--accent)"' : ""}>保留此篇</button></div>
        <div class="rv-field"><div class="fval">${dpHead(it.b)}</div>
          <button data-keep="b" ${sug && sug.keep === "b" ? 'style="border-color:var(--accent)"' : ""}>保留此篇</button></div>`;
      el.querySelectorAll("button[data-keep]").forEach((b) => b.addEventListener("click", async () => {
        const keep = b.dataset.keep === "a" ? it.a : it.b;
        const drop = b.dataset.keep === "a" ? it.b : it.a;
        if (!confirm(`确认保留「${(keep.title || "").slice(0, 50)}」并合并另一篇?\n(仅数据库合并,文件不动,可撤销)`)) return;
        b.disabled = true;
        try {
          const r = await api(`/api/merge/${keep.id}/${drop.id}`, { method: "POST" });
          toast(`合并完成:并入文件 ${r.files_moved} 个(同哈希跳过 ${r.files_skipped_same_sha}),补字段 ${r.fields_filled.length} 个(merge_log#${r.merge_log_id},可撤销)`);
          el.remove();
          await loadStats(); await loadPapers();
        } catch (e) {
          toast("合并失败: " + e.message, true);
          b.disabled = false;
        }
      }));
      box.appendChild(el);
    });

    // ---- version conflicts ----
    if (versions.count) {
      const vh = document.createElement("div");
      vh.className = "rv-item";
      vh.innerHTML = `<div class="rv-title">同文献不同版本(${versions.count} 篇,建议正本已标 ★;可在下方同哈希/文件级标记副本)</div>`;
      versions.items.slice(0, 20).forEach((v) => {
        const row = document.createElement("div");
        row.className = "rv-field";
        row.innerHTML = `<span class="fval"><b>${esc((v.title || v.folder).slice(0, 60))}</b><br>` +
          v.versions.map((x) =>
            `${x.suggested_primary ? "★" : "·"} ${esc(x.rel_path)} (${(x.size / 1e6).toFixed(1)}MB, ${x.sha256})`
          ).join("<br>") + `</span>`;
        vh.appendChild(row);
      });
      box.appendChild(vh);
    }

    // ---- recent merges with undo ----
    if (merges.length) {
      const mh = document.createElement("div");
      mh.className = "rv-item";
      mh.innerHTML = `<div class="rv-title">最近合并(可撤销)</div>`;
      merges.forEach((mg) => {
        const row = document.createElement("div");
        row.className = "rv-field";
        row.innerHTML = `<span class="fval">#${mg.id} 保留 ${esc(mg.kept_folder.slice(0, 45))} ← 并入 ${esc(mg.dropped_folder.slice(0, 45))} ${mg.undone ? "<b>[已撤销]</b>" : ""}</span>`;
        if (!mg.undone) {
          const b = document.createElement("button");
          b.textContent = "撤销";
          b.addEventListener("click", async () => {
            if (!confirm(`撤销合并 #${mg.id},恢复「${mg.dropped_folder.slice(0, 40)}」为独立文献?`)) return;
            try {
              const r = await api(`/api/merge/undo/${mg.id}`, { method: "POST" });
              toast(`已恢复独立文献:${r.restored_folder.slice(0, 50)}(新 id ${r.restored_paper_id})`);
              loadDupPairs(); await loadStats(); await loadPapers();
            } catch (e) { toast("撤销失败: " + e.message, true); }
          });
          row.appendChild(b);
        }
        mh.appendChild(row);
      });
      box.appendChild(mh);
    }

    const fh = document.createElement("div");
    fh.className = "rv-item";
    fh.innerHTML = `<div class="rv-title">同哈希文件组(字节级相同,前 ${Math.min(files.count, 100)} 组)</div>`;
    files.items.slice(0, 30).forEach((g) => {
      const row = document.createElement("div");
      row.className = "rv-field";
      row.innerHTML = `<span class="fmeta">${(g.size / 1e6).toFixed(1)}MB ×${g.files.length}</span>
        <span class="fval">${g.files.slice(0, 3).map((f) =>
          esc(`${f.folder}/${f.rel_path}`)).join("<br>")}${g.files.length > 3 ? "<br>…" : ""}</span>`;
      g.files.forEach((f) => {
        const b = document.createElement("button");
        b.textContent = f.status === "duplicate" ? `✓已标副本#${f.id}` : `标副本#${f.id}`;
        if (f.status === "duplicate") b.style.borderColor = "var(--accent)";
        b.addEventListener("click", async () => {
          const next = f.status === "duplicate" ? "indexed" : "duplicate";
          try {
            await api(`/api/files/${f.id}/status`, { method: "POST",
              body: JSON.stringify({ status: next }) });
            f.status = next;
            b.textContent = next === "duplicate" ? `✓已标副本#${f.id}` : `标副本#${f.id}`;
            b.style.borderColor = next === "duplicate" ? "var(--accent)" : "";
          } catch (e) { toast("标记失败: " + e.message, true); }
        });
        row.appendChild(b);
      });
      fh.appendChild(row);
    });
    box.appendChild(fh);
  } catch (e) {
    note.textContent = "";
    toast(friendlyApiError(e, "重复数据加载失败"), true);
  }
}

async function loadReviewUsage() {
  try {
    const u = await api("/api/usage");
    const parts = Object.entries(u.usage).map(([k, v]) => `${k} ${v} 次`);
    $("#rv-note").dataset.usage =
      `API 用量:${parts.join(" · ") || "0"} | Elsevier 配额 ${u.elsevier.weekly_quota} 次/周` +
      `(${u.elsevier.policy})`;
  } catch { /* note only */ }
}

async function loadReviewQueue() {
  $("#rv-note").textContent = "加载中…";
  $("#rv-items").innerHTML = "";
  await loadReviewUsage();
  try {
    const q = await api("/api/review/queue?max_conf=0.75&limit=100");
    $("#rv-note").textContent =
      `${$("#rv-note").dataset.usage || ""}\n` +
      `待确认 ${q.count} 项(置信度<0.75 或字段缺失;仅显示前 100)。` +
      `操作: ✓确认=采纳当前值 · ✎修改=填新值 · ✗拒绝=清空该字段;` +
      `"在线补全此篇"=按需触发 Crossref/OpenAlex(逐次记账)。` +
      `所有决定以 manual(1.0) 留痕,永不被自动来源覆盖。`;
    // ---- phase-4 batch actions ----
    const bar = document.createElement("div");
    bar.className = "rv-actions";
    const mkBtn = (label, fn, title) => {
      const b = document.createElement("button");
      b.textContent = label; b.title = title || "";
      b.addEventListener("click", fn);
      bar.appendChild(b);
    };
    mkBtn("整篇确认本页全部", async (e) => {
      if (!confirm("把本页显示各篇的低置信(<0.75)字段全部确认为 manual(采纳当前值)。继续?")) return;
      e.target.disabled = true;
      try {
        const ids = q.items.map((it) => it.paper_id);
        const r = await api("/api/review/batch", { method: "POST",
          body: JSON.stringify({ mode: "papers", paper_ids: ids }) });
        toast(`批量确认 ${r.fields_confirmed} 个字段,涉及 ${r.papers_touched.length} 篇`);
        loadReviewQueue(); await loadStats(); await loadPapers();
      } catch (err) { toast("批量确认失败: " + err.message, true); e.target.disabled = false; }
    }, "按文献整篇确认");
    mkBtn("按来源采纳(filename)", async (e) => {
      if (!confirm("把所有来源=filename 的字段确认为 manual(采纳当前值)。继续?")) return;
      e.target.disabled = true;
      try {
        const r = await api("/api/review/batch", { method: "POST",
          body: JSON.stringify({ mode: "source", sources: ["filename"] }) });
        toast(`按来源确认 ${r.fields_confirmed} 个字段,涉及 ${r.papers_touched.length} 篇`);
        loadReviewQueue(); await loadStats(); await loadPapers();
      } catch (err) { toast("失败: " + err.message, true); e.target.disabled = false; }
    }, "按来源批量采纳");
    mkBtn("批量补全DOI(≤10次/分)", async (e) => {
      const n = prompt("批量补全缺 DOI 文献(跳过中文标题;Crossref/OpenAlex,限速记账)。处理篇数(1-50):", "10");
      if (!n) return;
      e.target.disabled = true; e.target.textContent = "补全中(每篇间隔6秒)…";
      try {
        const r = await api("/api/enrich/batch", { method: "POST",
          body: JSON.stringify({ limit: Math.min(50, Math.max(1, +n || 10)) }) });
        toast(`批量补全完成: 尝试 ${r.attempted},新增 DOI ${r.new_dois},剩余未处理 ${r.remaining_unprocessed}`);
        loadReviewUsage(); loadReviewQueue(); await loadStats(); await loadPapers();
      } catch (err) { toast("批量补全失败: " + err.message, true); }
    });
    $("#rv-items").parentNode.insertBefore(bar, $("#rv-items"));
    const decisions = new Map();  // paper_id -> {field: {action, value}}
    q.items.forEach((it) => {
      const el = document.createElement("div");
      el.className = "rv-item";
      const fields = [
        ...it.weak_fields.map((w) => ({
          field: w.field, value: Array.isArray(w.value) ? w.value.join("; ") : w.value,
          meta: `${w.source} (${(+w.confidence).toFixed(2)})`, missing: false,
        })),
        ...it.missing_fields.map((f) => ({
          field: f, value: "", meta: "缺失", missing: true,
        })),
      ];
      el.innerHTML = `
        <div class="rv-title">${esc(it.title)}</div>
        <div class="rv-folder">${esc(it.folder)} · PDF${it.pdf_status === "available" ? "✓" : "✗"} MD${it.md_status === "available" ? "✓" : "✗"}</div>
        ${fields.map((f, i) => `
          <div class="rv-field" data-i="${i}">
            <span class="fname">${FIELD_NAMES[f.field] || f.field}</span>
            <span class="fval">${esc(f.missing ? "(缺失)" : String(f.value).slice(0, 80))}</span>
            <span class="fmeta">${esc(f.meta)}</span>
            <button data-act="confirm" ${f.missing ? "disabled" : ""}>✓确认</button>
            <button data-act="edit">✎修改</button>
            <button data-act="reject">✗拒绝</button>
          </div>`).join("")}
        <div class="rv-actions">
          <button class="rv-enrich" title="按需逐篇触发 Crossref/OpenAlex 补全(调用计入 api_usage;Elsevier 不参与批量)">在线补全此篇</button>
          <button class="rv-save" disabled>保存本篇决定</button>
        </div>`;
      const paperDec = () => {
        if (!decisions.has(it.paper_id)) decisions.set(it.paper_id, {});
        return decisions.get(it.paper_id);
      };
      el.querySelectorAll(".rv-field").forEach((row, i) => {
        const f = fields[i];
        row.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
          const act = b.dataset.act;
          let value = null;
          if (act === "edit") {
            let hint = "";
            if (f.field === "authors") hint = "多作者用 ; 分隔";
            else if (f.field === "keywords") hint = "多关键词用 , 分隔";
            else if (f.field === "journal") hint = "期刊名;学位论文可填 硕士/博士学位论文;会议文献可填会议名";
            const input = prompt(`新值(${FIELD_NAMES[f.field] || f.field}${hint ? ";" + hint : ""})`,
                                 f.missing ? "" : String(f.value));
            if (input === null) return;
            value = input;
          }
          paperDec()[f.field] = { action: act, value };
          row.querySelectorAll("button").forEach((x) => (x.style.borderColor = ""));
          b.style.borderColor = "var(--accent)";
          const mark = row.querySelector(".decided") || (() => {
            const s = document.createElement("span");
            s.className = "decided"; row.appendChild(s); return s;
          })();
          mark.textContent = act === "confirm" ? "→ 将确认" : act === "edit" ? "→ 将修改" : "→ 将清空";
          el.querySelector(".rv-save").disabled = Object.keys(decisions.get(it.paper_id)).length === 0;
        }));
      });
      el.querySelector(".rv-save").addEventListener("click", async () => {
        const dec = decisions.get(it.paper_id) || {};
        const body = Object.entries(dec).map(([field, d]) => ({
          field, action: d.action, value: d.value,
        }));
        if (!body.length) return;
        try {
          const r = await api(`/api/review/${it.paper_id}`, {
            method: "POST", body: JSON.stringify(body) });
          toast(`已保存 ${r.applied.length} 条决定(manual 留痕)`);
          el.remove();
          await loadStats(); await loadPapers();
        } catch (e) {
          toast("保存失败: " + e.message, true);
        }
      });
      el.querySelector(".rv-enrich").addEventListener("click", async (e) => {
        const btn = e.target;
        btn.disabled = true;
        btn.textContent = "补全中…";
        try {
          const r = await api(`/api/enrich/${it.paper_id}`, { method: "POST" });
          const parts = Object.entries(r).map(([k, v]) =>
            `${k}:${typeof v === "object" ? (v.status || JSON.stringify(v).slice(0, 40)) : v}`);
          toast(`补全结果 ${parts.join(" · ")}(调用已记入 api_usage)`);
          await loadReviewUsage();
          await loadStats(); await loadPapers();
          loadReviewQueue();  // refresh fields/confidences for this paper
        } catch (err) {
          toast("补全失败: " + err.message, true);
          btn.disabled = false;
          btn.textContent = "在线补全此篇";
        }
      });
      $("#rv-items").appendChild(el);
    });
    if (!q.items.length) $("#rv-note").textContent = "队列已清空,全部元数据已确认。";
  } catch (e) {
    $("#rv-note").textContent = "";
    toast(friendlyApiError(e, "审核队列加载失败"), true);
  }
}

/* -------------------------------- boot --------------------------------- */

(async function boot() {
  await loadStats();
  await loadPapers();
  await loadJobs();
  await loadGroups();
})();
