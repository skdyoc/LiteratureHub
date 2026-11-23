# 作者字段损坏修复 + 共享盘数据库根治（2026-09-15）

## 问题一：CDP 批量下载报 "database disk image is malformed"

- 根因：共享盘(SMB)上的 SQLite WAL 模式。WAL 的共享内存锁在 SMB 上不可靠，
  写事务挂死/报 malformed（历史损坏：2026-08-25、2026-08-26、2026-09-01 三次）。
- 根治（两层）：
  1. `db.py` 的 `Database.__init__` 在网络路径（UNC / DRIVE_REMOTE）不再启用 WAL；
  2. 存量库文件执行 `PRAGMA wal_checkpoint(TRUNCATE)` + `PRAGMA journal_mode=DELETE`
     （journal_mode 持久化在文件头，一次性切换）。
- 数据本体从未损坏：宿主机重启解锁后 integrity_check ok，当日 WAL 写入已合并。

## 问题二：大量作者变成 "A; d; i; t; y; a; ..." 单字符

- 根因：`db.py:_set_authors()` 假定入参为列表并逐个插入；AI 补齐（DeepSeek
  JSON）、编辑表单、文件名解析等路径会传入**字符串**，Python 对字符串迭代即
  逐字符，44 篇英文文献的作者串被逐字符入库（空格被 strip 丢弃，分隔符永久丢失）。
- 代码修复：`_set_authors` 类型归一——字符串按 ";" 拆分（项目级作者分隔符），
  无分号视为单个作者。新增回归测试 `tests/test_authors_regression.py`（4 项）。
- 数据修复（`<本地脚本目录>\repair_authors.py`）：44 篇损坏文献全部有 DOI，
  按 DOI 从 Crossref 官方元数据重建作者（given/family 全称），0 失败；
  孤儿单字符行已清扫（修复前 67 行 → 修复后 0 行）。
  示例：paper 255 `Aditya,bhuDeTvrnlpScjFOsBozm` →
  `Morgan, Alex; De Silva, Dana; Patel, Ravi;
  van der Berg, Sam; van Okafor, Dominic`。
- 中文文献（罗松/汪泉/王磊/原双 等 2 字姓名）是完整数据，非损坏。

## 问题三：按设计纪律移除"通用 CDP 兜底"

各出版商 DOM 不同，运行时猜 selector 只会产出错误文件/零文件。
`download_via_doi` 对未收录出版商返回 `unsupported_publisher`（附开发流程指引：
让 AI 解析该站 HTML → 按 `cdp_publishers/` 模板新增 `<name>.py` → 跑测试套件 →
重启服务自动生效）。前端进度列表与完成 toast 显示中文指引。

## 当前出版商支持列表（cdp_publishers/，自动发现）

mdpi / sage(中国镜像未覆盖) / aiaa / copernicus / springer / aip / iop(需代理) /
sciencedirect / asme —— 8/9 实测通过（sage 需补 cnpereading 镜像策略）。

## data/ 目录遗留文件（可自行删除）

`library5r.malformed-backup-20260901-142026.db`、`library5r.new.db`、
`library.recovered.db`、`library5r.rebuilt-20260915-1646.db` 均为恢复过程
中间产物（各 24-39MB），当前生效库为 `library.db`。确认系统正常后可删。
