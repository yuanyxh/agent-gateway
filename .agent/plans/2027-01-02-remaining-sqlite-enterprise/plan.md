# 剩余 SQLite 企业存储适配实施计划

**目标：** 把八个业务侧未接入企业后端端口的本地 SQLite 统一接入企业后端，同时保留本地适配器为可选后端。

**背景：** P2 已按 `contracts/storage.json` 落地 13 个企业端口（Postgres 16 + pgvector + S3），但 `memory_graph.sqlite`、`cold_sync.sqlite`、`tool_output.sqlite`、`data/memory_sync.sqlite`、`data/scheduler_state.sqlite`、`token_usage.sqlite`、`quality.sqlite`、项目 `graph.sqlite` 仍直连本地 SQLite；单机单写、无连接池/分片/复制，无法支撑多节点高并发调用，结论已记入 `utility/.agent/research.md:462-484`。

**架构：** 先用 `core/db.py:durable_connection` 统一本地连接与损坏归档，再按同一形式把队列/状态、用量/质量、项目图、记忆图四类库迁至企业关系表与对应端口；企业模式与本地模式通过 `storage.backend.driver` 选择，不做双写。

**技术栈：** Python ≥3.12、PostgreSQL 16 + pgvector 0.8、S3 兼容对象存储、SQLite 3 WAL、mypy strict、unittest、ruff、Swift 6.4.4。

**计划状态：** 待批准

**依据：** `utility/.agent/research.md:462-484`；P2 计划 `.agent/plans/2027-01-01-p2-enterprise-storage/plan.md`；`contracts/storage.json`（13 端口、4 错误码、3 观测事件）；`core/db.py:16,241`、`core/storage.py:11-24,175-207`、`services/memory/store.py:1343-1361`、`services/summarize/storage.py:36-75`、`services/proxy/usage_db.py:444-507`、`services/memory/sync_store.py:167,880`、`services/scheduler/leases.py:77`、`services/quality/store.py:77`、`services/graph/store.py:130-149`。

## 非目标

- 不处理 `data.sqlite`（macOS 应用本地库，用户 2027-01-02 明确数量级不会太大）与已下线的 `knowledge.sqlite`（两仓源码 0 命中，旧架构记忆已 superseded）。
- 不把本地数据自动迁移到企业库，不删除本地 SQLite 文件（P2 用户拍板「保留本地适配器为可选后端」「本地数据不自动迁移」）。
- 不触碰生产 Postgres/对象存储与生产配置，验证只用隔离 VM 与合成数据（沿用 P2 与 P4 的隔离约束）。

## 全局约束

- 依赖方向 `core/ ← services/* ← services/mcp/`，`tests/test_architecture.py` AST 守卫；配置读取唯一入口 `core.config`，所有新键登记 `core/config_schema.py` 并同步 utility 配置生成器与双语文档。
- 契约 `contracts/` 为生成产物，禁止手改；`--check-contracts` 与 utility `gen-contracts.py --check` 逐字节通过。
- 端口调用携带 `trace_id`、`request_id`、`reason_code`；错误码只用 `contracts/storage.json` 的 4 个，能力不足显式返回 `capability_unsupported`，禁止静默降级或吞异常。
- 超限必须返回游标、剩余量或 `truncated` 标记并支持分批续跑，禁止静默截断。
- 提交、推送、部署、外发需用户明确授权；真实凭据只来自显式配置，禁止入库与日志。

## 复杂度追踪

| 违反项 | 为什么必须 | 更简单方案为何不行 |
|---|---|---|
| `utility/AGENTS.md:33`「不保留旧实现、不加开关」 | P2 用户拍板「保留本地适配器为可选后端」；个人版 macOS 应用仍依赖本地 SQLite | 单一企业后端会剥夺本地离线能力，且与已生效的 P2 架构冲突；用 `storage.backend.driver` 一处选择，不做双写兼容层 |

## 假设

- 假设 A：企业后端沿用 P2 已验证的 Postgres 16 + pgvector + S3 与 `storage.backend.driver=enterprise`，不引入新数据库引擎。若不成立，改为先只做本地连接治理与按租户拆库。
- 假设 B：`memory_graph.sqlite` 的 120 个 `store.py` 调用方直连 `sqlite3.Connection`，企业化必须先收口 SQL 方言边界，不能在业务逻辑里逐处分支。若边界收口有遗漏，以全量单测与 VM 行为对照拦截。
- 假设 C：生产是多租户共享企业库 + `tenant_id`/`scope_id` + RLS，而不是每租户独立 Postgres 实例。若用户要求每租户独立库，RLS 策略改为实例路由，任务数不变。
- 最脆弱假设是 B：若 120 个调用方中存在无法纳入方言边界的原生 SQLite 语法（如 `INSERT OR IGNORE`、`AUTOINCREMENT`、JSON1 函数），则 T7 必须先替换这些语法，否则 T8 无法启动。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 八个库统一按「本地连接治理 → 企业表与端口 → 行为对照」形式推进 | 每个库都要补企业 schema、RLS 与迁移对账，工作量线性增加 | 用户要求只做其中部分库，或某库企业端口已由业务侧实装 |
| 队列、状态、用量、质量复用企业关系表而非对象存储 | 需新增 6 张表与 RLS 策略，顺序写仍有单行竞争 | 单表写入 P95 在 10 倍数据下超过 2 s，或审计要求不可变日志 |
| 两张图库迁共享 Postgres 而非按租户/项目拆本地库 | 120 个调用方与图库 schema 需要方言适配，工期最长 | 方言对照出现不可消除的语义差异，或用户确认部署形态始终是单机单租户 |
| 本地与企业模式互斥、不做双写 | 切换窗口需停机并导入快照 | 用户要求在线零停机切换且接受双写对账复杂度 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T5 | 本地连接统一治理；队列、状态、用量、质量四组库在企业后端跑通行为对照与并发压测 |
| 完整版 | T6-T8 | 项目图与记忆图企业化，维护协议与检索在隔离 VM 真实规模跑通 |
| 增强 | T9-T10 | 10 倍数据、故障注入、备份恢复、两仓契约与双语文档同步 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 企业模式创建表与 RLS 策略，首次写入落盘；本地模式沿用现有初始化 |
| 有旧格式数据 | 不自动迁移；通过 `POST /api/storage/migrate` 分批导入本地快照，导入前整目录备份 `.bak-p2-<ts>`，导入后逐表行数与哈希对账 |
| 数据文件解码失败 | 本地损坏文件由 `core/db.py:archive_corrupt_sqlite` 移入废纸篓，企业侧事务回滚并记 `trace_id`，不写半截状态 |
| 旧版本程序写回 | 旧版只读本地文件（`storage.backend.driver=local`），不访问企业库；误用旧配置时能力协商失败并显式报错 |
| 旧版本读到新数据 | 本地与企业数据目录隔离，旧版读本地旧数据、显示旧状态，不会写坏企业库；恢复命令为把 `storage.backend.driver` 改回 `local` 并重启 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 企业批次写入 | 200 条 | 返回 `budget_exceeded` 与 `max_batch_size` | 按 `next_cursor` 分批续跑，末批标 `truncated=false` | 200 条批次 P95 ≤2 s（VM 本地 Postgres） |
| 单次查询超时 | 10 s | 取消查询并返回 `trace_id` 与 `reason_code` | 带幂等键重试，大查询改游标分页 | 10 s 内返回成功或明确失败 |
| 本地连接忙等待 | `busy_timeout=10000`、5 次退避重试 | 抛出 `PlatformLockBusy`，不静默吞异常 | 调用方按幂等键重试，维护任务下一轮从游标续跑 | 并发 8 写者无 `database is locked` 静默失败 |
| 图库迁移单批 | 5000 行 | 返回 `next_cursor` 与已导入数 | 按游标续跑直至完成，报告含 `truncated` 与逐表校验和 | 中断后重启可从游标继续且幂等 |
| 工具输出与用量过期清理 | 5000 行/批 | 返回 `next_cursor` 与剩余量 | 分批删除并按批回收空间，标 `truncated` | 5 天保留策略生效，删除后体积可回收 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/core/db.py` | 修改 | 统一 `durable_connection` 为本地 SQLite 唯一入口，补忙等待与损坏归档 |
| `src/agent_gateway/core/config_schema.py` | 修改 | 登记 SQLite 连接预算键与企业图库开关键 |
| `src/agent_gateway/services/summarize/storage.py` | 修改 | `cold_sync` 去重改走 Outbox 端口，失败显式返回 |
| `src/agent_gateway/services/memory/sync_store.py` | 修改 | 投影队列与游标改走企业 Outbox 端口 |
| `src/agent_gateway/services/scheduler/leases.py` | 修改 | 调度租约改走企业 SchedulerLease 端口 |
| `src/agent_gateway/services/proxy/usage_db.py` | 修改 | `tool_output` 与 `token_usage` 企业表初始化与分批过期清理 |
| `src/agent_gateway/services/proxy/usage_record.py` | 修改 | `record_tool_outputs` 按后端写入企业表或本地 SQLite |
| `src/agent_gateway/services/quality/store.py` | 修改 | 质量记录与缓存改走企业 QualityStore 端口 |
| `src/agent_gateway/services/graph/store.py` | 修改 | 项目图读写改走企业 ProjectGraphStore 端口 |
| `src/agent_gateway/services/memory/graph_db.py` | 新建 | 记忆图 SQL 方言边界与连接工厂（本地 SQLite / 企业 Postgres） |
| `src/agent_gateway/services/storage/enterprise_schema.sql` | 修改 | 八库对应企业表、索引与 RLS 策略 |
| `src/agent_gateway/services/storage/enterprise_ports.py` | 修改 | 企业后端新增去重、投影队列、工具输出、质量与图库读写方法 |
| `src/agent_gateway/services/storage/admin.py` | 修改 | `POST /api/storage/migrate` 扩展分批导入与对账 |
| `contracts/*.json` 等 | 生成 | 由 `--export-contracts` 重导出并逐字节校验 |
| `docs/{zh,en}/guides/operations.md` 等 | 修改 | 企业后端配置、迁移、清理与恢复步骤（双语同步） |
| `tests/test_remaining_sqlite_enterprise.py` | 新建 | 行为对照、并发、过期清理、游标续跑与迁移测试 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 本地连接治理] --> T2[T2 cold_sync 与投影队列]
    T1 --> T3[T3 调度租约]
    T1 --> T4[T4 工具输出与用量]
    T1 --> T5[T5 质量记录]
    T1 --> T6[T6 项目图]
    T2 --> T7[T7 记忆图方言边界与 schema]
    T3 --> T7
    T4 --> T7
    T5 --> T7
    T6 --> T7
    T7 --> T8[T8 企业图路由与行为对照]
    T8 --> T9[T9 隔离 VM 压测]
    T9 --> T10[T10 契约文档同步]
```

任务索引与逐项验收清单见 [tasks.md](tasks.md)。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应任务 |
|---|---|---|
| 企业库连接中断 | 事务回滚，返回 `trace_id` 与明确错误码，不写半截数据 | T2-T8 |
| 本地库损坏 | 主库与 WAL 移入废纸篓，事件带 `trace_id`，不静默重建 | T1 |
| 并发写冲突 | 忙等待后重试，超限返回 `PlatformLockBusy` 且可幂等重试 | T1-T6 |
| 迁移游标中断 | 从 `next_cursor` 续跑，重复导入幂等，报告含 `truncated` | T7 |
| 旧版本读取新数据 | 读本地旧数据，不写企业库，恢复命令明确 | T7、T10 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 120 个调用方 SQL 方言不兼容 | 阻塞 T7/T8 | T7 先做方言对照与全量单测，原生 SQLite 语法集中替换 | 回退 T7 的 `graph_db.py` 引用至 `store.connect`，`git revert` 对应提交并跑全量单测 |
| 企业库写入并发导致锁竞争 | 高延迟或超时 | 200 条批次、10 s 超时、`tenant_id` 索引与 RLS | 把 `storage.backend.driver` 改回 `local` 并重启，判据为行为对照测试全绿 |
| 图库迁移中断留下半截数据 | 数据不完整 | 整目录备份、按游标续跑、幂等键与逐表校验和 | 从 `.bak-p2-<ts>` 恢复并重新执行导入 |

## 开放问题

- 无。八库范围、企业后端版本、保留本地可选后端与隔离验证约束均已有用户拍板或代码文档依据。

## 批准记录

- 状态：待批准
- 批准人：
- 批准时间：

## 实施记录（2027-01-02）

- 实际实现采用「每租户 Postgres schema + SQLite→Postgres 显式方言翻译桥」`services/storage/enterprise_sqlite.py`，八库表名、列名与业务 SQL 与本地保持一致，统一经 `open_store`/`store_connection`/`open_readonly_store` 路由；逐项目 `graph.sqlite` 以 `(tenant, project_root)` 派生独立 schema。替代原计划的逐端口重写，避免八库业务 SQL 分叉。
- 不支持的 SQLite 结构显式 `EnterpriseSQLiteError(reason_code="capability_unsupported")`；`gw_json_valid`/`gw_json_each` 辅助函数与 `gw_sqlite_ddl` 目录表在租户 schema 内创建；初始化与 DDL 以 `pg_advisory_xact_lock` 串行化；`BEGIN IMMEDIATE` 映射为事务级 advisory 写锁。
- 三轮独立审查共定位 18 条阻断/应修发现，全部修复并回灌单测；宿主门禁 2814 tests OK、ruff/mypy/contracts/config-schema/docs/overfitting 全 rc=0。
- 隔离 VM L3 实跑（Postgres 16.16，合成数据）输出 `REMAINING_SQLITE_ENTERPRISE_OK`：八库 CRUD、JSON 函数、只读、保存点、8 写者租约互斥、2000 行量与 200 条批次 P95 17.27 ms、故障注入、重启恢复与备份恢复全通过，Postgres 日志 0 ERROR / 0 WARNING，证据在 `evidence/`。
