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
- **关联网络。** episode 分组形成神经元，通过每日向量近邻搜索加 LLM 审查建立带权突触。边权使用原始余弦值，门槛由 `retrieval.network.minSynapseWeight` 控制（默认 0.62），稀疏 engram 编码负责候选排序。召回时经 attractor 激活扩散，共召回的记忆会强化突触；夜间重放补充低权推断边（14 天未审查则撤销）。每周任务把神经元分级为 active、warm、archive、trash，并在到期后物理清理。
- **记忆锚点。** 有持久证据的实体升级为锚点；内置一个隐式自我锚点，规范名为 `用户`，`我` 与 `用户` 归一到同一实体。锚点按查询文本解析，精确别名优先，其次用同模型向量相似度（余弦 ≥ 0.55），并把有界画像注入 `recall`；`anchor_get` 和 `anchor_list` 返回完整画像与目录。事实抽取与矛盾判定只使用原始正文。

### 检索

- 稠密热记忆、稠密冷记忆、全量词面记忆臂、笔记关键词兜底与关联臂经同一管线融合并过门控。
- `LexicalMemoryArm` 全量扫描活跃 `memory_nodes`，使用 IDF 加权原始关键词与 CJK bigram，分数封顶 0.60，只填补语义候选留下的缺口。`SemanticArm` 同时匹配 `entity_aliases`。
- 相关性下限按嵌入模型分别校准，换模型后可重新校准。
- 管线限额、词面评分、召回扩展、关联扩散、attractor 权重、网络门槛与搜索排序阈值都在 `agent-gateway.yaml` 的 `retrieval.*` 下；每个信号有独立开关，省略的键沿用基线值。
- 召回响应分层返回：`results` 只放确认命中（可为空），`candidates` 放未确认的入口并附 `reason`（`below_floor` 或 `filter_miss`），`status` 为 `ok`、`weak_match`、`candidates_only` 或 `empty`。被 reranker 拒绝的行会被丢弃。低于下限但被 reranker 接受的近邻占据空闲槽位并标记 `promoted_candidate`，同时报告 `weak_match`；没有空闲槽位时保留为 `below_floor` 候选。被 reranker 拒绝的词面记忆命中以 `rerank_rescued` 回到 `results`，救回的行不会排在 rerank 通过的行之前。追踪元数据可把结果关联回来源臂；网页读取失败时会把 `error_code` 记入追踪的 `error`。

### 项目理解

- 常驻的 tree-sitter 索引器为每个项目建立符号与调用图，支持 Python、Swift、JavaScript/TypeScript/TSX、Java、Kotlin、Objective-C 与 Vue。
- `project_lookup` 返回定义及一跳调用方上下文；`project_impact` 沿调用方或被调方遍历，估算改动影响面。
- 工作区路径的项目推断优先使用 `memory.projects`（或 `MEMORY_PROJECTS` JSON）里的项目名，其次回退到仓库目录名。

### 网页访问

- `websearch_engine` 查询可配置的搜索引擎（Bing、DuckDuckGo、Brave、Sogou、360、Baidu、Marginalia）；Google 可通过外部命令 provider 接入。内置搜索缓存、单引擎限流与可选的首页抓取。
- `read_url` 使用 trafilatura 把页面转成 Markdown，短页或空页回退到轻量转换器，并剔除样板内容。读取顺序为本地抓取 → 代理层 → 宿主注入的离屏渲染器（仅 `/api/read` 传 `render: true` 时使用 `GATEWAY_RENDER_PROVIDER`），渲染出的 HTML 走同一条转换链。
- 读取失败返回 `ok: false`、`error_code`、`failure_kind` 和 `hint`。`failure_kind` 取值包括 `paywall`、`network_ssl`、`network_error`、`fetch_failed`、`renderer_unavailable`、`render_timeout`、`render_failed`、`empty_content`、`login_shell`、`blocked` 或 `unknown`。付费墙检测扫描转换后的正文与 HTTP 401/402/403 响应体中的订阅标记；HTTP 402 或 401/403 带标记时以 `paywall` 失败。普通 401/403/429 仍会经代理层重试，所有层都失败时归为 `blocked`。被拒主机来自 `read.unsupportedHosts`（或 `READ_UNSUPPORTED_HOSTS` JSON），默认列表为空。

### 内容质量评分

- `services/quality` 通过可配置管线评分原始内容：先做确定性规则预检（短文本、链接过多、行变化过低），再走插件引擎链（`rules`、`llm`，自定义引擎按名称注册）。
- 画像定义提示词、最大输入字数、引擎链与加权维度。默认画像按深度、原创性、证据、信息密度与可操作性给出 0–100 整数分，再加权汇总总分。
- 每条结果携带 `kind`（`article` 或 `digest`）、`category`（`text`、`media`、`document`、`other`）、`types`（内置分类加上请求 `filter_types` 的命中项）、必需的 `deduction` 字段与 `reasons`。标记 `shallow` 且加权分不低于 `quality.rules.shallowContradictionScore`（默认 60）的响应视为矛盾并重试；截断作为预检信号传入，也参与缓存键。
- 各项结果互相隔离。批量请求默认 180 秒截止，拒绝超过 50 条或总计 600000 字符的请求，并按项返回错误码与部分结果。
- 配置位于 `quality.*`，可用 `QUALITY_*` 环境变量覆盖：单次 LLM 调用 60 秒、并发 4、最多两次尝试、5 次失败后熔断 30 秒、内容哈希缓存 TTL 30 天、`quality.sqlite` 事件保留 30 天。可观测性包括 `quality.log`、`GET /api/quality/stats?days=7`、`/health` 中的 `quality` 状态以及每条响应的追踪 id。

### 模型网关

- Token 代理在 `/v1/*` 接收 Anthropic 与 OpenAI 两种协议流量，并提供 `/open/*` 与 `/raw/*` 别名；`/raw` 透明转发，跳过全部内容改写。
- 请求按精确模型名在多 provider 间路由，可重映射上游模型。Provider URL 只写基础地址、不带协议路径，代理根据客户端与 provider 协议拼接 `v1/messages` 或 `v1/chat/completions`。
- 流式响应、`gzip`/`deflate`/`br`/`zstd` 解码、SSE 用量提取与逐请求记账统一在一处处理。
- 可选改写包括向每条真实用户消息注入规则、工具输出压缩、重复 skill 去重以及逐请求注记改写内容。请求 profile 可跳过全部内容改写并覆盖路由模型：Claude Code 安全分类器 profile（白名单客户端、非流式、无 tools、消息数不超过 2）跳过所有改写并改路由到配置的分类器模型（`server.proxy.classifierModel` / `MODEL_PROXY_CLASSIFIER_MODEL`；留空保持请求原模型），保证严格 verdict 格式不被破坏；只返回单个 JSON 对象的结构化回复同样跳过注记。
- 用量写入 SQLite，通过 `/usage/summary`、`/usage/tools`、`/usage/layers` 查询。每个请求都有追踪 id：响应头带 `X-Trace-Id`，同一 id 写入用量表与网关日志表。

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
    Client["Desktop agent / MCP client"] -->|MCP streamable HTTP| MCP["services.mcp.server"]
    Client -->|HTTP| REST["/api/*"]
    Client -->|Anthropic / OpenAI traffic| Proxy["services.proxy.token_proxy"]

    MCP --> Memory["Hot + cold memory"]
    MCP --> Graph["Code graph / notes"]
    MCP --> Web["Search / read"]
    MCP --> Mesh["Mesh registry"]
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
| MCP | `src/agent_gateway/services/mcp/` | MCP 服务、REST 路由、记忆工具、项目工具 |
| Memory | `src/agent_gateway/services/memory/` | 记忆图、锚点、事实、关联、网络、保留与浓缩 |
| Retrieval | `src/agent_gateway/services/retrieval/` | 管线、检索臂、融合、门控、校准与追踪 |
| Graph | `src/agent_gateway/services/graph/` | tree-sitter 索引器、解析器、语言支持 |
| Search / read | `src/agent_gateway/services/search/`、`read/`、`fetch/`、`markdown/` | 搜索引擎、页面抓取与 Markdown 转换 |
| Proxy | `src/agent_gateway/services/proxy/` | Token 代理、provider 路由、改写、用量记账 |
| Quality | `src/agent_gateway/services/quality/` | 内容质量评分、缓存与统计 |
| Summarize | `src/agent_gateway/services/summarize/` | 记忆摘要管线 |
| Mesh | `src/agent_gateway/services/mesh/` | 服务卡、节点路由与消息投递 |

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

extra 相互独立，按需安装：

| Extra | 安装内容 |
| --- | --- |
| `server` | MCP 服务、HTTP 层、页面抽取 |
| `memory` | mem0、fastembed、numpy、Qdrant 客户端 |
| `proxy` | aiohttp 与 Brotli/zstd 解码器 |
| `dev` | pip-audit（仅审计用） |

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
    maxTokens: 512
    concurrency: 4
    maxAttempts: 2
    circuitThreshold: 5
    circuitCooldown: 30
  rules:
    minChars: 200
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

每个键都有 `QUALITY_*` 环境变量覆盖。新增引擎时在 `services/quality/engines.py` 实现 `ScorerEngine.evaluate` 协议，调用 `register_engine(name, factory)` 注册，再把名称写入 `quality.pipeline` 或画像的 `engines`。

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
| `anchor_get` | 按实体 id、名称或别名读取一个记忆锚点及其全部事实与证据 |
| `anchor_list` | 列出活跃记忆锚点；隐式自我锚点默认隐藏 |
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
| `GET` | `/api/memories/recent` | 列出近期记忆 |
| `POST` | `/api/memories/processed` | 更新记忆处理状态 |
| `POST` | `/api/memories/status` | 设置生命周期状态 |
| `POST` | `/api/consolidation/run` | 执行浓缩，可 dry-run |
| `GET` | `/api/retrieval/stats` | 检索计数器 |
| `POST` | `/api/retrieval/rebuild` | 重建向量索引 |
| `GET` | `/api/retrieval/rebuild/status` | 重建进度 |
| `POST` | `/api/retrieval/diagnose` | 诊断某个查询的检索过程 |
| `POST` | `/api/retrieval/calibrate` | 校准相关性下限 |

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

`server.mesh.peers[].name` 必须等于对端自己的 `server.mesh.gatewayId`。`server.mcp.bind` 不是回环地址时必须配置 `server.mesh.token`。

```yaml
server:
  mcp:
    bind: 127.0.0.1
  mesh:
    enabled: true
    gatewayId: gw-local
    dataDir: /Users/demo-user/.config/utility/mesh
    heartbeatTtlSeconds: 120
    peers:
      - name: gw-b
        baseUrl: http://10.0.0.2:9001
```

## 配置

除非 `GATEWAY_CONFIG` 指向其他文件，`agent-gateway` 读取 `$GATEWAY_HOME/agent-gateway.yaml`。优先级为环境变量 > YAML > 内置默认值。

| 变量 | 用途 |
| --- | --- |
| `GATEWAY_HOME` | 状态根目录，默认 `~/.config/agent-gateway` |
| `GATEWAY_CONFIG` | 显式配置文件 |
| `GATEWAY_CACHE` | 缓存根目录，默认 `~/.cache/agent-gateway` |
| `GATEWAY_PROJECT_DIR` | 项目状态目录名，默认 `.agent-gateway` |
| `GATEWAY_LANG`、`GATEWAY_LOG_MAX_SIZE`、`GATEWAY_LOG_BACKUP_COUNT` | 语言与日志轮转 |
| `MCP_PORT`、`MODEL_PROXY_PORT` | 服务端口 |
| `QDRANT_PATH`、`FASTEMBED_CACHE_PATH`、`EMBEDDER_MODEL` | 向量存储与嵌入模型 |
| `AI_API_KEY`、`AI_LLM_TIMEOUT`、`SUMMARY_MODEL`、`SUMMARY_API_URL` | 模型访问 |
| `RETRIEVAL_TRACE`、`RETRIEVAL_TRACE_DAYS` | 检索追踪 |
| `GATEWAY_SEARCH_*` | 搜索引擎列表、顺序、provider 与运行时限 |
| `QUALITY_*` | 内容质量评分的开关、预算、缓存与画像 |
| `MEMORY_PROJECTS` | 项目推断用的项目名 JSON 数组 |
| `MEMORY_ANCHORS_*` | 记忆锚点升级、模糊匹配与召回注入上限 |
| `READ_UNSUPPORTED_HOSTS` | `read_url` 拒绝的主机 JSON 数组（`unsupported_site`） |
| `GATEWAY_RENDER_PROVIDER` | `/api/read` 使用的宿主离屏渲染命令 |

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

`memory.dedupe.*`、`memory.episode.*`、`memory.contradiction.*`、`memory.strength.*`、`memory.forgetting.*`、`summary.*` 与 `read.*Markers` 下的可选调优键在写入配置后覆盖内置默认值；省略的键沿用基线值。

`memory.neuron` 配置关联网络：`enabled`、`build` 与 `maintenance` 门控、扩散参数 `maxDepth` / `beam` / `activationFloor`、分层保留 `archiveDays` / `trashDays`、每日构建的 `llmPairs` 以及并行审查批次的 `reviewConcurrency`。

`memory.brain` 保存网关原生开关（`pairMode` 默认 v3、`sparseFloor`、`attractor`、`forgetting`、`buffer`、`replay`、`semantic`）。宿主会把 `mcp.brain` 持久化到 `agent-gateway.yaml`；需要调整时改用户 `config.yaml` 并重启。`neurons.centroid` 必须与当前 `EMBEDDER_MODEL` 处于同一向量空间：更换模型后先运行 `scripts/memory_centroids.py`（重算质心并写入新的 `network_meta.embedder_tag`），再执行 `memory_brain_backfill.py --sparse --force`；建边时若记录的 tag 与当前模型不一致会直接拒绝。

`memory.anchors` 通过 `MEMORY_ANCHORS_*` 环境变量覆盖控制记忆锚点：`enabled`、`autoPromote`、`minMentions`（3）、`minFactDegree`（2）、`minImportance`（7）、`autoMax`（200 个活跃非隐式锚点）、`fuzzyMatch`、`fuzzyFloor`（0.55），以及 `recall.maxAnchors`（3）、`recall.maxRelated`（3）、`recall.maxChars`（2000）、`recall.relevance`（true）、`recall.maxFacts`（8，限制在 1–20）。图 schema 版本为 6：`anchors` 与 `entity_aliases` 保存锚点及别名，`memory_edges(type='fact')` 增加 `category`/`slot`/`polarity`/`confidence` 四列与部分索引 `idx_edges_fact_profile`，`entity_merges` 审计已归并的实体。单值 slot 会关闭同槽旧边，多值事实并存；召回只注入 personal、非 negative、有证据的事实并按 `profile_sort_key` 排序，`anchor_get` 仍返回全部事实。别名同步、默认自我锚点创建、历史 `我`/`用户` 合并、升级与嵌入可用以下脚本回填：

```bash
python scripts/backfill_memory_anchors.py --db <memory_graph.sqlite> [--dry-run] [--limit N] [--user-id <id>] [--embeddings-only] [--force]
```

真实运行前会先通过 `VACUUM INTO` 写出 `memory_graph.pre-anchor-backfill-<stamp>.sqlite`；`--dry-run` 只读并输出相同计数器。`--limit` 只限制向量更新数量；`--embeddings-only` 要求 schema v5，且只重算嵌入。

历史事实分类、抽取与实体归并可用以下脚本回填：

```bash
python scripts/backfill_memory_facts.py --db <memory_graph.sqlite> [--dry-run] [--reclassify] [--extract] [--merge-entities] [--merge-scope all|core] [--min-mentions N] [--rollback-invalid-merges] [--anchor NAME] [--limit N] [--batch N] [--classify-batch N] [--concurrency 1..4] [--force]
```

真实运行前会先通过 `VACUUM INTO` 写出 `memory_graph.pre-fact-backfill-<stamp>.sqlite`。

`contracts/env.json` 由实现生成，列出包读取的全部环境变量；`contracts/entries.json` 列出宿主可启动的模块入口；`contracts/data.json` 声明网关拥有的持久化数据文件及宿主是否归档。消费方可以直接校验这些文件，无需跨仓扫描源码：

```bash
agent-gateway --export-contracts --contracts-out contracts
```

## 开发

```bash
pip install -e ".[proxy,memory,server]"
pip install ruff build

ruff format --check src tests scripts
ruff check src tests scripts
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
python -m build
agent-gateway --check
```

GitHub Actions 运行同一组命令。本地钩子启用一次即可：

```bash
git config core.hooksPath .githooks
```

`pre-commit` 执行格式化与 lint 检查，`commit-msg` 校验 `type(scope): summary`。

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
scripts/               维护与评估脚本
tests/                 unittest 测试集
```

## 参与贡献

欢迎提交 issue 与 pull request。保持改动聚焦，行为变更补充测试，提交 pull request 前运行上面的开发命令。

## 许可证

MIT。详见 [LICENSE](LICENSE)。
