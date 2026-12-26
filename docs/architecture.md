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

角色按 `memory-worker → scheduler-worker → gateway-edge` 启动。每个角色独立健康检查、崩溃重启和停止超时；`token-proxy` 独立启停。旧单进程入口 `services/mcp/server.py`、`server_app.py`、`server_rest.py`、`server_rest_api.py` 与脚本 `scripts/server.py`、`scripts/minod.py` 已移除，`services/mcp/` 只保留工具处理器与共享注册表。

## 租户模型

- `TenantContext(tenant_id, user_id, root)` 是所有存储、配置、运行时槽位的边界；`root` 归一并拒绝 `..`、相对路径与越界。
- `LocalTenantResolver` 只接受本地租户且拒绝不匹配的 `user_id`；`StaticTenantResolver` 用于多租户部署表，并拒绝根目录重叠。
- `server.auth.mode` 按租户级 YAML 解析，命名租户必须显式配置 `local|jwt`（缺失 fail-closed）；`local` 仅允许 loopback 请求并用 `x-agent-id` 作标签，`jwt` 通过 `server.auth.jwt.*` 验签（issuer/audience/JWKS/算法/时钟偏差/claim 名），`x-tenant-id`/`x-user-id`/`x-agent-id` 不再作为身份依据。JWT 身份含 `Principal(tenant_id,user_id,agent_id,actor_id,run_id,roles,readable_scope_ids,active_scope_id,...)` 与受租户约束的 `ScopeRef`/`ScopeFilter`；自定义 `tenantClaim` 名从未验签 claim 值候选中解析；JWT 部署缺 Bearer 令牌且无法解析租户时返回 `401 unauthorized`；`/mesh/*` 非认证分支只解析租户基础上下文、不要求 `user_id`；JWKS 缓存 TTL 300s、stale 900s、拉取超时 3s、未知 kid 强刷限频 60s，失败 fail-closed 并记 `jwks_refresh`/`jwks_fetch_failed`/`jwks_stale` 与 `auth_denied`/`invalid_token`/`scope_resolved`/`scope_invalid`。
- `server.mesh.token` 只用于 gateway 间 mesh：配置后所有 `/mesh/*` 请求必须携带匹配 Bearer 令牌（本地错误令牌不再回退 loopback）；未配置令牌时仅允许 loopback 来源。mesh 出站携带 `x-tenant-id`/`x-issuer` 与按租户绑定的 peer token，多租户部署校验 `gatewayId` 唯一、bind/port 一致；非回环绑定且启用 mesh 时必须配置 mesh token，JWT 模式本身不强制 mesh token。
- 项目统一配置位于 `<stateDir>/config.json`（v1 顶层 / v2 `graph.*` 兼容，graph 对象优先），热重载缓存键含 path/mtime/ctime/size/inode；凭据类键拒绝并记 `project_config_secret_rejected`，解析失败回退默认配置并记 `project_config_invalid`；未知字段（含嵌套段）保留并在写回时保留。
- 记忆库 schema v12 增加 `scopes`/`networks` 与各表 scope/network 列，重建 `entities`/`anchors`/`entity_aliases`/`anchor_summaries` 复合主键/唯一约束；旧库升级前 `VACUUM INTO` 生成 `pre-v12` 与 `pre-scope` 备份，旧行默认回填个人 scope，支持 `scripts/migrate_memory_scope.py --dry-run/--apply/--limit/--cursor` 与备份失败中止。冷层 scope 迁移 `scripts/migrate_cold_scope.py --limit/--cursor` 返回 `next_cursor` 续跑，图库改写只更新非跨 scope 且同 scope 的边；graph refresh Timer 线程绑定传入租户上下文；`recall` 经 `project_path`/`project_id` 读取已登记项目的 `memory.retrievalMode`，跨租户/未授权模式按 `scope_invalid` 拒绝；`authorized`/`global` 下热层稠密臂以 mem0 通配实体键搜索全部候选，再由 `metadata_visible` 按可读 scope 过滤。
- 配置按租户根目录的 `agent-gateway.yaml` 解析；命名租户不继承进程级 `QDRANT_PATH` 等 env 覆盖。
- 运行槽位 `RuntimeSlots` 通过 contextvars 绑定，热/冷 Qdrant 客户端不会跨租户共享。
- `gateway-edge`、`memory-worker`、`scheduler-worker` 均可通过 `GATEWAY_TENANTS` 加载多租户表；未配置时回退 `GATEWAY_TENANT_ID`/`GATEWAY_TENANT_ROOT`，再回退本地租户。
- 共享 Qdrant 服务模式由 `memory.qdrantUrl`/`memory.qdrantApiKey`（env `QDRANT_URL`/`QDRANT_API_KEY` 覆盖）开启；冷/热 collection 自动带租户命名空间 `t_<slug>_<sha256(tenant_id NUL root)[:8]>`，本地模式保留旧 collection 名。
- UDS 路径超过 100 字节时回退到 `/tmp/agent-gateway-<uid>/<role>-<hash>.sock`，避免 macOS `AF_UNIX` 长度限制。

## 记忆一致性

- 主存储是 Qdrant 热层/归档层/冷层；SQLite `memory_graph.sqlite` 是投影。
- 所有写操作先写 `data/memory_sync.sqlite` outbox 意图，再写主存储并触发投影；失败保留意图由后台 drain/scan 收敛。
- 删除写 tombstone；只有主存储确认不存在且图节点已清理后才确认 tombstone 并清理删除任务。
- 记忆图 schema v12 提供 `scopes(scope_id,...)` 与 `networks(network_id,...)`，旧数据按默认个人 scope 回填；连接迁移前生成 `memory_graph.pre-v12-*` 与 `memory_graph.pre-scope-*` 备份，备份失败不写新列；迁移事件与 `legacy_scope_backfill` 可在 server 日志与 `/metrics` 观察。
- `memory_projection_outbox` 使用租约与 owner 校验，ack/fail 仅接受当前 owner；drain 每批复用一个图数据库连接，每个任务执行期间由后台心跳按租约间隔续租，避免长任务被其他 worker 抢占。
- 投影记录保留图侧本地字段（如 `relevance`/`scored_at`），同时按上次来源键集合清除主存储已删除的字段；受控边按图层替换。
- 扫描使用租约互斥（`memory_projection_state` 的 `projection.scan_lease`，带 owner 与 TTL），同一租户同一时刻只允许一个扫描持有者；冲突返回 `status=busy`，租约过期可被接管。扫描使用游标分页，`idx_nodes_episode` 表达式索引加速 episode 边查询；收尾在单事务内更新孤儿状态与扫描完成标记，两轮未见的孤儿先隔离不物理删除；保留期清理由 `prune_history` 完成。
- 损坏 SQLite 仅在校验为 `SQLITE_CORRUPT`/`SQLITE_NOTADB` 时移入废纸篓并重建；锁/忙错误按瞬时错误重试或报错，不会误删有效数据库。

## 可观测性

- 日志按 `GATEWAY_LOG_ROLE` 与 `GATEWAY_TENANT_ID` 写入独立文件，避免多进程轮转冲突；关键事件为 JSON 行，普通运行日志沿用标准文本格式。
- `gateway-edge` 的 `/health` 返回 `status`、`ready`、`components`、`memory_network`、`quality`、`schedules`，`ready=false` 表示依赖未就绪；`memory-worker`/`scheduler-worker` 的 UDS `health` 返回 `status`、`ready`；`token-proxy` 的 `/health` 按 `conventions.json` 契约仅返回 `status=ok`。
- `/api/runtime/status` 在 1 秒总预算内并发查询 memory/scheduler，返回组件状态与投影队列指标，支持 `scope_id` 查询并返回 `migrations.scope_backfill_remaining`。
- `/health` 增加 `tenant_id` 与 `auth_mode`；`/metrics` 输出低基数 Prometheus 文本指标：`agent_gateway_up`、`agent_gateway_components_ready`、`agent_gateway_component_ready{component=...}`、队列剩余/隔离/最老时长、`agent_gateway_auth_denied_total{reason}`、`agent_gateway_jwks_age_seconds`、`agent_gateway_scope_backfill_remaining`，禁止租户/用户等高基数标签。
- 观察事件契约新增 `auth_denied`、`invalid_token`、`jwks_refresh/fetch_failed/stale`、`scope_resolved/scope_invalid`、`project_config_loaded/invalid/secret_rejected`、`project_path_denied`、`migration_started/progress/completed/backup_failed`、`legacy_scope_backfill` 等，脱敏字段禁止 token/正文。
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
- `llm/client.py` 的 `resolve_llm_target(context, profile, project)` 统一解析显式 profile、项目 `llm_provider_profile`、`llm.defaultProfile` 与 `llm.*`；token-proxy 的 provider `profile`、`X-Gateway-Profile` 与项目配置决定上游 provider，凭据仅经配置/env 解析且日志脱敏。

## 已知边界

- token-proxy、quality、summarize 与 CLI 配置已按租户上下文解析，usage/quality 状态按租户存储隔离；共享 Qdrant 部署下每个租户使用带命名空间的独立 collection。
- 调度状态由 scheduler-worker 持久化到租户 `data/scheduler_state.sqlite`，memory-worker 的只读 `/api/memory/schedules` 合并本地与持久化快照。
