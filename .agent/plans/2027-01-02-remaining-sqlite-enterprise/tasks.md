# 剩余 SQLite 企业存储适配任务清单

- [x] T1 本地连接统一治理与配置登记（依赖：无，规模：M）
- [x] T2 `cold_sync` 与 `data/memory_sync` 迁 Outbox 端口（依赖：T1，规模：M）
- [x] T3 `data/scheduler_state` 迁 SchedulerLease 端口（依赖：T1，规模：S）
- [x] T4 `tool_output` 与 `token_usage` 迁企业关系表（依赖：T1，规模：M）
- [x] T5 `quality` 迁 QualityStore 端口（依赖：T1，规模：S）
- [x] T6 项目 `graph.sqlite` 迁 ProjectGraphStore 端口（依赖：T1，规模：M）
- [x] T7 `memory_graph` 方言边界、企业 schema 与分批迁移（依赖：T2-T6，规模：L）
- [x] T8 记忆图企业读写路由与行为对照（依赖：T7，规模：L）
- [x] T9 隔离 VM 压测、故障注入与备份恢复（依赖：T8，规模：M）
- [x] T10 两仓契约、双语文档与生成器同步（依赖：T9，规模：M）

## 检查点 A（T1-T5，MVP）

- [x] 八库本地连接统一走 `durable_connection`，裸 `sqlite3.connect` 仅保留测试与只读快照
- [x] 队列、状态、用量、质量四组库在企业后端通过行为对照、并发写与过期清理测试

## 检查点 B（T6-T8，完整版）

- [x] 项目图与记忆图均经企业端口或方言边界收口，本地模式全量单测行为不变
- [x] 企业图库在隔离 VM 真实规模跑通迁移、检索与维护协议，RLS 无越权

## 检查点 C（T9-T10）

- [x] 10 倍数据、故障注入、重启恢复与备份恢复通过，VM 已停止且临时文件入废纸篓
- [x] 两仓契约逐字节一致，双语文档与生成器校验全绿

---

### T1 本地连接统一治理与配置登记

**文件**

- 修改：`src/agent_gateway/core/db.py:16,241-299`、`src/agent_gateway/core/config_schema.py`、`src/agent_gateway/services/memory/sync_store.py:880`、`src/agent_gateway/services/proxy/usage_db.py:52,310,419`、`src/agent_gateway/services/quality/store.py:77`、`src/agent_gateway/services/graph/store.py:142`
- 测试：`tests/test_db_durable.py`

**接口**

- 消费：`core/db.py:durable_connection(path, tenant_id, schema, trash_root, timeout)`
- 产出：本地 SQLite 统一连接入口与 `sqlite.busy_timeout_ms`、`sqlite.open_attempts` 配置 accessor

**验收**

- [x] 八库写路径均经 `durable_connection`，具备 WAL、忙等待、重试与损坏归档
- [x] 并发 8 写者下无静默 `database is locked`，失败返回 `trace_id` 与明确错误码
- [x] `--check-config-schema` 0 未登记键

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_db_durable` 与 `agent-gateway --check-config-schema`
- 期望：OK / `config schema ok`

**依赖 / 规模**：无 / M

- [x] 步骤 1：写失败测试，断言裸连接路径在并发写下抛 `PlatformLockBusy`
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：统一 `durable_connection` 并登记配置键，同步双语文档
- [x] 步骤 4：运行验证命令确认通过

### T2 `cold_sync` 与 `data/memory_sync` 迁 Outbox 端口

**文件**

- 修改：`src/agent_gateway/services/summarize/storage.py:36-75`、`src/agent_gateway/services/memory/sync_store.py:167,880`、`src/agent_gateway/services/storage/enterprise_schema.sql`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（去重与投影队列）

**接口**

- 消费：`Outbox` 端口与 `gateway_outbox` 的 `(tenant_id, scope_id, idempotency_key)` 主键
- 产出：`_cold_already_synced(content, source_file) -> bool`、`_mark_cold_synced(content, source_file) -> None` 与企业投影队列游标接口

**验收**

- [x] 企业模式将冷同步哈希与投影任务写入 `gateway_outbox`，幂等键重复不产生重复行
- [x] 企业库连接失败时显式返回失败并带 `trace_id`，不再吞异常当作未同步
- [x] 本地模式保留 `synced` 表与投影队列行为，与迁移前一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_remaining_sqlite_enterprise`
- 期望：OK，本地与企业后端行为对照一致

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试，断言企业库异常不再被静默吞掉
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现企业去重写入、投影队列与本地保留分支
- [x] 步骤 4：运行验证命令确认通过

### T3 `data/scheduler_state` 迁 SchedulerLease 端口

**文件**

- 修改：`src/agent_gateway/services/scheduler/leases.py:77`、`src/agent_gateway/services/storage/enterprise_schema.sql`、`src/agent_gateway/services/storage/enterprise_ports.py`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（租约）

**接口**

- 消费：`SchedulerLease` 端口与 `gateway_leases` 表
- 产出：企业租约获取、续期与释放方法，保持本地 `durable_connection` 分支

**验收**

- [x] 企业模式两个节点争抢同一租约仅一方成功，过期后可由另一方接管
- [x] 租约状态读写失败返回明确错误码与 `trace_id`，不写半截状态
- [x] 本地模式 `scheduler_state.sqlite` 行为不变

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_remaining_sqlite_enterprise`
- 期望：OK，双节点租约互斥

**依赖 / 规模**：T1 / S

- [x] 步骤 1：写失败测试，断言双节点租约互斥
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现企业租约端口与本地分支
- [x] 步骤 4：运行验证命令确认通过

### T4 `tool_output` 与 `token_usage` 迁企业关系表

**文件**

- 修改：`src/agent_gateway/services/proxy/usage_db.py:52,310,419,444-507`、`src/agent_gateway/services/proxy/usage_record.py:30-70`、`src/agent_gateway/services/storage/enterprise_schema.sql`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（工具输出与用量）

**接口**

- 消费：`UsageStore` 端口、`init_tool_output_db(context)`、`record_tool_outputs(tool_outputs, ...)`
- 产出：`gateway_tool_outputs`、`gateway_usage_events` 表与分批清理函数

**验收**

- [x] 企业模式写入与 5 天保留生效，`tool_call_id` 去重不产生重复行，用量统计与本地一致
- [x] 过期清理每批 ≤5000 行，返回 `next_cursor` 与剩余量，标 `truncated`，支持续跑
- [x] 本地模式 `tool_output_log` 与 `api_usage` 行为不变，并发写无静默锁失败

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_remaining_sqlite_enterprise`
- 期望：OK，清理后逐批计数与剩余量自洽

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试，断言超 5000 行过期数据返回游标而非静默截断
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现企业表、写入分支与游标清理
- [x] 步骤 4：运行验证命令确认通过

### T5 `quality` 迁 QualityStore 端口

**文件**

- 修改：`src/agent_gateway/services/quality/store.py:77`、`src/agent_gateway/services/storage/enterprise_schema.sql`、`src/agent_gateway/services/storage/enterprise_ports.py`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（质量记录）

**接口**

- 消费：`QualityStore` 端口与 `gateway_quality_records` 表
- 产出：企业质量记录读写与缓存查询方法，保持本地 `quality.sqlite` 分支

**验收**

- [x] 企业模式质量结果写入与按 scope 查询与本地一致，跨租户 0 命中
- [x] 企业库断连时返回明确错误码与 `trace_id`，不静默回退本地缓存
- [x] 本地模式 WAL 与忙等待行为不变

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_remaining_sqlite_enterprise`
- 期望：OK，跨租户隔离通过

**依赖 / 规模**：T1 / S

- [x] 步骤 1：写失败测试，断言跨租户查询返回空且断连不静默回退
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现企业质量记录端口与本地分支
- [x] 步骤 4：运行验证命令确认通过

### T6 项目 `graph.sqlite` 迁 ProjectGraphStore 端口

**文件**

- 修改：`src/agent_gateway/services/graph/store.py:130-149`、`src/agent_gateway/services/storage/enterprise_schema.sql`、`src/agent_gateway/services/storage/enterprise_ports.py`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（项目图）

**接口**

- 消费：`ProjectGraphStore` 端口与 `gateway_project_graph` 表
- 产出：按 `tenant_id`、`scope_id`、`project_root` 隔离的项目图读写方法

**验收**

- [x] 企业模式项目图读写、符号查询与重建结果与本地逐项一致
- [x] 不同项目与不同租户之间 0 越权命中
- [x] 本地模式 `<tenant_root>/projects/<digest>/graph.sqlite` 行为不变

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_remaining_sqlite_enterprise`
- 期望：OK，项目图行为对照一致

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试，断言跨项目查询被隔离
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现企业项目图端口与本地分支
- [x] 步骤 4：运行验证命令确认通过

### T7 `memory_graph` 方言边界、企业 schema 与分批迁移

**文件**

- 新建：`src/agent_gateway/services/memory/graph_db.py`
- 修改：`src/agent_gateway/services/memory/store.py:1343-1361` 及 `project_impact` 列出的 120 个调用方中命中原生 SQLite 语法的模块、`src/agent_gateway/services/storage/enterprise_schema.sql`、`src/agent_gateway/services/storage/admin.py`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（方言对照与迁移）

**接口**

- 消费：`core/db.py:durable_connection`、`POST /api/storage/migrate`
- 产出：`connect_graph(context, db_path=None, readonly=False) -> GraphConnection`、`dialect() -> str` 与 `migrate_graph_snapshot(cursor, batch_size=5000) -> MigrationResult`

**验收**

- [x] 120 个调用方全部经 `connect_graph` 获取连接，本地 SQLite 全量单测行为不变
- [x] 企业图 20 张表与 RLS 策略创建完整，跨租户与跨 scope 查询 0 越权命中
- [x] 5000 行/批返回 `next_cursor` 与 `truncated`，中断续跑幂等，逐表行数与哈希对账 0 差异

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` 与 VM 合成快照迁移脚本
- 期望：OK，逐表对账 0 差异，重复导入 0 新增行

**依赖 / 规模**：T2-T6 / L

- [x] 步骤 1：扫描 120 个调用方，写方言对照与 RLS 越权失败测试
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现 `graph_db.py`、企业 schema、RLS 与游标导入
- [x] 步骤 4：运行验证命令确认通过

### T8 记忆图企业读写路由与行为对照

**文件**

- 修改：`src/agent_gateway/services/storage/backend_ports.py`、`src/agent_gateway/services/memory/service.py`
- 测试：`tests/test_remaining_sqlite_enterprise.py`（行为对照）

**接口**

- 消费：`storage.backend.driver`、`graph_db.connect_graph`、`EnterpriseMemoryGraphPort`
- 产出：企业模式下记忆读写、检索与维护协议统一走企业图库

**验收**

- [x] 企业模式与本地模式在同一合成数据集上检索、维护与计数结果一致
- [x] 企业库断连时事务回滚并返回明确错误码与 `trace_id`，无半截写入
- [x] 本地模式完全不受影响，能力不足返回 `capability_unsupported`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_remaining_sqlite_enterprise` 与 VM 行为对照脚本
- 期望：OK，两模式对照结果一致

**依赖 / 规模**：T7 / L

- [x] 步骤 1：写失败测试，断言企业库断连不产生半截写入
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现后端路由与故障语义
- [x] 步骤 4：运行验证命令确认通过

### T9 隔离 VM 压测、故障注入与备份恢复

**文件**

- 测试：`tests/test_p2_vm_e2e.py` 增补或一次性 VM 脚本（不入仓）

**接口**

- 消费：T1-T8 全部产物、真实打包 Utility.app 与 gateway wheel
- 产出：`REMAINING_SQLITE_ENTERPRISE_OK` 证据文件

**验收**

- [x] VM 内 10 倍合成数据并发 8 写者、忙等待、游标续跑与 200 条批次 P95 实测通过
- [x] 故障注入（企业库中断、本地锁竞争、迁移中断、能力不足）按失败语义矩阵返回明确错误
- [x] 备份恢复与重启恢复通过，VM 停止且临时文件入废纸篓

**验证**

- 命令：VM 内合成数据 E2E 脚本
- 期望：输出 `REMAINING_SQLITE_ENTERPRISE_OK`，日志 0 ERROR/Traceback

**依赖 / 规模**：T8 / M

- [x] 步骤 1：准备隔离 VM 合成数据与压测脚本
- [x] 步骤 2：跑 10 倍数据与四类故障注入
- [x] 步骤 3：跑备份恢复与重启恢复，记录 P95 实测
- [x] 步骤 4：停止 VM、临时文件入废纸篓、证据落盘

### T10 两仓契约、双语文档与生成器同步

**文件**

- 修改：`contracts/*.json`（生成）、`Sources/Core/ProtocolConventions.swift`（生成）、`docs/{zh,en}/guides/operations.md`、`utility/docs/{zh,en}/reference/files-and-logs.md`、`.agent/status.md`
- 测试：`scripts/check_docs.py`、`scripts/check_overfitting.py`、`utility/scripts/gen-contracts.py`

**接口**

- 消费：T1-T9 的配置键、端口能力与错误码
- 产出：两仓逐字节一致的契约与中英对称文档

**验收**

- [x] 两仓契约逐字节一致，`--check-contracts`、`--check-config-schema`、`gen-contracts.py --check` 全 rc=0
- [x] 中英文档结构与命令示例对应，`check_docs.py`、`check-doc-contracts.py`、`check_overfitting.py` 全 rc=0
- [x] 文档不含内部表/列/字段与真实生产样本

**验证**

- 命令：两仓文档与契约门禁全集
- 期望：全部 rc=0

**依赖 / 规模**：T9 / M

- [x] 步骤 1：重导契约并同步 utility 生成物
- [x] 步骤 2：更新中英运维与文件路径文档
- [x] 步骤 3：运行两仓全部契约与文档检查
- [x] 步骤 4：提交（需用户授权）
