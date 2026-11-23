# secrets/ —— 凭据目录

本目录**不入版本库**(见 `.gitignore`)。所有外部服务都是可选的:没放密钥时,
界面上会如实提示「未配置」,本地功能(索引、检索、去重、引用导出)完全不受影响,
不会伪造任何数据。

## 放什么

| 文件名 | 用途 | 去哪里拿 |
|---|---|---|
| `elsevier_api_key.txt` | Scopus 在线检索(「在线搜索(Elsevier)」) | https://dev.elsevier.com —— 免费 2000 次/周 |
| `mineru_token.txt` | PDF → Markdown 转换 | https://mineru.net → API Keys |
| `ai_api_key.txt` | AI 摘要 / 要点 / 标签建议 / 知识库问答 | 任何 OpenAI 兼容服务;或改用本地 Ollama(免密钥) |
| `unpaywall_email.txt` | 开放获取 PDF 直链探测 | 填你的邮箱即可,无需注册 |

## 格式

每个文件**只放一行原始值**,不要加引号、不要加 `KEY=` 之类的前缀。例如:

```
secrets/elsevier_api_key.txt   →  <你的密钥,例如 32 位十六进制串>
secrets/mineru_token.txt       →  eyJhbGciOiJIUzI1NiIs...
secrets/unpaywall_email.txt    →  you@example.com
```

## 路径怎么对上

文件名由 `config/config.local.json` 里的 `*_file` 字段决定,相对**库根目录**:

```json
"connectors": {
  "elsevier": { "api_key_file": "secrets/elsevier_api_key.txt" },
  "mineru":   { "token_file":    "secrets/mineru_token.txt" }
}
```

改文件名也行,只要两边一致。

## 安全提醒

- **不要提交本目录**。`.gitignore` 已忽略 `secrets/*`,只保留本说明文件;
- 分享/打包整个库之前,直接删掉整个 `secrets/` 目录;
- 浏览器登录态存在 `data/chrome-profile/`(同样是 gitignore 的),里面可能有出版商的
  会话 cookie,分享前一并删除。
