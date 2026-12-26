# Agent Gateway 架构

本文说明四个进程角色、租户边界、投影一致性与共享 Qdrant 模式，回答「哪些不变量修改前必须确认」。

## 进程角色

Gateway 由四个独立角色组成，由宿主 `GatewayProcessSupervisor` 按顺序监督，也可通过 `agent-gateway --serve` 独立启动：

| 角色 | 模块入口 | 职责 | 传输 |
| --- | --- | --- | --- |
| `memory-worker` | `agent_gateway.services.memory.worker` | 记忆热/冷层、检索、投影 outbox、快照、锚点摘要 | 租户 UDS |
| `scheduler-worker` | `agent_gateway.services.scheduler.worker` | 定时维护任务、租约、心跳、任务状态 | 租户 UDS + 调用 memory-worker |
| `gateway-edge` | `agent_gateway.services.edge.server` | 对外 MCP/REST/Mesh、租户解析、鉴权、观测接口 | HTTP loopback（可配置 bind） |
| `token-proxy` | `agent_gateway.services.proxy.token_proxy` | 模型代理、协议转换、分类器跳过改写 | HTTP loopback |

角色按 `memory-worker → scheduler-worker → gateway-edge` 启动。每个角色独立健康检查、崩溃重启和停止超时；`token-proxy` 独立启停。旧单进程入口 `services/mcp/server.py`、`server_app.py`、`server_rest.py`、`server_rest_api.py` 与脚本 `scripts/server.py`、`scripts/minod.py` 已移除，`services/mcp/` 只保留工具处理器与共享注册表（真实路由规格在 `services/rest/spec.py`、edge handler 在 `services/rest/routes.py`）。

## 租户模型

- `TenantContext(tenant_id, user_id, root)` 是所有存储、配置、运行时槽位的边界；`root` 归一并拒绝 `..`、相对路径与越界。
- `LocalTenantResolver` 只接受本地租户且拒绝不匹配的 `user_id`；`StaticTenantResolver` 用于多租户部署表，并拒绝根目录重叠。
- `server.auth.mode` 按租户级 YAML 解析，命名租户必须显式配置 `local|jwt`（缺失 fail-closed）；`local` 仅允许 loopback 请求且携带非空 `Authorization` 头直接 401 `unauthorized`（`auth_denied` reason=`unexpected_authorization`），并用 `x-agent-id` 作标签，`jwt` 通过 `server.auth.jwt.*` 验签（issuer/audience/JWKS/算法/时钟偏差/claim 名），`x-tenant-id`/`x-user-id`/`x-agent-id` 不再作为身份依据。JWT 身份含 `Principal(tenant_id,user_id,agent_id,actor_id,run_id,roles,readable_scope_ids,writable_scope_ids,active_scope_id,...)` 与受租户约束的 `ScopeRef`/`ScopeFilter`；`writable_scope_ids` 缺省为个人 scope 且必须是 readable 子集，写/生命周期/promotion 目标均检查 `can_write`，越权返回 `scope_forbidden`；JWT 模式 `server.auth.members` 缺失或非法 fail-closed。自定义 `tenantClaim` 名从未验签 claim 值候选中解析；JWT 部署缺 Bearer 令牌且无法解析租户时返回 `401 unauthorized`；`/mesh/*` 非认证分支只解析租户基础上下文、不要求 `user_id`；JWKS 缓存 TTL/stale/强刷限频/超时由 `server.auth.jwt.jwks{TtlSeconds,MaxStaleSeconds,MinRefreshSeconds,FetchTimeoutSeconds}` 配置，cache key 含 tenant+issuer，`jwksUrl` 只允许 https 或回环 http，认证在事件循环外线程池执行，失败 fail-closed 并记 `jwks_refresh`/`jwks_fetch_failed`/`jwks_stale` 与 `auth_denied`/`invalid_token`/`scope_resolved`/`scope_invalid`。
- `server.mesh.token` 只用于 gateway 间 mesh：配置后所有 `/mesh/*` 请求必须携带匹配 Bearer 令牌（本地错误令牌不再回退 loopback）；未配置令牌时仅允许 loopback 来源。mesh 出站携带 `x-tenant-id`/`x-issuer` 与按租户绑定的 peer token，多租户部署校验 `gatewayId` 唯一、bind/port 一致；非回环绑定且启用 mesh 时必须配置 mesh token，JWT 模式本身不强制 mesh token。
- 项目声明配置固定位于 `<project_root>/.agent-gateway/config.json`（只接受 v2：`version: 2` + `graph.*` 以及 `project`/`ownership`/`memory`，只读源），项目状态（`graph.sqlite`、锁、日志、索引标记/watcher 标记）位于租户 root 下 `<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/`；`graph.stateDir`/`GATEWAY_PROJECT_DIR` 仅允许相对路径并解析到租户 root 内，绝对或越界拒绝为 `project_path_denied`。命名租户加载项目配置必须 `ownership.tenant == context.tenant_id`。热重载缓存键含 path/mtime/ctime/size/inode；凭据类键拒绝并记 `project_config_secret_rejected`，解析失败回退默认配置并记 `project_config_invalid`；未知字段（含嵌套段）保留并在写回时保留。
- 项目 `memory.scope`：`personal` 解析为当前用户个人 scope，显式 scope 需属于项目租户且主体可读（写路径要求可写）；`recall`/`remember` 带 `project_id`/`project_path` 时以项目 scope 为默认 active/write scope，项目 scope 越权映射 `scope_invalid`/`scope_forbidden`。
- 跨 scope promotion 仅经 `POST /api/memories/promote`、`POST /api/memory/network/promote` 或 `agent-gateway memories promote`；要求 actor 可读 source、可写 target、同租户不同 scope，target 为 shared scope 时要求 admin/local，越权返回 `promotion_denied`，保留 `promotion_audit` 与 `derived_from` 审计字段。
- 记忆库 schema v13 在 v12 `scopes`/`networks` 与 scope 列基础上，为 `entities`/`anchors`/`entity_aliases` 增加 `owner_user_id` 并为 self 实体/锚点/别名按用户归属与过滤：个人 scope 旧 self 实体/锚点/别名归并到 self_entity_id(scope)，并在已 v13 库连接时幂等修复（兼容历史固定 self ID、孤儿 canonical 锚点与重复 owner 行）；共享 scope self 使用 `uuid5(namespace, f"{scope_id}\0{user_id}")`，无用户身份写入共享 self 被拒绝（`scope_forbidden`）；旧库升级前 `VACUUM INTO` 生成 `pre-v13`（及更早版本）备份，共享旧 self 按 evidence 用户重建（冲突行合并 supports/evidence/嵌入/锚点摘要/别名，不丢数据）或降级 `legacy_self`（事实保留但不再以 self 返回）；v13 唯一键含 `owner_user_id`，迁移幂等可续跑并做完整性断言；v12 scope 回填、冷层迁移、`memory.retrievalMode` 与可读资源过滤保持。
- 配置按租户根目录的 `agent-gateway.yaml` 解析；命名租户不继承进程级 `QDRANT_PATH` 等 env 覆盖。
- 运行槽位 `RuntimeSlots` 通过 contextvars 绑定，热/冷 Qdrant 客户端不会跨租户共享。
- `gateway-edge`、`token-proxy` 与 `tenant-supervisor` 通过 `GATEWAY_TENANTS` 加载严格租户表（重复/嵌套/符号链接 root 拒绝）；`memory-worker`/`scheduler-worker` 只接受单租户上下文，多租户表启动退出 2，由 `TenantProcessSupervisor` 为每租户独立拉起并写 `<tenant_root>/runtime/<role>.json`。`MembershipResolver` 成员校验在 JWT 模式从配置读取，支持 `agent-gateway members list|add|remove` 原子维护。
- 共享 Qdrant 服务模式由 `memory.qdrantUrl`/`memory.qdrantApiKey`（env `QDRANT_URL`/`QDRANT_API_KEY` 覆盖）开启；冷/热 collection 自动带租户命名空间 `t_<slug>_<sha256(tenant_id NUL root)[:8]>`，本地模式保留旧 collection 名。
- UDS 路径超过 100 字节时回退到 `/tmp/agent-gateway-<uid>/<role>-<hash>.sock`，避免 macOS `AF_UNIX` 长度限制。

## 记忆一致性

- 主存储是 Qdrant 热层/归档层/冷层；SQLite `memory_graph.sqlite` 是投影。
- 所有写操作先写 `data/memory_sync.sqlite` outbox 意图，再写主存储并触发投影；失败保留意图由后台 drain/scan 收敛。
- 删除写 tombstone；只有主存储确认不存在且图节点已清理后才确认 tombstone 并清理删除任务。
- 记忆图 schema v13 在 v12 `scopes(scope_id,...)` 与 `networks(network_id,...)`（旧数据按默认个人 scope 回填）基础上为 `entities`/`anchors`/`entity_aliases` 增加 `owner_user_id` 并按用户归属 self，已 v13 库连接时幂等归并个人 legacy self 到 scope canonical；连接迁移前生成 `memory_graph.pre-v13-*`（及更早版本）、`memory_graph.pre-v12-*` 与 `memory_graph.pre-scope-*` 备份，备份失败不写新列；迁移事件与 `legacy_scope_backfill` 可在 server 日志与 `/metrics` 观察。
- `memory_projection_outbox` 使用租约与 owner 校验，ack/fail 仅接受当前 owner；drain 每批复用一个图数据库连接，每个任务执行期间由后台心跳按租约间隔续租，避免长任务被其他 worker 抢占。
- 投影记录保留图侧本地字段（如 `relevance`/`scored_at`），同时按上次来源键集合清除主存储已删除的字段；受控边按图层替换。
- 扫描使用租约互斥（`memory_projection_state` 的 `projection.scan_lease`，带 owner 与 TTL），同一租户同一时刻只允许一个扫描持有者；冲突返回 `status=busy`，租约过期可被接管。扫描使用游标分页，`idx_nodes_episode` 表达式索引加速 episode 边查询；收尾在单事务内更新孤儿状态与扫描完成标记，两轮未见的孤儿先隔离不物理删除；保留期清理由 `prune_history` 完成。
- 损坏 SQLite 仅在校验为 `SQLITE_CORRUPT`/`SQLITE_NOTADB` 时移入废纸篓并重建；锁/忙错误按瞬时错误重试或报错，不会误删有效数据库。

## 可观测性

- 日志按 `GATEWAY_LOG_ROLE` 与 `GATEWAY_TENANT_ID` 写入独立文件，避免多进程轮转冲突；关键事件为 JSON 行，普通运行日志沿用标准文本格式。
- `gateway-edge` 的 `/health` 返回 `status`、`ready`、`components`、`memory_network`、`quality`、`schedules`，`ready=false` 表示依赖未就绪；`memory-worker`/`scheduler-worker` 的 UDS `health` 返回 `status`、`ready`；`token-proxy` 的 `/health` 按 `conventions.json` 契约仅返回 `status=ok`。
- `/api/runtime/status` 在 1 秒总预算内并发查询 memory/scheduler，返回组件状态与投影队列指标，支持 `scope_id` 查询并返回 `migrations.scope_backfill_remaining`。
- `/health` 增加 `tenant_id` 与 `auth_mode`；`/metrics` 输出低基数 Prometheus 文本指标：`agent_gateway_up`、`agent_gateway_components_ready`、`agent_gateway_component_ready{component=...}`、队列剩余/隔离/最老时长、`agent_gateway_auth_denied_total{reason}`、`agent_gateway_jwks_age_seconds`、`agent_gateway_scope_backfill_remaining`、`agent_gateway_rate_limited_total`，禁止租户/用户等高基数标签。
- 观察事件契约新增 `auth_denied`、`invalid_token`、`jwks_refresh/fetch_failed/stale`、`scope_resolved/scope_invalid`、`project_config_loaded/invalid/secret_rejected`、`project_path_denied`、`migration_started/progress/completed/backup_failed`、`legacy_scope_backfill` 等，脱敏字段禁止 token/正文。认证拒绝计数与 JWKS 年龄按租户存储，`/metrics` 只输出当前认证租户并含 `agent_gateway_rate_limited_total`；trace 环形缓冲与写错误计数按租户分片；mesh/edge 安全与传输缓存键含配置文件指纹，peer token 轮换热生效。
- `MemoryWorkerClient`/`SchedulerWorkerClient` 使用有界 LRU 连接池（默认 64 连接、空闲 TTL 300s，活跃连接不淘汰，后台回收并支持 `pool_stats`/`sweep_idle`/`evict`/`close`）。
- `agent-gateway runtime status|health` 提供命令行检查，支持 `--json`、`--url`、`--port`、`--tenant-id`、`--token`。

## 快照与对账

- 快照导出/恢复仅允许租户根目录内路径（解析符号链接后校验），校验 manifest、embedder 身份/维度、分片与点数。
- 共享 Qdrant 模式下快照只导出当前租户的冷/热 collection（重建后目标为 alias 时按 alias 解析并保留租户目标名）；恢复前校验 manifest 不得引用他租户 collection，目标为 alias 时先删 alias 与 backing 再按当前租户 collection 重建并校验点数。
- 快照恢复完成后内存服务自动执行一次 `projection.reconcile_once`，结果写入响应 `reconcile` 字段；对账异常不掩盖恢复成功。
- 检索索引重建在共享 Qdrant 模式下按当前租户 collection/scoped source 选择，冷层来源候选只接受带当前租户命名空间的 collection。
- `scripts/reconcile_memory_projection.py` 在需要主存储操作时初始化对应租户的 `MemoryRuntime`；`--apply` 遇错误或失败任务返回非零退出码。
- CLI 只能解析本地租户或通过 `GATEWAY_TENANT_ID`/`GATEWAY_TENANT_ROOT` 显式声明的租户，不再由 tenant id 推断目录。

## 项目注册与 LLM 路由

- `core/project_registry.py` 是项目白名单的唯一入口：租户 `projects.json` 与配置 `projects` 列表合并，路径经 `realpath` 与 `commonpath` 校验；CLI `agent-gateway projects register|list` 与宿主 local 工作区自动登记共用同一实现；`project_lookup`/`project_impact`、记忆图工具与 `services/graph/refresh.py` 统一经 `resolve_project_path`，定时器键含 tenant/project。
- `llm/client.py` 的 `resolve_llm_target(context)` 解析 `llm.*` 默认目标（`baseURL`/`model`/`apiKey`）；token-proxy 的路由顺序为 `body.model` 精确匹配 provider `models`、provider `aliases` 别名命中（上游模型改写为真实模型）与默认 provider 兜底，凭据仅经配置/env 解析且日志脱敏。

## 已知边界

- token-proxy、quality、summarize 与 CLI 配置已按租户上下文解析，usage/quality 状态按租户存储隔离；共享 Qdrant 部署下每个租户使用带命名空间的独立 collection。
- 调度状态由 scheduler-worker 持久化到租户 `data/scheduler_state.sqlite`，memory-worker 的只读 `/api/memory/schedules` 合并本地与持久化快照。
