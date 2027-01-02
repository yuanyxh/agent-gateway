# 配置指南

本文介绍 agent-gateway 的配置文件位置、优先级、主要配置分组与完整示例。全部配置键、默认值、类型与环境变量映射以 [contracts/config.json](../../contracts/config.json) 为准。

## 配置文件与位置

| 范围 | 位置 | 说明 |
| --- | --- | --- |
| 本地租户配置 | `$GATEWAY_HOME/agent-gateway.yaml` | `GATEWAY_HOME` 默认 `~/.config/agent-gateway`；`GATEWAY_CONFIG` 可指向其他文件 |
| 缓存与日志 | `$GATEWAY_CACHE/` | `GATEWAY_CACHE` 默认 `~/.cache/agent-gateway`；嵌入模型缓存在其下 `fastembed/` |
| 命名租户配置 | `<租户根目录>/agent-gateway.yaml` | 由租户表或 `GATEWAY_TENANT_ROOT` 指定 root，按租户独立解析 |
| 项目声明配置 | `<项目根目录>/.agent-gateway/config.json` | 只读 v2 配置，仅含 `version: 2` 与 `graph.*`、`project`、`ownership`、`memory` |

- 项目声明配置是只读来源：凭据类键（token、secret、password、authorization、api_key 等）会被拒绝，未知字段保留，文件变化后下次读取生效。项目运行状态位于 `<租户根目录>/projects/<hash>/`，不写入项目目录；注册与路径校验见[项目图](guides/project-graph.md)。
- 多租户的租户表、命名租户环境变量、认证模式与成员管理见[多租户与鉴权](guides/multi-tenant.md)。
- Windows 上 `GATEWAY_HOME` 与 `GATEWAY_CACHE` 未显式设置时，分别使用用户配置目录与本地缓存目录下的 `agent-gateway` 子目录；回收站使用应用数据目录下的 `.trash`。macOS 与 Linux 的默认路径与上表一致；Linux 上 `XDG_DATA_HOME` 可覆写回收站所在的 XDG 数据根目录。

## 优先级与加载规则

配置按以下优先级解析，高优先级覆盖低优先级：

1. 环境变量（仅本地租户读取进程级 env；命名租户不继承进程级覆盖）
2. `agent-gateway.yaml`
3. 内置默认值

- YAML 键使用 camelCase（如 `server.mcp.port`、`memory.qdrantPath`）；环境变量为每个键提供单项覆盖，JSON 形式的环境变量使用小写下划线字段名（如 `MODEL_PROXY_PROVIDERS`），列表环境变量使用 CSV 或 JSON。
- 空字符串、空数组、空对象或缺失值通常回退到默认值或派生路径：`memory.qdrantPath` 为 `<GATEWAY_HOME>/data/qdrant`，`notes.dir` 为 `<GATEWAY_HOME>/notes`，`memory.embedder.cacheDir` 为 `<GATEWAY_CACHE>/fastembed`。
- 配置文件变更后下次读取自动生效；通过环境变量注入给子进程的配置在进程启动时固定，修改后需要重启对应服务。命名租户必须在自身配置中显式声明 `server.auth.mode`，缺失时按失败关闭拒绝请求。
- `server.proxy.clientText` 同时接受 `replaceDefaults` 与 `replace_defaults`，两者映射到同一开关；`server.proxy.classifierAdapters` 的字段在 YAML 中用 camelCase，在环境变量 JSON 中用小写下划线。
- 密钥等敏感值只放在环境变量或未纳入版本控制的配置中；日志与契约中的敏感字段会脱敏。
- YAML 中的日期与时间会转换为 ISO 字符串；非有限数、循环 alias 与非字符串 key 会作为配置错误拒绝。

## 验证配置与契约

修改配置后运行以下命令验证：

```bash
agent-gateway --check
agent-gateway --check-config-schema
agent-gateway --export-contracts
agent-gateway --check-contracts
```

- `--check` 检查配置根目录、配置文件解析、Python 版本、运行时目录以及 MCP 与代理端口空闲或健康。
- `--check-config-schema` 扫描源码读取点，报告未登记到配置 schema 的键。
- 新增或修改配置键后运行 `--export-contracts` 重导契约，再运行 `--check-contracts` 确认仓库 `contracts/` 与最新导出一致。
- 完整键表、类型、约束与归属见 [contracts/config.json](../../contracts/config.json)，全部环境变量见 [contracts/env.json](../../contracts/env.json)。

## LLM、语言与日志

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `llm.model` | `""` | 默认模型名；env `SUMMARY_MODEL` |
| `llm.timeout` | `120` | 单次模型调用超时（秒），非正数按 120 处理；env `AI_LLM_TIMEOUT` |
| `language` | `""` | 输出与提示词语言（`zh-Hans` 或 `en`）；env `GATEWAY_LANG` |
| `logging.maxSize` | `10485760` | 单个日志文件轮转大小（字节）；env `GATEWAY_LOG_MAX_SIZE` |
| `logging.backupCount` | `3` | 每个日志保留的轮转备份数量；env `GATEWAY_LOG_BACKUP_COUNT` |

内置 LLM 调用只配置模型名，经本地模型代理按模型名路由；需启用 `server.proxy`，并在 `server.proxy.providers` 的 `models` 或 `aliases` 中配置该模型。提供方地址与密钥只配置在 `server.proxy.providers`；模型未命中时请求失败，不回退到其他提供方。模型调用、失败分类与提示词见 [LLM 与提示词](guides/llm-and-prompts.md)。

## MCP 服务

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `server.mcp.enabled` | `false` | 启用 MCP/REST 服务（`memory-worker`、`scheduler-worker`、`gateway-edge`） |
| `server.mcp.port` | `9001` | MCP/REST 监听端口，设为 `0` 时自动选择空闲端口 |
| `server.mcp.bind` | `127.0.0.1` | 监听地址；非回环地址时必须配置 `server.mesh.token`，否则拒绝启动 |
| `server.mcp.synonyms` | `{}` | 查询同义词扩展表，键命中时追加值中的空白分隔词；env `MCP_SYNONYMS` |
| `server.mcp.toolDefaults` | `{}` | MCP 工具参数默认值增量，例如 `recall: {limit: 6}`；env `MCP_TOOL_DEFAULTS` |

端点、SSE 与客户端接入见 [MCP 服务](guides/mcp.md)。

## 模型代理

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `server.proxy.enabled` | `false` | 启用模型代理（`token-proxy`） |
| `server.proxy.port` | `8613` | 监听端口，设为 `0` 时自动选择空闲端口；本地租户可用 env `MODEL_PROXY_PORT` 覆盖 |
| `server.proxy.classifierModel` | `""` | 安全分类器请求使用的模型；env `MODEL_PROXY_CLASSIFIER_MODEL` |
| `server.proxy.providers` | `[]` | 上游提供方列表，启用代理时不能为空；env `MODEL_PROXY_PROVIDERS`（JSON） |
| `server.proxy.classifierAdapters` | `[]` | 安全分类器适配器列表；env `MODEL_PROXY_CLASSIFIER_ADAPTERS`（JSON） |
| `server.proxy.clientText` | `{}` | 客户端注入的续写、摘要前缀与标签；env `MODEL_PROXY_CLIENT_TEXT`（JSON） |
| `server.proxy.outputFilter` | `{}` | shell 工具输出瘦身配置；env `MODEL_PROXY_OUTPUT_FILTER`（JSON） |
| `server.proxy.toolOutputDedup` | `true` | 将逐字节相同的重复工具结果折叠为短提示；env `MODEL_PROXY_TOOL_OUTPUT_DEDUP` |
| `server.proxy.responseAnnotationEnabled` | `true` | 在最终文本回复末尾追加一行改写摘要；env `MODEL_PROXY_RESPONSE_NOTE` |
| `server.proxy.strictRouting` | `false` | 严格路由：用于路由的模型未命中 `aliases`/`models` 时返回 400 错误，不回退首个提供方；env `MODEL_PROXY_STRICT_ROUTING` |
| `server.proxy.contextWarnTokens` | `300000` | 上下文超过该 token 数时提示新开会话，`0` 关闭；env `MODEL_PROXY_CONTEXT_WARN` |
| `server.proxy.pricing` | `{}` | 按上游提供方与真实模型配置的计费规则，字段 `currencySymbol`（单字符，默认 `¥`）与 `models`（每项 `provider`、`model`、`formula`；缺少 `provider` 的规则被忽略）；用于按天费用与响应注记费用段 |

`server.proxy.providers` 每项字段：

| 字段 | 说明 |
| --- | --- |
| `name` | 提供方名称，用于日志与模型列表 |
| `url` | 上游基础地址，末尾不加 `/` |
| `apiFormat` | `anthropic`、`openai` 或 `responses`（OpenAI Responses API），缺省为 `anthropic` |
| `apiKey` | 转发时替换的密钥；留空则透传客户端密钥 |
| `models` | 该提供方支持的模型列表 |
| `aliases` | 可选，别名到真实模型名的映射，真实模型必须在 `models` 中 |

- `classifierAdapters` 每项字段：

  | 分组 | 字段 |
  | --- | --- |
  | 标识 | `id`、`name`、`builtin`、`enabled`、`apiFormat`（`anthropic` 或 `openai`） |
  | 客户端匹配 | `clients`（`name`、`userAgentContains`、`headerPresent`） |
  | 请求形态 | `bypassRewrites`、`rewritePrompt`、`localOnly`、`disableThinking`、`minMaxTokens`、`temperature`、`maxMessages`、`allowStream`、`allowTools` |
  | 动作提取 | `extract`（`messageRole`、`textBlockType`、`transcriptStartTag`、`transcriptEndTag`、`skipKeys`） |
  | 裁决解析 | `response`（`severityTag`、`categoryTag`、`thinkingTag`、`threshold`、`maxSeverity`、`categoryPattern`、`passStopReasons`、`refusalStopReason`、`defaultBlockCategory`） |
  | 可选 | `rewriteInstruction` |

  关键行为：

  - `rewritePrompt` 为 `false` 时升级请求不做精简改写，直接发送客户端原始请求。
  - `temperature` 控制分类请求采样温度（0 到 1，默认 `0`）。
  - `localOnly` 为 `true` 时本地规则引擎全量接管，未命中、升级/询问、解析失败或本地引擎异常均按默认拦截分类返回拦截裁决，不再请求上游模型（默认 `false`）。

  所有适配器共享通用规则目录 `<GATEWAY_HOME>/classifier/`。

- `clientText` 字段：`continuationPrefixes`、`summaryPrefixes`、`injectedTags` 与 `replaceDefaults`；为 `true` 时只用配置值，不加载内置列表。
- `outputFilter` 字段：`enabled`（默认 `true`）、`maxBytes`（默认 `0`，使用内置上限）、`formatCompress`（默认 `true`）、`foldRepeatedLines`（默认 `false`）、`bypassTools`、`shellTools`、`rules`。
- 环境变量形式的 JSON 使用小写下划线字段（如 `api_format`、`api_key`），`clientText` 同时接受 `replaceDefaults` 与 `replace_defaults`。

路由、协议转换、内容治理与用量接口见 [模型代理](guides/token-proxy.md)。

## 认证与多租户

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `server.auth.mode` | `local` | 认证模式：`local` 或 `jwt`；命名租户必须显式声明，缺失时失败关闭 |
| `server.auth.members` | `{}` | 允许登录的成员，支持数组、逗号字符串、以租户为键的对象或 `["*"]`；JWT 模式必须非空 |
| `server.auth.jwt.issuer` | `""` | 期望的 `iss`；JWT 模式必填 |
| `server.auth.jwt.audience` | `""` | 期望的 `aud`；JWT 模式必填 |
| `server.auth.jwt.jwksUrl` | `""` | JWKS 地址，仅允许 HTTPS 或回环地址上的 HTTP |
| `server.auth.jwt.jwksFile` | `""` | 本地 JWKS 文件，解析后必须位于租户 root 内 |
| `server.auth.jwt.algorithms` | `["RS256", "ES256"]` | 允许的 JWT 签名算法 |
| `server.auth.jwt.tenantClaim` | `tenant_id` | 租户声明名；同类键还有 `userClaim`（`sub`）、`scopeClaim`（`scope_ids`）、`agentClaim`（`agent_id`） |
| `server.auth.jwt.jwksTtlSeconds` | `300` | JWKS 缓存新鲜期（秒）；同类键还有 `jwksMaxStaleSeconds`（900）、`jwksMinRefreshSeconds`（60）、`jwksFetchTimeoutSeconds`（3） |
| `server.auth.jwt.clockSkewSeconds` | `30` | 时钟偏差容忍秒数（0 到 300） |

- `local` 模式只接受回环来源且不允许携带 `Authorization` 头，本地主体自动拥有租户全部可用 scope；JWT 模式校验签名、时效、签发者、受众与声明，`x-tenant-id` 与 token 租户声明不一致时拒绝请求。
- 成员可用 `agent-gateway members list|add|remove` 原子维护；租户表环境变量为 `GATEWAY_TENANTS`，单租户为 `GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID`。

scope 格式、权限校验、成员管理、限流与指标见[多租户与鉴权](guides/multi-tenant.md)。

## Agent Mesh

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `server.mesh.enabled` | `true` | 启用 Mesh（在 `server.mcp.enabled` 为真时生效） |
| `server.mesh.gatewayId` | `""` | 网关唯一标识；留空时按主机名派生 |
| `server.mesh.dataDir` | `""` | Mesh 服务卡与消息目录；留空位于租户 root 下的 `mesh/` |
| `server.mesh.token` | `""` | 网关间 Mesh 鉴权令牌；非回环绑定时必填 |
| `server.mesh.heartbeatTtlSeconds` | `120` | 服务卡心跳过期时间（秒） |
| `server.mesh.peers` | `[]` | 对端网关列表，每项含 `name`、`baseUrl` 与可选 `token` |
| `server.mesh.advertiseUrl` | `""` | 对外广播的网关地址；监听非回环地址时建议配置为可达 URL |

服务卡、消息路由、peer 转发与安全边界见 [Agent Mesh](guides/mesh.md)。

## 记忆

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `memory.qdrantPath` | `<GATEWAY_HOME>/data/qdrant` | 本地 Qdrant 数据目录；env `QDRANT_PATH` |
| `memory.qdrantUrl` | `""` | 共享 Qdrant 服务地址；留空使用本地目录；env `QDRANT_URL` |
| `memory.qdrantApiKey` | `""` | 共享 Qdrant 服务密钥；env `QDRANT_API_KEY` |
| `memory.embedder.model` | 内置默认模型 | 嵌入模型；更换后需要重建索引，见配置契约与检索指南；env `EMBEDDER_MODEL` |
| `memory.embedder.cacheDir` | `<GATEWAY_CACHE>/fastembed` | 嵌入模型缓存目录；env `FASTEMBED_CACHE_PATH` |
| `memory.embedder.idleUnloadSeconds` | `0` | 空闲卸载嵌入器的时间（秒），`0` 常驻；env `EMBEDDER_IDLE_UNLOAD_SECONDS` |
| `memory.projects` | `[]` | 用于从路径推断项目维度的项目名列表；env `MEMORY_PROJECTS` |
| `memory.protectImportance` | 未设置（`0` 关闭） | 重要度达到该值的记忆受保护，不会被自动归档或覆盖；env `MEMORY_PROTECT_IMPORTANCE` |
| `memory.consistency.candidateMax` | `50` | 单次写入一致性检查最多比较的旧记忆候选数 |
| `memory.consistency.batchSize` | `20` | 单次送入模型判定的候选批大小 |
| `memory.consistency.minConfidence` | `0.8` | 自动标记取代或争议所需的最低模型置信度（0 到 1） |
| `memory.consistency.batchTimeoutSeconds` | `60.0` | 单批一致性判定的超时秒数；超时跳过该批继续后续批次 |
| `memory.consistency.totalBudgetSeconds` | `120.0` | 单次写入一致性检查的总时间预算（秒）；超限时跳过候选收集或写回并标记截断 |
| `memory.consistency.maxConcurrentTasks` | `2` | 后台一致性检查的并发上限 |
| `memory.consistency.queueMaxSize` | `1000` | 后台一致性检查队列容量；满时丢弃新任务并告警，同一记忆只保留最新一次检查 |
| `memory.buffer.writebackLockTimeoutSeconds` | `2.0` | 工作记忆写回等待写锁的秒数；超时放弃本次写回并告警，下次检索补写 |
| `memory.maxContentChars` | 未设置（`0` 不限） | 单条记忆软长度上限（字符）；env `MEMORY_MAX_CONTENT_CHARS` |
| `memory.maxSummaries` | 未设置（`0` 不折叠） | 活跃总结折叠上限；env `MEMORY_MAX_SUMMARIES` |
| `memory.maxSummariesPerEpisode` | 未设置（`0` 不折叠） | 单个 episode 的总结上限；env `MEMORY_MAX_SUMMARIES_PER_EPISODE` |

### 记忆神经网

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `memory.neuron.enabled` | `true` | 启用联想检索与神经网写入；env `MEMORY_NEURON_ENABLED` |
| `memory.neuron.build` | `true` | 每日建边任务；同类键 `maintenance` 控制维护任务；env `MEMORY_NEURON_BUILD`、`MEMORY_NEURON_MAINTENANCE` |
| `memory.neuron.maxDepth` | `3` | 关联扩散深度（1 到 5）与每层候选数 `beam`；env `MEMORY_NEURON_MAX_DEPTH`、`MEMORY_NEURON_BEAM` |
| `memory.neuron.activationFloor` | 见配置模板 | 扩散激活下限，低于该值不继续扩散；env `MEMORY_NEURON_ACTIVATION_FLOOR` |
| `memory.neuron.archiveDays` | `180` | 归档与回收前的保留天数；同类键 `trashDays` 为回收前保留天数；env `MEMORY_NEURON_ARCHIVE_DAYS`、`MEMORY_NEURON_TRASH_DAYS` |
| `memory.neuron.llmPairs` | `100` | 建边任务的 LLM 复核对数与 `reviewConcurrency` 并发数；env `MEMORY_NEURON_LLM_PAIRS`、`MEMORY_NEURON_REVIEW_CONCURRENCY` |
| `memory.neuron.orphanSweep` | `200` | 每日孤立神经元补扫上限（`0` 关闭）；同类键 `orphanLlmPairs` 控制补扫复核对数；env `MEMORY_NEURON_ORPHAN_SWEEP`、`MEMORY_NEURON_ORPHAN_LLM_PAIRS` |
| `memory.brain.pairMode` | `v3` | 记忆配对算法（`v2` 或 `v3`）；env `MEMORY_BRAIN_PAIR_MODE` |
| `memory.brain.sparseFloor` | `0.0` | 稀疏码相似度下限，`0` 关闭；env `MEMORY_BRAIN_SPARSE_FLOOR` |
| `memory.brain.attractor` | `true` | 学习、遗忘与重放开关：`attractor`、`forgetting`、`buffer`、`replay`、`semantic` 默认均为 `true`；对应 env 为 `MEMORY_BRAIN_*` |
| `memory.backup.retentionDays` | `5` | 程序创建的数据库备份保留天数，每天自动把过期备份移入废纸篓；`0` 在下一次清理时全部移走 |
| `memory.rankSignal.recency` | `0.0` | 检索排序权重（0 到 1）：`recency` 时近性、`access` 访问频率、`quality` 质量；env `RANK_SIGNAL_*` |

### 记忆锚点

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `memory.anchors.enabled` | `true` | 启用记忆锚点与自动晋升（`autoPromote` 默认 `true`）；env `MEMORY_ANCHORS_ENABLED`、`MEMORY_ANCHORS_AUTO_PROMOTE` |
| `memory.anchors.minMentions` | `3` | 自动晋升所需的最少提及次数；env `MEMORY_ANCHORS_MIN_MENTIONS` |
| `memory.anchors.minFactDegree` | `2` | 自动晋升所需的最少事实连接数；env `MEMORY_ANCHORS_MIN_FACT_DEGREE` |
| `memory.anchors.minImportance` | `7` | 自动晋升所需的最低重要度；env `MEMORY_ANCHORS_MIN_IMPORTANCE` |
| `memory.anchors.autoMax` | `200` | 活跃非隐式锚点上限；env `MEMORY_ANCHORS_AUTO_MAX` |
| `memory.anchors.fuzzyMatch` | `true` | 启用别名向量模糊匹配；env `MEMORY_ANCHORS_FUZZY_MATCH` |
| `memory.anchors.fuzzyFloor` | 见配置模板 | 模糊匹配余弦相似度下限（0 到 1）；env `MEMORY_ANCHORS_FUZZY_FLOOR` |
| `memory.anchors.recall.maxAnchors` | `3` | 召回注入的最大锚点数；env `MEMORY_ANCHORS_RECALL_MAX_ANCHORS` |
| `memory.anchors.recall.maxRelated` | `3` | 关联画像数量上限与画像字符预算 `maxChars`（默认 2000）；env `MEMORY_ANCHORS_RECALL_MAX_RELATED`、`MEMORY_ANCHORS_RECALL_MAX_CHARS` |
| `memory.anchors.recall.maxFacts` | `8` | 召回注入的最大强锚点事实数；env `MEMORY_ANCHORS_RECALL_MAX_FACTS` |
| `memory.anchors.relevance.lexicalWeight` | `0.35` | 锚点事实粗排词面权重；同类键 `vectorWeight`（`0.45`）、`profileWeight`（`0.20`）、`coreBoost`（`0.25`）；`0` 关闭对应信号 |
| `memory.anchors.relevance.coreSlots` | `[]` | 参与核心加权与直通的 slot 列表（不区分大小写）；默认空，不启用该信号 |
| `memory.anchors.relevance.coreDirectLimit` | `3` | 核心 slot 事实直通上限；`0` 关闭直通 |
| `memory.anchors.relevance.maxCandidates` | `20` | 粗排候选池上限（至少 1） |
| `memory.anchors.relevance.embedBatch` / `sqliteChunk` | `64` / `500` | 事实向量嵌入批大小与 SQLite 查询分块（至少 1） |
| `sqlite.busyTimeoutMs` / `sqlite.openAttempts` | `5000` / `5` | 本地 SQLite 忙等待超时（毫秒）与打开重试次数（1–20） |

锚点复核、画像摘要与召回注入见[记忆锚点](guides/memory-anchors.md)；神经网与记忆图见[记忆图](guides/memory-graph.md)；记忆生命周期见[记忆系统](guides/memory.md)。

## 笔记

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `notes.dir` | `<GATEWAY_HOME>/notes` | 笔记目录；env `NOTES_DIR` |
| `notes.excludeTags` | `[]` | 不参与摘要与知识沉淀的标签；env `SUMMARY_EXCLUDE_TAGS`（CSV） |
| `notes.excludeDirs` | `[]` | 不扫描的笔记目录名；env `NOTE_EXCLUDE_DIRS`（JSON） |
| `notes.extensions` | 内置集合 | 笔记扩展名；留空使用 `.md`、`.txt`、`.py`、`.yaml`、`.yml`、`.json`、`.toml`；env `NOTE_EXTENSIONS`（JSON） |

## 搜索

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `search.order` | 见配置模板 | 按查询语言排列的引擎顺序（`cjk` 与 `latin`）；env `GATEWAY_SEARCH_ORDER` |
| `search.engines` | 内置 7 个引擎与通用广告过滤 | 搜索引擎配置，字段 `enabled`、`endpoint`、`home`、`parser`、`min_interval`、`warmup`；`enabled: false` 移除引擎；env `GATEWAY_SEARCH_ENGINES` |
| `search.engines.adFilters` | 4 条默认广告域名正则 | 通用 URL 过滤正则数组，对所有引擎生效；env `GATEWAY_SEARCH_ENGINES` |
| `search.providers` | `{}` | 外部搜索命令，字段 `command`（字符串或数组，支持 `{q}` 与 `{limit}`）与 `timeout`；env `GATEWAY_SEARCH_PROVIDERS` |
| `search.runtime.timeoutSeconds` | `25.0` | 一轮搜索的总时间上限（秒）；env `GATEWAY_SEARCH_RUNTIME` |
| `search.runtime.parallel` | `false` | 是否并行调度多个引擎，以及并行最大并发数 `concurrency`（默认 4）；env `GATEWAY_SEARCH_RUNTIME` |

内置搜索引擎：

| 引擎 | parser | min_interval | warmup | 默认 endpoint |
| --- | --- | --- | --- | --- |
| `bing` | `bing` | `1.2` | `false` | `https://www.bing.com/search?q={q}&count=10` |
| `duckduckgo` | `duckduckgo` | `2.5` | `false` | `https://html.duckduckgo.com/html/?q={q}` |
| `brave` | `brave` | `2.5` | `false` | `https://search.brave.com/search?q={q}` |
| `sogou` | `sogou` | `2.0` | `false` | `https://www.sogou.com/web?query={q}` |
| `so360` | `so360` | `1.5` | `false` | `https://www.so.com/s?q={q}` |
| `baidu` | `baidu` | `2.0` | `true` | `https://www.baidu.com/s?wd={q}&rn=10` |
| `marginalia` | `marginalia` | `1.5` | `false` | `https://old-search.marginalia.nu/search?query={q}` |

默认顺序中，CJK 查询优先 `sogou`、`google`、`so360`、`baidu`，拉丁查询优先 `bing`、`google`、`marginalia`、`brave`、`duckduckgo`。搜索引擎的使用、冷却与抓取见[网页访问](guides/web-access.md)。

## 质量评分

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `quality.enabled` | `true` | 启用质量评分；env `QUALITY_ENABLED` |
| `quality.pipeline` | `["rules", "llm"]` | 默认引擎管线；env `QUALITY_PIPELINE` |
| `quality.profiles` | `{}` | 自定义评分画像，留空使用内置 `default`；env `QUALITY_PROFILES`（JSON） |
| `quality.dbPath` | `""` | 缓存与统计 SQLite 路径；留空为 `<GATEWAY_CACHE>/quality.sqlite`；env `QUALITY_DB_PATH` |
| `quality.llm.timeout` | `60.0` | 单次评分 LLM 超时（秒）；env `QUALITY_LLM_TIMEOUT` |
| `quality.llm.maxTokens` | `1024` | 最大输出 token；env `QUALITY_LLM_MAX_TOKENS` |
| `quality.llm.concurrency` | `4` | LLM 并发槽位；env `QUALITY_LLM_CONCURRENCY` |
| `quality.llm.maxAttempts` | `2` | 单条最大尝试次数；env `QUALITY_LLM_MAX_ATTEMPTS` |
| `quality.llm.circuitThreshold` | `5` | 连续失败达到该次数后熔断；同类键 `circuitCooldown` 控制冷却秒数；env `QUALITY_LLM_CIRCUIT_THRESHOLD`、`QUALITY_LLM_CIRCUIT_COOLDOWN` |
| `quality.rules.minChars` | `200` | 去空白后的最短正文长度；env `QUALITY_RULES_MIN_CHARS` |
| `quality.rules.minProseChars` | `400` | 最少正文有效字符 |
| `quality.rules.minProseRatio` | `0.3` | 正文占比下限，低于该值判定正文过少并直接短路 |
| `quality.rules.referenceRatio` | `0.45` | 参考资料占比达到该值且正文占比低于 `referenceProseCeiling` 时判定为参考页 |
| `quality.rules.nonArticleCap` | `45` | 非 `article` 形态的封顶分 |
| `quality.rules.gateDeficientCap` | `55` | 已验证门槛不足 3 项时的封顶分 |
| `quality.rules.*` | 见配置模板 | 其余规则参数：`referenceProseCeiling`、`linkHeavyRatio`、`lowVarietyMinLines`、`lowVarietyRatio` 等见配置契约 |
| `quality.cache.enabled` | `true` | 启用评分缓存；env `QUALITY_CACHE_ENABLED` |
| `quality.cache.ttlDays` | `30` | 缓存保留天数与条目上限：`ttlDays` 默认 30、`maxEntries` 默认 20000；env `QUALITY_CACHE_*` |
| `quality.observe.statsRetentionDays` | `30` | 统计事件保留天数；env `QUALITY_STATS_RETENTION_DAYS` |

评分输入必须是原始正文，分数由程序计算；画像结构、规则与错误码见[质量评分](guides/quality.md)。

## 检索

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `retrieval.mode` | `personal` | 召回范围：`personal`、`authorized` 或 `global` |
| `retrieval.pipeline.perArmLimit` | `10` | 每路召回进入管线的条数上限 |
| `retrieval.pipeline.termVariants` | `3` | 单一查询词扩展的变体数 |
| `retrieval.pipeline.boost.enabled` | `true` | 启用字段命中加权（步长等见配置契约） |
| `retrieval.pipeline.rerankRescue.enabled` | `true` | 重排判负时保留词面命中 |
| `retrieval.rerank.minScore` | `0.0` | 重排 logit 判定门槛；分数不高于该值视为负相关 |
| `retrieval.lexical.enabled` | `true` | 启用词面召回兜底 |
| `retrieval.recall.floorFallback.enabled` | `true` | 启用召回相关性下限兜底 |
| `retrieval.recall.hotLiteralCoverage` | `0.5` | 热层字面覆盖率阈值（其余 recall 参数见配置契约） |
| `retrieval.search.candidateTarget` | `15` | 网页搜索候选数目标，达到后停止级联 |
| `retrieval.search.minScore` | 见配置模板 | 拉丁查询的搜索相关性过滤下限 |
| `retrieval.search.cjkMinScore` | 见配置模板 | CJK 查询的搜索相关性过滤下限 |
| `retrieval.search.timeout` | `12` | 单引擎请求超时（秒）；失败阈值与冷却时间见配置契约 |
| `retrieval.associative.maxActivatedNeurons` | `30` | 联想评分阶段最多处理的激活神经元数，超出按分数截断 |
| `retrieval.graphIndex.rebuildSeconds` | `120.0` | 关联图索引缓存有效期（秒）；过期时仅重建一次，其余请求复用旧索引 |
| `retrieval.associative.*` / `attractor.*` / `network.*` | 见配置模板 | 关联扩散、吸引子扩散与神经网络召回参数 |

检索追踪与部分开关还支持环境变量（如 `RETRIEVAL_TRACE`、`RETRIEVAL_TRACE_DAYS`、`RECALL_RERANK`、`RECALL_FLOOR_FALLBACK`），完整列表见 [contracts/env.json](../../contracts/env.json)。管线、重排、相关性地板与诊断见[检索](guides/retrieval.md)。

## 网页读取

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `read.unsupportedHosts` | `[]` | 拒绝读取的站点主机名，命中时按不支持的站点报错；env `READ_UNSUPPORTED_HOSTS` |
| `read.urlRewrites` | `[]` | URL 重写规则列表 |
| `read.minChars` | `200` | 转换后正文最短字符数；短于该值判为 `short` 并丢弃 |

宿主渲染器由环境变量 `GATEWAY_RENDER_PROVIDER` 配置，值为 `{"command": [...], "timeout": 30}`；未配置时回退内置抓取层级。读取层级、失败分类与搜索见[网页访问](guides/web-access.md)。

## 摘要

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `summary.memoryDays` | `3` | 每日摘要回溯的记忆天数 |
| `summary.memoryLimit` | `200` | 摘要读取的记忆条数上限 |
| `summary.minContentLen` | `150` | 纳入摘要的最短内容长度 |
| `summary.aggregateBatchThreshold` | `60` | 触发聚合批处理的条目数（批大小与最大轮数见配置契约） |
| `summary.mergeLookbackChars` | `8000` | 合并已有笔记时的回看字符数 |
| `summary.ruleSummaryMaxChars` | `2000` | 规则摘要长度上限 |
| `summary.dupSimThreshold` | `0.7` | 摘要去重的相似度阈值 |

其余 token 预算、聚合温度与质量复核参数见配置契约；定时任务与摘要管线见[调度与摘要](guides/scheduler-and-summarize.md)。

## 项目图

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `graph.stateDir` | `""` | 项目图状态目录，相对租户 root 且不得逃逸；env `GATEWAY_PROJECT_DIR` |
| `graph.languages` | `[]` | 要索引的语言；留空使用全部内置解析器：`python`、`swift`、`javascript`、`typescript`、`java`、`kotlin`、`vue`、`objc` |

项目登记、白名单隔离与图查询见[项目图](guides/project-graph.md)。

## 完整示例

### 最小配置示例

```yaml
server:
  mcp:
    enabled: true
    bind: 127.0.0.1
    port: 9001
llm:
  baseURL: 'https://api.example.com/v1'
  model: 'your-model'
```

### 模型代理示例

```yaml
server:
  proxy:
    enabled: true
    port: 8613
    providers:
      - name: example
        url: 'https://api.example.com/v1'
        apiFormat: openai
        apiKey: 'sk-provider-key'
        models: [your-model]
        aliases:
          fast-model: your-model
```

### 质量评分画像示例

```yaml
quality:
  profiles:
    explainer:
      prompt: quality_score
      maxChars: 8000
      dimensions:
        - {name: clarity, weight: 0.4, description: Clear structure and plain language}
        - {name: evidence, weight: 0.3, description: Concrete facts and examples}
```

## 相关文档

- [快速开始](getting-started.md)
- [命令行参考](cli.md)
- [多租户与鉴权](guides/multi-tenant.md)
- [模型代理](guides/token-proxy.md)
- [跨仓契约](contracts.md)
