# Agent Gateway 运维手册

本文说明角色启停、环境变量、健康检查、日志、投影对账与常见告警的排查入口。

## 启动与停止

- 宿主应用通过 `GatewayProcessSupervisor` 管理 `memory-worker`、`scheduler-worker`、`gateway-edge`；应用退出调用 `stopAndWait`，并发等待角色退出。
- 独立运行：`agent-gateway --serve --service all|memory-worker|scheduler-worker|gateway-edge|proxy`。
- 健康恢复：角色进程异常退出按退避重启，达到重启上限上报告警；健康看门狗在首次就绪后持续探测，连续失败触发重启；就绪信号超时会终止并重启。
- 复用已有健康进程前会校验进程命令行包含当前角色入口，不匹配的旧进程会被替换；被复用进程记录 PID，停止时一并终止。

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `GATEWAY_HOME` | 本地租户根目录，默认 `~/.config/agent-gateway` |
| `GATEWAY_CONFIG` | 本地配置文件路径覆盖 |
| `GATEWAY_TENANT_ID` / `GATEWAY_TENANT_ROOT` / `GATEWAY_USER_ID` | 命名租户身份与根目录 |
| `GATEWAY_LOG_ROLE` / `GATEWAY_TENANT_ID` | 日志文件角色与租户后缀（角色启动时设置） |
| `GATEWAY_CACHE` | 日志与缓存根目录，默认 `~/.cache/agent-gateway` |
| `QDRANT_PATH` / `EMBEDDER_MODEL` | 仅本地租户生效；命名租户使用各自配置文件 |
| `QDRANT_URL` / `QDRANT_API_KEY` | 共享 Qdrant 服务地址与 key；YAML 对应 `memory.qdrantUrl`/`memory.qdrantApiKey` |
| `GATEWAY_TENANTS` | 多租户 JSON 数组，`gateway-edge`、`memory-worker`、`scheduler-worker` 共用 |

## 健康与状态

```bash
agent-gateway runtime health --url http://127.0.0.1:9001 --json
agent-gateway runtime status --url http://127.0.0.1:9001 --json
curl -s http://127.0.0.1:9001/metrics
```

- `status=ok` 且 `ready=true` 表示 memory-worker、scheduler-worker 均可用；`partial` 表示部分组件不可用，CLI 返回 0 但响应中 `ready=false`。
- 健康契约按角色区分：`/health` 的 `gateway-edge` 与 worker 返回 `status` + `ready`；`token-proxy` 按 `conventions.json` 仅返回 `status=ok`，宿主健康解析不得强制要求 `ready` 字段。
- `/metrics` 不含租户/用户高基数标签；组件指标固定为 `memory_worker` 与 `scheduler_worker`，并暴露 `agent_gateway_auth_denied_total{reason}`、`agent_gateway_jwks_age_seconds`、`agent_gateway_scope_backfill_remaining`。
- `/health` 含 `tenant_id` 与 `auth_mode`；`/api/runtime/status` 接受 `scope_id` 查询并返回 `migrations.scope_backfill_remaining`。
- 多租户部署访问状态或指标需携带目标租户身份头；`jwt` 模式还必须携带有效 `Authorization: Bearer <token>`，`local` 模式仅允许回环来源。
- 记忆库升级生成 `memory_graph.pre-v12-*` 与 `memory_graph.pre-scope-*` 备份；迁移可用 `scripts/migrate_memory_scope.py --db <path> --dry-run|--apply [--limit N] [--cursor C]` 分页续跑，备份失败即中止且不写新列。
- 共享 Qdrant 模式下每个租户使用带 `t_<slug>_<sha256(tenant_id NUL root)[:8]>` 后缀的冷/热 collection；`/api/runtime/status` 与 memory runtime 状态返回 `qdrant_mode=remote|local`。
- UDS socket 路径超过 100 字节时落在 `/tmp/agent-gateway-<uid>/<role>-<hash>.sock`，排障时同时检查租户 `run/` 与该目录。

## 日志

- 日志按角色与租户写入 `GATEWAY_CACHE/server-<role>-<tenant>.log`（未设置角色时沿用 `server.log`）。
- 关键事件以 JSON 行输出 `event`、`role`、`tenant_id`、`error_code`、`duration_ms` 等字段，普通 logger 记录沿用标准文本格式；不记录正文、密钥与绝对路径。
- 轮转大小与备份数来自 `logging.maxSize` / `logging.backupCount`。

## 投影对账与恢复

```bash
# 只读检查
python3 scripts/reconcile_memory_projection.py --dry-run

# 执行对账（需要主存储时自动启动租户 MemoryRuntime）
python3 scripts/reconcile_memory_projection.py --apply --limit 100

# 续跑完整扫描
python3 scripts/reconcile_memory_projection.py --apply --scan --cursor "<next_cursor>"
```

- 非零退出码表示本次存在错误或失败任务（`status=error|busy`、`failed>0`、`errors>0`）。
- 扫描租约保存在租户 `data/memory_sync.sqlite` 的 `memory_projection_state`（键 `projection.scan_lease`）；并发扫描返回 `status=busy` 且包含当前 `lease_holder`，等待租约过期或持有者结束后重试。
- 投影任务租约为 300 秒，执行期间后台心跳持续续租；单任务异常中断后租约到期才可被其他 worker 接管。
- 损坏 SQLite 会被移动到 `~/.Trash`；锁冲突只重试瞬时错误并最终报错，不会归档有效数据。
- 快照导出/恢复路径必须位于当前租户根目录内；恢复前会完整校验 manifest、embedder 与分片。共享 Qdrant 模式下快照只能包含当前租户 collection，恢复后自动执行投影对账，恢复结果仍成功时 `reconcile` 字段记录对账结果或错误码。
- 调度状态由 scheduler-worker 写入租户 `data/scheduler_state.sqlite` 的 `schedule_status`；只读 `/api/memory/schedules` 合并 memory-worker 进程内状态与该持久化快照。

## 项目注册与 LLM Profile

- 项目登记写入租户 `projects.json`（`project_id`/`root`/`scope_id`/`tenant_id`），读写经 `flock`；也可由租户配置 `projects` 列表提供。用 `agent-gateway projects register --project-id <id> --root <path>` 登记，`agent-gateway projects list [--json]` 查看；local 租户未设置 `GATEWAY_USER_ID` 时使用当前系统用户。注册表损坏时移动到 `~/.Trash/projects.json.<tenant>.corrupt-<stamp>` 并拒绝项目请求。
- `project_lookup`/`project_impact`、memory 图工具与自动建图只接受 `project_id` 或登记根目录内的真实路径；未登记、相对路径、`..` 与符号链接越界统一返回 `project_path_denied` 并记录同事件日志（不含路径正文）。
- LLM profile 在 `agent-gateway.yaml` 的 `llm.profiles.<name>` 定义，`apiKeyEnv` 优先于内联 `apiKey`；解析顺序为显式 profile > 项目 `llm.providerProfile` > `llm.defaultProfile` > `llm.*`。日志 `llm_profile_resolved` 仅含 profile、tenant 与 model。

## 多租户部署、迁移与回滚

1. 升级前停止角色进程，备份 `agent-gateway.yaml`、`<tenant_root>/projects.json`、`memory_graph.sqlite`、`data/` 与 Qdrant 存储（或执行记忆快照导出）。
2. 启动新版本完成 schema v12 与 scope 回填；如迁移中断，按日志 `migration_*`/`legacy_scope_backfill` 与 `scripts/migrate_memory_scope.py --cursor` 续跑。
3. 命名租户需显式设置 `server.auth.mode: jwt` 或 `local`；JWT 配置 `server.auth.jwt.{issuer,audience,jwksUrl,jwksFile,algorithms,clockSkewSeconds,tenantClaim,userClaim,agentClaim,scopeClaim}`，无状态鉴权由企业网关签发，网关仅验签与作用域校验。
4. 项目与 profile 配置先写入租户配置/项目配置，再校验 `--check-config-schema`；`projects.json` 由 `register_project` 原子写入，避免手工并发编辑。
5. 回滚：停止新版本，恢复上一步备份文件，切回旧 wheel/宿主版本；迁移后的数据库不能直接被旧版本读取，必须使用升级前备份。回滚后检查 `git status` 与运行日志确认无残留临时文件。

## 告警与排障

| 现象 | 检查 |
| --- | --- |
| `ready=false` | `/api/runtime/status` 组件状态、对应角色日志、运行状态 JSON |
| 投影队列持续增长 | `agent_gateway_queue_remaining`、最老任务时长、主存储可用性 |
| 孤儿被隔离 | 先确认主存储是否真缺失，再检查 tombstone 与图节点 |
| 角色反复重启 | 就绪超时、端口占用、存储锁、旧进程入口不匹配 |
| 租户身份被拒 | `auth_denied`/`invalid_token` 原因、`auth_mode`、Bearer token 签名/iss/aud/tenant claim、JWKS 拉取事件与缓存年龄 |
| JWT 全部 401 | `jwks_fetch_failed`/`jwks_stale`、JWKS 文件/URL、时钟偏差、scope 是否属于当前租户；确认日志无 token 原文 |
| 迁移未完成 | `migration_started/progress/completed/backup_failed`、`legacy_scope_backfill`、`agent_gateway_scope_backfill_remaining`、`--cursor` 续跑 |
