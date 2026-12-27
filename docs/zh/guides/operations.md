# 运维操作

本指南面向负责部署、值守、备份与升级 `agent-gateway` 的读者，所有命令均可直接复制。开始前请确认已按[快速开始](../getting-started.md)完成安装，并准备好租户根目录与 `agent-gateway.yaml`。文中脚本命令默认在仓库根目录执行；已安装为命令行工具时可直接使用 `agent-gateway`。文件与日志位置见[文件与日志参考](../reference/files-and-logs.md)。

## 启动与停止

```bash
agent-gateway --check                 # 检查 Python 版本、配置与端口
agent-gateway --serve                 # 前台启动全部已启用角色
agent-gateway --serve --service memory-worker
agent-gateway --serve --service gateway-edge
agent-gateway --serve --service proxy
```

- `--service` 可取 `all`（默认）、`memory-worker`、`scheduler-worker`、`gateway-edge`、`proxy`。`server.mcp.enabled: true` 启用前三者，`server.proxy.enabled: true` 启用 `proxy`；全部关闭时输出 `nothing to serve` 并退出 1。
- 启动顺序固定为 `memory-worker` → `scheduler-worker` → `gateway-edge` → `proxy`，启动器等待各角色就绪最长 90 秒。默认端口为 9001（`server.mcp.port` / `MCP_PORT`）与 8613（`server.proxy.port` / `MODEL_PROXY_PORT`），端口被占用时退出 1。
- 停止时向启动器发送 `SIGTERM`、`SIGINT` 或 `SIGHUP`，最多等待 10 秒后强制结束并清理 `runtime/` 状态文件。`--serve` 不提供进程守护，生产值守由宿主或监督进程负责。

退出码：0 表示正常退出或命令成功；1 表示端口占用、健康等待超时、无可用服务、代理未配置 provider 或非回环绑定缺少 token；2 表示租户上下文或参数错误（非法租户表、命名租户缺少认证模式、多租户表下直接启动 worker）。

### 多租户启动

```bash
GATEWAY_TENANTS='[{"tenant_id":"tenant-a","user_id":"user-1","root":"/srv/gateway/tenant-a"}]' \
  agent-gateway supervisor run --interval 0.5
agent-gateway tenants validate
agent-gateway members list --tenant tenant-a
```

`supervisor run` 按租户拉起独立的 `memory-worker` 与 `scheduler-worker`，崩溃后指数退避重启（初始 0.5 秒，上限 30 秒）；存在多租户表时直接启动单个 worker 会以退出码 2 退出。命名租户必须显式配置 `server.auth.mode`（`local` 或 `jwt`）。`tenants validate` 校验租户表、认证模式与成员配置，`members add|remove --tenant <id> --user <id>` 原子维护 JWT 成员。细节见[多租户指南](multi-tenant.md)。

## 健康检查与观测

```bash
agent-gateway runtime health --json
agent-gateway runtime status --json
curl -sS http://127.0.0.1:9001/health
curl -sS http://127.0.0.1:9001/api/runtime/status
curl -sS http://127.0.0.1:9001/metrics
```

`runtime` 子命令支持 `--url`、`--port`、`--tenant-id`、`--token`；未传令牌时读取当前租户的 `server.mesh.token`，`--tenant-id` 与本地租户不同时附加 `X-Tenant-Id`。响应 `status` 为 `ok` 或 `partial` 时命令返回 0，但 `partial` 的 `ready` 为 `false`，判断就绪请看响应字段。

| 端点 | 关键字段与含义 |
| --- | --- |
| `GET /health` | `status`、`ready`、`tenant_id`、`auth_mode`、`components.memory_worker` / `scheduler_worker` / `gateway_edge`；`ready=true` 要求两个 worker 均可用 |
| `GET /api/runtime/status` | `status`（`ok` / `partial`）、`ready`、`components`、`queue.remaining` / `quarantine` / `oldest_age_s`、`migrations.scope_backfill_remaining` |
| `GET /metrics` | Prometheus 文本指标，按当前认证租户过滤 |
| `GET /mesh/health` | Mesh 健康检查，返回 `ok` 与 `gateway` |
| `proxy` 的 `GET /health` | 模型代理健康检查，仅返回 `status: ok` |

常用指标：`agent_gateway_up`、`agent_gateway_components_ready{component="..."}`（memory / scheduler worker 就绪）、`agent_gateway_queue_remaining` / `quarantine` / `oldest_age_seconds`（投影队列）、`agent_gateway_scope_backfill_remaining`、`agent_gateway_auth_denied_total{reason="..."}`、`agent_gateway_jwks_age_seconds`、`agent_gateway_rate_limited_total`。指标不包含租户、用户等高基数标签。

## 备份

| 对象 | 说明 |
| --- | --- |
| `agent-gateway.yaml`、`projects.json` | 运行时配置与项目登记表；凭据只存在配置里，备份需妥善保管 |
| `memory_graph.sqlite` | 记忆图、锚点、事实与摘要投影；连同目录下的 `memory_graph.pre-*.sqlite` 自动备份 |
| `data/` 与状态文件 | `data/memory_sync.sqlite`、`data/scheduler_state.sqlite`、`consolidation_state.json`、`cold_sync.sqlite`、`summarize_last_run`、`token_usage.sqlite`、`tool_output.sqlite`、`retrieval_thresholds.json` |
| 笔记与记忆向量 | `notes/` 目录、模型缓存（可重新下载）、本地 Qdrant 目录 `data/qdrant/` 或记忆快照；共享 Qdrant 模式只备份当前租户 collection |

完整持久化清单以 `contracts/data.json` 为准。备份前建议先停服务，避免 SQLite 与本地 Qdrant 处于写入中。

### 记忆快照

服务运行中通过 REST 导出与恢复：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/export \
  -H 'Content-Type: application/json' \
  -d '{"target_dir":"/path/to/tenant/snapshots/memory/2026-01-01","batch_size":256}'
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/restore \
  -H 'Content-Type: application/json' \
  -d '{"source_dir":"/path/to/tenant/snapshots/memory/2026-01-01"}'
```

- 导出可选 `max_points`、`time_budget_seconds`、`scope_ids`、`full_tenant`；快照目录必须位于当前租户根目录内。恢复需要 admin 或 local 身份，校验 manifest、嵌入模型身份与维度、分片 sha256 与点数；共享 Qdrant 模式只接受当前租户 collection，恢复后自动触发投影对账。
- 本地模式先写 staging 再原子替换，旧目录移入 `.trash`。常见错误码：`snapshot_locked`、`snapshot_incomplete`、`snapshot_embedder_mismatch`、`snapshot_point_mismatch`、`snapshot_timeout`；超时保留分片与游标，对同一 `target_dir` 重新导出可续跑。

离线导出、校验与恢复使用 `memorySnapshot` 模块入口：

```bash
PYTHONPATH=src .venv/bin/python -m agent_gateway.services.memory.snapshot validate \
  --source-dir /path/to/tenant/snapshots/memory/2026-01-01
PYTHONPATH=src .venv/bin/python -m agent_gateway.services.memory.snapshot export \
  --target-dir /path/to/tenant/snapshots/memory/2026-01-01 \
  --qdrant-path /path/to/tenant/data/qdrant \
  --hot-path /path/to/tenant/data/qdrant/mem0 \
  --batch-size 256 --time-budget-seconds 300
PYTHONPATH=src .venv/bin/python -m agent_gateway.services.memory.snapshot restore \
  --source-dir /path/to/tenant/snapshots/memory/2026-01-01 \
  --qdrant-path /path/to/tenant/data/qdrant \
  --hot-path /path/to/tenant/data/qdrant/mem0
```

离线访问本地 Qdrant 前请停止占用该目录的服务，否则返回 `snapshot_locked`。成功输出 JSON 到标准输出，失败输出到标准错误；退出码 0 成功、1 操作错误、2 参数错误。

### 升级前备份

1. 停止全部角色，确认 `runtime/*.json` 中的 PID 已不存在。
2. 复制 `agent-gateway.yaml`、`projects.json`、`memory_graph.sqlite`、`data/`、上述状态文件与 `notes/`。
3. 备份本地 Qdrant 目录，或停止服务后导出记忆快照并运行 `validate` 确认完整。

## 数据迁移与升级

### 升级步骤

1. 停止服务并按上一节完成备份。
2. 安装新版本 wheel 或更新工作区代码，运行 `agent-gateway --check`；先以临时 `GATEWAY_HOME` 跑一次隔离自检，再启动生产租户。
3. 服务打开旧库时自动按版本执行 schema 迁移，当前版本为 13；迁移前用 `VACUUM INTO` 生成 `memory_graph.pre-v13-<stamp>.sqlite`（更早版本为 `pre-v12`、`pre-v11` 等），备份失败会中止迁移。
4. 启动后检查 `/health`、`/api/runtime/status`、`/metrics` 与日志中的 `migration_*` 事件，确认 `scope_backfill_remaining` 归零、投影队列无持续增长。
5. 若同时更换嵌入模型，先停止写入，运行 `scripts/memory_centroids.py` 重算质心并写回新身份，再调用 `POST /api/retrieval/rebuild` 并用 `GET /api/retrieval/rebuild/status` 确认完成。

### 迁移脚本

```bash
# v12 scope 回填：先只读查看，再分页执行
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_scope.py \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_scope.py \
  --db /path/to/tenant/memory_graph.sqlite --apply --limit 500 --cursor ""
# self 锚点归并与冷层 legacy 点 scope 回填
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_self.py \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_cold_scope.py \
  --tenant-id local --tenant-root /path/to/tenant \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
```

三个脚本均支持 `--dry-run`、`--limit` 与 `--cursor`；未传 `--apply` 时只报告，写入前自动生成备份（`pre-scope`、`pre-self-migration` 等），中断后用上次输出中的 `next_cursor` 续跑。`migrate_cold_scope.py` 写入需要 `--apply`，命名租户必须提供 `--tenant-root`，写入前先停服务。

### 回滚

1. 停止新版本全部角色，还原升级前备份的配置、`memory_graph.sqlite`、`data/`、状态文件与 Qdrant 数据（或从记忆快照恢复）。
2. 切回旧版本并运行 `agent-gateway --check`；已完成 schema 迁移的数据库不能被旧版本读取，回滚必须使用升级前备份。
3. 启动后复查健康状态与日志。

## 维护脚本速查表

以下脚本位于 `scripts/`，在仓库根目录用 `PYTHONPATH=src .venv/bin/python scripts/<name>` 运行。写库前先执行只读或 `--dry-run` 模式并完成备份；操作本地 Qdrant 的脚本需先停服务。`calibrate_thresholds.py` 的 `--write` 写入 `<GATEWAY_HOME>/retrieval_thresholds.json`，必须与运行服务使用同一 `GATEWAY_HOME`；`memory_network_migrate.py` 默认只报告，`--apply` 才写入；删除类操作优先移入废纸篓或 `.trash`。完整参数可用 `--help` 查看。

| 脚本 | 用途 | 常用参数 |
| --- | --- | --- |
| `reconcile_memory_projection.py` | 对账投影 outbox、tombstone 与全量扫描 | `--tenant-id`、`--dry-run`、`--apply`、`--scan`、`--limit`、`--cursor`、`--requeue-quarantine` |
| `reconcile_memory_facts.py` | 清理被退休记忆或争议支撑的活跃 fact 边 | `--db`、`--dry-run`、`--limit`、`--cursor`、`--offset`、`--backup-dir` |
| `repair_memory_graph.py` | 清理悬挂边并回填元数据来源 | `--db`、`--dry-run`、`--apply`、`--trash-dir` |
| `backfill_anchor_summaries.py` | 回填锚点画像摘要缓存 | `--db`、`--apply`、`--force`、`--limit`、`--cursor`、`--anchor`、`--status` |
| `backfill_memory_anchors.py` | 回填锚点与事实嵌入 | `--db`、`--dry-run`、`--limit`、`--batch`、`--user-id`、`--embeddings-only`、`--force` |
| `backfill_memory_facts.py` | 回填、分类、抽取并重判 fact 边 | `--db`、`--dry-run`、`--rejudge-anchors`、`--limit`、`--cursor`、`--offset`、`--concurrency`、`--force` |
| `backfill_fact_embeddings.py` | 持久化 fact 级嵌入 | `--db`、`--apply`、`--force`、`--limit`、`--batch-size` |
| `memory_centroids.py` | 用当前嵌入模型重算神经元质心并写回身份 | `--db`、`--dry-run`、`--batch` |
| `calibrate_thresholds.py` | 按标注集校准检索相关性下限 | `--gold <标注集>`、`--endpoint`、`--limit`、`--write`、`--out`、`--trace-dir` |
| `review_entity_merges.py` | 审核实体合并候选 | `summary`、`list`、`approve`、`reject`、`reject-blocked`；`--min-score`、`--max-score`、`--include-resolved` |
| `memory_network_migrate.py` | 将记忆图迁移到神经元网络或对账成员 | `--db`、`--apply`、`--reconcile` |
| `memory_network_rollback.py` | 禁用、导出、导入或删除网络表 | `--db`、`--disable`、`--export-network`、`--import-network`；`--drop-network` 需同时提供 `--export-network`、`--disable` 与 `--confirm` |

## 相关文档

- [故障排查](../troubleshooting.md)
- [文件与日志参考](../reference/files-and-logs.md)
- [配置指南](../configuration.md)
- [多租户指南](multi-tenant.md)
- [跨仓契约](../contracts.md)
- [架构说明](../architecture.md)
