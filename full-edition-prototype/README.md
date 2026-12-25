# 星座计划完整版 · 参考原型

> **Beta / 测试版（v0.2.1-beta）**：原型接口仍在迭代；目前仅通过离线 `--mock` 自测，尚未实测线上模型 API。使用前请阅读仓库根目录的 [DISCLAIMER.md](../DISCLAIMER.md)。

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

# 外部 API 模式：任意 OpenAI 兼容模型（DeepSeek 只是参考示例）
export LLM_API_KEY=...             # 不要把密钥写进文件
export LLM_BASE_URL=<服务商提供的 OpenAI 兼容地址>
export LLM_MODEL=<服务商提供的模型名>
python3 constellation.py chat
```

交互命令：`/mem` 查看记忆，`/consolidate` 执行一次整理，`/quit` 退出。

其他命令：`list`、`stats`、`consolidate`、`export-md`、`import-md`、`remember`、`recall`，数据库路径用 `--db` 或环境变量 `CONSTELLATION_DB` 指定。

外部 API 的环境变量见下面的「外部 API 模式」。

## 直写模式（`--direct`，免外部 API）

挂到支持 MCP 的编码 / 桌面客户端（例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop）时，推荐直写模式：不需要配置任何外部模型 API Key，也没有额外 API 费用。宿主模型自己提炼要记住的事实，再直接写入本地 SQLite。

```bash
# 命令行直写
python3 constellation.py --direct remember --content "用户喜欢喝乌龙茶。" --layer L3 --tags 饮品偏好 --entity 乌龙茶
python3 constellation.py --direct recall --query "乌龙茶"
python3 constellation.py --direct export-md --out memories.md
python3 constellation.py --direct import-md --in memories.md
python3 constellation.py --direct consolidate

# MCP Server 直写
python3 mcp_server.py --direct --db constellation.sqlite3
```

也可以设置环境变量 `CONSTELLATION_DIRECT=1`，效果与 `--direct` 相同。

- `remember` 的正文用 `--content`，也兼容 `--text`。可选 `--layer`（L0–L5，默认 L2）、`--kind`、`--tags`、`--entity`、`--importance`、`--protected`、`--supersedes-id`。
- 写入只做本地敏感信息拦截和本地重复检测，不调用外部模型。`--supersedes-id` 会把指定的旧条目标记为已取代。
- 直写模式下，Markdown 导入的新条目也只做本地重复检测；同一标签下已有不同内容时记为冲突待确认。
- 直写模式的整理不调用模型：只归档同一标签下正文重复的未保护条目，并生成本地概述。
- 结果以 JSON 输出。写入成功退出码为 0，被拦截或重复时为 1。

## 外部 API 模式：通用 OpenAI 兼容配置

**DeepSeek-V4.1-Flash 仅作为参考示例。** 任何兼容 OpenAI Chat Completions 接口的模型都可以使用，例如 Kimi / Moonshot、GLM / 智谱、通义千问 Qwen、OpenAI、OpenRouter、本地 Ollama 等，只需修改下面三个环境变量：

```bash
export LLM_API_KEY=...             # 不要把密钥写进文件
export LLM_BASE_URL=<服务商提供的 OpenAI 兼容地址>
export LLM_MODEL=<服务商提供的模型名>
```

| 变量 | 说明 |
| --- | --- |
| `LLM_API_KEY` | 优先读取的 API 密钥 |
| `LLM_BASE_URL` | 优先读取的 OpenAI 兼容 base URL，程序会在其后请求 `/chat/completions` |
| `LLM_MODEL` | 优先读取的模型名 |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 旧变量，仅在对应的 `LLM_*` 未设置时使用 |
| `LLM_SEND_THINKING` | 是否发送 `thinking` 扩展字段。默认只在沿用旧 DeepSeek 配置时发送，其他兼容接口默认不发送 |

地址和模型名以各服务商官方文档为准。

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
- 新增条目的冲突判定会调用模型；不加 `--mock` 或 `--direct` 时需要外部模型 API 密钥（`LLM_API_KEY`，或旧变量 `DEEPSEEK_API_KEY`）。`--direct` 时只做本地重复检测。

## MCP Server

```bash
python3 mcp_server.py --direct --db constellation.sqlite3 # 直写模式：不调用外部模型 API（推荐）
python3 mcp_server.py --mock --db constellation.sqlite3   # 离线规则模型
python3 mcp_server.py --db constellation.sqlite3          # 外部 API 模式：OpenAI 兼容接口，读取 LLM_API_KEY 等
python3 mcp_server.py --selftest                          # 离线协议自测
```

stdio 传输，每行一条 JSON-RPC 2.0 消息。支持 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。

工具：`constellation_remember`、`constellation_recall`、`constellation_export_markdown`、`constellation_import_markdown`、`constellation_maintain`、`constellation_stats`。

**桌面端零额外 API 费用推荐配置（`--direct` 直写模式）**。典型场景是支持 MCP 的编码 / 桌面客户端，例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop：宿主模型直接调用工具，把提炼好的事实写入本地 SQLite，不需要外部模型 API Key。如果客户端的工作目录不是本目录，请把脚本路径改成实际路径：

```json
{
  "mcpServers": {
    "constellation": {
      "command": "python3",
      "args": ["mcp_server.py", "--direct", "--db", "constellation.sqlite3"]
    }
  }
}
```

也可以用环境变量 `CONSTELLATION_DB` 指定记忆库，用 `CONSTELLATION_DIRECT=1` 打开直写模式，用 `CONSTELLATION_MOCK=1` 打开离线规则模型。

直写模式下，`constellation_remember` 接受 `content`（也兼容 `text`），以及可选的 `layer`（默认 L2）、`kind`、`tags`、`entity`、`importance`、`protected`、`supersedes_id`。

## 文件

- `constellation.py`：存储、OpenAI 兼容客户端、直写模式、离线 mock 模型、管线、Markdown 导入导出、自测和命令行。
- `mcp_server.py`：零依赖 stdio MCP Server，以及 `--selftest` 协议自测。
- 运行时生成的 `*.sqlite3` 是记忆库，导出的 Markdown 是记忆副本，都不属于源码。

## 说明

- `--mock` 用关键词规则模拟模型的抽取、判定、改写和整理，只覆盖自测里的说法（称呼、饮品、城市、生日、项目、忘掉等）。它验证的是管线流程，不代表真实模型效果。
- 真实模式的客户端已实现 JSON 输出、关闭思考、空 JSON 重试，但尚未联网验证。
- 自测覆盖：写入、取代并保留历史、去重、时序更新、情感锚点保护、敏感信息过滤、不存琐事、后台处理、检索只注入现状、核心块、预算、整理不归档锚点、星座连线、真正遗忘（记忆、历史版本、审计、对话原文）、持久化、FTS5、审计，以及 Markdown 导出、导入修改、改层级、新增、重复跳过、敏感拦截、格式错误不修改、`--prune` 删除。MCP 协议自测单独运行。
