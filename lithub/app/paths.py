"""app 用到的全部接口路径。

这里是对等测试(``tests/test_app_parity.py``)的依据:页面 ``web/app.js`` 调用的每一个接口
都必须出现在 ``ENDPOINTS`` 里,一个都不能少。模板用 ``{}`` 占位;``format`` 出真正的地址。
路径的注册顺序等约束在 ``lithub/main.py``(静态路径先于参数路径),这里只管拼。
"""
from __future__ import annotations

# ---- 文献 ----
STATS = "/api/stats"
PAPERS = "/api/papers"                       # GET:列表(筛选参数);不带参数 = 全部
PAPER = "/api/papers/{}"                     # GET 详情 / PATCH 保存 / DELETE 移出库
PAPER_TAGS = "/api/papers/{}/tags"           # POST 加标签 / DELETE ?name= 去掉
PAPERS_DELETE_BATCH = "/api/papers/delete-batch"
PAPER_MARKDOWN = "/api/papers/{}/markdown"   # 服务端渲染好的安全 HTML
PAPER_PDF = "/api/papers/{}/pdf"
PAPER_IMAGE = "/api/papers/{}/images/{}"       # 页面没有直接调,见下面的 EXTRA
PAPER_CITE = "/api/papers/{}/cite"           # ?format=bibtex|gbt7714
PAPER_SIMILAR = "/api/papers/{}/similar"     # ?top=5

# ---- 导入 / 检索 / 补全 ----
IMPORT = "/api/import"
IMPORT_PDF = "/api/import/pdf"
IMPORT_ELSEVIER = "/api/import/elsevier"
SEARCH_EXTERNAL = "/api/search/external"
SEARCH_GROUP_MOVE = "/api/search-group/{}/move"
ENRICH = "/api/enrich/{}"
ENRICH_SMART = "/api/enrich/smart/{}"
ENRICH_BATCH = "/api/enrich/batch"

# ---- 转换 / 获取 / CDP ----
CONVERT = "/api/convert/{}"
CONVERT_BATCH = "/api/convert/batch"
BATCH_PROGRESS = "/api/batch-progress/{}"
ACQUIRE_CHAINS = "/api/acquire/chains"
ACQUIRE_BATCH = "/api/acquire/batch"
ACQUIRE_BATCH_CANCEL = "/api/acquire/batch/{}/cancel"
CDP_BATCH = "/api/cdp/batch"
CDP_PROGRESS = "/api/cdp/batch/{}/progress"
CDP_DECIDE = "/api/cdp/batch/{}/decide"
PAPER_SKIP = "/api/paper-skips/{}"           # DELETE = 撤销「记住这篇文献」

# ---- 任务 / 审核 / 重复 ----
JOBS = "/api/jobs"
USAGE = "/api/usage"
REVIEW_QUEUE = "/api/review/queue"
REVIEW = "/api/review/{}"
REVIEW_BATCH = "/api/review/batch"
DUP_PAPERS = "/api/duplicates/papers"
DUP_FILES = "/api/duplicates/files"
DUP_VERSIONS = "/api/duplicates/versions"
DUP_AUTO_MERGE = "/api/duplicates/auto-merge"
DUP_FILES_AUTO_MARK = "/api/duplicates/files/auto-mark"
DUP_FILES_ROLLBACK = "/api/duplicates/files/rollback"
MERGES = "/api/merges"
MERGE = "/api/merge/{}/{}"                   # POST (keep, drop)
MERGE_UNDO = "/api/merge/undo/{}"
FILE_STATUS = "/api/files/{}/status"

# ---- 分组 / 设置 / AI / 其它 ----
GROUPS = "/api/groups"
GROUP = "/api/groups/{}"                     # PATCH 重命名 / DELETE 删除
GROUP_PAPERS = "/api/groups/{}/papers"       # POST 加入 / 移出
SETTINGS = "/api/settings"
AI_STATUS = "/api/ai/status"
AI = "/api/ai/{}/{}"                         # summarize | keypoints | tags
AI_ASK = "/api/ai/{}/ask"
AI_KB_ASK = "/api/ai/kb/ask"
VERSION = "/api/version"
SHUTDOWN = "/api/shutdown"

#: 页面没有直接调、但 app 需要的接口(各有原因,对等测试单独核对)
EXTRA = {
    # Markdown 预览里的图片:页面上由浏览器按后端渲染好的 <img src> 直接取;
    # app 里 MarkdownView 经同一个客户端取(app 可能附着在别人的服务上,不带 cookie 之类)
    PAPER_IMAGE,
}

#: 页面在用的全部接口(与 web/app.js 逐个对上)
ENDPOINTS = frozenset(filter(None, (
    STATS, PAPERS, PAPER, PAPER_TAGS, PAPERS_DELETE_BATCH, PAPER_MARKDOWN, PAPER_PDF,
    PAPER_CITE, PAPER_SIMILAR,
    IMPORT, IMPORT_PDF, IMPORT_ELSEVIER, SEARCH_EXTERNAL, SEARCH_GROUP_MOVE,
    ENRICH, ENRICH_SMART, ENRICH_BATCH,
    CONVERT, CONVERT_BATCH, BATCH_PROGRESS, ACQUIRE_CHAINS, ACQUIRE_BATCH,
    ACQUIRE_BATCH_CANCEL, CDP_BATCH, CDP_PROGRESS, CDP_DECIDE, PAPER_SKIP,
    JOBS, USAGE, REVIEW_QUEUE, REVIEW, REVIEW_BATCH,
    DUP_PAPERS, DUP_FILES, DUP_VERSIONS, DUP_AUTO_MERGE, DUP_FILES_AUTO_MARK,
    DUP_FILES_ROLLBACK, MERGES, MERGE, MERGE_UNDO, FILE_STATUS,
    GROUPS, GROUP, GROUP_PAPERS, SETTINGS, AI_STATUS, AI, AI_ASK, AI_KB_ASK,
    VERSION, SHUTDOWN,
)))
