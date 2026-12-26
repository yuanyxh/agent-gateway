# agent-gateway

[English](README.md) | 简体中文

[![CI](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

面向桌面 Agent 的自托管 AI 能力层。它在模型之外提供 Agent 需要的能力 —— 持久记忆、代码索引、网页访问、内容质量评分与模型网关 —— 通过 MCP 和普通 HTTP 对外暴露。

本包可作为独立 Python 服务运行，也可由宿主作为子进程拉起。它不依赖任何桌面框架；宿主通过 MCP 工具、HTTP 端点与生成的 JSON 契约集成，不直接导入内部实现。

> 状态：0.1.0。公开接口可用，但次要版本之间仍可能变化。

## 功能

### 持久记忆

- **分层存储。** 热层用 mem0 保存原始事实，底层是嵌入式 Qdrant 集合；冷层把浓缩后的知识索引到另一个集合。两层共用一个嵌入模型和一份本地向量存储。
- **写入期治理。** 近似重复事实会去重，矛盾会被检查，同一 episode 的事实会分组成组，召回时一起返回。
- **生命周期控制。** 记忆在 active、superseded、archived、deleted 之间流转。重要条目可受保护，被取代的版本保持可追溯，不做原地覆盖。
- **记忆图。** SQLite 图记录版本链、episode 归属、派生关系、矛盾、关联条目、突触与事实，通过 `memory_graph` 和 `memory_expand` 暴露。
- **增长有界。** 定时任务归档陈旧条目、浓缩摘要并折叠摘要预算，热层不会无限增长。
- **关联网络。** episode 分组形成神经元，通过每日向量近邻搜索加 LLM 审查建立带权突触。边权使用原始余弦值，门槛由 `retrieval.network.minSynapseWeight` 控制（默认 0.62），稀疏 engram 编码负责候选排序。召回时经 attractor 激活扩散，共召回的记忆会强化突触；夜间重放补充低权推断边（14 天未审查则撤销）。每周任务把神经元分级为 active、warm、archive、trash，并在到期后物理清理。 <!-- overfit-allow: 配置默认值说明 -->
- **记忆锚点。** 有持久证据的实体升级为锚点；内置一个隐式自我锚点，规范名为 `self`，稳定实体 ID 由旧规范名按共享 uuid5 实体规则推导（不写 UUID 字面量）。运行期解析只读取已存储的 role/source；v7 旧行分类冻结在迁移模块内，`ensure_default_anchors` 不做任何语种打标。事实抽取对任意语言的第一人称自指标记 `role="self"` 与保留名 `self`，把原语种自指表面形式原样保留为自指别名，不依赖硬编码代词词表；CJK 单字自指别名使用词边界分词（缺分词器时回退 Unicode 脚本边界）避免复合词误命中，泛化标签只用于精确解析，不参与召回匹配。`anchor_worthy` 默认 false，按开放判定树判断：来源核心须直接陈述主体自身可跨情境保持的一般性画像属性，命题须为属性句而非情境句，归属须属于主体自身而非外部环境或非主体自身的状态、清单与归属；脱离语境画像价值与全部门控均须满足。来源体裁不决定真假，来源核心对主体持久属性的纠正或确认可满足；指令、规则、风格约束、对助手行为的要求与记忆系统自身元数据不是主体画像；来源中转述、引用其他记忆、记录、标签或他人结论，或把偏好、评价作为当次任务背景、依据、理由引用的，不构成当前来源直接陈述；长期持有或使用的具体个人对象、长期职责本身可为画像属性，具体性、单件、并列列举或非聚合表述不构成否定理由；外部环境、工具、设备、账号、平台或项目状态的配置、标识、清单、归属或操作记录仍为 false；若来源把软件、工具、终端或设备作为机器、系统、配置或操作环境中的现状、可用性或清单来描述，或从场景、操作或问题处理上下文归纳主体使用某工具，属于外部环境上下文，不是主体画像，不得因来源出现“仅”“使用”“长期”等措辞或对象客观上存在于主体环境就判 true；这里的环境清单不包括来源直接陈述主体自身长期持有或使用的个人物品，个人持有物即使以多项并举、分件或规格细节陈述仍属于主体自身长期属性；只有来源核心直接以主体自身长期属性、偏好或持有物为陈述重点且不是机器或场景现状或操作记录时才可满足，不要求来源体裁是画像介绍，来源在核实、纠正或确认语境中直接断言主体长期属性、偏好或持有物即满足该重点；来源描述主体在特定语境下对某个具体对象、主题或事项的一次性反应、顾虑、计划、判断、评价或选择属于情境句或当前状态，不得由单次对象语境自行升级为“持久”“长期”或“一贯”属性，除非来源直接以跨情境的一般属性或倾向陈述它而非针对当时对象；主体针对某个具体议题、对象或事项提出的观点、理论、概念、原则或设计主张属于议题内容或情境句，即使写成某人认为、理念、长期原则、偏好或标准，也不得由单次分享或讨论语境升格为主体的一般性倾向；长期职责或关系本身的事实及其起止时间、归属等关系细节属于该持久属性的组成部分，不因包含日期、项目或关系名称而自动判为情境句，长期职责或关系即使限定在具体项目、组织或关系范围或带有起止时间仍可为持久属性，纯当前项目分工或任务归属仅指当次任务中的临时分工与归属而不指主体的长期职责或关系本身；不预设领域、属性、类别、关键词或来源标题关键词白名单，`anchor_worthy` 不与 `category` 绑定。初次判定为 `true` 的候选在写入与重判路径经独立 `anchor_validate` 语义复核（输入含来源记忆 title/context/fact；要求来源文本非空且 `subject_bound`、`session_independent`、`source_direct`、`source_about_subject`、`personal_attribute`、`stable_general`、`profile_value` 与非空可追溯 `anchor_reason` 同时满足；明确判否（`anchor_worthy=0`）或任一必需 gate 显式为 0 写 false；gate 缺失或为 None、理由为空、来源缺失、响应结构不完整、校验不可用或失败保留 `anchor_worthy=NULL` 交自动重判）。锚点按查询文本解析，精确别名优先，其次用同模型向量相似度（余弦 ≥ 0.55），并把有界画像注入 `recall`；`anchor_get` 和 `anchor_list` 返回完整画像与目录。事实抽取与矛盾判定只使用原始正文。

### 检索

- 稠密热记忆、稠密冷记忆、全量词面记忆臂、笔记关键词兜底与关联臂经同一管线融合并过门控。
- `LexicalMemoryArm` 全量扫描活跃 `memory_nodes`，使用 IDF 加权原始关键词与 CJK bigram，分数封顶 0.60，只填补语义候选留下的缺口。`SemanticArm` 同时匹配 `entity_aliases`。
- 召回延迟路径：热层元数据更新直接合并 Qdrant payload（过滤身份键并写 UTC `updated_at`），不调用 mem0 `update` 重嵌入全文；mem0 查询嵌入复用 `embed_query` 缓存，重排线程数取 `min(8, CPU)`，锚点阶段与检索管线并行，episode 扩展四路子阶段并行；不改变召回阈值、融合权重与排序语义。
- 相关性下限按嵌入模型分别校准，换模型后可重新校准。
- 管线限额、词面评分、召回扩展、关联扩散、attractor 权重、网络门槛与搜索排序阈值都在 `agent-gateway.yaml` 的 `retrieval.*` 下；每个信号有独立开关，省略的键沿用基线值。
- 召回响应分层返回：`results` 只放确认命中（可为空），`candidates` 放未确认的入口并附 `reason`（`below_floor` 或 `filter_miss`），`status` 为 `ok`、`weak_match`、`candidates_only` 或 `empty`。被 reranker 拒绝的行会被丢弃。低于下限但被 reranker 接受的近邻占据空闲槽位并标记 `promoted_candidate`，同时报告 `weak_match`；没有空闲槽位时保留为 `below_floor` 候选。被 reranker 拒绝的词面记忆命中以 `rerank_rescued` 回到 `results`，救回的行不会排在 rerank 通过的行之前。追踪元数据可把结果关联回来源臂；网页读取失败时会把 `error_code` 记入追踪的 `error`。

### 项目理解

- 常驻的 tree-sitter 索引器为每个项目建立符号与调用图，支持 Python、Swift、JavaScript/TypeScript/TSX、Java、Kotlin、Objective-C 与 Vue。
- `project_lookup` 返回定义及一跳调用方上下文；`project_impact` 沿调用方或被调方遍历，估算改动影响面。
- 工作区路径的项目推断优先使用 `memory.projects`（或 `MEMORY_PROJECTS` JSON）里的项目名，其次回退到仓库目录名。

### 网页访问

- `websearch_engine` 查询可配置的搜索引擎（Bing、DuckDuckGo、Brave、Sogou、360、Baidu、Marginalia）；Google 可通过外部命令 provider 接入。内置搜索缓存、单引擎限流与可选的首页抓取。
- `read_url` 使用 trafilatura 把页面转成 Markdown，短页或空页回退到轻量转换器，并剔除样板内容。提取后的 Markdown 会按抓取 URL 绝对化相对链接并合并分离的标题文本；回退转换器保留代码块的缩进与空行。读取顺序为本地抓取 → 代理层 → 宿主注入的离屏渲染器（仅 `/api/read` 传 `render: true` 时使用 `GATEWAY_RENDER_PROVIDER`），渲染出的 HTML 走同一条转换链。
- 读取失败返回 `ok: false`、`error_code`、`failure_kind` 和 `hint`。`failure_kind` 取值包括 `paywall`、`network_ssl`、`network_error`、`fetch_failed`、`renderer_unavailable`、`render_timeout`、`render_failed`、`empty_content`、`login_shell`、`blocked` 或 `unknown`。付费墙检测扫描转换后的正文与 HTTP 401/402/403 响应体中的订阅标记；HTTP 402 或 401/403 带标记时以 `paywall` 失败。普通 401/403/429 仍会经代理层重试，所有层都失败时归为 `blocked`。被拒主机来自 `read.unsupportedHosts`（或 `READ_UNSUPPORTED_HOSTS` JSON），默认列表为空。

### 内容质量评分

- `services/quality` 通过可配置管线评分原始内容：先做确定性规则门槛，再走插件引擎链（`rules`、`llm`，自定义引擎按名称注册）。规则引擎在原始正文上度量结构：短文本、链接过多与行变化过低信号，参考/说明页（代码、表格、链接占比高而连续正文低于 `quality.rules.referenceProseCeiling`）以及成段正文不足（`minProseChars` / `minProseRatio`）。结构不达标的条目直接短路为 0 分，不调用 LLM。
- 画像定义提示词、最大输入字数、引擎链与加权维度。默认画像按深度、原创性、证据、信息密度与可操作性给出 0–100 整数分，再加权汇总总分。LLM 响应还必须给出内容形态 `form`（`article`、`announcement`、`reference`、`news_brief`、`aggregation`、`other`）、四个质量门槛（`analysis`、`mechanism`、`evidence`、`value`）以及每个为真门槛的 `evidence` 逐字引文；引文会与正文核对（缺失或改写即该门槛不成立并重试）。非 `article` 形态得分封顶 `nonArticleCap`（默认 45）；`article` 形态已验证门槛少于 3 项时封顶 `gateDeficientCap`（默认 55）。`types` 只包含带正文逐字证据的已配置 `filter_types` 命中项，不再输出内置标签。
- 每条结果携带 `kind`（`article` 或 `digest`）、`category`（`text`、`media`、`document`、`other`）、`form`、`gates`、`types`、必需的 `deduction` 字段与 `reasons`。截断作为预检信号传入，也参与缓存键。
- 各项结果互相隔离。批量请求默认 180 秒截止，拒绝超过 50 条或总计 600000 字符的请求，并按项返回错误码与部分结果。
- 配置位于 `quality.*`，可用 `QUALITY_*` 环境变量覆盖：单次 LLM 调用 60 秒、并发 4、最多两次尝试、5 次失败后熔断 30 秒、内容哈希缓存 TTL 30 天、`quality.sqlite` 事件保留 30 天。可观测性包括 `quality.log`、`GET /api/quality/stats?days=7`、`/health` 中的 `quality` 状态以及每条响应的追踪 id。LLM 无效响应会记录 `reason`（`json_not_object`、`missing_json_keys`、`invalid_fields`、`evidence_unverified`）、`attempt/attempts` 与安全细节（缺失键、字段或 gate 名），不记录用户正文或原始模型响应。

### 模型网关

- Token 代理在 `/v1/*` 接收 Anthropic 与 OpenAI 两种协议流量，并提供 `/open/*` 与 `/raw/*` 别名；`/raw` 透明转发，跳过全部内容改写。
- 请求按精确模型名在多 provider 间路由，可重映射上游模型。Provider URL 只写基础地址、不带协议路径，代理根据客户端与 provider 协议拼接 `v1/messages` 或 `v1/chat/completions`。
- 流式响应、`gzip`/`deflate`/`br`/`zstd` 解码、SSE 用量提取与逐请求记账统一在一处处理。
- 可选改写包括向每条真实用户消息注入规则、工具输出压缩、重复 skill 去重以及逐请求注记改写内容。请求 profile 可跳过全部内容改写并覆盖路由模型：Claude Code 安全分类器 profile（白名单客户端、非流式、无 tools、消息数不超过 2）跳过所有改写并改路由到配置的分类器模型（`server.proxy.classifierModel` / `MODEL_PROXY_CLASSIFIER_MODEL`；留空保持请求原模型），保证严格 verdict 格式不被破坏；分类器 profile 还把小于 256 的 `max_tokens` 提升到 256，空输出、无标签、非文本结构或坏 JSON 的 verdict 时向上游重试一次，并在非流式 200 响应侧把含唯一明确 `<severity>N</severity>` 的输出归一化为严格 verdict（不可修复时原样透传，保持 fail-closed，仅记录形态摘要），Claude 专属逻辑集中在 `proxy_claude_classifier.py`；只返回单个 JSON 对象的结构化回复同样跳过注记。
- 用量写入 SQLite，通过 `/usage/summary`、`/usage/tools`、`/usage/layers` 查询。每个请求都有追踪 id：响应头带 `X-Trace-Id`，同一 id 写入用量表与网关日志表。
- 直接 LLM 调用统一走同一客户端：单次读取超时来自 `llm.timeout` 且连接阶段有短上限；仅瞬时故障（超时、连接/协议错误、HTTP 429 与 5xx）按指数退避重试，且只有后台调用方最多尝试两次；HTTP 400/401/402/403 与其他失败不重试。失败携带结构化分类（`timeout_read`/`timeout_connect`/`timeout_write`/`timeout_pool`、`connection`、`protocol`、`http_auth`/`http_quota`/`http_rate_limit`/`http_client`/`http_server`、`invalid_response`、`no_choices`、`no_content`、`empty`、`truncated`、`unconfigured`、`unknown`），并在 `llm_client.log` 写入结构化 JSON 行（`llm_call_ok`/`llm_call_retry`/`llm_call_failed`/`llm_not_configured`，含 timestamp、label、kind、attempt/attempts、duration 与重试延迟）。失败分类、重试常量、HTTP 状态分类与系统提示词折叠模板统一由 `core/llm_contract.py` 定义，并经 `contracts/prompts.json` 导出给宿主生成常量。

### 服务网格

- Agent 之间通过存放在 `server.mesh.dataDir` 下的 JSON 服务卡互相发现与通信，暴露为 `/mesh/*` REST 路由和 8 个 `service_*` MCP 工具。
- 超过 `heartbeatTtlSeconds` 未心跳的卡片会过期，但在注销前仍可读取。投递为尽力而为：失败返回 `target_offline`（附 `startable`）或 `peer_unreachable`。
- `server.mcp.bind` 不是回环地址时必须配置 `server.mesh.token`：REST、MCP 与 `/mesh/*` 都要求 `Authorization: Bearer <token>`，缺少 token 时服务拒绝启动。

### 本地优先

- `agent-gateway.yaml` 是唯一配置源，环境变量可覆盖单项值。
- 向量数据、缓存、日志与 SQLite 数据库都留在 `GATEWAY_HOME` 与 `GATEWAY_CACHE` 下。
- 没有托管控制面，没有遥测。嵌入模型只下载一次，之后由本地缓存提供。

## 架构

```mermaid
flowchart TD
    Client["Desktop agent / MCP client"] -->|MCP streamable HTTP| Edge["services.edge.server"]
    Client -->|HTTP| REST["/api/*"]
    Client -->|Anthropic / OpenAI traffic| Proxy["services.proxy.token_proxy"]

    Edge -->|IPC| Worker["services.memory.worker"]
    Edge -->|IPC| Scheduler["services.scheduler.worker"]
    Edge --> Web["Search / read"]
    Edge --> Mesh["Mesh registry"]
    Worker --> Memory["Hot + cold memory"]
    Worker --> Graph["Code graph / notes"]
    REST --> LLM["llm.client"]
    REST --> Summ["Summarize"]
    REST --> Quality["Quality scorer"]
    Proxy --> Upstream["LLM providers"]

    Memory --> Qdrant[("Qdrant (local)")]
    Memory --> MemGraph[("SQLite memory graph")]
    Graph --> TS["tree-sitter"]
    Web --> Fetch["trafilatura / HTTP"]
```

| 模块 | 路径 | 职责 |
| --- | --- | --- |
| CLI | `src/agent_gateway/cli/` | `agent-gateway` 入口、服务托管、契约导出 |
| Core | `src/agent_gateway/core/` | 配置、路径、日志、端口、提示词、l10n、生命周期常量 |
| LLM | `src/agent_gateway/llm/` | 模型调用唯一出口 |
| Edge | `src/agent_gateway/services/edge/` | MCP/REST/Mesh 入口、租户路由与 IPC 客户端 |
| Workers | `src/agent_gateway/services/memory/`、`scheduler/`、`runtime/`、`ipc/` | memory/scheduler worker、运行时与 IPC |
| Protocol | `src/agent_gateway/services/mcp/`、`protocol/`、`rest/` | 工具处理器与共享 REST/工具注册表 |
| Memory | `src/agent_gateway/services/memory/` | 记忆图、锚点、事实、关联、网络、保留与浓缩 |
| Retrieval | `src/agent_gateway/services/retrieval/` | 管线、检索臂、融合、门控、校准与追踪 |
| Graph | `src/agent_gateway/services/graph/` | tree-sitter 索引器、解析器、语言支持 |
| Search / read | `src/agent_gateway/services/search/`、`read/`、`fetch/`、`markdown/` | 搜索引擎、页面抓取与 Markdown 转换 |
| Proxy | `src/agent_gateway/services/proxy/` | Token 代理、provider 路由、改写、用量记账 |
| Quality | `src/agent_gateway/services/quality/` | 内容质量评分、缓存与统计 |
| Summarize | `src/agent_gateway/services/summarize/` | 记忆摘要管线 |
| Mesh | `src/agent_gateway/services/mesh/` | 服务卡、节点路由与消息投递 |

`llm.client` 是模型调用唯一出口。可选的系统提示词会与正文折叠为单条 user 消息（`---system_prompts` … `---system_prompts`，随后 `---content` … `---content`）；系统提示词为空时保持纯正文，不发送 `role=system` 消息。

## 环境要求

- Python 3.12 或更高版本。
- 用于存放 Qdrant 数据与嵌入模型缓存的本地目录。
- 不需要 Node.js 或任何 JavaScript 运行时；图索引器与全部服务都是纯 Python 加 tree-sitter 语法包。

## 安装

从源码安装：

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
. .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

`memory` extra 依赖 `mem0ai[nlp]>=2.2,<3.0` 以稳定带入 spaCy，`requirements.lock` 记录解析后的完整依赖集。

extra 相互独立，按需安装：

| Extra | 安装内容 |
| --- | --- |
| `server` | MCP 服务、HTTP 层、页面抽取 |
| `memory` | `mem0ai[nlp]`（稳定带入 spaCy）、fastembed、numpy、Qdrant 客户端 |
| `proxy` | aiohttp 与 Brotli/zstd 解码器 |
| `dev` | mypy 与 pip-audit（仅开发用） |

构建分发用 wheel：

```bash
python -m build
```

wheel 包含提示词与语言文件，宿主可直接安装到隔离环境，无需复制源码。

## 快速开始

创建配置根目录：

```bash
mkdir -p ~/.config/agent-gateway
export GATEWAY_HOME="$HOME/.config/agent-gateway"
```

写入 `~/.config/agent-gateway/agent-gateway.yaml`：

```yaml
server:
  mcp:
    enabled: true
  proxy:
    enabled: false

memory:
  qdrantPath: ~/.config/agent-gateway/data/qdrant
  embedder:
    model: sentence-transformers/all-MiniLM-L6-v2

notes:
  dir: ~/notes
```

检查环境并启动 MCP 服务：

```bash
agent-gateway --check
agent-gateway --serve --service mcp
```

首次启动会把嵌入模型下载到缓存。服务监听 `http://127.0.0.1:9001`，把 MCP 客户端指向 streamable HTTP 端点：

```json
{
  "mcpServers": {
    "agent-gateway": {
      "url": "http://127.0.0.1:9001/mcp"
    }
  }
}
```

`/health` 报告存活状态。若 `server.mcp.port` 为 `0`，CLI 会探测空闲端口并把结果记录在 `GATEWAY_HOME/runtime/`。`--serve` 默认 `--service all`，可同时启动两个服务。

### 启用模型网关

添加一个或多个 provider 并启动代理：

```yaml
server:
  proxy:
    enabled: true
    port: 8613
    providers:
      - name: anthropic
        url: https://api.anthropic.com
        apiFormat: anthropic
        apiKey: "your-key"
        models: [claude-sonnet-5-5]
```

```bash
agent-gateway --serve --service proxy
```

把客户端的 base URL 指向 `http://127.0.0.1:8613`。

### 配置内容质量评分

REST 端点在默认配置下即可使用。可在 `quality` 下覆盖：

```yaml
quality:
  enabled: true
  pipeline: [rules, llm]
  llm:
    timeout: 60
    maxTokens: 1024
    concurrency: 4
    maxAttempts: 2
    circuitThreshold: 5
    circuitCooldown: 30
  rules:
    minChars: 200
    minProseChars: 400
    minProseRatio: 0.30
    referenceRatio: 0.45
    referenceProseCeiling: 0.30
    nonArticleCap: 45
    gateDeficientCap: 55
    linkHeavyRatio: 0.5
    lowVarietyMinLines: 5
    lowVarietyRatio: 0.5
  cache:
    enabled: true
    ttlDays: 30
    maxEntries: 20000
  observe:
    statsRetentionDays: 30
  profiles:
    default:
      prompt: quality_score
      maxChars: 12000
      dimensions:
        - {name: depth, weight: 0.25, description: Technical depth}
        - {name: originality, weight: 0.20, description: Original insight}
        - {name: evidence, weight: 0.20, description: Concrete facts}
        - {name: density, weight: 0.20, description: Information density}
        - {name: actionability, weight: 0.15, description: Actionable methods}
```

`quality.enabled`、`pipeline`、`llm`、`cache`、`observe` 有 `QUALITY_*` 环境变量覆盖；`quality.rules.*` 从 `agent-gateway.yaml` 读取（`minChars` 另有 `QUALITY_RULES_MIN_CHARS`）。新增引擎时在 `services/quality/engines.py` 实现 `ScorerEngine.evaluate` 协议，调用 `register_engine(name, factory)` 注册，再把名称写入 `quality.pipeline` 或画像的 `engines`。

## MCP 工具

服务暴露 16 个核心工具：

| 工具 | 用途 |
| --- | --- |
| `remember` | 写入一条事实，可带上下文、类型、来源、重要度与生命周期关联 |
| `remember_batch` | 一次写入多条事实 |
| `recall` | 检索热记忆、冷知识与笔记；命中的锚点放在 `anchors` 中返回 |
| `memory_get` | 按 id 读取一条记忆，包含已归档条目 |
| `memory_expand` | 沿内存中的神经元图跳转，不查 SQL、不做嵌入、不调用 LLM |
| `memory_graph` | 沿版本、episode、派生、争议、提及、突触或关联边追踪 |
| `anchor_get` | 按实体 id、名称或别名读取一个记忆锚点及其全部强锚点事实、证据、最多三跳关联锚点画像与缓存摘要（`refresh` 异步入队刷新） |
| `anchor_list` | 列出活跃记忆锚点及摘要预览/状态；隐式自我锚点默认隐藏 |
| `catch_up` | 按天数读取近期记忆，支持分页 |
| `forget` | 删除一条记忆或一个知识点 |
| `set_memory_processed` | 设置或清除记忆的处理位 |
| `project_lookup` | 查找符号或文件定义，并附带一跳调用方 |
| `project_impact` | 沿调用方或被调方遍历，估算改动影响面 |
| `websearch_engine` | 联网搜索，可选把首页抓取为 Markdown |
| `read_url` | 将页面转为 Markdown，支持代理层与宿主渲染器 |
| `tool_resource` | 按指令加载内置参考文档或脚本 |

8 个网格工具包装 `/mesh/*` API：`service_register`、`service_deregister`、`service_list`、`service_probe`、`service_send`、`service_inbox`、`service_heartbeat` 和 `service_start`。

`<notes>/MCP/Skills` 下的技能也会作为无参工具暴露。

## HTTP API

MCP 服务在同一端口提供通用 REST 能力：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/health` | 存活检查，包含 quality 状态 |
| `POST` | `/api/summarize` | 按指令总结文本 |
| `POST` | `/api/read` | 抓取 URL 并转为 Markdown |
| `POST` | `/api/llm/chat` | 执行一轮 LLM 对话 |
| `POST` | `/api/quality/score` | 评分单条内容 |
| `POST` | `/api/quality/score_batch` | 最多评分 50 条，逐项返回结果 |
| `GET` | `/api/quality/stats` | 质量计数器、分数桶、延迟与错误 |
| `POST` | `/api/memory/add_knowledge` | 写入冷层知识点 |
| `GET` | `/api/memories/recent` | 列出近期记忆，支持游标/偏移分页（`truncated`/`has_more`/`next_offset`）；坏时间戳记录会跳过并计数 |
| `POST` | `/api/memories/processed` | 更新记忆处理状态 |
| `POST` | `/api/memories/status` | 设置生命周期状态 |
| `GET` | `/api/memories/archive` | 查询归档物理迁出状态（`hot_archived`、`archive_points`） |
| `POST` | `/api/memories/archive` | 触发归档物理迁出：`action` 为 `run` 或 `rollback` |
| `GET` | `/api/memory/schedules` | 只读查询归档/浓缩/重放/对账调度状态与追踪字段 |
| `POST` | `/api/memory/snapshot/export` | 导出冷/热 Qdrant 存储为可续跑分片与 `manifest.json` |
| `POST` | `/api/memory/snapshot/restore` | 校验快照并原子恢复到冷/热 Qdrant 目录 |
| `POST` | `/api/consolidation/run` | 执行浓缩，可 dry-run |
| `GET` | `/api/retrieval/stats` | 检索计数器 |
| `POST` | `/api/retrieval/rebuild` | 重建向量索引 |
| `GET` | `/api/retrieval/rebuild/status` | 重建进度 |
| `POST` | `/api/retrieval/diagnose` | 诊断某个查询的检索过程 |
| `POST` | `/api/retrieval/calibrate` | 校准相关性下限 |

归档 pass 始终把热层归档点物理迁出到同存储的归档 collection；`POST /api/memories/archive` 支持 `run`（触发一次归档 pass）与 `rollback`（把全部归档点搬回热层）。`memory_get` 与生命周期恢复支持热层/归档层读取与搬移。

记忆快照也可完全离线通过 `memorySnapshot` 模块入口（`export`、`restore`、`validate`）执行，宿主 Setup 可在启动 MCP 服务前完成校验或恢复。归档内快照目录相对路径为 `snapshots/memory`；manifest 记录 schema/embedder 身份、collection 向量配置与点数，恢复会先完整校验快照，再把旧目录移入 `.trash` 并原子落位。未完成快照从已保存分片与游标续跑（热层目录尚未存在也可）；失败快照重导时把旧目标移入 `.trash` 后按源数据重建。服务未运行时离线导出可用；若其它进程持有本地 Qdrant 锁则返回 `snapshot_locked`。

Token 代理额外提供：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| 任意 | `/v1/{path}` | Anthropic/OpenAI 兼容转发 |
| 任意 | `/open/{path}` | 旧版别名 |
| 任意 | `/raw/{path}` | 透明转发，不做改写 |
| `GET` | `/health` | 存活检查 |
| `GET` | `/usage/summary` | Token 用量汇总 |
| `GET` | `/usage/tools` | 按工具的调用统计 |
| `GET` | `/usage/layers` | 请求级用量记录 |

### 服务网格路由

同一 MCP 端口提供 `/mesh/*`。服务卡是 `server.mesh.dataDir` 下的 JSON 文件；超过 `heartbeatTtlSeconds` 未心跳的卡片会过期，但在注销前仍可读取。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/mesh/register` | 注册或更新服务卡（仅回环） |
| `POST` | `/mesh/deregister` | 把服务卡移入 `.trash`（仅回环） |
| `POST` | `/mesh/send` | 投递消息，属主在别处时转发到节点 |
| `POST` | `/mesh/heartbeat` | 刷新存活状态与可选状态文本 |
| `GET` | `/mesh/services` | 列出服务卡，合并可达节点 |
| `GET` | `/mesh/services/{id}` | 读取单个服务卡 |
| `GET` | `/mesh/health` | 网格存活检查 |

`server.mesh.peers[].name` 必须等于对端自己的 `server.mesh.gatewayId`。`server.mcp.bind` 不是回环地址时必须配置 `server.mesh.token`，并建议配置 `server.mesh.advertiseUrl` 为远程客户端实际访问的基址（如 `http://192.168.1.10:9001`）。该地址必须包含 `http://` 或 `https://` scheme，缺少 scheme 的值会被忽略并输出启动告警；它用于派生 Host/Origin 白名单，未配置时按 `server.mcp.bind`（`0.0.0.0`/`::` 时取主机名）与监听端口推导，非回环绑定会在启动时输出告警。MCP（`/`、`/mcp`）、REST 与 mesh 路由的 Host/Origin 校验统一由外层安全中间件执行：携带有效 token 的请求可用任意合法 Host 通过，但 Origin 校验仍然生效；回环请求的非法 Host/Origin 仍会被拒绝。

```yaml
server:
  mcp:
    bind: 127.0.0.1
  mesh:
    enabled: true
    gatewayId: gw-local
    dataDir: ~/.config/agent-gateway/mesh
    advertiseUrl: http://192.168.1.10:9001
    heartbeatTtlSeconds: 120
    peers:
      - name: gw-b
        baseUrl: http://10.0.0.2:9001
```

## 配置

除非 `GATEWAY_CONFIG` 指向其他文件，`agent-gateway` 读取 `$GATEWAY_HOME/agent-gateway.yaml`。优先级为环境变量 > YAML > 内置默认值。`contracts/config.json` 中的全部键（含 `QDRANT_PATH`、`QDRANT_URL`、`QDRANT_API_KEY`、`FASTEMBED_CACHE_PATH`、`EMBEDDER_MODEL`、`EMBEDDER_IDLE_UNLOAD_SECONDS`、`MCP_SYNONYMS`、`MCP_TOOL_DEFAULTS`、`MODEL_PROXY_*`）统一经 `core.config` 解析；默认值由 `GATEWAY_HOME`/`GATEWAY_CACHE` 派生，不依赖宿主注入；稠密嵌入器与 Qdrant/bm25 稀疏编码器都从该缓存目录加载。YAML `server.proxy.clientAccel` 与 `server.proxy.clientText` 同时接受 `replaceDefaults` 与 `replace_defaults`，映射为加载器的 `replace_defaults`（默认 false）。

| 变量 | 用途 |
| --- | --- |
| `GATEWAY_HOME` | 状态根目录，默认 `~/.config/agent-gateway` |
| `GATEWAY_CONFIG` | 显式配置文件 |
| `GATEWAY_CACHE` | 缓存根目录，默认 `~/.cache/agent-gateway` |
| `GATEWAY_PROJECT_DIR` | 租户 root 下的相对项目状态目录；未设置时默认解析为 `<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/` |
| `GATEWAY_LANG`、`GATEWAY_LOG_MAX_SIZE`、`GATEWAY_LOG_BACKUP_COUNT` | 语言与日志轮转 |
| `MCP_PORT`、`MODEL_PROXY_PORT` | 服务端口 |
| `QDRANT_PATH`、`QDRANT_URL`、`QDRANT_API_KEY`、`FASTEMBED_CACHE_PATH`、`EMBEDDER_MODEL`、`EMBEDDER_DOC_PREFIX`、`EMBEDDER_QUERY_PREFIX` | 向量存储与嵌入模型 |
| `GATEWAY_TENANTS`、`GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID` | 边缘与工作进程多租户上下文 |
| `AI_API_KEY`、`AI_LLM_TIMEOUT`、`SUMMARY_MODEL`、`SUMMARY_API_URL` | 模型访问 |
| `RETRIEVAL_TRACE`、`RETRIEVAL_TRACE_DAYS` | 检索追踪 |
| `GATEWAY_SEARCH_*` | 搜索引擎列表、顺序、provider 与运行时限 |
| `QUALITY_*` | 内容质量评分的开关、预算、缓存与画像 |
| `MEMORY_PROJECTS` | 项目推断用的项目名 JSON 数组 |
| `MEMORY_ANCHORS_*` | 记忆锚点升级、模糊匹配与召回注入上限 |
| `READ_UNSUPPORTED_HOSTS` | `read_url` 拒绝的主机 JSON 数组（`unsupported_site`） |
| `GATEWAY_RENDER_PROVIDER` | `/api/read` 使用的宿主离屏渲染命令 |

设置 `EMBEDDER_DOC_PREFIX` 或 `EMBEDDER_QUERY_PREFIX` 会改变嵌入输入。启用任一前缀的部署在升级后必须调用 `POST /api/retrieval/rebuild` 并指定 `target=hot` 重建热索引，使此前未带前缀写入的向量重新嵌入；两者均未配置的部署不受影响。

设置 `memory.qdrantUrl`（或 `QDRANT_URL`）后记忆存储切换到共享 Qdrant 服务；`memory.qdrantApiKey`（或 `QDRANT_API_KEY`）提供对应 API key。共享模式下冷热 collection 自动带租户命名空间，快照导出/恢复与检索重建只允许当前租户 collection；未设置时沿用租户根本地 Qdrant 路径与旧 collection 名。

`agent-gateway.yaml` 主要配置段：

| 配置段 | 内容 |
| --- | --- |
| `llm` | API key、base URL、模型与超时 |
| `language`、`logging` | 界面/提示词语言与日志轮转 |
| `server.mcp`、`server.proxy` | 开关、端口、provider、客户端加速、分类器模型、输出过滤、工具输出去重、响应注记 |
| `server.mesh` | 网关 id、数据目录、心跳 TTL、节点与 token |
| `memory`、`notes` | Qdrant、嵌入模型、记忆限额、保护阈值、锚点、神经元/大脑调优、笔记路径与规则 |
| `search`、`quality` | 搜索引擎与限流；质量管线、画像、LLM、规则、缓存与统计 |
| `retrieval`、`read`、`summary`、`graph` | 检索管线与调优；阅读器限制与标记；摘要；项目图 |

项目声明配置固定位于 `<project>/.agent-gateway/config.json`；每租户图状态默认位于 `<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/`，`graph.stateDir`/`GATEWAY_PROJECT_DIR` 仅允许相对路径并解析到租户 root，命名租户必须声明匹配的 `ownership.tenant`，`memory.scope` 选择个人或已授权共享 scope，旧 `<project>/.agent-gateway/graph.sqlite` 不迁移。项目级配置位于 `<project>/.agent-gateway/config.json`（兼容 v1 顶层 `includes`/`excludes`/`languages` 与 v2 `graph.*`，graph 对象优先；凭据类键拒绝、未知字段保留；按 stat 指纹热重载）。项目需经租户注册表 `<tenant_root>/projects.json` 或租户配置 `projects` 列表登记（`project_id`/`root`/`tenant_id`，可用 `agent-gateway projects register --project-id <id> --root <path>` 登记、`agent-gateway projects list [--json]` 查看），`project_lookup`/`project_impact` 与建图只接受 `project_id` 或已登记路径，未登记、`..` 与符号链接越界返回 `project_path_denied`，损坏注册表移入废纸篓并拒绝请求。`llm.profiles.<name>.{baseURL,model,apiFormat,apiKey,apiKeyEnv}` 与 `llm.defaultProfile` 定义模型 profile；解析顺序为显式 profile > 项目 `llm.providerProfile` > `llm.defaultProfile` > `llm.*`，`apiKeyEnv` 优先于内联 key，`/api/llm/chat` 接受 `profile`/`provider`，`recall` 接受 `project_path`/`project_id` 并在调用方授权 scope 内应用项目 `memory.retrievalMode`，proxy 按 `X-Gateway-Profile`/项目偏好 > `body.model` > 默认 provider 路由，日志 `llm_profile_resolved` 不含密钥与 endpoint。schema v13 升级前以 `VACUUM INTO` 生成 `<db>.pre-v13-*`（及更早版本）备份，为 self 实体/锚点/别名增加 `owner_user_id`（个人 self 保留旧 ID，共享 scope self 按用户隔离（冲突行合并 supports/evidence/嵌入/锚点摘要/别名，不丢数据），无法归属的旧共享 self 降级 `legacy_self` 且不再以 self 返回；v13 唯一键含 `owner_user_id`）；v12 仍生成 `<db>.pre-v12-*` 与 `<db>.pre-scope-*` 并回填默认个人 scope；`scripts/migrate_memory_scope.py --db <path> --dry-run|--apply [--limit N] [--cursor C]` 与 `scripts/migrate_cold_scope.py --cursor` 支持有界续跑；快照导出接受 `scope_ids="all"`/`full_tenant`，manifest 记录 `tenant_id`/`scope_ids`。命名租户必须显式配置 `server.auth.mode: jwt`（`local` 仅允许 `local` 单租户且仅允许回环）；`jwt` 通过 `Authorization: Bearer` 与 `server.auth.jwt.*` 验签（JWKS TTL/stale/最小刷新间隔/拉取超时可配，`jwksUrl` 仅允许 https 或回环 http），失败返回 `401 invalid_token`/`401 unauthorized`。JWT 的 `scope_ids` 为可读集合，写入需 `writable_scope_ids`（缺省仅个人 scope，显式空数组为只读），越权返回 `403 scope_forbidden`；JWT 模式必须配置 `server.auth.members`（显式成员或 `["*"]`），可用 `agent-gateway members list|add|remove` 原子维护，`agent-gateway tenants validate` 校验租户表/配置。多租户 worker 由 `agent-gateway supervisor run` 按租户拉起，memory/scheduler worker 直接启动遇多租户表退出 2。管理入口（含 `POST /api/memories/promote`、`POST /api/memory/network/promote`、CLI `memories promote` 与 full-tenant snapshot）仅 admin/local，高消耗接口按 `(tenant,user)` 限流，超限 `429 rate_limited` + `Retry-After`。`server.mesh.token` 仅用于 gateway 间 mesh，启用 mesh 且非回环绑定时必填。

`memory.dedupe.*`、`memory.episode.*`、`memory.contradiction.*`、`memory.strength.*`、`memory.forgetting.*`、`summary.*` 与 `read.*Markers` 下的可选调优键在写入配置后覆盖内置默认值；省略的键沿用基线值。

`memory.neuron` 配置关联网络：`enabled`、`build` 与 `maintenance` 门控、扩散参数 `maxDepth` / `beam` / `activationFloor`、分层保留 `archiveDays` / `trashDays`、每日构建的 `llmPairs` 以及并行审查批次的 `reviewConcurrency`。

`memory.brain` 保存网关原生开关（`pairMode` 默认 v3、`sparseFloor`、`attractor`、`forgetting`、`buffer`、`replay`、`semantic`）。宿主会把 `mcp.brain` 持久化到 `agent-gateway.yaml`；需要调整时改用户 `config.yaml` 并重启。`neurons.centroid` 必须与当前 `EMBEDDER_MODEL` 处于同一向量空间：更换模型后先运行 `scripts/memory_centroids.py`（重算质心并写入新的 `network_meta.embedder_tag`），再执行 `memory_brain_backfill.py --sparse --force`；建边时若记录的 tag 与当前模型不一致会直接拒绝。

`memory.anchors` 通过 `MEMORY_ANCHORS_*` 环境变量覆盖控制记忆锚点：`enabled`、`autoPromote`、`minMentions`（3）、`minFactDegree`（2）、`minImportance`（7）、`autoMax`（200 个活跃非隐式锚点）、`fuzzyMatch`、`fuzzyFloor`（0.55），以及 `recall.maxAnchors`（3）、`recall.maxRelated`（3）、`recall.maxChars`（2000）、`recall.maxFacts`（8，限制在 1–20）。锚点相关性完全在本地完成、不调用 LLM：对活跃事实按 `profile_sort_key` 顺序生成字面重合与画像先验分，读取 `fact_embeddings` 中持久化的 fact 级向量做余弦粗筛（缺失或文本哈希变化时按当前 `EMBEDDER_MODEL` 懒回填），核心槽位 `residence`/`spouse` 最多 3 条直带，取前 20 条送入本地 CrossEncoder `bge-reranker-base-int8` 重排并按正分保留至多 `maxFacts` 条；reranker 不可用或异常时降级为本地字面/画像/向量融合排序。可观测：`recall` 响应新增 `anchors_relevance`（engine、degraded、每锚点 pool/kept/filtered、vector_ready/missing/embedded、每候选 edge_id 与 lexical/vector/profile/pre/rerank 分数及阶段、latency_ms），日志写 `[anchors] relevance` 摘要（不含查询与事实正文）。图 schema 版本为 12（scopes/networks 分层表与旧数据默认个人 scope 回填；升级前生成 pre-v12 与 pre-scope 备份）：`anchors` 与 `entity_aliases` 保存锚点、别名、锚点 `role` 与别名 `role`/`source` 来源，`memory_edges(type='fact')` 增加开放的 `category`/`slot`/`polarity`/`confidence` 以及 `anchor_worthy`/`anchor_reason`/`functional`，并建部分索引 `idx_edges_fact_profile` 与 `idx_edges_fact_anchor`，`idx_nodes_episode` 索引 `metadata.episode_id` 以加速 episode 投影边查询，`entity_merges` 审计已归并的实体，`fact_embeddings(edge_id, model, dims, text_hash, vector, updated_at)` 持久化锚点强相关事实的嵌入，embedder 身份/维度或文本哈希变化时失效重算，`anchor_summaries(anchor_id, lang, content, facts_snapshot, facts_hash, model, prompt_sha256, fact_count, status, last_error, attempts, next_retry_at, updated_at)` 缓存锚点画像摘要（delta 事实增量重算、失效要点本地清理、触发式刷新与访问兜底、失败退避），`anchor_get` 附带最多 3 跳仅经 active 锚点的 `related_profiles`（`via_path` 可追溯、有界截断）与摘要，只读状态见 `GET /api/memory/anchor-summaries` 与 `[anchor_summary] refresh` 日志。隐式自我锚点按 `role="self"`/`implicit=1` 与稳定实体 ID 识别，规范名为 `self`；`entity_extract` 输出 `role="self"` 与原语种表面形式别名，代码按角色归一，不依赖内置代词词表。只有 `role=self_ref` 的别名参与自我锚点召回匹配；历史泛化标签与身份名（如规范标签或用户 ID）只保留精确解析。开放描述只做去空白与小写，不设固定 category 或 slot 白名单；`anchor_worthy` 默认 false 且不与 category 绑定：来源体裁不决定真假；来源核心须直接陈述主体自身持续画像属性，命题须为属性句而非情境句，归属须属于主体自身且脱离语境画像价值成立；`anchor_worthy=true` 必须同时满足来源文本非空、`subject_bound`、`session_independent`、`source_direct`、`source_about_subject`、`personal_attribute`、`stable_general`、`profile_value` 与非空 `anchor_reason`；指令/要求/风格约束与记忆系统元数据为 `false`；来源二手转述、引用其他记忆/记录/标签/他人结论，或把偏好/评价作为当次任务背景、依据、理由引用的，不构成当前来源直接陈述；长期持有或使用的具体个人对象、长期职责本身可为画像属性，具体性、单件、并列列举或非聚合表述不构成否定理由；外部环境、工具、设备、账号、平台或项目状态的配置、标识、清单、归属或操作记录仍为 `false`；不设维度/关键词/来源标题关键词白名单；初次判 `true` 的候选在写入与重判路径须经过独立 `anchor_validate` 复核，输入包含来源记忆 title/context/fact，明确判否（`anchor_worthy=0`）或任一必需 gate 显式为 0 写 false，缺失/None gate、空理由、缺来源、结构不完整、校验不可用或未得出结论保留 `anchor_worthy=NULL` 交自动重判；写入路径从调用方传入的记忆原文或 `memory_nodes` 读取来源，重判路径按 edge `metadata.evidence` 读取来源，输入过大时分批调用而不静默截断；事实有非空 slot 或模型判定为 `functional` 时按单值关闭同槽旧边，多值事实并存。只有 `anchor_worthy=true` 的事实进入画像、召回与 `anchor_list`（`fact_count` 统计强锚点事实，`total_fact_count` 统计全部活跃事实边）；未判定事实不展示并通过 `unjudged_count` 返回，有证据的负面偏好仍是锚点事实。记忆被取代或退休时，仅由退休证据支撑的事实会关闭，混用证据保留并重算 `supports`，冲突事实关闭旧边并令 `contradicts+1`。旧库升级后的历史 NULL 事实由 `consolidation_scheduler` 的小时 tick 自动、有界重判：每轮最多处理 80 条活跃 fact 边，每批最多 40 条、并发最多 2、单次调用走 `llm.timeout` 且后台重试总尝试不超过 2 次；无待判边或 LLM 未配置时不调用 LLM；新边优先，失败或未判定保持 NULL，并在 `memory_edges.metadata` 以 additive 键 `anchor_rejudge_attempts` / `anchor_rejudge_next_at` 记录尝试次数与下次重试时间，指数退避基数为 3600s、上限为 86400s；成功判定会清理重试键且不覆盖其他 metadata。写入路径在抽取未给出 `anchor_worthy`、true 候选缺可追溯理由，或独立校验不可用、未得出结论、抛出异常时也保留 NULL；未判定事实不进入锚点画像与召回，只计入 `unjudged_count`。需要批量或按游标处理历史数据时仍可运行 `scripts/backfill_memory_facts.py --rejudge-anchors`（与自动任务共用服务端实现；先用 `--dry-run` 检查，真实执行会用 `VACUUM INTO` 创建备份）。未判定前历史事实的 `anchor_worthy` 保持 NULL，普通非锚点召回与事实冲突处理不受影响，但不会出现在锚点画像、`anchor_list` 与锚点召回中，也不计为非锚点事实，只计入 `unjudged_count`，首次召回会记录 `anchor_worthy` NULL 占比告警日志，并说明自动重判会按有界重试与退避处理。别名同步、默认自我锚点创建、历史兼容角色、升级与嵌入可用以下脚本回填： <!-- overfit-allow: 配置默认值说明 -->

```bash
python scripts/backfill_memory_anchors.py --db <memory_graph.sqlite> [--dry-run] [--limit N] [--user-id <id>] [--embeddings-only] [--force]
```

真实运行前会先通过 `VACUUM INTO` 写出 `memory_graph.pre-anchor-backfill-<stamp>.sqlite`；`--dry-run` 只读并输出相同计数器。`--limit` 只限制向量更新数量；`--embeddings-only` 要求 schema v5，且只重算嵌入。

锚点事实嵌入可预热或抽查：

```bash
python scripts/backfill_fact_embeddings.py --db <memory_graph.sqlite> [--apply] [--force] [--limit N] [--batch-size N]
```

默认 dry-run 只读；`--apply` 写入前通过 `VACUUM INTO` 备份 `memory_graph.pre-fact-embeddings-<stamp>.sqlite`，按 `EMBEDDER_MODEL` 身份与文本哈希跳过已就绪事实，重复执行幂等。

锚点事实嵌入可预热或抽查：

```bash
python scripts/backfill_fact_embeddings.py --db <memory_graph.sqlite> [--apply] [--force] [--limit N] [--batch-size N]
```

默认 dry-run 只读；`--apply` 写入前通过 `VACUUM INTO` 备份 `memory_graph.pre-fact-embeddings-<stamp>.sqlite`，按 `EMBEDDER_MODEL` 身份与文本哈希跳过已就绪事实，重复执行幂等。

锚点画像摘要可预热、按游标回填或查看状态：

```bash
python scripts/backfill_anchor_summaries.py --db <memory_graph.sqlite> [--apply] [--force] [--limit N] [--cursor CURSOR] [--anchor NAME_OR_ID] [--status]
```

默认 dry-run 只读；`--apply` 写入前通过 `VACUUM INTO` 备份 `memory_graph.pre-anchor-summary-<stamp>.sqlite`，增量/全量按事实差异选择，重复执行幂等。

历史分裂自我锚点与别名（含泛化 `User` 标签、当前/配置的 user_id 与显式 `--alias`）用以下幂等脚本合并：

```bash
python scripts/migrate_memory_self.py --db <memory_graph.sqlite> [--dry-run] [--user-id <id>] [--alias NAME ...] [--limit N] [--cursor CURSOR] [--refresh-embedding]
```

真实运行前会先通过 `VACUUM INTO` 写出 `memory_graph.pre-self-migration-<stamp>.sqlite`；`--dry-run` 只读。分页输出 `remaining`/`truncated`/`next_cursor`，合并复用既有实体 ID 并原地更新别名归属，重复执行不再产生合并。

历史事实分类、抽取与实体归并可用以下脚本回填：

```bash
python scripts/backfill_memory_facts.py --db <memory_graph.sqlite> [--dry-run] [--reclassify] [--rejudge-anchors] [--active-only] [--anchor-worthy-only] [--extract] [--merge-entities] [--merge-scope all|core] [--min-mentions N] [--rollback-invalid-merges] [--anchor NAME] [--limit N] [--cursor CURSOR] [--offset N] [--batch N] [--classify-batch N] [--concurrency 1..4] [--force]
```

真实运行前会先通过 `VACUUM INTO` 写出 `memory_graph.pre-fact-backfill-<stamp>.sqlite`；`--rejudge-anchors` 分页重判 fact 边并返回 `remaining`/`truncated`/`next_cursor`，失败或未判定都会计数且不隐藏后续工作；`--rejudge-anchors` 对初次判 `true` 的候选再调用独立 `anchor_validate` 复核，失败或未知保持 `anchor_worthy` 为 NULL 并记录重试元数据；`--active-only` 与 `--anchor-worthy-only` 可把重判范围收窄到活跃且当前 `anchor_worthy=1` 的事实边；手动路径与自动调度 tick 共用 `services/memory/anchor_rejudge.py`。需要按已退休记忆与矛盾关系修复活跃事实（含同主体冲突）时可用：

```bash
python scripts/reconcile_memory_facts.py --db <memory_graph.sqlite> [--dry-run] [--limit N] [--cursor CURSOR] [--offset N] [--backup-dir DIR]
```

修复脚本在写入前用 `VACUUM INTO` 备份，重复执行幂等，并输出 `truncated`/`remaining`/`next_cursor`。

冷层图节点缺失 `metadata.fact` 时可用以下脚本从冷层 Qdrant `payload.content` 回填：

```bash
python scripts/backfill_cold_fact.py --qdrant <qdrant-root> --collection knowledge_base_jinazh768 --db <memory_graph.sqlite> [--apply]
```

默认只读 dry-run；`--apply` 前会复制备份为 `<db>.bak-<stamp>`，按节点 `metadata.point_id`/`legacy_ids` 匹配，跳过已有 `fact`，重复执行幂等。

`contracts/env.json` 由实现生成，列出包读取的全部环境变量；`contracts/entries.json` 列出宿主可启动的模块入口（含 `memorySnapshot`）；`contracts/data.json` 声明网关拥有的持久化数据文件及宿主是否归档，并补充记忆 schema 版本、迁移注册表、Qdrant 目录与 collection 身份、embedder 身份与已知模型目录及快照布局；`contracts/prompts.json` 列出 `prompts/<lang>/` 下全部提示词的分组（front-matter `group`：`translation`/`rss`/`memory_summary`/`memory_brain`/`memory_anchor`/`quality`）、占位符、JSON 输出键、语言集合与按语言真实计算的 SHA-256，并导出提示词加载器的覆盖优先级（当 `GATEWAY_HOME` 指向宿主配置根目录时 `<GATEWAY_HOME>/prompts/` 为语言无关覆盖）、reload 行为、LLM 请求折叠格式（`---system_prompts`/`---content`）、来自 `core/llm_contract.py` 的重试/失败常量与 `status_classification`，以及语言包清单；`group_metadata` 导出每组 id、展示顺序与 runtime（`swift`/`gateway`），作为宿主生成分组声明的唯一来源；`contracts/graph.json` 记录图引擎版本、schema 版本与语言扩展；`contracts/conventions.json` 导出 `core/conventions.py` 的全局协议：命名与序列化、契约版本协商、UTC RFC3339 毫秒时间、ID/trace 规则、按命名空间登记的错误码与 HTTP 状态映射、响应信封、分页/截断字段、配置优先级与空值语义、锁与原子写、健康字段、日志字段及监听/鉴权边界。`contracts/config.json` 覆盖网关读取的全部配置键（`_YAML_FALLBACKS`、`config.get`/`raw`/`yaml_value`、env_builder 与调参读取），含键路径、类型、默认值、env 映射与序列化、owner（`shared`/`host`/`gateway`）、可写范围、枚举/约束及完整 `search.*`；`core/config_schema.py` 同时提供未登记键发现（`agent-gateway --check-config-schema`）。`contracts/api.json` 导出 MCP 服务 REST、mesh 与 proxy 的全部 HTTP 路由（请求/响应元数据、信封、已登记错误码、健康端点与流式/SSE 例外），并包含记忆调度状态与快照端点。`contracts/tools.json` 从真实 MCP 注册内省得到全部 24 个静态工具名、描述、input schema 以及与 `core.tool_defaults.arg_default` 同源的默认值；用户技能工具单列为动态工具。`contracts/graph-protocol.json` 定义图索引器 JSONL 操作、响应字段、已登记 reason 码、项目 `config.json` schema 与 stateDir 规则；`contracts/runtime.json` 定义 `runtime/<service>.json` 字段、健康/就绪探测、健康响应期望值（`demo-mcp`/`ok`）、就绪日志信号、固定标识、服务端口/名称与轮询字段。`contracts/memory.json` 导出生命周期状态、processed 位、浓缩折叠层级上限、冷/热/归档 collection 命名、检索阈值、embedder 身份与已知模型目录、调度状态字段以及快照 manifest/CLI/错误语义，并包含快照校验字段清单（`embedder_identity_fields`、`store_ids`、`collection_required_fields`、`shard_required_fields`、`top_shard_required_fields`、`vector_config_kinds`）；`contracts/proxy.json` 覆盖代理路由、JSON/SSE 请求响应格式、`X-Trace-Id` 等 header、provider schema 与用量表；`contracts/quality.json` 覆盖内容分类/形态/门槛、引擎、请求/响应、日志/状态与错误码；`contracts/summarize.json` 覆盖流水线产物、退出/锁/幂等规则、账本与死信、CLI 入口、输出状态与文件路径；`contracts/mesh.json` 覆盖服务卡与消息字段、宿主使用的 kind/transport/capability/status、注册表与 inbox 布局、传输/鉴权规则、路由与错误码。`contracts/observability.json` 是全渠道可观测性单一契约，覆盖 8 个渠道、43 个代理事件、受控 trace 字段白名单、事件渠道/字段唯一性、追踪关联、错误词表，以及既有 logging 字段派生关系。每个契约文件顶层均含 `contract_version: 1`；`contracts/manifest.json` 按固定顺序（`env`、`entries`、`graph`、`data`、`prompts`、`conventions`、`config`、`api`、`tools`、`graph-protocol`、`runtime`、`memory`、`proxy`、`quality`、`summarize`、`mesh`、`observability`）列出全部 17 个契约。`contracts/observability.json` 冻结 `server`/`llm_client`/`token_proxy`/`quality`/`graph`/`summarize_error`/`retrieval_trace`/`swift_debug_llm` 8 个渠道的事件名、字段、受控 trace 字段、隐私策略、`X-Trace-Id` 追踪规格与错误词表；`conventions/proxy/memory/quality/graph-protocol` 的 logging 字段由它派生，受控 trace 字段仅内部保留、禁止进入 API/工具响应。消费方可以直接校验这些文件，无需跨仓扫描源码。契约所有权、17 个契约与 manifest 顺序、变更同步清单、单一来源常量与导出/校验门禁见 [docs/contracts.md](docs/contracts.md)。`--check-contracts` 将 `contracts/` 与临时导出的结果逐字节比对：

```bash
agent-gateway --export-contracts --contracts-out contracts
```

## 开发

```bash
pip install -e ".[dev,proxy,memory,server]"
pip install ruff build

ruff format --check src tests scripts
ruff check src tests scripts
mypy
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
python -m build
agent-gateway --check
```

GitHub Actions 运行同一组命令。本地钩子启用一次即可：

```bash
git config core.hooksPath .githooks
```

`pre-commit` 执行格式化、lint 与 mypy 检查，`commit-msg` 校验 `type(scope): summary`。宿主保存 gateway 提示词覆盖文件后会调用 `POST /api/prompts/reload` 清除 `prompt_loader` 进程内缓存。

测试必须通过带 `PYTHONPATH=src` 的模块入口运行，使 `src/sitecustomize.py` 与 `tests/__init__.py` 生效并隔离 `GATEWAY_HOME`、`QDRANT_PATH` 与缓存；`-t .` 不可省略。单文件可运行 `PYTHONPATH=src .venv/bin/python -m unittest tests.test_x` 或 `PYTHONPATH=src .venv/bin/python tests/test_x.py`。不带 `PYTHONPATH=src` 直接执行 `python tests/test_x.py` 会跳过引导，禁止使用。

## 项目结构

```text
src/agent_gateway/     包源码
  cli/                 命令行、服务托管、契约导出
  core/                配置、路径、日志、生命周期常量
  llm/                 模型调用唯一出口
  services/            MCP、memory、retrieval、graph、search、read、proxy、quality、summarize、mesh
  prompts/             各语言提示词模板
  locales/             各语言界面文案
contracts/             生成的宿主集成 JSON 契约
scripts/               维护与评估脚本（共享 JSON-RPC 客户端 _common.py）
tests/                 unittest 测试集
```

## 参与贡献

欢迎提交 issue 与 pull request。保持改动聚焦，行为变更补充测试，提交 pull request 前运行上面的开发命令。

## 许可证

MIT。详见 [LICENSE](LICENSE)。
