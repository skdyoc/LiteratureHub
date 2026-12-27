"""app 用到的全部接口路径。

``tests/test_app_parity.py`` 核对这里的每个路径常量都对应后端真实路由(后端 2.0-b1 起以
``/api/v1`` 为规范前缀,``/api`` 为兼容别名;app 统一走 v1)。
模板用 ``{}`` 占位;``format`` 出真正的地址。路径的注册顺序等约束在 ``lithub/main.py``
(静态路径先于参数路径),这里只管拼。
"""
from __future__ import annotations

# ---- 文献 ----
STATS = "/api/v1/stats"
PAPERS = "/api/v1/papers"                       # GET:列表(筛选参数);不带参数 = 全部
PAPER = "/api/v1/papers/{}"                     # GET 详情 / PATCH 保存 / DELETE 移出库
PAPER_TAGS = "/api/v1/papers/{}/tags"           # POST 加标签 / DELETE ?name= 去掉
PAPERS_DELETE_BATCH = "/api/v1/papers/delete-batch"
PAPER_MARKDOWN = "/api/v1/papers/{}/markdown"   # 服务端渲染好的安全 HTML
PAPER_READING = "/api/v1/papers/{}/reading"
READING_VERSION = PAPER_READING + "/versions/{}"
GROUP_PREVIEW = "/api/v1/groups/preview"
LIBRARY_QUALITY = "/api/v1/library/quality"
LIBRARY_PORTABLE = "/api/v1/library/portable"
PAPER_PDF = "/api/v1/papers/{}/pdf"
PAPER_IMAGE = "/api/v1/papers/{}/images/{}"       # Markdown 预览里的图片,见下面的 EXTRA
PAPER_CITE = "/api/v1/papers/{}/cite"           # ?format=bibtex|gbt7714
PAPER_SIMILAR = "/api/v1/papers/{}/similar"     # ?top=5

# ---- 导入 / 检索 / 补全 ----
IMPORT = "/api/v1/import"
IMPORT_PDF = "/api/v1/import/pdf"
IMPORT_ELSEVIER = "/api/v1/import/elsevier"
SEARCH_EXTERNAL = "/api/v1/search/external"
SEARCH_GROUP_MOVE = "/api/v1/search-group/{}/move"
ENRICH = "/api/v1/enrich/{}"
ENRICH_SMART = "/api/v1/enrich/smart/{}"
ENRICH_BATCH = "/api/v1/enrich/batch"

# ---- 转换 / 获取 / CDP ----
CONVERT = "/api/v1/convert/{}"
CONVERT_BATCH = "/api/v1/convert/batch"
BATCH_PROGRESS = "/api/v1/batch-progress/{}"
ACQUIRE_CHAINS = "/api/v1/acquire/chains"
ACQUIRE_BATCH = "/api/v1/acquire/batch"
ACQUIRE_BATCH_CANCEL = "/api/v1/acquire/batch/{}/cancel"
CDP_BATCH = "/api/v1/cdp/batch"
CDP_PROGRESS = "/api/v1/cdp/batch/{}/progress"
CDP_DECIDE = "/api/v1/cdp/batch/{}/decide"
PAPER_SKIP = "/api/v1/paper-skips/{}"           # DELETE = 撤销「记住这篇文献」

# ---- 任务 / 审核 / 重复 ----
JOBS = "/api/v1/jobs"
TASKS = "/api/v1/tasks"
USAGE = "/api/v1/usage"
REVIEW_QUEUE = "/api/v1/review/queue"
REVIEW = "/api/v1/review/{}"
REVIEW_BATCH = "/api/v1/review/batch"
DUP_PAPERS = "/api/v1/duplicates/papers"
DUP_FILES = "/api/v1/duplicates/files"
DUP_VERSIONS = "/api/v1/duplicates/versions"
DUP_AUTO_MERGE = "/api/v1/duplicates/auto-merge"
DUP_FILES_AUTO_MARK = "/api/v1/duplicates/files/auto-mark"
DUP_FILES_ROLLBACK = "/api/v1/duplicates/files/rollback"
MERGES = "/api/v1/merges"
MERGE = "/api/v1/merge/{}/{}"                   # POST (keep, drop)
MERGE_UNDO = "/api/v1/merge/undo/{}"
FILE_STATUS = "/api/v1/files/{}/status"

# ---- 分组 / 设置 / AI / 其它 ----
GROUPS = "/api/v1/groups"
GROUP = "/api/v1/groups/{}"                     # PATCH 重命名 / DELETE 删除
GROUP_PAPERS = "/api/v1/groups/{}/papers"       # POST 加入 / 移出
SETTINGS = "/api/v1/settings"
AI_STATUS = "/api/v1/ai/status"
AI = "/api/v1/ai/{}/{}"                         # summarize | keypoints | tags
AI_ASK = "/api/v1/ai/{}/ask"
AI_KB_ASK = "/api/v1/ai/kb/ask"
SHUTDOWN = "/api/v1/shutdown"

#: app 需要、但不属于 74 个旧业务路由清单的额外接口
EXTRA = {
    # Markdown 预览里的图片:页面上由浏览器按后端渲染好的 <img src> 直接取;
    # app 里 MarkdownView 经同一个客户端取(app 可能附着在别人的服务上,不带 cookie 之类)
    PAPER_IMAGE,
}

#: app 用到的全部业务接口(每个都必须对应后端真实路由)
ENDPOINTS = frozenset(filter(None, (
    PAPER_READING, READING_VERSION, GROUP_PREVIEW, LIBRARY_QUALITY, LIBRARY_PORTABLE,
    STATS, PAPERS, PAPER, PAPER_TAGS, PAPERS_DELETE_BATCH, PAPER_MARKDOWN, PAPER_PDF,
    PAPER_CITE, PAPER_SIMILAR,
    IMPORT, IMPORT_PDF, IMPORT_ELSEVIER, SEARCH_EXTERNAL, SEARCH_GROUP_MOVE,
    ENRICH, ENRICH_SMART, ENRICH_BATCH,
    CONVERT, CONVERT_BATCH, BATCH_PROGRESS, ACQUIRE_CHAINS, ACQUIRE_BATCH,
    ACQUIRE_BATCH_CANCEL, CDP_BATCH, CDP_PROGRESS, CDP_DECIDE, PAPER_SKIP,
    JOBS, TASKS, USAGE, REVIEW_QUEUE, REVIEW, REVIEW_BATCH,
    DUP_PAPERS, DUP_FILES, DUP_VERSIONS, DUP_AUTO_MERGE, DUP_FILES_AUTO_MARK,
    DUP_FILES_ROLLBACK, MERGES, MERGE, MERGE_UNDO, FILE_STATUS,
    GROUPS, GROUP, GROUP_PAPERS, SETTINGS, AI_STATUS, AI, AI_ASK, AI_KB_ASK,
    SHUTDOWN,
)))
