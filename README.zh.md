# agent-gateway

[English](README.md) | 简体中文

[![CI](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

面向桌面 Agent 的自托管 AI 能力层。它提供模型之外 Agent 需要的能力——持久记忆、
代码理解、网页访问与模型网关——并统一封装为 MCP 与 HTTP 接口。

本包既可以作为独立的 Python 服务运行，也可以作为大型宿主的子进程运行。它不依赖
特定桌面框架；宿主通过 MCP 工具、HTTP 端点与 JSON 契约接入，而不是导入内部实现。

> 状态：0.1.0。公开接口已可用，但在次版本之间仍可能调整。

## 特性

### 持久记忆

- **两层存储。** 热层用 mem0 保存原始事实，底层是内嵌的 Qdrant 集合；冷层在独立
  集合中索引整理后的知识。两层共用同一个嵌入模型与本地向量库。
- **写入时治理。** 近似重复的事实会去重，矛盾记忆会检查，同一段经历中的事实按
  episode 分组，召回时可以带出相关上下文。
- **生命周期。** 记忆在 active、superseded、archived、deleted 之间流转；重要条目
  可以保护，被取代的版本保留追溯链而不是直接覆盖。
- **记忆图谱。** SQLite 图记录版本链、episode 归属、派生关系、矛盾、关联与提及，
  并通过 `memory_graph` 查询。
- **有界增长。** 定时任务归档过期条目、整合摘要并按预算折叠，避免热层无限增长。
- **关联网络。** episode 分组成为神经元，神经元之间以带权突触相连：每日向量近邻加
  LLM 审查建边，写入权重用原始余弦（门槛由 `retrieval.network.minSynapseWeight` 配置，
  默认 0.62），稀疏码参与候选排序。检索可沿最强
  路径做吸引子扩散，同批召回会强化突触，夜间重放生成低权重推断边（14 天未采纳撤销）；
  每周任务把神经元归入 active、warm、archive、trash 并按时限物理清理。
- **记忆锚点。** 有持续证据的实体自动晋升为锚点；隐式自我锚点规范名为 `用户`，`我`
  与 `用户` 归并到同一实体。锚点按查询文本的别名精确匹配或向量相似度解析，并把受预算
  约束的事实与证据画像注入 `recall`；`anchor_get` 与 `anchor_list` 分别提供完整画像与
  锚点目录。

### 检索

- 稠密热层、稠密冷层、全量词面记忆与词法项目笔记多路检索，由同一条管线融合与门控。
  全量词面记忆（`LexicalMemoryArm`）扫描 `memory_nodes` 活跃节点，按 IDF 加权原始关键词与
  CJK bigram 匹配，分数封顶 0.60 且仅在语义候选不足时补位；`SemanticArm` 同时匹配
  `entity_aliases` 与规范实体名。
- 相关性下限按嵌入模型标定，更换模型后可以重新标定。
- 管线上限、词面打分、召回扩展、关联扩散、吸引子权重、建边门槛与搜索排序阈值都在
  `agent-gateway.yaml` 的 `retrieval.*` 下；每个信号有独立开关，缺省值保持基线行为。
- 返回值分层：`results` 只含已证实命中（可为空），`candidates` 是带 `reason`
  （`below_floor` / `filter_miss`）的未证实入口；被 reranker 判负的行直接丢弃。
  below-floor 近失若被 reranker 判正且有空余名额，会带 `promoted_candidate` 升格进
  `results`，状态为 `weak_match`；没有空位时仍作为 `below_floor` 候选返回。状态为
  `ok` / `weak_match` / `candidates_only` / `empty`。
  `weak_match` 表示命中是词法或关联上下文，而非语义命中。词面记忆命中被 reranker
  判负时始终带 `rerank_rescued` 回到 `results`；短查询（≤3 词）上交叉编码器不可靠，
  词面覆盖达标的判负行同样会被救援。救援行绝不越过 rerank 通过行。追踪信息可把结果
  关联回各检索臂。

### 项目理解

- 常驻的 tree-sitter 索引器为每个项目建立符号与调用图，支持 Python、Swift、
  JavaScript/TypeScript/TSX、Java、Kotlin、Objective-C 与 Vue。
- `project_lookup` 返回定义以及一跳调用方上下文。
- `project_impact` 沿调用方或被调用方遍历，展示改动会影响哪些位置。
- 工作区路径的项目推断优先使用 `memory.projects`（或 `MEMORY_PROJECTS` JSON）配置的项目名，
  未配置时回退到仓库目录名。

### 网页访问

- `websearch_engine` 查询可配置的搜索引擎，内置 Bing、DuckDuckGo、Brave、搜狗、
  360、百度与 Marginalia；Google 可以通过外部命令提供方接入。
- `read_url` 用 trafilatura 把页面转成 Markdown；短页面或空页面退回轻量转换器，
  并丢弃模板噪声。调用方显式传 `render=true` 时，本地与代理都失败后会调用宿主注入的
  离屏渲染命令（`GATEWAY_RENDER_PROVIDER`），把渲染后的 HTML 仍交给同一转换链。
- 失败读取返回 `error_code`、`failure_kind` 与 `hint`；`failure_kind` 取值为 `paywall`、
  `network_ssl`、`network_error`、`fetch_failed`、`renderer_unavailable`、`render_timeout`、
  `render_failed`、`empty_content`、`login_shell`、`blocked` 或 `unknown`。付费墙识别会扫描
  转换后的正文与 gzip/deflate 解压后的 HTTP 401/402/403 响应体中的订阅标记：短页面命中任一
  标记即判定，长页面需要多个强标记，或一个强标记加两个弱标记。HTTP 401/402/403 响应体
  命中标记或状态为 402 时，本地 tier 直接以 `error_code` 与 `failure_kind` 为 `paywall`
  终止；转换后的正文命中付费墙标记记 `status: paywall`，所有 tier 失败后
  `failure_kind` 为 `paywall`。未命中标记的 HTTP 401/403/429 仍会尝试代理 tier，全部失败后
  归为 `blocked`。
- 以 `unsupported_site` 拒绝的站点来自 `read.unsupportedHosts`（或 `READ_UNSUPPORTED_HOSTS`
  JSON），默认为空列表。查询同义词扩展完全由用户通过 `MCP_SYNONYMS` 配置，无内置词表。
- 内置搜索缓存、按引擎限速与可选的首页抓取。

### 内容质量评分

- `services/quality` 通过可配置管线为原始内容打分：先做确定性规则前置（过短、
  链接占比高、行重复度高），再进入可注册引擎链（内置 `rules`、`llm`，自定义引擎按名注册）。
- profile 定义提示词、输入字符上限、引擎链与加权维度；默认 profile 对技术深度、
  原创性、证据、信息密度与可操作性打 0-100 分并加权汇总。评分结果同时带
  `category` 内容类别：`text`、`media`、`document` 或 `other`，以及 `types` 内容类型数组
  （`personal_narrative`、`statistics_only`、`release_announcement`、`advertisement`、
  `tool_showcase`、`duplicate`、`outdated`、`shallow`、`policy_advocacy`、
  `institutional_statement`、`product_launch`、`podcast_episode`、`security_roundup`、
  `dataset_release`、`opinion_roundup`）。未知 `category` 回退为 `other`，未知或重复的
  `types` 被丢弃；LLM JSON 缺少 `category`/`types` 或类型不符时按无效响应重试。结果同时返回
  必填 `deduction`（过滤时的主要扣分依据）与 `reasons`；`types` 只描述内容体裁，不是质量扣分项。
  若 `types` 含 `shallow` 且加权分 ≥ 60，视为矛盾响应并按无效响应重试。截断输入会以 `truncated`
  规则信号传给模型；提示词指纹与 `truncated` 均纳入缓存 key。`category`/`types` 在响应、缓存与
  `quality.log` 中保留，`deduction` 在响应与缓存中保留。
- 配置位于 `agent-gateway.yaml` 的 `quality.*`，可用 `QUALITY_*` 环境变量覆盖并导出到
  `contracts/env.json`。默认单次 LLM 调用超时 60 s、并发 4、最多 2 次尝试、连续 5 次
  失败熔断 30 s，内容哈希缓存 TTL 30 天，事件保留 30 天，存放在 `quality.sqlite`。
- 逐条隔离错误；批量默认总时限 180 s，拒绝超过 50 条或总字符超过 600000 的请求，
  并返回逐条错误码与部分结果。
- 可观测：`quality.log` 结构化日志、`quality.sqlite` 事件、`GET /api/quality/stats?days=7`、
  `/health` 的 `quality` 状态，以及响应 trace id。

### 模型网关

- token 代理在 `/v1/*` 上接收 Anthropic 与 OpenAI 两种协议的流量，并提供 `/open/*`
  兼容入口与 `/raw/*` 透明转发入口。
- 按模型名精确路由到多个提供方，并支持改写上游模型名。
- 流式响应、`gzip`/`deflate`/`br`/`zstd` 解码、SSE 用量提取与逐请求记录集中在
  一处处理。
- 可选的请求/响应改写包括工具输出压缩、重复工具输出去重，以及逐请求说明本轮改写
  了什么；分类器请求跳过该说明与请求侧规则注入，避免严格判定格式被破坏。
- 用量写入 SQLite，并通过 `/usage/summary`、`/usage/tools`、`/usage/layers` 查询。
- 每个请求带 trace id：响应头 `X-Trace-Id` 与用量表、网关日志表的同名列一致，
  客户端报障可直接定位到对应行。

### 本地优先

- `agent-gateway.yaml` 是唯一配置源，环境变量可以覆盖单项配置。
- 向量数据、缓存、日志与 SQLite 数据库都位于 `GATEWAY_HOME` 与 `GATEWAY_CACHE`
  下。
- 不依赖托管控制面，也不上报遥测。嵌入模型首次下载后由本地缓存提供。

## 架构

```mermaid
flowchart TD
    Client["桌面 Agent / MCP 客户端"] -->|MCP streamable HTTP| MCP["services.mcp.server"]
    Client -->|HTTP| REST["/api/*"]
    Client -->|Anthropic / OpenAI 流量| Proxy["services.proxy.token_proxy"]

    MCP --> Memory["热层 + 冷层记忆"]
    MCP --> Graph["代码图 / 项目笔记"]
    MCP --> Web["搜索 / 阅读"]
    REST --> LLM["llm.client"]
    REST --> Summ["摘要"]
    Proxy --> Upstream["模型提供方"]

    Memory --> Qdrant[("Qdrant（本地）")]
    Memory --> MemGraph[("SQLite 记忆图谱")]
    Graph --> TS["tree-sitter"]
    Web --> Fetch["trafilatura / HTTP"]
```

| 模块 | 路径 | 职责 |
| --- | --- | --- |
| CLI | `src/agent_gateway/cli/` | `agent-gateway` 入口、服务托管、契约导出 |
| Core | `src/agent_gateway/core/` | 配置、路径、日志、端口、提示词、国际化 |
| LLM | `src/agent_gateway/llm/` | 模型调用的唯一出口 |
| MCP | `src/agent_gateway/services/mcp/` | MCP 服务、REST 路由、记忆与项目工具 |
| Memory | `src/agent_gateway/services/memory/` | 记忆图谱、关联、保留与整合 |
| Retrieval | `src/agent_gateway/services/retrieval/` | 检索管线、融合、门控、标定与追踪 |
| Graph | `src/agent_gateway/services/graph/` | tree-sitter 索引器、解析器与符号解析 |
| Search | `src/agent_gateway/services/search/` | 搜索引擎注册与执行 |
| Read / fetch | `src/agent_gateway/services/read/`、`fetch/`、`markdown/` | 页面抓取与 Markdown 转换 |
| Proxy | `src/agent_gateway/services/proxy/` | token 代理、提供方路由、用量统计 |
| Quality | `src/agent_gateway/services/quality/` | 内容质量评分、缓存与统计 |
| Summarize | `src/agent_gateway/services/summarize/` | 记忆摘要管线 |
| Scanner | `src/agent_gateway/scanner/` | AST 符号提取器与 JS 辅助脚本 |

## 环境要求

- Python 3.12 或更高版本。
- 用于 Qdrant 数据与嵌入模型缓存的本地目录。
- 可选：仅当使用旧版 AST 扫描器的 JavaScript/Vue 分支时需要 Node.js 18+。
  图索引器是纯 Python 实现。

## 安装

从源码安装：

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
. .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

可选依赖按需叠加，安装你要用的能力对应的 extra：

| extra | 安装内容 |
| --- | --- |
| `server` | MCP 服务、HTTP 层、页面提取 |
| `memory` | mem0、fastembed、numpy、Qdrant 客户端 |
| `proxy` | aiohttp 与 Brotli/zstd 解码器 |

构建可分发的 wheel：

```bash
python -m build
```

wheel 内含提示词、语言包与 `ast-js` 辅助脚本，宿主可以直接安装到隔离环境，无需
复制源码。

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

首次启动会把嵌入模型下载到缓存。服务监听 `http://127.0.0.1:9001`，把 MCP 客户端
指向 streamable HTTP 端点：

```json
{
  "mcpServers": {
    "agent-gateway": {
      "url": "http://127.0.0.1:9001/mcp"
    }
  }
}
```

`/health` 返回存活状态。若 `server.mcp.port` 为 `0`，CLI 会探测空闲端口，并把结果记录到
`GATEWAY_HOME/runtime/`。

### 启用模型网关

添加一个或多个提供方并启动代理：

```yaml
server:
  proxy:
    enabled: true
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

把客户端的 base URL 指向 `http://127.0.0.1:8613`。提供方 `url` 只写基础地址，不带
协议路径；代理会根据客户端与提供方格式追加 `v1/messages` 或
`v1/chat/completions`。

### 配置内容质量评分

REST 端点使用内置默认值即可工作；可在 `quality` 下覆盖：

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
        - {name: depth, weight: 0.25, description: 技术深度}
        - {name: originality, weight: 0.20, description: 原创洞察}
        - {name: evidence, weight: 0.20, description: 具体事实与示例}
        - {name: density, weight: 0.20, description: 信息密度}
        - {name: actionability, weight: 0.15, description: 可复用方法}
```

每个键都有对应的 `QUALITY_*` 环境变量覆盖。新增引擎时在
`services/quality/engines.py` 实现 `ScorerEngine.evaluate` 协议，用
`register_engine(name, factory)` 注册，并把名称加入 `quality.pipeline` 或
profile 的 `engines`。

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `remember` | 写入一条事实，可带上下文、类型、来源、重要度与生命周期关联 |
| `remember_batch` | 一次写入多条事实 |
| `recall` | 检索热层记忆、冷层知识与项目笔记；命中锚点通过 `anchors` 返回 |
| `anchor_get` | 按实体 id、名称或别名读取单个记忆锚点及全部事实与证据记忆 |
| `anchor_list` | 列出活跃记忆锚点，默认隐藏隐式自我锚点 |
| `catch_up` | 读取最近若干天的记忆，支持分页 |
| `forget` | 删除一条记忆或知识条目 |
| `set_memory_processed` | 设置或清除记忆的处理位 |
| `memory_get` | 按 id 读取单条记忆，包括归档条目 |
| `memory_graph` | 沿版本、episode、派生、矛盾或提及边遍历 |
| `project_lookup` | 查找符号或文件定义，并返回一跳调用方 |
| `project_impact` | 遍历调用方或被调用方，评估改动影响 |
| `websearch_engine` | 搜索网页，可选抓取首页内容 |
| `read_url` | 把页面转换为 Markdown（可选宿主渲染） |
| `tool_resource` | 在收到指令时加载包内参考文件或脚本 |
| `service_register` | 注册或更新服务卡 |
| `service_deregister` | 把服务卡移入网格废纸篓 |
| `service_list` | 列出服务卡，合并已配置的 peer |
| `service_probe` | 探测单个服务的存活与状态 |
| `service_send` | 投递消息，必要时转发到服务的归属网关 |
| `service_inbox` | 读取投递给某服务的消息 |
| `service_heartbeat` | 刷新存活时间，可选上报状态 |
| `service_start` | 请求服务启动其命令 |

`<笔记目录>/MCP/Skills` 下的 skill 也会以无参数工具的形式暴露。

## HTTP API

MCP 服务在同一端口提供通用 REST 能力：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/health` | 存活检查 |
| `POST` | `/api/summarize` | 按指令总结文本 |
| `POST` | `/api/read` | 抓取 URL 并返回 Markdown |
| `POST` | `/api/llm/chat` | 执行一次模型对话 |
| `POST` | `/api/quality/score` | 为单条内容评分 |
| `POST` | `/api/quality/score_batch` | 为最多 50 条内容评分并返回逐条结果 |
| `GET` | `/api/quality/stats` | 质量评分计数、分数分布、延迟与错误 |
| `POST` | `/api/memory/add_knowledge` | 写入冷层知识 |
| `GET` | `/api/memories/recent` | 列出最近记忆 |
| `POST` | `/api/memories/processed` | 更新记忆处理状态 |
| `POST` | `/api/memories/status` | 设置生命周期状态 |
| `POST` | `/api/consolidation/run` | 执行整合，可 dry-run |
| `GET` | `/api/retrieval/stats` | 检索统计 |
| `POST` | `/api/retrieval/rebuild` | 重建向量索引 |
| `GET` | `/api/retrieval/rebuild/status` | 重建进度 |
| `POST` | `/api/retrieval/diagnose` | 诊断指定查询的检索结果 |
| `POST` | `/api/retrieval/calibrate` | 标定相关性下限 |

token 代理额外提供：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| 任意 | `/v1/{path}` | Anthropic/OpenAI 兼容转发 |
| 任意 | `/open/{path}` | 兼容旧配置的别名 |
| 任意 | `/raw/{path}` | 不做内容改写的透明转发 |
| `GET` | `/health` | 存活检查 |
| `GET` | `/usage/summary` | token 用量汇总 |
| `GET` | `/usage/tools` | 按工具统计调用次数 |
| `GET` | `/usage/layers` | 请求级用量记录 |

### 服务网格

同一端口在 `/mesh/*` 下提供一个小型服务注册表，让 agent 跨进程、跨机器互相发现和投递消息。服务卡以 JSON 文件存放在 `server.mesh.dataDir`；超过 `heartbeatTtlSeconds` 未心跳的卡会过期，但在注销前仍可读取。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/mesh/register` | 注册或更新服务卡（仅本机） |
| `POST` | `/mesh/deregister` | 把服务卡移入 `.trash`（仅本机） |
| `POST` | `/mesh/send` | 投递消息，归属他机时转发到 peer |
| `POST` | `/mesh/heartbeat` | 刷新存活时间与可选状态 |
| `GET` | `/mesh/services` | 列出服务卡，合并可达 peer |
| `GET` | `/mesh/services/{id}` | 读取单个服务卡 |
| `GET` | `/mesh/health` | 网格存活检查 |

8 个 `service_*` 工具封装同一套 API。投递不保证送达：失败返回 `target_offline`（附 `startable`）或 `peer_unreachable`，由调用方决定是否重试。`server.mesh.peers[].name` 必须等于对方的 `server.mesh.gatewayId`。`server.mcp.bind` 非回环时必须配置 `server.mesh.token`：REST、MCP 与 `/mesh/*` 统一要求 `Authorization: Bearer <token>`，缺失时服务拒绝启动。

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

除非 `GATEWAY_CONFIG` 指向其他文件，`agent-gateway` 读取
`$GATEWAY_HOME/agent-gateway.yaml`。环境变量始终优先于 YAML，YAML 优先于内置默认值。
旧宿主的 `config.yaml` 形状会翻译成新结构并保留一个发布周期
（`GATEWAY_CONFIG_FORMAT=legacy` 可强制走适配器）。

| 环境变量 | 用途 |
| --- | --- |
| `GATEWAY_HOME` | 状态根目录，默认 `~/.config/agent-gateway` |
| `GATEWAY_CONFIG` | 显式指定配置文件 |
| `GATEWAY_CACHE` | 缓存根目录，默认 `~/.cache/agent-gateway` |
| `GATEWAY_PROJECT_DIR` | 项目内状态目录名，默认 `.agent-gateway` |
| `GATEWAY_LANG`、`GATEWAY_LOG_MAX_SIZE`、`GATEWAY_LOG_BACKUP_COUNT` | 语言与日志轮转 |
| `MCP_PORT`、`MODEL_PROXY_PORT` | 服务端口 |
| `QDRANT_PATH`、`FASTEMBED_CACHE_PATH`、`EMBEDDER_MODEL` | 向量存储与嵌入模型 |
| `AI_API_KEY`、`AI_LLM_TIMEOUT`、`SUMMARY_MODEL`、`SUMMARY_API_URL` | 模型访问 |
| `RETRIEVAL_TRACE`、`RETRIEVAL_TRACE_DAYS` | 检索追踪 |
| `GATEWAY_SEARCH_*` | 搜索引擎列表、顺序、提供方与运行时限制 |
| `QUALITY_*` | 内容质量评分开关、预算、缓存与 profile |
| `MEMORY_PROJECTS` | 用于路径推断的项目名 JSON 数组 |
| `READ_UNSUPPORTED_HOSTS` | `read_url` 拒绝的站点 JSON 数组（`unsupported_site`） |

`UTILITY_DATA_DIR`、`UTILITY_LANG`、`UTILITY_LOG_*` 与 `UTILITY_USER_ID` 作为
已弃用别名保留一个发布周期。

`agent-gateway.yaml` 的主要配置段：

| 配置段 | 内容 |
| --- | --- |
| `llm` | API key、base URL、模型、超时 |
| `language`、`logging` | 界面/提示词语言与日志轮转 |
| `server.mcp`、`server.proxy` | 启用开关、端口、提供方、输出过滤、工具输出去重 |
| `memory`、`notes` | Qdrant、嵌入模型、记忆上限、笔记路径与规则 |
| `search` | 引擎列表、顺序、各引擎端点与限速 |
| `quality` | 内容质量评分管线、profile、LLM、规则、缓存与统计 |
| `retrieval` | 检索管线、词面、关联、吸引子、建边与搜索调参 |
| `read` | 阅读器站点限制、挑战/付费墙标记与渲染提供方设置 |

`memory.dedupe.*`、`memory.episode.*`、`memory.contradiction.*`、
`memory.strength.*`、`memory.forgetting.*`、`summary.*` 与 `read.*Markers`
可在 `agent-gateway.yaml` 中覆盖内置默认值；缺省键保持基线值。
| `summary`、`graph` | 产品模块与项目图配置 |

`memory.neuron` 配置关联网络：`enabled`、`build`、`maintenance` 开关，扩散
`maxDepth` / `beam` / `activationFloor`，分层保留 `archiveDays` / `trashDays`，
每日建边 `llmPairs`，以及并行审查批次 `reviewConcurrency`。

`memory.brain` 是网关原生键（`pairMode` 默认 v3、`sparseFloor`、`attractor`、
`forgetting`、`buffer`、`replay`、`semantic`），宿主会把 `mcp.brain` 写入 `agent-gateway.yaml`，
改用户 `config.yaml` 后重启生效。
`neurons.centroid` 必须与现役 `EMBEDDER_MODEL` 同源同维：换模型后用
`scripts/memory_centroids.py` 重算质心，再 `memory_brain_backfill.py --sparse --force`
重算稀疏码；跨模型的余弦不可比较。

网关原生 `memory.anchors` 配置段通过 `MEMORY_ANCHORS_*` 环境变量覆盖：`enabled`、
`autoPromote`、`minMentions`（3）、`minFactDegree`（2）、`minImportance`（7）、
`autoMax`（200 个活跃非隐式锚点）、`fuzzyMatch`、`fuzzyFloor`（0.55），以及
`recall.maxAnchors`（3）、`recall.maxRelated`（3）、`recall.maxChars`（2000，实际预算为
`min(maxChars, recall max_chars / 4)`）、`recall.relevance`（true，注入事实的相关性判定）、
`recall.maxFacts`（8，裁剪 1..20）。图 schema 版本为 6：`anchors` 与 `entity_aliases`
保存锚点与别名，`memory_edges(type='fact')` 新增 `category`/`slot`/`polarity`/`confidence`
四列与部分索引 `idx_edges_fact_profile`，`entity_merges` 审计实体归并；事实抽取与矛盾判定
只用原始正文，单值槽位关闭同槽旧边、多值并存；recall 注入个人类、非 negative 且有证据的
事实并按 `profile_sort_key` 排序，`anchor_get` 仍返回全量。别名补齐、默认自我锚点创建、
历史 `我`/`用户` 合并、晋升与向量回填可执行
`python scripts/backfill_memory_anchors.py --db <memory_graph.sqlite> [--dry-run] [--limit N] [--user-id <id>] [--embeddings-only] [--force]`。
真实运行会先用 `VACUUM INTO` 写出 `memory_graph.pre-anchor-backfill-<stamp>.sqlite`；
`--dry-run` 只读并返回相同的摘要计数；`--limit` 只限制向量回填数量，`--embeddings-only`
要求 schema v5 且只重算向量。历史事实分类、抽取与实体归并可执行
`python scripts/backfill_memory_facts.py --db <memory_graph.sqlite> [--dry-run] [--reclassify] [--extract] [--merge-entities] [--merge-scope all|core] [--min-mentions N] [--rollback-invalid-merges] [--anchor NAME] [--limit N] [--batch N] [--classify-batch N] [--concurrency 1..4] [--force]`；
真实运行会先用 `VACUUM INTO` 写出 `memory_graph.pre-fact-backfill-<stamp>.sqlite`。

`contracts/env.json` 从实现生成，列出本包读取的全部环境变量；
`contracts/entries.json` 列出宿主可以启动的模块入口。消费方可以基于这些文件校验，
而不是跨仓扫描源码。

## 开发

```bash
pip install -e ".[proxy,memory,server]"
pip install ruff build

ruff format --check src tests scripts
ruff check src tests scripts
PYTHONPATH=src python -m unittest discover -s tests -t .
python -m build
agent-gateway --check
```

GitHub Actions 执行同一组命令。本地钩子只需启用一次：

```bash
git config core.hooksPath .githooks
```

`pre-commit` 执行格式化与静态检查；`commit-msg` 校验
`类型(范围): 摘要` 格式。

## 项目结构

```text
src/agent_gateway/     包源码
  cli/                 命令行与契约导出
  core/                配置、路径、日志、生命周期常量
  llm/                 模型调用的唯一出口
  services/            MCP、记忆、检索、图、搜索、阅读、代理、摘要
  scanner/             AST 符号提取器与 JS 辅助脚本
  prompts/             分语言提示词模板
  locales/             分语言界面文案
contracts/             供宿主集成的生成式 JSON 契约
scripts/               维护与评测脚本
tests/                 unittest 测试集
```

## 参与贡献

欢迎提交 Issue 与 Pull Request。改动保持聚焦，行为变更补充测试，并在提交前运行
上面的开发命令。

## 许可证

MIT，见 [LICENSE](LICENSE)。
