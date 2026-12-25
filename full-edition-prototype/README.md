# 星座计划完整版 · 参考原型

> **Beta / 测试版（v0.1.0-beta）**：原型接口仍在迭代；目前仅通过离线 `--mock` 自测，尚未实测线上 DeepSeek API。使用前请阅读仓库根目录的 [DISCLAIMER.md](../DISCLAIMER.md)。

> ### 🧭 【本原型仅用于「完整版（普通 AI）」】
>
> 本脚本是**版本 B｜完整版**的外部记忆管线，只给没有接 AstrBot 等外挂记忆框架、不能自己整理记忆的普通对话模型 / API 使用，配套说明见 [`constellation-full-edition.md`](../constellation-full-edition.md)。
>
> ❌ **常驻型 Agent 无需运行本脚本**，直接看根目录的 [`constellation-rules-edition.md`](../constellation-rules-edition.md)。版本选择见 [README 的「先选版本，别下错」](../README.md#choose-edition)。

单文件 Python 实现，只用标准库（`sqlite3` + FTS5 trigram + `urllib`）。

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

其他命令：`list`、`stats`、`consolidate`，数据库路径用 `--db` 或环境变量 `CONSTELLATION_DB` 指定。

可选环境变量：`DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）、`DEEPSEEK_MODEL`（默认 `deepseek-flash`）。

## 文件

- `constellation.py`：存储、DeepSeek 客户端、离线 mock 模型、管线、自测和命令行。
- 运行时生成的 `*.sqlite3` 是记忆库，不属于源码。

## 说明

- `--mock` 用关键词规则模拟模型的抽取、判定、改写和整理，只覆盖自测里的说法（称呼、饮品、城市、生日、项目、忘掉等）。它验证的是管线流程，不代表真实模型效果。
- 真实模式的客户端已实现 JSON 输出、关闭思考、空 JSON 重试，但本次没有密钥，未联网验证。
- 自测覆盖：写入、取代并保留历史、去重、时序更新、情感锚点保护、敏感信息过滤、不存琐事、后台处理、检索只注入现状、核心块、预算、整理不归档锚点、星座连线、真正遗忘（记忆、历史版本、审计、对话原文）、持久化、FTS5、审计。
