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

`runtime` 子命令支持 `--url`、`--port`、`--tenant-id`、`--token`；未传令牌时读取当前租户的 `server.mesh.token`，`--tenant-id` 与本地租户不同时附加 `X-Tenant-Id`。服务可用或部分可用时命令返回 0，但部分可用不代表已就绪，请以响应中的就绪标记为准。

| 端点 | 说明 |
| --- | --- |
| `GET /health` | 整体状态、就绪标记、租户与认证模式以及各组件可用性；两个 worker 都可用才算就绪 |
| `GET /api/runtime/status` | 整体状态、就绪标记、组件状态、投影队列剩余与隔离数量及最早积压时长、scope 回填剩余量 |
| `GET /metrics` | Prometheus 文本指标，按当前认证租户过滤 |
| `GET /mesh/health` | Mesh 健康检查，返回运行状态与网关标识 |
| `proxy` 的 `GET /health` | 模型代理健康检查，仅返回服务正常 |

常用指标覆盖组件存活与就绪（记忆与调度 worker）、投影队列剩余数量、隔离数量与最早积压年龄、scope 回填剩余量、鉴权拒绝次数、JWKS 年龄与限流次数。指标不包含租户、用户等高基数标签。

## 备份

| 对象 | 说明 |
| --- | --- |
| `agent-gateway.yaml`、`projects.json` | 运行时配置与项目登记表；凭据只存在配置里，备份需妥善保管 |
| `memory_graph.sqlite` | 记忆图、锚点、事实与摘要投影；连同目录下的 `memory_graph.pre-*.sqlite` 自动备份 |
| `data/` 与状态文件 | `data/memory_sync.sqlite`、`data/scheduler_state.sqlite`、`consolidation_state.json`、`cold_sync.sqlite`、`<GATEWAY_HOME>/summarize_last_run`、`token_usage.sqlite`、`tool_output.sqlite`、`retrieval_thresholds.json` |
| 笔记与记忆向量 | `notes/` 目录、模型缓存（可重新下载）、本地 Qdrant 目录 `data/qdrant/` 或记忆快照；共享 Qdrant 模式只备份当前租户 collection |

完整持久化清单以 `contracts/data.json` 为准。备份前建议先停服务，避免 SQLite 与本地 Qdrant 处于写入中。

### 记忆快照

服务运行中通过 REST 导出与恢复：

服务运行中可通过 `POST /api/memory/snapshot/export` 导出、`POST /api/memory/snapshot/restore` 恢复，请求体字段见 [REST API 参考](../reference/rest-api.md)。

- 导出可限制最大点数、时间预算、指定 scope 或整个租户；快照目录必须位于当前租户根目录内。恢复需要 admin 或 local 身份，会校验清单、嵌入模型身份与维度、分片校验和与点数；共享 Qdrant 模式只接受当前租户 collection，恢复后自动触发投影对账。
- 本地模式先写临时目录再原子替换，旧目录移入 `.trash`。常见失败包括快照被占用、快照不完整、嵌入模型不一致、点数不一致或超时；超时会保留分片与进度，对同一目标目录重新导出可续跑。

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

离线访问本地 Qdrant 前请停止占用该目录的服务，否则会因快照被占用而失败。成功输出 JSON 到标准输出，失败输出到标准错误；退出码 0 成功、1 操作错误、2 参数错误。

### 升级前备份

1. 停止全部角色，确认 `runtime/*.json` 中的 PID 已不存在。
2. 复制 `agent-gateway.yaml`、`projects.json`、`memory_graph.sqlite`、`data/`、上述状态文件与 `notes/`。
3. 备份本地 Qdrant 目录，或停止服务后导出记忆快照并运行 `validate` 确认完整。

## 归档保留

到期清理不再直接删除源数据：先导出为带 SHA-256 校验的 tar.gz 归档包，校验通过后才删源；归档包在 `archive.retentionDays`（默认 365 天）到期后移入废纸篓。归档按租户根隔离，超预算时按账本游标续跑；可用 `scripts/restore_archive.py --archive <包路径>` 预览内容，加 `--apply --db <库路径>` 按白名单回灌。校验失败时保留源数据并标记损坏包。

## 数据迁移与升级

### 升级步骤

1. 停止服务并按上一节完成备份。
2. 安装新版本 wheel 或更新工作区代码，运行 `agent-gateway --check`；先以临时 `GATEWAY_HOME` 跑一次隔离自检，再启动生产租户。
3. 服务打开旧库时会自动执行数据库升级，升级前自动生成带时间戳的数据库备份，备份失败会中止升级；升级幂等，失败会回滚。
4. 启动后检查 `/health`、`/api/runtime/status`、`/metrics` 与日志，确认回填计数归零、投影队列无持续增长。
5. 若同时更换嵌入模型，先停止写入，运行 `scripts/memory_centroids.py` 重算质心并写回新身份，再调用 `POST /api/retrieval/rebuild` 并用 `GET /api/retrieval/rebuild/status` 确认完成。

### 迁移脚本

```bash
# v12 scope 回填：先只读查看，再分页执行；写入必须显式指定归属来源
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_scope.py \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_scope.py \
  --db /path/to/tenant/memory_graph.sqlite --apply --user-id <user-id> --limit 500 --cursor ""
# self 锚点归并与冷层 legacy 点 scope 回填
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_self.py \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_cold_scope.py \
  --tenant-id local --tenant-root /path/to/tenant \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
```

三个脚本均支持 `--dry-run`、`--limit` 与 `--cursor`；未传 `--apply` 时只报告，写入前自动生成备份，中断后用上次输出中的游标续跑。`migrate_cold_scope.py` 写入需要 `--apply`，命名租户必须提供 `--tenant-root`，写入前先停服务。`migrate_memory_scope.py` 写入必须显式提供 `--user-id`、`GATEWAY_USER_ID` 或 `--default-scope`，不会按本机登录用户猜归属。

### Extracts 存量迁移

迁移只处理当前租户或 scope 笔记根下的 `Extracts/` 目录，不会读取其他租户或 scope 的内容。每次执行都在同一笔记根内创建唯一的整目录备份 `.bak-extracts-migration-<时间戳>-<随机后缀>` 并校验源文件与备份哈希一致，校验失败即中止；按 20 份一批、单批 30 秒超时迁入 `wiki/`，返回剩余游标以支持中断续跑。

没有 git 提交出处的旧条目会被标记为陈旧，陈旧条目及逐份校验结果都会写入同一笔记根的校验报告，不会作为有效知识被检索；迁移器不从正文词句推断可信度。迁移不删除源文件，保留源 `Extracts/` 与备份；人工确认校验报告后，再把旧 `Extracts/` 移入废纸篓。需要回退时先停服，从上述备份恢复 `Extracts/`，并把同一笔记根下已迁出的 `wiki/` 与 `_ports/` 移入废纸篓。跨租户或跨 scope 的源目录会被拒绝并返回稳定原因码与追踪编号。

### 分层规则与 wiki 检索模式

分层规则源（`wiki/Rules/norms_*.rules`，由维护协议规则沉淀适配层生成）会编译进 wiki 规则页 `wiki/Rules/norms_*.md`，旧 `MCP/Rules/` 已停用，每条规则带所属层级、作用域与有效期；检索时按层级权威与有效期裁决，低权威条目让位而不删除，过期条目不进入结果但保留原文。wiki 检索支持三种模式：`personal` 只看个人范围，`authorized` 按已授权范围读取，`global` 只看共享公开范围；越权请求拒绝且不扩大范围。单次返回上限 20 条，候选超出上限时返回截断标记与续跑游标。

首次启用时先停服，再以只读预演检查需要补齐的存量条目：

```bash
PYTHONPATH=src .venv/bin/python scripts/migrate_claim_authority.py \
  --notes-root <notes-root> --wiki-root <notes-root>/wiki --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_claim_authority.py \
  --notes-root <notes-root> --wiki-root <notes-root>/wiki --apply --limit 32 --cursor ""
```

预演零写盘；`--apply` 在同一笔记根内生成唯一时间戳备份（含 wiki 与编译缓存），按 32 页一批、单批 30 秒超时补齐，输出 JSON 报告与续跑游标。中断后用上次报告的游标续跑，重复执行幂等。回退时先停服，从该备份恢复 wiki 与编译缓存，再重启并复跑编译校验；不要允许旧版进程写回已补齐的 wiki 页面。运行状态页与指标页会显示待补齐数量，归零即完成迁移。

### 历史清理与空间回收

- 用量历史：`agent-gateway usage cleanup --dry-run` 只统计不改库；去掉 `--dry-run` 后按当前上限裁剪请求预览与用户输入，并默认压缩租户用量数据库；`--no-vacuum` 可跳过压缩，`--tenant <id>` 指定命名租户。重复执行幂等，输出清理统计 JSON。
- 记忆图：手动运行每周巩固任务（非预览模式）会清理没有任何引用的实体并回收空间；可按[记忆系统](memory.md)的手动整理方式触发，先以预览模式确认。
- 同步库：投影扫描每 5 分钟调度一次；扫描收尾只保留当前进行中的扫描与最近一次完整扫描，其余旧扫描记录与明细按短事务分批删除并支持中断续跑，超过 5 天的已完成同步记录同步清理。仅在有实际删除且距上次超过 24 小时时压缩当前租户库（SQLite 后端；企业后端由数据库自动回收）。
- 后台一致性判定：单次判定有总时长与单批超时上限，超时后记录未完成数量并在下次写入时重算，不会无期限占用后台资源。

### 回滚

1. 停止新版本全部角色，确认 `runtime/*.json` 中的 PID 已不存在；未完成停服前不要切回旧版本，否则旧版笔记扫描会读取 `wiki/` 并把页面头部元信息当作笔记正文。
2. 涉及 Extracts 迁移时，在同一笔记根内从最后一次 `.bak-extracts-migration-<时间戳>-<随机后缀>` 恢复 `Extracts/`，并把已迁出的 `wiki/` 与 `_ports/` 移入废纸篓；迁移本身保留源 `Extracts/` 与备份，仅人工确认校验报告后才移入废纸篓。
3. 还原升级前备份的配置、`memory_graph.sqlite`、`data/`、状态文件与 Qdrant 数据（或从记忆快照恢复），仅还原 P1 改动并用 P1 前已提交基线 `ad3a7f6` 重新打包部署（保留其代理互操作修复，不得回退到 P0 契约提交；不作整体工作区回退以免误伤非 P1 未提交改动），运行 `agent-gateway --check`；已完成 schema 迁移的数据库不能被旧版本读取，回滚必须使用升级前备份。
4. 启动后复查健康状态与日志。

## 维护脚本速查表

以下脚本位于 `scripts/`，在仓库根目录用 `PYTHONPATH=src .venv/bin/python scripts/<name>` 运行。写库前先执行只读或 `--dry-run` 模式并完成备份；操作本地 Qdrant 的脚本需先停服务。

- `calibrate_thresholds.py` 的 `--write` 写入 `<GATEWAY_HOME>/retrieval_thresholds.json`，必须与运行服务使用同一 `GATEWAY_HOME`。
- `memory_network_migrate.py` 默认只报告，`--apply` 才写入；删除类操作优先移入废纸篓或 `.trash`。

完整参数可用 `--help` 查看。

| 脚本 | 用途 | 常用参数 |
| --- | --- | --- |
| `reconcile_memory_projection.py` | 对账投影 outbox、tombstone 与全量扫描 | `--tenant-id`、`--dry-run`、`--apply`、`--scan`、`--limit`、`--cursor`、`--requeue-quarantine` |
| `reconcile_memory_facts.py` | 清理被退休记忆或争议支撑的活跃 fact 边 | `--db`、`--dry-run`、`--limit`、`--cursor`、`--offset`、`--backup-dir` |
| `repair_memory_graph.py` | 修复悬挂边、元数据来源、跨仓项目与争议退役；hot 退役与元数据/Qdrant 同步需 `--worker-socket`（`--skip-metadata` 仅做图内修复），保护阈值沿用 `memory.protectImportance` | `--db`、`--dry-run`、`--apply`、`--trash-dir`、`--worker-socket`、`--projects-file`、`--skip-metadata` |
| `backfill_anchor_summaries.py` | 回填锚点画像摘要缓存 | `--db`、`--apply`、`--force`、`--limit`、`--cursor`、`--anchor`、`--status` |
| `backfill_memory_anchors.py` | 回填锚点与事实嵌入 | `--db`、`--dry-run`、`--limit`、`--batch`、`--user-id`、`--embeddings-only`、`--force` |
| `backfill_memory_facts.py` | 回填、分类、抽取并重判 fact 边 | `--db`、`--dry-run`、`--rejudge-anchors`、`--limit`、`--cursor`、`--offset`、`--concurrency`、`--force` |
| `backfill_fact_embeddings.py` | 持久化 fact 级嵌入 | `--db`、`--apply`、`--force`、`--limit`、`--batch-size` |
| `memory_centroids.py` | 用当前嵌入模型重算神经元质心并写回身份 | `--db`、`--dry-run`、`--batch` |
| `calibrate_thresholds.py` | 按标注集校准检索相关性下限 | `--gold <标注集>`、`--endpoint`、`--limit`、`--write`、`--out`、`--trace-dir` |
| `review_entity_merges.py` | 审核实体合并候选 | `summary`、`list`、`approve`、`reject`、`reject-blocked`；`--min-score`、`--max-score`、`--include-resolved` |
| `memory_network_migrate.py` | 将记忆图迁移到神经元网络或对账成员 | `--db`、`--apply`、`--reconcile` |
| `memory_network_rollback.py` | 禁用、导出、导入或删除网络表 | `--db`、`--disable`、`--export-network`、`--import-network`；`--drop-network` 需同时提供 `--export-network`、`--disable` 与 `--confirm` |
| `migrate_claim_authority.py` | 补齐存量 wiki 条目的层级与有效期默认值 | `--notes-root`、`--wiki-root`、`--dry-run`、`--apply`、`--limit`、`--cursor` |

## 企业存储后端

显式设置 `storage.backend.driver: enterprise`（或环境变量 `STORAGE_BACKEND_DRIVER=enterprise`）后，13 个存储端口改由 PostgreSQL 16 + pgvector 0.8 与 S3 兼容对象存储承载；默认 `local` 保持本地参考适配器，不自动迁移旧数据。连接与凭据只从显式配置读取：`storage.backend.pgDsn`、`storage.backend.bucket`、`storage.backend.s3Endpoint`、`storage.backend.s3Region`、`storage.backend.s3AccessKey`、`storage.backend.s3SecretKey`（对应 `STORAGE_*` 环境变量）。缺少 DSN 或桶名时显式报错并停止，不静默回退本地。对象存储单对象上限 5 MB，超限拒绝写入并返回可续跑的游标信息。

首次启用前执行 `enterprise_schema.sql` 创建表、索引与行级安全策略。以下 5 个端点均需管理员权限（admin），非管理员调用返回 403 `unauthorized`：

| 端点 | 用途 |
|---|---|
| `GET /api/storage/health` | 后端健康与就绪状态；2 秒超时，连续 3 次失败标记不就绪（不就绪返回 503） |
| `GET /api/storage/capabilities` | 13 端口能力矩阵与预算策略 |
| `POST /api/storage/migrate` | 从本地 JSONL 快照按游标导入，首次导入自动备份 `.bak-p2-migrate-<时间戳>` |
| `POST /api/storage/backup` | 按游标分批导出记忆记录 |
| `POST /api/storage/restore` | 幂等恢复记忆记录，支持游标续跑；`items` 传完整列表，`cursor` 为当前批次偏移 |

所有管理调用（含 403 拒绝）发出 `storage.admin.audit` 审计事件，端口调用发出 `storage.port.call` / `storage.port.reject` / `storage.port.budget_exceeded`；日志不记录连接串、凭据与记忆正文。回滚方式：将 `storage.backend.driver` 改回 `local` 并重启，本地数据目录与企业库互不覆盖。

## 相关文档

- [故障排查](../troubleshooting.md)
- [文件与日志参考](../reference/files-and-logs.md)
- [配置指南](../configuration.md)
- [多租户指南](multi-tenant.md)
- [跨仓契约](../contracts.md)
- [架构说明](../architecture.md)
