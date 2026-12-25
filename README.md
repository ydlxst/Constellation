<p align="center">
  <img src="assets/icon.png" alt="Constellation Project" width="160" />
</p>

# 星座计划（Constellation Project）

> **Beta / 测试版（v0.2.1-beta）**
>
> 本项目当前为测试版。方案结构、分层细则和脚本接口仍在迭代，后续版本可能调整文档内容、目录结构和命令行参数。
> 完整版 Python 原型目前仅通过离线自测（`--mock` 和 `--direct`），**尚未实测线上模型 API**。

<a id="choose-edition"></a>

## ⚠️ 先选版本，别下错

> **3 秒判断法：**
>
> - 你的 AI 是**封闭的常驻助手**：平台自带持久记忆，但它**改不了底层记忆存储**，只能按规则读写平台给它的记忆 → **用版本 A 规则版**。
> - 你的 AI 是**普通对话模型 / 纯 API**，不能自己整理记忆 → **用版本 B 完整版**。
> - **中间态**：自己搭建、带工具或插件能力，但**没有自带原生托管记忆**的 Agent（能外挂存储或接 MCP 的，例如各类 Agent 框架、桌面 MCP 客户端）→ **统一归到版本 B 完整版**，也可以直接挂载完整版的 MCP Server。支持 MCP 的编码 / 桌面客户端（例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop）是「完整版 + `--direct` 直写模式 MCP」的典型推荐场景：零额外 API 费用，由宿主模型直接调用工具，把提炼好的事实写入本地 SQLite。

| | **版本 A｜规则版（Rules Edition）** | **版本 B｜完整版（Full Edition）** |
| --- | --- | --- |
| **适用对象** | **仅适用于封闭的常驻型 Agent**：本身自带持久记忆系统、能自己整理记忆，但改不了底层记忆存储的常驻 AI 助手 | **适用于普通 AI 和中间态**：没有接 AstrBot 等外挂记忆框架、不能自己整理记忆的普通对话模型 / API（如 DeepSeek-V4.1-Flash）；以及自己搭建、带工具 / 插件能力但没有原生托管记忆的 Agent（能外挂存储或接 MCP） |
| **需要下载的文件** | 只需下载 / 复制 [`constellation-rules-edition.md`](constellation-rules-edition.md) | 需要看 [`constellation-full-edition.md`](constellation-full-edition.md)，并配合 [`full-edition-prototype/`](full-edition-prototype/) 的外部脚本运行；支持 MCP 的客户端可直接挂载 `full-edition-prototype/mcp_server.py` |
| **推荐接入方式** | 把规则模板复制到该常驻 Agent 的规则文件 | 支持 MCP 的编码 / 桌面客户端（例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop）：推荐「完整版 + `--direct` 直写模式 MCP」，不需要外部模型 API Key，没有额外 API 费用。普通对话程序也可以用外部 API 模式，接入任意 OpenAI 兼容模型 |
| **不需要的文件** | **不需要**下载 `full-edition-prototype/` 的 Python 脚本 | 不需要 `constellation-rules-edition.md`（规则版依赖 AI 自己执行规则，普通 AI 无法落地） |
| **谁来整理记忆** | 常驻型 Agent 自己按规则读写记忆 | 模型外面的管线替普通 AI 抽取、存储、检索和整理记忆 |

星座计划是一套 AI 长期记忆管理方案，意思是像星座一样把长期记忆整理、串联起来。

本项目提供两种方式：

1. **Rules 版（规则版）**：给能自己读写记忆和文件的常驻型 Agent。
2. **完整版**：给没有接入记忆框架、不能自己整理记忆的普通 AI，由外部管线代管记忆。参考模型 DeepSeek-V4.1-Flash。

两版共用同一套分类标准（存什么、不存什么、忘了会伤感情的事项）。

## 免责声明

完整内容见 [DISCLAIMER.md](DISCLAIMER.md)。要点：

1. 本项目当前为测试版（Beta），按「现状（AS IS）」提供，仅供学习、研究与个人实验参考，不提供任何明示或默示担保。
2. 记忆抽取、冲突合并、摘要与遗忘依赖大语言模型或规则执行，可能存在误记、遗漏、冲突或幻觉，关键信息请使用者自行核对与备份。
3. 请勿在缺乏加密与隔离的环境存入密码、密钥、支付卡、证件号等高敏感信息；接入第三方模型 API（如 DeepSeek 等）涉及数据外发与计费，相关合规与费用责任由使用者自行承担。
4. 第三方参考项目（mem0、Letta、Graphiti、MemOS、EverOS、LightRAG 等）仅作架构思路参考与公开链接引用，其版权与开源协议归原项目所有。

## 文件

| 文件 | 内容 |
| --- | --- |
| `constellation-rules-edition.md` | 方式一：分层、触发条件、整理节奏、实操经验、可复制的规则模板 |
| `constellation-full-edition.md` | 方式二：架构、DeepSeek V4.1 Flash 核实信息、GitHub 参考表、成本估算、关键机制 |
| `full-edition-prototype/` | 完整版 Python 参考原型，支持 `--mock` 离线自测、Markdown 导入导出 |
| `full-edition-prototype/mcp_server.py` | 完整版的零依赖 MCP Server（stdio），支持 `--selftest` 离线协议自测 |
| `DISCLAIMER.md` | 免责声明 |
| `LICENSE` | MIT 许可证 |

## 两版对照

| | Rules 版（常驻型 Agent） | 完整版（普通 AI 外挂管线） |
| --- | --- | --- |
| 适用 | 有原生记忆工具和文件能力，能自己判断该记什么 | 无状态聊天模型，没有记忆工具，不能自己整理 |
| 谁来整理记忆 | Agent 自己按规则当轮写入、取代、整理 | 外部管线：后台抽取、冲突判定、检索注入、离线整理 |
| 存储 | 平台记忆类型（behavior / user_profile / world / workstream）+ 外置文件 | 本地 SQLite + FTS5 + 星座连线边，可选向量 |
| 核心内容如何保持可见 | 核心 behavior 写短，场景细则外置，只留短指针 | 每轮固定注入核心块（身份、边界、情感锚点），其余按预算检索 |
| 新旧冲突 | 先停用旧条再写新条，不并列 | 判定 duplicate / supersede / conflict，旧条标记失效并保留历史 |
| 情感锚点 | 整理时不删，提起时克制 | `protected` 标记，自动归档永不触碰 |
| 额外成本 | 无额外模型调用 | 每轮若干次后台 Flash 调用，估算见完整版第 5 节 |
| 主要风险 | 依赖 Agent 自觉执行；整理过度会变拘谨 | 依赖抽取和判定质量；后台写入有一轮延迟 |

两版共用的标准：

- 必须存：明确要求记住的事、主动告知的长期要点、长期边界、已接未开工的长期事项。
- 忘了会伤感情（仅三条）：郑重谈及的家人、健康、承诺、纪念日或明确感情事件；因忘了而被补过一次的事；答应过且对方指望记住的承诺。
- 不存：琐事、一次性任务过程、操作步骤、未确认的猜测、联系方式与密码类敏感信息。
- 取代不并列；变更保留旧值；用户说忘掉就真正遗忘。

## 架构图

```text
                    星座计划
          ┌────────────┴────────────┐
     Rules 版                    完整版
  常驻 Agent 自己执行          外部管线替模型执行
          │                         │
  L0 人设底本（文件）          回复路径：改写 → 检索 → 预算注入 → 回复
  L1 核心 behavior                  │
  L2 情感锚点                  写入路径：原文 → 后台抽取 → 冲突/取代 → SQLite
  L3 用户事实 / world               │
  L4 workstream                定期整理：分组概述、归档（锚点除外）
  L5 外置场景文档 + 短指针      星座连线：实体关系边
```

## 快速开始

**Rules 版**

1. 打开 `constellation-rules-edition.md`，复制第 8 节模板，替换占位符，存为该 Agent 的 `notes/记忆管理规则.md`。
2. 在该 Agent 自己的 `behavior` 里写入第 9 节的一条短指针。
3. 按第 5 节在需要时整理，遵守第 6 节的经验：不过度瘦身、不堆否定句、场景细则外置。

**完整版**

1. 阅读 `constellation-full-edition.md`。
2. 运行离线自测（需要 Python 3，且其 `sqlite3` 支持 FTS5 trigram 分词）：

```bash
cd full-edition-prototype
python3 constellation.py --mock selftest
```

3. 导出 / 导入可读 Markdown：

```bash
python3 constellation.py export-md --out memories.md
python3 constellation.py --mock import-md --in memories.md          # 同步修改和新增
python3 constellation.py --mock import-md --in memories.md --prune  # 另外同步删除文件里删掉的条目
```

4. 支持 MCP 的客户端可以挂载完整版 MCP Server。通用配置示例（路径相对于仓库根目录，按客户端实际情况调整）：

**桌面端零额外 API 费用推荐配置（`--direct` 直写模式）**：适用于支持 MCP 的编码 / 桌面客户端，例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop。不需要配置任何外部模型 API Key。

```json
{
  "mcpServers": {
    "constellation": {
      "command": "python3",
      "args": ["full-edition-prototype/mcp_server.py", "--direct", "--db", "constellation.sqlite3"]
    }
  }
}
```

直写模式下，宿主模型自己提炼要记住的事实，再调用 `constellation_remember` 写入本地 SQLite。写入只做本地敏感信息拦截和本地重复检测；检索、导出、导入、整理和统计也都在本地完成。

也可以用离线规则模型启动：把 `--direct` 换成 `--mock`。离线协议自测：`python3 full-edition-prototype/mcp_server.py --selftest`。

5. 外部 API 模式：接入任意 OpenAI Chat Completions 兼容模型。**DeepSeek-V4.1-Flash 仅作为参考示例**，Kimi / Moonshot、GLM / 智谱、通义千问 Qwen、OpenAI、OpenRouter、本地 Ollama 等都可以使用，只需设置环境变量：

```bash
export LLM_API_KEY=...             # 不要把密钥写进文件
export LLM_BASE_URL=<服务商提供的 OpenAI 兼容地址>
export LLM_MODEL=<服务商提供的模型名>
python3 constellation.py chat
```

| 变量 | 作用 | 说明 |
| --- | --- | --- |
| `LLM_API_KEY` | 外部模型 API 密钥 | 优先读取。只放环境变量，不要写进文件 |
| `LLM_BASE_URL` | OpenAI 兼容接口的 base URL | 优先读取。填服务商文档给出的地址，程序会在其后请求 `/chat/completions` |
| `LLM_MODEL` | 模型名 | 优先读取。填服务商文档给出的模型名 |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 旧变量 | 仅在对应的 `LLM_*` 未设置时使用，旧配置不用改 |
| `LLM_SEND_THINKING` | 是否发送 `thinking` 扩展字段 | 默认只在沿用旧 DeepSeek 配置时发送；其他兼容接口默认不发送，避免因未知字段被拒绝。需要时可设为 `1` |

| 模型或服务（示例） | 怎么接 |
| --- | --- |
| DeepSeek（仅作参考示例） | 设置 `LLM_BASE_URL`、`LLM_MODEL` 为 DeepSeek 文档给出的值，或继续使用旧的 `DEEPSEEK_*` 变量 |
| Kimi / Moonshot | 同上，改成 Moonshot 文档给出的 OpenAI 兼容地址和模型名 |
| GLM / 智谱 | 同上，改成智谱文档给出的 OpenAI 兼容地址和模型名 |
| 通义千问 Qwen | 同上，改成阿里云文档给出的 OpenAI 兼容地址和模型名 |
| OpenAI | 同上，改成 OpenAI 文档给出的地址和模型名 |
| OpenRouter | 同上，改成 OpenRouter 文档给出的地址和模型名 |
| 本地 Ollama 等 | 同上，改成本地服务的 OpenAI 兼容地址和已下载的模型名；若本地服务不校验密钥，仍需设置一个非空的 `LLM_API_KEY` 占位值 |

各服务商的地址、模型名和价格以其官方文档为准，本文不列出具体值。

真实 API 调用尚未验证，使用前请自行测试。

## 状态

- 版本：v0.2.1-beta（测试版），文档为草案。
- v0.2.0-beta 新增：选型表的中间态说明、规则版防漂移口令、完整版 Markdown 导入导出、完整版零依赖 MCP Server。
- v0.2.1-beta 新增：免外部 API 的 `--direct` 直写模式；外部 API 模式改为通用 OpenAI 兼容配置（`LLM_*`，兼容旧的 `DEEPSEEK_*`）。
- 原型与 MCP Server 的离线自测已通过；真实模型 API 调用尚未验证。

## 署名与反馈

- 作者：LUOXUAN（GitHub: [ydlxst](https://github.com/ydlxst)）
- 反馈与问题：请通过本仓库的 [GitHub Issues](https://github.com/ydlxst/Constellation/issues) 提交。

## 许可证

本项目以 [MIT License](LICENSE) 发布。
