# tools/mihomo/ —— 无 GUI 代理内核(可选)

LiteratureHub 下载部分出版商(IOP `10.1088` 等)的 PDF 时需要走代理,否则会停在
Radware 人机验证页。本项目**不打包**代理内核(二进制体积大、且各平台不同),
但它支持按需自动启停:配好之后,下载时自动拉起、结束后自动关闭。

## 一键准备

```bash
python scripts/setup_mihomo.py
```

脚本会:识别你的平台 → 从 GitHub Release 下载对应的 mihomo 内核 → 放进本目录。
之后你只需要把**自己的订阅配置**放成 `config.yaml`(见下)。

## 手动准备

1. 去 https://github.com/MetaCubeX/mihomo/releases 下载对应平台的内核:
   - Windows: `mihomo-windows-amd64.exe`
   - macOS(Apple Silicon): `mihomo-darwin-arm64`
   - Linux: `mihomo-linux-amd64`
2. 放进本目录;
3. 把你机场/订阅提供的 `config.yaml` 也放进本目录,确认里面的 `mixed-port`
   与 `config/config.local.json` 里 `proxy_autostart.port` 一致(默认 7890);
4. 在 `config/config.local.json` 里填上 `connectors.cdp.proxy` 和
   `connectors.cdp.proxy_autostart.exe`(示例见 `config/config.example.json`)。

## 本目录内容说明

| 文件 | 说明 | 是否入库 |
|---|---|---|
| `mihomo-*`(内核) | 代理内核二进制 | ✗ 已 gitignore |
| `config.yaml` | **你的订阅配置**(含节点信息,敏感) | ✗ 已 gitignore |
| `*.mmdb` / `*.dat` | GeoIP/GeoSite 数据库 | ✗ 已 gitignore |
| `cache.db*` | 内核缓存 | ✗ 已 gitignore |
| `README.md` | 本文件 | ✓ |

## 启动/关闭由谁负责

配置了 `proxy_autostart` 后,**所有权原则**生效:

- 端口**已在监听** → 只复用,绝不动它(比如你自己开的代理);
- 端口空闲 → 本项目启动它,任务结束**只关自己启动的那个**;
- 没配 `proxy_autostart` → 只做探测,代理没开就在日志里如实说明。

手动启停(调试用):

```bash
# 启动
./mihomo -d . -f config.yaml

# 关闭(Windows)
taskkill /IM mihomo-windows-amd64.exe /F
```

## 连通性自检

端口开着 ≠ 节点可用。启动后请确认:

```bash
curl -x http://127.0.0.1:7890 -I https://www.google.com
```

返回 `HTTP/2 200` 之类才说明节点真的通了。这条检查也内置在
`lithub/connectors/proxy.py` 的 `health_url` 里。
