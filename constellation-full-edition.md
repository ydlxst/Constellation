# 星座计划 · 方式二：普通 AI · 完整版（独立外挂记忆管线）

版本：v2 草案，2026-12-25（UTC+8）

> **Beta / 测试版（v0.2.1-beta）**：本文仍在迭代，使用前请阅读 [DISCLAIMER.md](DISCLAIMER.md)。

> ### 🧭 【适用对象：普通 AI / 纯 API（无外挂记忆框架、不能自己整理记忆）】
>
> 本文是**版本 B｜完整版**，给没有接 AstrBot 等外挂记忆框架、不能自己整理记忆的普通对话模型 / API 使用，需要配合 [`full-edition-prototype/`](full-edition-prototype/) 的外部脚本运行。
>
> **中间态也用完整版**：自己搭建、带工具或插件能力，但没有自带原生托管记忆的 Agent（能外挂存储或接 MCP 的，例如各类 Agent 框架、桌面 MCP 客户端），统一归到完整版，也可以直接挂载 [`full-edition-prototype/mcp_server.py`](full-edition-prototype/mcp_server.py)。支持 MCP 的编码 / 桌面客户端（例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop）推荐使用「完整版 + `--direct` 直写模式 MCP」：零额外 API 费用，由宿主模型直接调用工具写入本地 SQLite。
>
> ❌ 若你用的是**自带持久记忆、但改不了底层记忆存储的封闭常驻型 Agent**，请改用 [`constellation-rules-edition.md`](constellation-rules-edition.md)，不需要本文和原型脚本。版本选择见 [README 的「先选版本，别下错」](README.md#choose-edition)。

适用对象：没有接入记忆框架（如 AstrBot）、没有文件或记忆工具、不能自己整理记忆的普通 / 无状态大模型。模型本身每轮只看到我们发给它的消息，记忆的抽取、判断、存储、检索、整理全部由模型外面的管线完成。
参考模型：**DeepSeek-V4.1-Flash**（API 模型名 `deepseek-flash`），**仅作为参考示例**。外部 API 模式使用通用的 OpenAI Chat Completions 兼容接口，可以换成其他兼容模型，见第 11 节。
参考实现：`full-edition-prototype/`。

---

## 1. 参考模型核实（2026-12-25 查阅官方页面）

| 项目 | 核实结果 | 来源 |
| --- | --- | --- |
| 官方名称 | DeepSeek-V4.1-Flash，2026-09-09 发布 | https://www.deepseek.com/en/news/deepseek-v4-1-flash/ |
| API 模型名 | `deepseek-flash`。旧名 `deepseek-v4-flash`、`deepseek-v4-flash-vision-exp` 仍可用，但对应模型已退役，请求由 V4.1-Flash 处理并按 Flash 价格计费 | https://api-docs.deepseek.com/quick_start/pricing/ |
| 当前模型版本 | 定价页标注 `DeepSeek-V4.1-Flash-1214` | 同上 |
| 架构 | 552B 参数 MoE；输入激活 8B、输出激活 16B；原生视觉理解 | 发布稿 |
| 上下文长度 | 1M | 定价页 |
| 最大输出 | 384K | 定价页 |
| JSON 输出 | 支持（`response_format: {"type": "json_object"}`）。官方提示：输出无法识别为 JSON 时，内容可能被替换成空格，需要在代码里处理空返回并重试 | https://api-docs.deepseek.com/guides/json_mode/ |
| 工具调用 | 支持 | 定价页 |
| 思考模式 | 默认开启思考，默认强度 high；可用 `{"thinking": {"type": "disabled"}}` 关闭 | https://api-docs.deepseek.com/guides/thinking_mode/ |
| 接口 | OpenAI 格式 base URL `https://api.deepseek.com`；也支持 Anthropic 格式 | 定价页 |
| 价格（每 1M tokens） | 输入缓存命中：空闲 $0.003 / 高峰 $0.006；输入缓存未命中：空闲 $0.15 / 高峰 $0.3；输出：空闲 $0.6 / 高峰 $1.2 | 定价页 |
| 峰谷时段 | 高峰为空闲价的 2 倍。高峰：周一至周五 UTC 01:00–04:00 和 06:00–10:00（即 UTC+8 09:00–12:00 和 14:00–18:00），中国法定节假日除外；其余时间及周末、节假日全天为空闲 | 定价页 |
| 并发上限 | 2500 | 定价页 |
| 延迟 / 速度 | 官方发布稿只说「更快的推理、更高的吞吐」，**没有给出具体延迟或 tokens/s 数字**。第三方测速不作为规格引用 | 发布稿 |

结论：V4.1-Flash 价格低、上下文长、支持 JSON 输出和关闭思考，适合承担记忆管线里频繁、结构化的后台调用。

---

## 2. GitHub 参考项目

以下信息于 2026-12-25 通过 GitHub 仓库页面 / API 核实。星数为当日快照，会变化。

| 项目 | 地址 | 许可 | 最近推送（UTC） | 它最擅长的 | 完整版借鉴什么 |
| --- | --- | --- | --- | --- | --- |
| Mem0 | https://github.com/mem0ai/mem0 | Apache-2.0 | 2026-12-16 | 面向 Agent 的即插即用记忆层。README 介绍 2026 年 4 月的新算法：单次调用、只追加的事实抽取；实体链接；语义 + BM25 + 实体多信号融合检索；按时间排序 | 借鉴「一轮一次抽取调用」和多信号融合检索。**不照搬只追加**：星座计划要求新旧冲突时取代旧条，否则改口后的偏好会同时存在 |
| Letta（原 MemGPT） | https://github.com/letta-ai/letta （README 说明当前源码在 https://github.com/letta-ai/letta-code ） | Apache-2.0 | letta 仓库 2026-10-18；letta-code 2026-12-25 | 有状态 Agent；核心记忆常驻上下文，档案记忆按需检索 | 借鉴「核心块常驻 + 档案按需检索」：每轮固定注入身份、边界、情感锚点，其余按问题检索 |
| Graphiti（Zep） | https://github.com/getzep/graphiti | Apache-2.0 | 2026-12-25 | 时序上下文图：事实带有效期，被取代时标记失效而不是删除；每个事实可追溯到原始 episode；语义 + 关键词 + 图遍历混合检索 | 借鉴时序取代（`valid_from` / `valid_to` / `superseded_by`）、失效不删除、记忆追溯到原文 |
| MemOS | https://github.com/MemTensor/MemOS | Apache-2.0 | 2026-12-25 | 记忆操作系统；本地插件使用 SQLite，混合检索 FTS5 + 向量；异步写入调度；支持自然语言反馈纠正记忆 | 借鉴本地 SQLite + FTS5 混合检索、异步写入、用户反馈纠正（用户说「不对」「忘掉」时改记忆） |
| EverOS（原 EverMemOS 地址现指向此仓库） | https://github.com/EverMind-AI/EverOS | Apache-2.0 | 2026-12-25 | 本地优先，记忆存成可直接打开的 Markdown 文件；用户画像 + 按日 episode；README 列出 AstrBot 集成 | 借鉴本地优先、可读可导出：完整版提供导出为 Markdown 的方向，方便用户审查记忆 |
| LightRAG | https://github.com/HKUDS/LightRAG | MIT | 2026-12-25 | 轻量知识图谱 RAG；图 + 向量双层；实体与关系；增量更新 | 借鉴轻量「星座连线」：实体—关系边，用于从一个实体扩展到相关记忆。不引入它的完整图谱服务 |

另外看过但未列入主表：

- Cognee https://github.com/topoteretes/cognee ：知识图谱记忆平台，接口为 remember / recall / forget / improve。
- memU https://github.com/NevaMind-AI/memU ：把个人记忆整理成 Wiki，后台定时把会话沉淀为记忆。
- LangMem https://github.com/langchain-ai/langmem ：区分对话中即时写入（hot path）和后台整理（background）两种记忆管理方式。完整版的「回复路径」与「后台写入 / 离线整理」分离与此思路一致。

---

## 3. 总体架构

```text
                 ┌────────────── 回复路径（用户在等）──────────────┐
用户消息 ──► 查询改写(Flash, 可省) ──► 检索：核心块 + FTS5/关键词 + 星座连线
                                              │
                                              ▼
                                   按预算拼装记忆块 ──► 对话模型生成回复 ──► 返回用户
                                              │
                 └────────────── 写入路径（回复之后，后台）──────────┘
回复完成 ──► 原文入库(episodes) ──► 后台抽取(Flash, JSON) ──► 敏感信息过滤
                                              │
                                              ▼
                              候选旧记忆 ──► 冲突/取代判定(Flash, JSON)
                                              │
                         新增 / 重复跳过 / 取代旧条(保留历史) / 标记冲突待确认
                                              │
                                              ▼
                              SQLite：memories + FTS5 + edges + audit
                                              │
                              定期离线整理：分组概述、归档低价值条目（锚点除外）
```

### 3.1 本地优先的存储

一个 SQLite 文件即可，不需要数据库服务：

| 表 | 作用 |
| --- | --- |
| `episodes` | 对话原文，作为记忆的来源依据 |
| `memories` | 记忆条目：类型、主体、属性槽 `slot`、正文、实体、重要度、是否受保护、状态（active / superseded / archived / forgotten）、有效期、取代关系、来源 |
| `memories_fts` | FTS5 全文索引，使用 trigram 分词以支持中文子串检索 |
| `edges` | 星座连线：主体→实体、实体↔实体的轻量关系边 |
| `summaries` | 离线整理生成的分组概述 |
| `audit` | 写入、取代、遗忘、拒绝写入的操作记录 |

向量检索为可选项：中文关键词 + trigram FTS 已能覆盖多数个人记忆查询。记忆量变大、同义表达检索不到时，再加一个本地嵌入模型或嵌入 API，把向量相似度作为第三路信号融合。原型暂未实现向量检索。

### 3.2 记忆类型

与 Rules 版的分层对应：

| kind | 含义 | 是否进入每轮核心块 |
| --- | --- | --- |
| `identity` | 称呼、身份等稳定信息 | 是 |
| `boundary` | 长期边界 | 是 |
| `anchor` | 忘了会伤感情的事项 | 是，且 `protected=1` |
| `preference` | 偏好 | 按检索 |
| `status` | 会变的现状（带「截至某日」） | 按检索 |
| `person` | 人物、地点、组织 | 按检索 |
| `workstream` | 进行中的长期事项 | 按检索 |
| `event` | 用户要求记住的其他事项 | 按检索 |

---

## 4. 各阶段与 DeepSeek V4.1 Flash 的对应

| 阶段 | 是否在回复路径上 | 建议设置 | 说明 |
| --- | --- | --- | --- |
| 查询改写 | 是 | `deepseek-flash`，关闭思考，JSON 输出，`max_tokens` 约 300 | 把当前问题和最近几句改写成检索词和实体。为省一次往返，也可以跳过模型，直接用本地关键词切分 |
| 回复生成 | 是 | 用户选定的对话模型；若也用 Flash，可按需要开关思考 | 记忆块放在 system 消息里 |
| 记忆抽取 | 否，后台 | Flash，关闭思考，JSON 输出 | 一轮一次调用，输出候选记忆和「要求遗忘」列表 |
| 冲突 / 取代判定 | 否，后台 | Flash，关闭思考，JSON 输出 | 只在找到候选旧记忆时调用 |
| 离线整理 | 否，定时或手动 | Flash，可开启思考（low） | 频率低，允许稍慢，换取更稳的归纳 |

后台任务关闭思考，是因为抽取和判定属于结构化分类任务，思考会增加输出 token 和等待时间。这个取舍是设计建议，没有做实测对比。

---

## 5. 成本与延迟预算（估算）

价格用第 1 节核实的官方单价。**token 数是假设值**，用来估算量级，不是实测。中文 token 数与字数的换算因分词而异，这里按「1 个汉字约 0.6–1 token」的粗略范围理解即可，实际以 API 返回的 usage 为准。

假设每轮：

| 调用 | 输入 tokens | 输出 tokens |
| --- | --- | --- |
| 查询改写 | 400 | 60 |
| 记忆抽取 | 1,200 | 250 |
| 冲突判定（假设每轮都触发） | 900 | 120 |
| 后台合计 | 2,500 | 430 |

按输入缓存未命中计算，每轮后台记忆开销：

- 空闲时段：2,500 / 1M × $0.15 + 430 / 1M × $0.6 ≈ **$0.00063**
- 高峰时段：2,500 / 1M × $0.30 + 430 / 1M × $1.2 ≈ **$0.00127**

折合每天 100 轮、每月 30 天（3,000 轮）：空闲约 $1.9，高峰约 $3.8。若提示词前缀稳定命中缓存，输入部分会更低，但后台提示较短，不宜把缓存命中当作保证。

回复本身的费用另算。注入的记忆块上限约为核心 1,200 字 + 检索 1,600 字，所以每轮额外输入有上限，不会随记忆总量增长。

延迟：

- 官方没有公布 V4.1-Flash 的延迟数字，本文不给具体秒数。
- 结构上，回复路径最多多一次很短的查询改写调用；抽取和判定在回复发出之后的后台线程执行，不阻塞用户看到回复。
- 代价是：刚说完的事实要等后台处理完，下一轮才一定能检索到。原型的自测会等待后台队列清空后再检查。

---

## 6. 关键机制

### 6.1 后台写入（write-behind）

回复先返回，再把这一轮放进队列，由后台线程抽取。后台失败只记日志，不影响对话。

### 6.2 抽取规则

抽取提示词沿用本项目的分类标准：

- 抽取：用户明确要求记住的事、主动告知的长期事实、长期边界、情感锚点、进行中的长期事项。
- 不抽取：闲聊琐事、一次性任务、玩笑、猜测。
- 同一属性使用同一个 `slot`（如「饮品偏好」「所在城市」），便于之后判断冲突。
- 正文一句一条、自包含、带来源日期。

### 6.3 时序取代与冲突处理

新记忆先找候选旧记忆：同一主体同一 `slot` 的有效条目，加上 FTS 检索到的相近条目。交给模型判定关系：

| 判定 | 处理 |
| --- | --- |
| duplicate | 不重复写入 |
| supersede | 写入新条；旧条状态改为 `superseded`，记录 `valid_to` 和 `superseded_by`，保留历史 |
| conflict | 写入新条，旧条保留，在审计里标记「待用户确认」 |
| unrelated | 正常写入 |

检索只取 `status='active'` 的条目，所以被取代的旧偏好不会再被当成现状注入。

### 6.4 情感锚点保护

- `anchor` 类型强制 `protected=1`。
- 离线整理和自动归档永远跳过受保护条目。
- 锚点只有在用户明确改口或要求遗忘时才改变。
- 锚点进入每轮核心块，但不要求回复主动提起；提示词中说明记忆仅供参考。

### 6.5 真正遗忘

用户要求忘掉某事时：

1. 找到提到该内容的有效条目，并顺着取代链找到它的旧版本。
2. 抹掉这些条目的正文和实体，状态改为 `forgotten`，删除相关的边。
3. 删除提到该内容的分组概述。
4. 审计日志中相关记录的正文也替换掉。
5. 对话原文中提到该内容或其相关实体的句子也替换掉。

原型按「忘掉 X」中的 X 及其实体做匹配，属于参考实现；更稳妥的做法是让用户确认将要遗忘的条目列表。

### 6.6 敏感信息

写入前用规则过滤邮箱、手机号、长数字卡号、密码和验证码。命中则拒绝写入并记录审计（审计不保存原文）。地址类信息难以用规则识别，需要在抽取提示词中禁止，原型尚未单独处理地址。

### 6.7 按预算检索与注入

1. 核心块：`identity`、`boundary`、`anchor` 中的有效条目，受保护和高重要度优先，上限 `CORE_BUDGET_CHARS`（默认 1,200 字）。
2. 检索块：查询改写得到检索词，三路取候选：FTS5、LIKE 关键词、星座连线邻居。按命中来源、重要度、是否受保护打分排序，上限 `RECALL_BUDGET_CHARS`（默认 1,600 字）。
3. 记忆块前后加标记，并注明「与当前对话冲突时以用户现在说的为准」。

### 6.8 定期离线整理（星座连线 / 归档）

- 按 `slot` 或类型分组，对两条以上的组生成一段概述。
- 归档低价值、未受保护的条目；受保护条目即使被模型列入归档也会被代码拦截。
- 星座连线在写入时建立：主体→实体、同一条记忆中共同出现的实体之间连边。检索时可由实体扩展到相关记忆。
- 建议频率：每天一次或累计一定轮数后一次，放在空闲时段运行以使用较低价格。

---

## 7. 与 Rules 版的关系

两版共用同一套「存什么、不存什么、忘了会伤感情」的标准。区别只在执行者：Rules 版由常驻 Agent 自己按规则读写记忆；完整版由外部管线替普通模型完成。详见 `README.md` 的对照表。

---

## 8. 原型现状与未完成项

已实现并在离线自测中验证：SQLite + FTS5 存储、后台写入、抽取、取代与去重、敏感信息过滤、核心块与预算检索、星座连线、锚点保护、整理归档、真正遗忘、重启后持久化。

未实现或仅部分实现：

- 向量检索（设计为可选）。
- 冲突条目的用户确认流程。
- 地址类敏感信息识别。
- 真实外部模型 API 调用：客户端已写好，但尚未联网验证。离线自测使用规则模拟模型，验证的是管线流程，不代表真实模型的抽取质量。

v0.2.1-beta 已补上 Markdown 导出和导入（见第 9 节），并新增 MCP Server（见第 10 节）。

---

## 9. 可读 Markdown 导入导出（v0.2.1-beta）

记忆库是 SQLite，不方便直接阅读和修改。`export-md` 把当前有效记忆导出成按层排列的 Markdown，用户可以直接改；`import-md` 把改过的文件同步回记忆库。

```bash
cd full-edition-prototype
python3 constellation.py export-md --out memories.md
# 手动编辑 memories.md
python3 constellation.py --mock import-md --in memories.md
python3 constellation.py --mock import-md --in memories.md --prune
```

导出格式：按 L0–L5 分层，每条一个块，标题是条目编号（如 `### M3`），下面列出层级、类型、标签、实体、重要度、受保护和更新时间，然后是正文。原型没有单独的置信度字段，用重要度（1–3）表示。L0 是人设底本文件，记忆库里通常为空。层级默认按类型推断：身份和边界为 L1，情感锚点为 L2，偏好、现状、人物和其他事项为 L3，进行中事项为 L4；在 Markdown 里改过的层级会被记住。

编辑规则：

- 修改：直接改正文，或改层级、类型、标签、实体、重要度。不要改标题里的编号。
- 新增：复制一个条目块，把标题改成 `### 新增`。
- 删除：删掉整个条目块。只有导入时加 `--prune` 才会同步删除；不加时，文件里缺少的条目保持不变。
- `--prune` 删除普通条目时将其归档，不再参与检索；删除受保护的情感锚点时，视为用户明确要求删除，会抹掉正文。

导入时的校验：

- 复用写入时的敏感信息过滤。新增或修改后的内容含邮箱、电话、卡号、密码、验证码时，该条被拒绝，原内容保留。
- 新增条目复用冲突 / 取代判定：重复内容跳过，同一属性的新说法会取代旧条，无法判断的记为冲突待确认。
- 修改后的正文若与另一条有效记忆完全相同，拒绝这次修改。修改后与同一属性的其他有效条目并存时，在审计里记为待确认。
- 文件格式有错误（层级、类型、重要度无效，编号重复，正文为空）时，整次导入不做任何修改。
- 编号指向已取代、已归档或不存在的条目时，该条不修改并在结果中说明。

导入命令会输出一份 JSON 结果，列出更新、未变、新增、重复跳过、敏感拦截、拒绝、删除和冲突。新增条目的冲突判定会调用模型；离线使用时加 `--mock`。

## 10. MCP Server（v0.2.1-beta）

`full-edition-prototype/mcp_server.py` 是一个只用 Python 标准库实现的 stdio MCP Server，消息为每行一条的 JSON-RPC 2.0。它复用 `constellation.py` 的存储和逻辑，适合支持 MCP 的客户端，尤其是选型表里的中间态 Agent。

支持的协议方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。

| 工具 | 作用 |
| --- | --- |
| `constellation_remember` | 写入一条记忆。直写模式下接受 `content`（兼容 `text`）及可选的 `layer`（默认 L2）、`kind`、`tags`、`entity`、`importance`、`protected`、`supersedes_id`，只做本地敏感信息拦截和本地重复检测；其他模式做敏感信息过滤和重复 / 取代 / 冲突判定 |
| `constellation_recall` | 按问题返回核心块和相关记忆 |
| `constellation_export_markdown` | 导出分层 Markdown，可写入指定文件 |
| `constellation_import_markdown` | 导入编辑后的 Markdown，可选 `prune` |
| `constellation_maintain` | 执行一次离线整理，不归档受保护锚点 |
| `constellation_stats` | 返回条目状态、受保护条目和连线数量 |

```bash
python3 full-edition-prototype/mcp_server.py --direct --db constellation.sqlite3 # 直写模式：不调用外部模型 API（推荐）
python3 full-edition-prototype/mcp_server.py --mock --db constellation.sqlite3   # 离线规则模型
python3 full-edition-prototype/mcp_server.py --db constellation.sqlite3          # 外部 API 模式：OpenAI 兼容接口，读取 LLM_API_KEY 等
python3 full-edition-prototype/mcp_server.py --selftest                          # 离线协议自测
```

**桌面端零额外 API 费用推荐配置（`--direct` 直写模式）**。典型场景是支持 MCP 的编码 / 桌面客户端，例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop。宿主模型自己提炼要记住的事实，再调用 `constellation_remember` 写入本地 SQLite，不需要配置外部模型 API Key。路径相对于仓库根目录，按客户端实际情况调整：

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

记忆库路径也可以用环境变量 `CONSTELLATION_DB` 指定；直写模式也可以用 `CONSTELLATION_DIRECT=1` 打开；离线规则模型也可以用 `CONSTELLATION_MOCK=1` 打开。MCP Server 尚未在具体客户端里实测，离线协议自测覆盖了 `initialize` → `tools/list` → `tools/call` 全链路。

---

## 11. 直写模式与通用外部 API 配置（v0.2.1-beta）

### 11.1 免外部 API 直写模式（`--direct`）

当完整版挂到支持 MCP 的编码 / 桌面客户端（例如 Antigravity、Grok Build 桌面端、Codex、Claude Code、Cursor、Claude Desktop）时，宿主模型本身就能提炼要记住的事实。直写模式让它直接调用工具写入本地 SQLite，不需要配置任何外部模型 API Key，也没有额外 API 费用。

```bash
python3 full-edition-prototype/constellation.py --direct remember --content "用户喜欢喝乌龙茶。" --layer L3 --tags 饮品偏好 --entity 乌龙茶
python3 full-edition-prototype/mcp_server.py --direct --db constellation.sqlite3
```

也可以设置环境变量 `CONSTELLATION_DIRECT=1`。

- 写入：`content` 为正文，兼容 `text`。可选 `layer`（L0–L5，默认 L2）、`kind`、`tags`、`entity`、`importance`、`protected`、`supersedes_id`。只做本地敏感信息拦截和本地重复检测。
- 检索、导出、导入、整理、统计全部在本地完成，不发出外部请求。
- 直写模式不做模型抽取：对话里哪些内容值得记，由宿主模型判断后再调用写入工具。

### 11.2 外部 API 模式：通用 OpenAI 兼容配置

**DeepSeek-V4.1-Flash 仅作为参考示例。** 任何兼容 OpenAI Chat Completions 接口的模型，例如 Kimi / Moonshot、GLM / 智谱、通义千问 Qwen、OpenAI、OpenRouter、本地 Ollama 等，只需修改 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` 即可使用。

| 变量 | 说明 |
| --- | --- |
| `LLM_API_KEY` | 优先读取的 API 密钥 |
| `LLM_BASE_URL` | 优先读取的 OpenAI 兼容 base URL，程序会在其后请求 `/chat/completions` |
| `LLM_MODEL` | 优先读取的模型名 |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 旧变量，仅在对应的 `LLM_*` 未设置时使用，旧配置不用改 |

| 模型或服务（示例） | 怎么接 |
| --- | --- |
| DeepSeek（仅作参考示例） | 填 DeepSeek 文档给出的地址和模型名，或继续使用旧的 `DEEPSEEK_*` 变量 |
| Kimi / Moonshot、GLM / 智谱、通义千问 Qwen、OpenAI、OpenRouter | 填对应服务商文档给出的 OpenAI 兼容地址和模型名 |
| 本地 Ollama 等 | 填本地服务的 OpenAI 兼容地址和已下载的模型名；若本地服务不校验密钥，仍需设置一个非空的 `LLM_API_KEY` 占位值 |

各服务商的地址、模型名和价格以其官方文档为准，本文不列出具体值。`thinking` 是部分服务商的扩展字段，默认只在沿用旧 DeepSeek 配置时发送；其他兼容接口默认不发送，需要时设置 `LLM_SEND_THINKING=1`。
