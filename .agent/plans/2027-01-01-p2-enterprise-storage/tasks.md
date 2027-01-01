# P2 企业存储适配器与统一管理协议任务清单

- [x] T1 配置与连接层（依赖：无，规模：M）
- [x] T2 关系型端口：MemoryStore / Outbox / SchedulerLease（依赖：T1，规模：L）
- [x] T3 向量端口：VectorIndex（依赖：T1，规模：M）
- [x] T4 文档与对象端口：DocumentStore / BlobStore（依赖：T2，规模：M）
- [x] T5 其余端口覆盖：GraphStore / UsageStore / QualityStore / ProjectGraphStore / Policy / Embedder / Reranker（依赖：T2、T3、T4，规模：L）
- [x] T6 统一管理协议与契约同步（依赖：T4、T5，规模：M）
- [x] T7 utility 改走网关管理 API（依赖：T6，规模：M）
- [x] T8 隔离 VM 端到端与故障验证（依赖：T7，规模：M）

## 检查点 A（T1-T3，MVP）

- [x] 全量单测、ruff、mypy、check_docs、check_overfitting 全绿
- [x] VM 内合成数据通过 MemoryStore/Outbox/SchedulerLease/VectorIndex 行为对照

## 检查点 B（T4-T7，完整版）

- [x] 13 端口全部有实现或显式 `capability_unsupported`，无静默降级
- [x] 18 份契约逐字节校验通过，utility 侧 Swift 校验通过
- [x] 管理端点在 VM 内通过健康、能力协商、迁移、备份恢复验证

## 检查点 C（T8）

- [x] 故障注入、10 倍数据规模、重启恢复通过，VM 已停止、临时文件入废纸篓

---

### T1 配置与连接层

**文件**

- 新建：`src/agent_gateway/services/storage/enterprise_connection.py`
- 修改：`src/agent_gateway/core/config_schema.py`、`src/agent_gateway/services/storage/backend_ports.py:357-400`
- 测试：`tests/test_p2_enterprise_config.py`

**接口**

- 消费：`core/config.py:get`、`core/tenant.py:TenantContext`
- 产出：`EnterpriseConnection.driver() -> str`、`EnterpriseConnection.pg_dsn(context) -> str`、`EnterpriseConnection.bucket(context) -> str`

**验收**

- [x] `storage.backend.driver` 只接受 `local|enterprise`，未设置时返回 `local`
- [x] 缺少非生产 DSN 或桶名时返回 `capability_unsupported` 与 `trace_id`，不静默回退本地
- [x] `--check-config-schema` 登记 0 未登记键

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p2_enterprise_config` 与 `agent-gateway --check-config-schema`
- 期望：OK / `config schema ok`

**依赖 / 规模**：无 / M

- [x] 步骤 1：写失败测试，断言非法 driver 被拒绝
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现配置 accessor 与连接工厂，同步 schema 与双语文档
- [x] 步骤 4：运行验证命令确认通过
- [x] 步骤 5：提交（需用户授权）

### T2 关系型端口

**文件**

- 新建：`src/agent_gateway/services/storage/enterprise_schema.sql`、`src/agent_gateway/services/storage/enterprise_relational.py`
- 修改：`src/agent_gateway/services/storage/backend_ports.py:392`
- 测试：`tests/test_p2_enterprise_ports.py`（MemoryStore/Outbox/SchedulerLease）

**接口**

- 消费：`contracts/storage.json` 的 `MemoryStore`/`Outbox`/`SchedulerLease` 能力声明与 `LocalMemoryStore` 同类方法签名
- 产出：`EnterpriseMemoryStore`、`EnterpriseOutbox`、`EnterpriseSchedulerLease`，均继承 `local_ports._LocalPort` 并复用 `_ok`/`_error`/`_budget`/`_paginate`

**验收**

- [x] 事务、CAS、幂等键、租约在合成并发下无双写；断连与 CAS 冲突按失败语义矩阵回滚并可幂等重试
- [x] scope 越权返回 `scope_invalid`，超 200 条返回 `budget_exceeded` 与 `next_cursor`
- [x] 每次调用发出 `storage.port.call`，拒绝与超限各发对应事件且四项身份字段齐全，日志无 DSN 与正文

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p2_enterprise_ports`
- 期望：OK，且对照本地适配器行为一致

**依赖 / 规模**：T1 / L

- [x] 步骤 1：写失败测试覆盖事务回滚与游标续跑
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现 SQL schema 与三个端口
- [x] 步骤 4：运行验证命令确认通过
- [x] 步骤 5：提交（需用户授权）

### T3 向量端口

**文件**

- 新建：`src/agent_gateway/services/storage/enterprise_vector.py`
- 修改：`src/agent_gateway/services/storage/backend_ports.py:65-94`
- 测试：`tests/test_p2_enterprise_ports.py`（VectorIndex）

**接口**

- 消费：`LocalVectorIndex.upsert/query` 与 `contracts/storage.json` 的 `VectorIndex` 预算
- 产出：`EnterpriseVectorIndex`，使用 pgvector 余弦距离与租户/scope 过滤

**验收**

- [x] 租户与 scope 过滤无越权命中
- [x] 超过 1000 候选返回 `truncated=true` 与 `next_cursor`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p2_enterprise_ports`
- 期望：OK

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试覆盖 scope 过滤与游标
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现 pgvector 端口并注册
- [x] 步骤 4：运行验证命令确认通过

### T4 文档与对象端口

**文件**

- 新建：`src/agent_gateway/services/storage/enterprise_document.py`
- 修改：`src/agent_gateway/services/storage/backend_ports.py:392`
- 测试：`tests/test_p2_enterprise_ports.py`（DocumentStore/BlobStore）

**接口**

- 消费：`LocalDocumentStore.put/get`、`contracts/storage.json` 的 `DocumentStore`/`BlobStore`
- 产出：`EnterpriseDocumentStore`（Postgres 元数据 + 版本 CAS）、`EnterpriseBlobStore`（S3 兼容对象）

**验收**

- [x] 版本 CAS 冲突返回明确 `reason_code`，不覆盖并发写入
- [x] 超过 5 MB 对象拒绝写入并返回 `budget_exceeded`，不留半截对象

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p2_enterprise_ports`
- 期望：OK

**依赖 / 规模**：T2 / M

### T5 其余端口覆盖

**文件**

- 新建：`src/agent_gateway/services/storage/enterprise_aux.py`
- 修改：`src/agent_gateway/services/storage/backend_ports.py:392`
- 测试：`tests/test_p2_enterprise_ports.py`（能力矩阵断言）

**接口**

- 消费：13 端口契约能力声明
- 产出：其余 7 个端口的实现或 `capability_unsupported` 显式拒绝

**验收**

- [x] 13 端口逐一有明确归属，无未覆盖端口
- [x] 不支持的能力返回 `capability_unsupported`，不静默模拟

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p2_enterprise_ports`
- 期望：OK

**依赖 / 规模**：T2、T3、T4 / L

### T6 统一管理协议与契约同步

**文件**

- 新建：`src/agent_gateway/services/storage/admin.py`
- 修改：`src/agent_gateway/services/rest/spec.py`、`src/agent_gateway/cli/contracts.py`、`contracts/*.json`（生成）、`docs/zh/guides/operations.md`、`docs/en/guides/operations.md`
- 测试：`tests/test_p2_storage_admin.py`

**接口**

- 消费：T1-T5 的端口注册表
- 产出：REST/MCP 管理端点 `POST /api/storage/migrate`、`GET /api/storage/health`、`GET /api/storage/capabilities`、`POST /api/storage/backup`、`POST /api/storage/restore`

**验收**

- [x] 健康检查与能力协商返回稳定结构，含 `trace_id`；健康检查 2 s 超时、连续 3 次失败标不就绪
- [x] 管理端点审计事件已登记 `core/observability.py` 与契约，四项身份字段齐全且不记凭据
- [x] `--check-contracts` 逐字节通过，`check_docs.py` 双语对称通过

**验证**

- 命令：`agent-gateway --check-contracts`、`PYTHONPATH=src .venv/bin/python scripts/check_docs.py`、`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p2_storage_admin`
- 期望：全部 rc=0

**依赖 / 规模**：T4、T5 / M

### T7 utility 改走网关管理 API

**文件**

- 修改：`utility/Sources/Core/Archive/MemorySnapshot.swift`、`utility/Sources/CLI/ArchiveCheckCommand.swift`、`utility/Sources/Core/Archive/ArchiveScope.swift`（按调用链最小范围）
- 测试：`utility` 现有 Swift 测试与 `scripts/check-docs.py`

**接口**

- 消费：T6 的 REST 管理端点
- 产出：Swift 侧网关 API 客户端调用，不再直连企业侧 Qdrant/Postgres

**验收**

- [x] `swift build` 通过，归档校验与快照导出/恢复走网关端点
- [x] utility `check-docs`、`check-contracts`、`check-overfitting` 全绿

**验证**

- 命令：`swift build`、`bash scripts/run-tests.sh`、`python3 scripts/check-docs.py`
- 期望：全部 rc=0

**依赖 / 规模**：T6 / M

### T8 隔离 VM 端到端与故障验证

**文件**

- 测试：`tests/test_p2_vm_e2e.py`（或一次性 VM 脚本，不入仓）

**接口**

- 消费：T1-T7 全部产物、真实打包 Utility.app + gateway wheel
- 产出：`P2_VM_E2E_OK` 证据（健康、能力协商、多租户隔离、迁移、备份恢复、10 倍数据、重启恢复）

**验收**

- [x] VM 内 Postgres+pgvector+MinIO 启动，真实 app 与全部 Python 角色加载企业后端 wheel
- [x] 故障注入（数据库中断、对象 404、CAS 冲突、能力不足）按失败语义矩阵返回明确错误且不写半截数据，重启后游标续跑完成
- [x] 输出各端口 200 条批次与 1000 候选向量检索的 P95 实测、10 倍数据对照及观测事件四项身份字段检查证据

**验证**

- 命令：VM 内 `open -a /Applications/Utility.app` 与合成数据 E2E 脚本
- 期望：输出 `P2_VM_E2E_OK`，日志 0 ERROR/Traceback；VM 停止、临时文件入废纸篓

**依赖 / 规模**：T7 / M
