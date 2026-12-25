# 星座计划完整版 · 参考原型

> **Beta / 测试版（v0.2.0-beta）**：原型接口仍在迭代；目前仅通过离线 `--mock` 自测，尚未实测线上 DeepSeek API。使用前请阅读仓库根目录的 [DISCLAIMER.md](../DISCLAIMER.md)。

> ### 🧭 【本原型仅用于「完整版（普通 AI）」】
>
> 本脚本是**版本 B｜完整版**的外部记忆管线，给没有接 AstrBot 等外挂记忆框架、不能自己整理记忆的普通对话模型 / API 使用，配套说明见 [`constellation-full-edition.md`](../constellation-full-edition.md)。
>
> **中间态也用完整版**：自己搭建、带工具或插件能力，但没有自带原生托管记忆的 Agent（能外挂存储或接 MCP），可以运行本脚本，或挂载 `mcp_server.py`。
>
> ❌ **封闭的常驻型 Agent（自带持久记忆、但改不了底层记忆存储）无需运行本脚本**，直接看根目录的 [`constellation-rules-edition.md`](../constellation-rules-edition.md)。版本选择见 [README 的「先选版本，别下错」](../README.md#choose-edition)。

只用 Python 标准库（`sqlite3` + FTS5 trigram + `urllib`）。`constellation.py` 是记忆管线本体，`mcp_server.py` 是可选的 MCP Server。

自己搭建、带工具或插件能力但没有原生托管记忆的 Agent（中间态）也使用完整版，可以直接挂载下面的 MCP Server。

## 运行

```bash
cd full-edition-prototype

# 离线自测：不联网、不需要密钥
python3 constellation.py --mock selftest

# 离线演示
python3 constellation.py --mock demo

# 真实调用 DeepSeek（模型名 deepseek-flash，即 DeepSeek-V4.1-Flash）
export DEEPSEEK_API_KEY=...        # 不要把密钥写进文件
python3 constellation.py chat
```

交互命令：`/mem` 查看记忆，`/consolidate` 执行一次整理，`/quit` 退出。

其他命令：`list`、`stats`、`consolidate`、`export-md`、`import-md`，数据库路径用 `--db` 或环境变量 `CONSTELLATION_DB` 指定。

可选环境变量：`DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）、`DEEPSEEK_MODEL`（默认 `deepseek-flash`）。

## Markdown 导入导出

```bash
# 导出当前有效记忆为分层 Markdown；省略 --out 则打印到屏幕
python3 constellation.py export-md --out memories.md

# 手动编辑 memories.md 后同步回记忆库
python3 constellation.py --mock import-md --in memories.md

# 同时把 Markdown 里删掉的条目同步删除
python3 constellation.py --mock import-md --in memories.md --prune
```

- 导出按 L0–L5 分层，保留条目编号、层级、类型、标签、实体、重要度、是否受保护和更新时间。原型没有单独的置信度字段，用重要度（1–3）表示。
- 修改：直接改正文或字段，不要改标题里的编号。新增：把块标题写成 `### 新增`。删除：删掉整个条目块，并在导入时加 `--prune`。
- `--prune` 会归档被删掉的普通条目；被删掉的受保护锚点视为用户明确删除，正文会被抹掉。
- 导入复用敏感信息过滤和冲突 / 取代判定。格式错误时整次导入不做修改。结果以 JSON 输出。
- 新增条目的冲突判定会调用模型；不加 `--mock` 时需要 `DEEPSEEK_API_KEY`。

## MCP Server

```bash
python3 mcp_server.py --mock --db constellation.sqlite3   # 离线模式
python3 mcp_server.py --db constellation.sqlite3          # 真实 API 模式，需要 DEEPSEEK_API_KEY
python3 mcp_server.py --selftest                          # 离线协议自测
```

stdio 传输，每行一条 JSON-RPC 2.0 消息。支持 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。

工具：`constellation_remember`、`constellation_recall`、`constellation_export_markdown`、`constellation_import_markdown`、`constellation_maintain`、`constellation_stats`。

通用 MCP 客户端配置示例（如果客户端的工作目录不是本目录，请把脚本路径改成实际路径）：

```json
{
  "mcpServers": {
    "constellation": {
      "command": "python3",
      "args": ["mcp_server.py", "--mock", "--db", "constellation.sqlite3"]
    }
  }
}
```

也可以用环境变量 `CONSTELLATION_DB` 指定记忆库，用 `CONSTELLATION_MOCK=1` 打开离线模式。

## 文件

- `constellation.py`：存储、DeepSeek 客户端、离线 mock 模型、管线、Markdown 导入导出、自测和命令行。
- `mcp_server.py`：零依赖 stdio MCP Server，以及 `--selftest` 协议自测。
- 运行时生成的 `*.sqlite3` 是记忆库，导出的 Markdown 是记忆副本，都不属于源码。

## 说明

- `--mock` 用关键词规则模拟模型的抽取、判定、改写和整理，只覆盖自测里的说法（称呼、饮品、城市、生日、项目、忘掉等）。它验证的是管线流程，不代表真实模型效果。
- 真实模式的客户端已实现 JSON 输出、关闭思考、空 JSON 重试，但本次没有密钥，未联网验证。
- 自测覆盖：写入、取代并保留历史、去重、时序更新、情感锚点保护、敏感信息过滤、不存琐事、后台处理、检索只注入现状、核心块、预算、整理不归档锚点、星座连线、真正遗忘（记忆、历史版本、审计、对话原文）、持久化、FTS5、审计，以及 Markdown 导出、导入修改、改层级、新增、重复跳过、敏感拦截、格式错误不修改、`--prune` 删除。MCP 协议自测单独运行。
