# 架构

`agent-gateway` 是自包含的 Python（>=3.12）AI 能力层，为宿主与客户端提供 MCP 记忆、LLM 网关、模型代理、项目图与桌面自动化服务。本文面向准备修改或扩展它的贡献者，说明进程角色、模块边界与长期不变量；用户操作细节见各功能指南，协议字段与同步流程见[跨仓契约](contracts.md)。

## 进程角色

| 角色 | 模块入口 | 职责 | 传输 |
| --- | --- | --- | --- |
| `memory-worker` | `agent_gateway.services.memory.worker` | 记忆热层/冷层/归档、检索、图投影、快照、锚点与摘要刷新 | 租户 UDS |
| `scheduler-worker` | `agent_gateway.services.scheduler.worker` | 定时维护任务、租约、心跳与调度状态持久化 | 租户 UDS，并调用 `memory-worker` |
| `gateway-edge` | `agent_gateway.services.edge.server` | 对外 MCP、REST、Mesh 入口，租户解析、鉴权与观测接口 | HTTP loopback（可配置 bind） |
| `token-proxy` | `agent_gateway.services.proxy.token_proxy` | 模型代理、协议转换、分类器、输出处理与用量记录 | HTTP loopback |

按需入口：`summarize`（`agent_gateway.services.summarize.summarize`）、`graphIndexer`（`agent_gateway.services.graph.indexer`）与 `memorySnapshot`（`agent_gateway.services.memory.snapshot`）。宿主按模块名启动，每个入口暴露同步 `main()`，异步逻辑放在 `async def serve()`；完整清单见 `contracts/entries.json`。

```mermaid
flowchart TD
    Client["MCP / REST / Mesh 客户端"] --> Edge["gateway-edge"]
    ModelClient["模型客户端"] --> Proxy["token-proxy"]
    Host["宿主 / CLI"] --> Edge
    Host --> Proxy
    Edge -->|"UDS IPC"| Memory["memory-worker"]
    Edge -->|"UDS IPC"| Scheduler["scheduler-worker"]
    Scheduler -->|"UDS IPC"| Memory
    Memory --> Qdrant["Qdrant 热层 / 归档层 / 冷层"]
    Memory --> Graph["memory_graph.sqlite"]
    Proxy --> Upstream["上游 LLM 服务"]
    Proxy --> Usage["usage SQLite"]
```

启动顺序为 `memory-worker` → `scheduler-worker` → `gateway-edge`，`token-proxy` 独立启停。`edge` 与 `token-proxy` 通过 IPC 客户端连接 worker，单进程入口已移除，对外 HTTP 能力统一经 `gateway-edge`。

## 数据流与存储

- **Qdrant 是记忆主存储**：热层保存原始记忆条目，冷层保存整理后的知识与摘要，归档层是与热层同存储的 `<hot>_archive` collection；默认使用本地目录 `data/qdrant/`，也可配置远程 `QDRANT_URL`。元数据更新直接修改存储中的 payload，避免触发重嵌入。
- **`memory_graph.sqlite` 是图投影**：实体、事实、锚点、摘要与神经元网络。写入意图进入 `data/memory_sync.sqlite` outbox，由后台任务或对账脚本投影；SQLite 备份统一使用 `VACUUM INTO`。
- **笔记与摘要**：`notes/` 目录是笔记检索、动态技能、规则注入与摘要产出的输入输出位置；本地租户直接使用该目录，命名租户在绑定活动 scope 时使用 `<笔记根目录>/scopes/` 下的对应目录；摘要错误追加写入 `pipeline_error_log.jsonl`。
- **用量与质量**：`token_usage.sqlite`、`tool_output.sqlite` 记录模型代理用量与工具输出；质量与 trace 数据按租户隔离存储。
- **13 个领域端口与本地参考适配器**：`services/storage/` 按 `contracts/storage.json` 提供 13 个端口的本地实现，笔记检索与 wiki 读写经文档端口执行。游标端口超限返回续跑游标并标记截断，非游标端口超限直接拒绝；所有路径经当前租户与范围的笔记根解析并做真实路径根内校验，跨租户或跨范围访问返回范围无效与追踪标识，调用、拒绝与预算超限三类事件按身份字段发点。wiki 的 Markdown 页面是文档存储的唯一事实来源，派生索引与声明缓存按租户与范围隔离。其中 6 个端口另以后端委托适配器实现：端口保留本地参考语义，并在委托方法内连接现有 mem0、Qdrant、SQLite 与 fastembed 后端，按身份字段记录调用、拒绝与预算超限三类事件并执行预算校验。记忆、调度与质量服务均经本地存储端口注册表访问端口，检查点 C「领域服务直连后端为 0」已达成，生产数据形态与语义不变。

## 依赖方向与配置

- 依赖方向为 `core/ ← services/* ← services/mcp/`：`core` 不得导入 `services`，领域服务不得导入 `services.mcp`；`cli/` 只构建契约与提供命令入口，领域服务不得反向导入 `cli`。这些规则由 AST 测试守卫。
- 类型边界统一走 `core/types.py` 的边界类型与校验辅助；配置、REST/MCP、快照与 mesh/proxy 入参不得保留未解释的类型强转或类型忽略。
- 配置读取唯一入口是 `core/config.py` 的 accessor，解析顺序为 env → 租户 YAML → 默认值，并支持 `context`；配置加载器按文件指纹热重载。禁止模块级配置、租户或路径快照，禁止把配置值写成默认参数（AST 守卫）。
- 配置键全部静态登记在 `core/config_schema.py`，检索、搜索与质量默认值集中在 `core/config_defaults.py`；模型规格在 `core/models.py`，嵌入器在 `core/embedder.py`，持久化文件与迁移表在 `core/storage.py`。

## 多租户与鉴权边界

- `core/tenant.py` 定义 frozen 的 `TenantContext` / `RequestContext` 与解析器，根目录归一化并拒绝路径逃逸，租户配置非法时稳定拒绝请求。命名租户从 `<root>/agent-gateway.yaml` 读取配置；进程级 env 覆盖只对 local 租户生效。
- 认证在 `core/auth.py` 按租户 `server.auth.mode` 处理：`local` 仅回环且拒绝非空 `Authorization`；`jwt` 验签并解析 claims，JWKS 缓存按租户与 issuer 隔离，`server.auth.members` 缺失按失败关闭处理。未认证或令牌无效时拒绝请求。
- `core/principal.py` 定义身份与范围引用（租户、租户公开与个人范围）及可写范围；`core/access.py` 校验写权限，越权返回 403。管理接口与高消耗接口经 `core/rate_limit.py` 限流（429 与 `Retry-After`）。
- `server.mesh.token` 只用于 gateway 之间的 Mesh 请求；配置后错误 token 不回退 loopback，非回环 bind 且启用 Mesh 时必须配置令牌。多租户部署由 `TenantProcessSupervisor` 按租户拉起 worker，状态写入各租户根目录。
- 指标与 trace 按当前认证租户过滤或分片，禁止租户、用户等高基数标签。

## 记忆一致性与快照

- 写入先落 Qdrant，再通过 outbox 投影到 SQLite；投影任务带租约与心跳续租，异常任务进入 quarantine，可用对账脚本重入队或全量扫描。损坏的 SQLite 仅在确认损坏时移入废纸篓重建。
- 锚点判定为三态（true、false、NULL）：首次判 true 的候选必须经独立 `anchor_validate` 复核全部必需 gate 与可追溯理由，未得出结论时保留 NULL 交有界自动重判（指数退避）；只有通过复核的强锚点事实进入画像与召回。
- 锚点相关性完全本地计算（fact 嵌入粗筛 + 可选本地重排，不可用时降级为融合排序）；画像摘要按事实增量刷新，失败保留旧摘要并退避重试。
- 记忆快照 manifest 为 `agent-gateway/memory-snapshot/v1`，按 JSONL 分片保存并带 sha256 校验；导出超时保留分片与游标可续跑。恢复前校验嵌入模型身份/维度与点数，本地模式 staging 后原子替换，共享 Qdrant 模式只处理当前租户 collection，恢复后触发投影对账。

## 关键不变量

- **LLM 传输**：不回传 `role=system`，系统提示词与正文折叠为单条 user 消息；仅瞬时故障可重试，总尝试上限 2，默认单次，后台任务显式开启，禁止与调用方重试环叠加；读取超时按 `llm.timeout` 解析。失败分类、重试常量与折叠模板单一来源为 `core/llm_contract.py`，经 `contracts/prompts.json` 导出给宿主。
- **提示词**：位于包内 `src/agent_gateway/prompts/<lang>/`，front-matter 必须声明 `group`；长驻进程统一经 `prompt_loader.prompt()` 读取以受缓存失效覆盖，覆盖文件保存后调用 `POST /api/prompts/reload`。
- **质量评分**：输入必须是原始正文，禁止使用标题、摘要等展示字段；`rules` 引擎按原始结构硬门槛短路；LLM 必须按约定结构给出评分依据（含门槛与类型的逐字引文、各维度得分与扣分说明），校验失败按响应非法重试；分数由程序计算，截断以 `truncated` 信号参与缓存键。
- **Mesh**：文件目录注册表（无数据库）、不保投递不重试、网关即代理转发前探测存活；反向注册只接受已鉴权 peer 的特定卡片。
- **检索**：每个排序信号有独立开关；查询同义词只来自用户配置；禁止新增无评测来源的固化阈值。
- **分层规则与 wiki 检索**：分层规则文件经规则编译入口写入 wiki 规则页，每条规则携带层级、作用域与有效期；权威档位由规则层级配置单一来源导出，存量条目由迁移脚本按固定默认值补齐并先做唯一备份。检索按有效期与权威裁决排序（同档按分数与标识稳定排序、同权层级按名称字典序并记录日志），支持个人、授权与共享公开三种范围模式，越权请求拒绝且不扩大范围；候选池 500、返回上限 20，超限返回截断与续跑游标。

## 模块目录

| 目录 | 职责 | 相关文档 |
| --- | --- | --- |
| `core/` | 类型、配置、租户与鉴权、principal、存储与迁移、提示词目录、LLM 协议常量、观测规范 | [配置指南](configuration.md) |
| `cli/` | `agent-gateway` 命令、启动环境构建、运行态查询与契约构建器 | [CLI 参考](cli.md) |
| `llm/` | LLM 客户端、目标解析、重试与系统提示词折叠 | [LLM 与提示词](guides/llm-and-prompts.md) |
| `services/edge/` | `gateway-edge` 入口、租户解析、鉴权中间件与观测端点 | [REST API](reference/rest-api.md) |
| `services/rest/`、`services/mcp/`、`services/protocol/` | 共享路由规格、edge handler、工具处理器与注册表 | [MCP 工具](reference/mcp-tools.md) |
| `services/memory/` | 记忆热/冷/归档、投影、锚点与事实、摘要缓存、快照、worker 与运行时 | [记忆系统](guides/memory.md)、[记忆锚点](guides/memory-anchors.md) |
| `services/retrieval/` | 检索管线、重排、追踪、重建与下限校准 | [记忆系统](guides/memory.md) |
| `services/scheduler/`、`services/runtime/` | 调度 worker、租约、定时任务与运行态辅助 | [运维操作](guides/operations.md) |
| `services/proxy/` | 模型代理、协议适配与转换（`protocols/` 以协议无关中间表示隔离各协议）、provider 路由、输出处理与用量 | [模型代理](guides/token-proxy.md) |
| `services/usage/` | 可配置计价公式求值与按天用量费用聚合（proxy 与 edge 共用） | [模型代理](guides/token-proxy.md) |
| `services/quality/` | 质量评分引擎、服务、缓存与统计 | [配置指南](configuration.md) |
| `services/summarize/` | 每日摘要流水线、锁与节流 | [运维操作](guides/operations.md) |
| `services/graph/` | 项目符号与调用图索引、解析器与查询 | [项目图](guides/project-graph.md) |
| `services/read/`、`services/fetch/`、`services/search/`、`services/markdown/` | 网页读取分层、抓取、搜索与正文规范化 | [网页读取与搜索](guides/web-access.md) |
| `services/mesh/` | Mesh 卡片注册表、消息路由与 API | [MCP 工具](reference/mcp-tools.md) |
| `services/supervisor/`、`services/ipc/` | 多租户进程监督、UDS/HTTP 帧协议与连接池 | [多租户指南](guides/multi-tenant.md) |

## 已知边界与修改前须知

- 本仓库只做能力层；服务端与 Agent 循环在 workspace 仓，不纳入本仓。依赖只通过 wheel extras（`proxy`、`memory`、`server`）分发，不发布 `requirements.txt`。
- 本地 Qdrant 是单写入者模型；离线脚本与运行中的 worker 不能同时打开同一目录，需要停服或改用 REST 端点。
- 修改前先确认对应不变量与同步清单：配置键须登记 schema 与默认值；路由与工具须同步规格模块、handler 与契约；错误码先登记 `core/conventions.py`；schema 迁移须更新迁移表与备份语义；提示词须维护分组与宿主副本。统一流程见[跨仓契约](contracts.md)与[开发指南](development.md)。

## 相关文档

- [跨仓契约](contracts.md)
- [开发指南](development.md)
- [运维操作](guides/operations.md)
- [故障排查](troubleshooting.md)
- [配置指南](configuration.md)
