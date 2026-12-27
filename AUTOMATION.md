# LiteratureHub 自动化接入

## 发现文献库

`lithub libraries --json` 只读列出本机文献库。每项提供 `root`、`name`、`papers`、`legacy`、`selected`、`last_opened` 和 `modified`。没有打开记录时 `last_opened` 为空。附加 `--data-root 目录` 仅搜索该目录和下四层，此时不关联用户历史。后续命令请显式传入所选库的根目录。

## 在本地库中搜索

CLI 和 AI 工具沿用默认分词模式 `word`。搜中文片段请指定 `substring`。从 2.1.1 起，一至两个字符使用已索引文本逐篇匹配，三个及以上字符走 trigram 索引。完整 DOI、带 doi: 前缀的标识和 doi.org 链接还会检查题录 DOI 字段，结果可同时包含正文命中。

```powershell
$cli = "$env:LOCALAPPDATA\Programs\LiteratureHub\lithub.exe"
& $cli search "风机" --mode substring --data-root "D:\NewLibrary" --json
& $cli search "https://doi.org/10.1234/example" --data-root "D:\NewLibrary" --json
```

已获授权的 AI 客户端可向 `POST /api/v1/tools/search_papers/call` 发送 `{"arguments":{"query":"风机","mode":"substring"}}`。返回值中 `result.total` 为匹配总数，`result.items` 为当前页。

## 检查和重新定位外部引用（2.1.0）

本机所有者可在没有 GUI 的情况下执行以下命令。清单只读数据库，检查会访问对应文件。省略 `--asset-id` 时范围为全部外部引用，可重复传入该参数限定范围。

```powershell
$cli = "$env:LOCALAPPDATA\Programs\LiteratureHub\lithub.exe"
$lib = @("--data-root", "D:\NewLibrary", "--json")
$list = & $cli links list @lib | ConvertFrom-Json
$list.items | Select-Object asset_id, status, path, paper_ids
& $cli links check @lib --asset-id "替换为清单中的标识"
$move = @("--old-root", "F:\Papers", "--new-root", "E:\Papers")
$preview = & $cli links relocate @lib @move | ConvertFrom-Json
$preview.items | Format-Table status, old_path, new_path
```

核对 `ok`、`planned`、`skipped` 和明细后，确认提交时执行 `& $cli links relocate @lib @move --apply --plan-id $preview.plan_id`。如果允许跳过冲突项，预览和提交两次都须加 `--verified-only`。预览失效请重新生成。清单与报告含有私人路径。

本地所有者 API 提供 `GET /api/v1/library/external?probe=false`，省略参数会检查文件。按范围核验用 `POST /api/v1/library/external/check`，请求体为 `{"asset_ids":["文件标识"]}`。重新定位用 `POST /api/v1/library/relocate`，先传 `old_root`、`new_root`、`dry_run=true` 和可选的 `asset_ids`、`verified_only`。提交时保持范围与策略一致，改为 `dry_run=false`，并附上预览返回的 `plan_id`。普通外部客户端无权使用库维护接口。

## 旧库副本升级

以下命令直接在本机运行，不需要服务或图形界面。先关闭占用旧库的进程，单独保存原始备份。预检不会创建目标库。

```powershell
$cli = "$env:LOCALAPPDATA\Programs\LiteratureHub\lithub.exe"
$locations = @("--data-root", "D:\OldLibrary", "--target", "D:\NewLibrary", "--json")
$check = & $cli recover-copy @locations | ConvertFrom-Json
$check | Format-List
$check.issues | Format-List
```

无差异时，核对源、目标和外部引用数量后执行 `& $cli recover-copy @locations --plan-id $check.plan_id --apply`。有差异时，需要在执行命令后为每个经人工核实的文件分别加 `--accept-file "文件编号=磁盘SHA256"`。请使用文件编号 `id`，文献编号为 `paper_id`。源库或附件变化后需要重新预检。任一阶段失败会返回非零退出码及 JSON 错误体。

如果源是手动复制出的旧库，仍记录原机器的绝对路径，可在两次调用中同时指定 `--original-root "D:\OriginalLibrary"`。该参数仅用于匹配源副本里记录的路径。数据库及托管文件均须在 `--data-root` 指定的目录内。

## 工具与任务

安装版可将下文的 `python -m lithub` 替换成安装目录下的 `lithub.exe`。直接运行命令行无需打开桌面窗口。

在运行中的 LiteratureHub 服务上创建专用客户端。只给它所需的 `read`、`tools:read` 或 `tools:write` 权限。通过进程环境变量提供 `LITHUB_API_TOKEN`，需要覆盖服务地址时另外设置 `LITHUB_API_URL`。CLI 的 `--data-root` 应指向服务使用的数据根路径，CLI 在发送凭据前会核对服务公布的数据根身份。外部凭据模式支持 `tool`、`task` 和 `acquire`。服务拒绝请求后，CLI 返回原错误和非零退出码。

```powershell
python -m lithub --data-root "D:/example/library" tool list --json
python -m lithub --data-root "D:/example/library" tool schema get_fulltext --json
python -m lithub --data-root "D:/example/library" tool call get_fulltext --arguments '{"paper_id":42,"kind":"md","max_chars":16000}' --json
python -m lithub --data-root "D:/example/library" task show 17 --json
```

`get_fulltext` 每次返回一段文本。`source` 包含内容 SHA-256、资产版本及位置。Markdown 位置是字符偏移，PDF 还包含从 1 开始的页码。`has_more` 为真时，把 `next_cursor` 原样传给下一次请求的 `cursor`，并保留同一 `paper_id` 和 `kind`。按返回顺序拼接各段 `text`。收到 `stale_cursor` 表示要从当前版本重新读取。

`import_paper` 在人工确认并执行后返回任务 ID。用 `GET /api/v1/tasks/{id}` 查询状态，完成后从 `GET /api/v1/tasks/{id}/result` 读取结果。对同一次导入重试时复用 `idempotency_key`，并保留相同的根目录与补全参数。发起取消后，工作线程在下一个检查点停止，已经提交的导入记录保留。

`download_pdf` 的 `chains` 参数按填写顺序尝试获取链路。指定单条链路时仍可用 `chain`。CLI 对应写法为 `acquire --paper-id 42 --chain multisource --chain cdp`。通过 `POST /api/v1/tasks` 创建获取任务时，将有序列表放在 `params.chains`。

写工具由人工在桌面界面或真实的本地终端确认。自动化流程可以提交请求、轮询任务和读取结果。

## 2.3.2 只读体检与换机副本

使用 lithub quality --json 获取 counts、paper_ids 和 items。默认逐页打开 PDF 并核对哈希，--quick 检查首尾页并跳过哈希。lithub portable --target 绝对目录 --json 生成清单。核对之后在同一命令附加 --apply --plan-id 预检标识。两者均可显式指定 --data-root。API 限本机所有者，POST /api/v1/library/quality 传 deep，POST /api/v1/library/portable 传 target、dry_run 和 plan_id。

父任务按 result.counts 分类，以 result.downloaded 表示本次入库数量。每项 result.history 保留来源、结果、是否已启动等信息。未实际启动的来源不增加 attempts。

## 2.4.0 本机只读 MCP

将 MCP 客户端的命令设为安装目录里的 `lithub.exe`，参数依次填写 `mcp`、`--data-root` 和文献库根目录。下面的路径仅作示例，配置时请换成本机绝对路径。

```json
{
  "mcpServers": {
    "literaturehub": {
      "command": "C:\\Users\\Example\\AppData\\Local\\Programs\\LiteratureHub\\lithub.exe",
      "args": ["mcp", "--data-root", "D:\\MyLibrary"]
    }
  }
}
```

源码环境用 python -m lithub mcp --data-root 绝对目录。也可省略 --data-root 以使用默认文献库。通过标准输入输出传递每行一条的 JSON-RPC 消息，客户端可发送 initialize、tools/list、tools/call。无需桌面窗口或后台 HTTP 服务。仅为可信的本机客户端启用，授权后客户端能读取文献内容。连接期间使用只读上下文，如需看到其他程序刚写入的数据可重连。

| 工具 | 典型参数 | 返回内容 |
| --- | --- | --- |
| search_papers | query | 本地检索结果 |
| get_paper | paper_id | 元数据、摘要和附件概要 |
| get_fulltext | paper_id、kind | 分段读取 md 或 pdf |
| get_pdf_pages | paper_id、start_page、end_page | 最多连续十页，含起止页。可用 chars_per_page 控制每页文本长度 |
| get_pdf_page_image | paper_id、page、max_side | JPEG 页图和引用 |
| get_annotations | paper_id、page | 当前版本的批注，省略页码则返回各页批注 |

页码从 1 开始。核实实验条件时先确定文献号，再读指定页。检查 truncated 字段，遇到扫描件或图表可取页图核对。引用包含 paper_id、sha256 和 page。仅有摘要时会标明 abstract_only，请勿据此声称读过全文。

HTTP 所有者接口 GET /api/v1/papers/{id}/reading 返回当前阅读位置、新旧批注和附件哈希。POST 同一路径传入 sha256 及 position 或 annotation。选区为旋转后显示页上的归一化矩形，顺序为左、上、右、下。GET /api/v1/papers/{id}/reading/versions/{sha256} 仅返回与此文献关联且内容匹配的 PDF。MCP 不提供写入和联网操作。
