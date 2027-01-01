# P2 企业存储适配器与统一管理协议实施计划

**目标：** 按 `contracts/storage.json` 的 13 个端口实现 Postgres + pgvector + 对象存储后端，提供统一 REST/MCP 管理协议，并让 utility 改走网关接口，同时保留本地参考适配器作为可选后端。

**背景：** P0 契约与 P1 本地参考适配器已完成并验收（`4f7910e`）；本地 SQLite/Qdrant 单进程锁与直连存储使多节点共享、多成员隔离和备份恢复受限。`utility/.agent/research.md:405` 把 P2 排在 P3/P4 之前，要求先落企业承载再谈规则与睡眠维护。

**架构：** 在 `services/storage/` 增加 `enterprise_ports.py` 实现同一组端口类，由 `backend_ports.py` 的注册表按配置选择本地或企业后端；新增 `services/storage/admin.py` 暴露后端健康、能力协商、迁移与备份恢复；`services/rest/spec.py` 与 MCP 工具表同步导出管理端点；utility 侧 `MemorySnapshot.swift`、`ArchiveCheckCommand.swift` 改调网关 REST。

**技术栈：** Python ≥3.12、PostgreSQL 16 + pgvector 0.8、S3 兼容对象存储（VM 内用 MinIO RELEASE.2025-04-22）、httpx、mypy strict、unittest、ruff、Swift 6.4.4。

**计划状态：** 已批准（2027-01-01 用户 /goal「开始，改完 review(三轮)，虚拟机端到端，允许真实 LLM 调用」）

**依据：** `utility/.agent/research.md:288-297,404-407`；`contracts/storage.json`（13 端口、4 错误码、3 观测事件）；`agent-gateway/CLAUDE.md` 常驻约束 8/15/16/35；P0 计划 `.agent/plans/2026-12-31-p0-domain-contract.md`；P1 计划 `.agent/plans/2026-12-31-p1-local-adapter-wiki/plan.md`（状态：已批准并完成）；用户 2027-01-01 拍板「全量 + 隔离 VM 起 Postgres+pgvector 验证 + 保留本地适配器为可选后端」。

## 非目标

- 不做 P3 分层规则沉淀、P4 睡眠维护与上游失效批量传播（用户 2027-01-01 确认按 research 顺序）。
- 不删除本地 SQLite/Qdrant 参考适配器，不把本地路径改成必须迁移（用户 2027-01-01 拍板保留为可选后端）。
- 不启用 Memorilla、不让 wiki 取代热/冷层、不发明通用 CRUD 协议（`research.md:192-217,325-329`）。
- 不触碰生产 Postgres/对象存储与生产配置，不改生产进程；验证只用隔离 VM 与合成数据。

## 全局约束

- 依赖方向 `core/ ← services/* ← services/mcp/`，`tests/test_architecture.py` AST 守卫；配置读取唯一入口 `core.config` accessor，所有新键登记 `core/config_schema.py` 并同步 utility 配置生成器与双语文档。
- 契约 `contracts/` 为生成产物，禁止手改；`--check-contracts` 逐字节通过；单文件 ≤256 KB。
- 端口调用必须携带 `trace_id`、`request_id`、`reason_code`，错误码只用 `contracts/storage.json` 的 4 个；能力不足显式返回 `capability_unsupported`，禁止静默降级或模拟。
- 超限必须返回游标/剩余量/`truncated` 标记，支持分批续跑；禁止静默截断。
- 提交、推送、部署、外发需用户明确授权；真实凭据只来自显式配置，禁止入库与日志。

## 复杂度追踪

| 违反项 | 为什么必须 | 更简单方案为何不行 |
|---|---|---|
| `CLAUDE.md:15` 架构升级一次到位、不做降级兼容 | 用户 2027-01-01 明确要求「保留本地适配器作为可选后端」 | 单一企业后端会剥夺本地可选能力，且与用户拍板冲突；用配置选择后端，不做双写兼容层 |

## 假设

- 假设隔离 VM 可安装 Postgres 16 + pgvector 0.8 与 MinIO；若网络不可用，改为宿主提前下载离线包传入 VM，验证环境不变。
- 假设企业后端以 `storage.backend.driver` 显式选择，未配置时保持本地后端；若用户要求企业后端为唯一默认，改为删掉本地注册项并重跑全量对照。
- 假设对象存储提供 S3 兼容 API；若 MinIO 不可用，用本地 S3 兼容服务替身，接口不变。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 13 端口全部落到企业后端，未实现的能力显式 `capability_unsupported` | 实现面大，部分端口要补 SQL 表结构 | 实测本地适配器与企业后端行为对照出现不可接受偏差 |
| 管理协议复用现有 REST/MCP 路由注册与契约生成链 | 需要同步双仓契约与 Swift 生成器 | 管理端点无法承载备份恢复所需的流式传输 |
| 保留本地适配器为可选后端 | 两套实现并存，需持续做行为对照测试 | 用户改为要求删除本地路径 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T3 | 配置可选后端、MemoryStore/Outbox/SchedulerLease/VectorIndex 在 VM Postgres+pgvector 上跑通，单测与对照测试通过 |
| 完整版 | T1-T7 | 13 端口覆盖、管理协议、utility 改走网关 API、双语文档同步、VM 合成数据端到端通过 |
| 增强 | T8 | 故障注入、10 倍数据规模、备份恢复与重启恢复压测；不阻塞完整版验收 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 创建空 schema 与对象存储桶，首次写入落盘 |
| 有旧格式数据 | 本地数据不自动迁移；企业侧提供 `POST /api/storage/migrate` 从本地快照导入，导入前整目录备份 `.bak-p2-migrate-<ts>` |
| 数据文件解码失败 | 记录 `invalid_request` 与 `trace_id`，目标表事务回滚；损坏对象改名 `.corrupt-<timestamp>` 后从备份重建 |
| 旧版本程序写回 | 旧版只读本地文件，不会写企业库；若误用旧配置启动，能力协商失败并显式报错，不覆盖企业数据 |
| 旧版本读到新数据 | 本地后端与企业后端数据目录隔离，旧版读本地旧数据、显示旧状态，不会写坏企业库；恢复命令为把 `storage.backend.driver` 改回 `local` 并重启 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 单端口批次 | 200 条 | 返回 `budget_exceeded` 与 `max_batch_size` | 按 `next_cursor` 分批续跑，末批标 `truncated=false` | 200 条批次延迟 P95 ≤2 s（VM 本地 Postgres） |
| 单次查询超时 | 10 s | 取消查询并返回 `trace_id` | 可重试，带幂等键；大查询改游标分页 | 10 s 内返回成功或明确失败 |
| 向量检索 | 1000 候选 | 返回 `truncated=true` 与 `next_cursor` | 游标续跑合并排序 | 1000 候选 P95 ≤500 ms |
| 对象存储单对象 | 5 MB | 拒绝写入并标 `budget_exceeded` | 分片上传入口，返回已传分片与续传游标 | 5 MB 内写入成功，超限不留半截对象 |
| 后台迁移任务 | 5 分钟/批 | 返回 `next_cursor` 与已处理数 | 按游标续跑直至完成，报告含 `truncated` | 中断后重启可从游标继续且幂等 |

## 四项硬性要求落点

| 要求 | 落点（复用现有实现与契约） | 验收断言 |
|---|---|---|
| 性能 | 契约预算表 `contracts/storage.json:budgets` 与 `services/storage/budgets.py:35` 的 `calibrated_budget`；上表数值为上界，P95 实测在 T8 记录为证据、不写成不变量 | 每端口批次/游标超限返回 `budget_exceeded` 与 `next_cursor`；T8 输出各端口 P95 实测与 10 倍数据量对照 |
| 可观测性 | 复用 `contracts/storage.json:724-763` 的 3 个事件（`storage.port.call` / `storage.port.reject` / `storage.port.budget_exceeded`）与四项身份字段（`tenant_id`、`user_id`、`scope_id`、`agent_id`），经 `services/storage/budgets.py:62` 的 `emit_port_event` 发出；管理端点另发审计事件须先登记 `core/observability.py` 与契约 | 每次企业端口调用在日志中恰有 1 条 `storage.port.call`，拒绝与超限各对应 1 条事件且四项身份字段齐全；日志不出现 DSN、凭据、记忆正文 |
| 稳定 | 事务、CAS、幂等键、租约与失败语义矩阵（见下表）；健康检查 2 s 超时、连续 3 次失败标不就绪；能力未实现显式 `capability_unsupported` | 断连/冲突/对象缺失/能力不足四类故障均有确定 `reason_code` 与可重试标记，事务回滚无半截写入，重启后游标幂等续跑 |
| 可扩展 | 后端由 `storage.backend.driver` 一处选择；新增端口实现只需继承 `local_ports._LocalPort` 并在 `backend_ports.py:392` 注册；能力矩阵以 `contracts/storage.json` 为单一事实源导出 | 新增后端或端口不改业务代码与 utility 侧调用；不新增运行时开关；`--check-contracts` 与 `tests/test_architecture.py` 全绿 |

失败语义矩阵（稳定要求的具体判据）：

| 故障 | `reason_code` | 可重试 | 数据状态 |
|---|---|---|---|
| Postgres 连接中断或超时 | `invalid_request` | 是（带幂等键） | 事务回滚，无半截写入 |
| 版本 CAS 冲突 | `invalid_request` | 是（重读后重试） | 保留既有版本，不覆盖 |
| 批次/对象超限 | `budget_exceeded` | 是（按 `next_cursor` 续跑） | 未写入本次超限部分 |
| 对象存储 404 | `invalid_request` | 是 | 不本地生成替代文件 |
| 端口能力未实现 | `capability_unsupported` | 否 | 不写不模拟 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/storage/enterprise_ports.py` | 新建 | 企业版 13 端口实现（Postgres + pgvector + S3） |
| `src/agent_gateway/services/storage/enterprise_schema.sql` | 新建 | 表结构、索引与迁移版本号 |
| `src/agent_gateway/services/storage/backend_ports.py` | 修改 | 按 `storage.backend.driver` 注册本地或企业后端 |
| `src/agent_gateway/services/storage/admin.py` | 新建 | 后端健康、能力协商、迁移、备份恢复 |
| `src/agent_gateway/services/rest/spec.py` | 修改 | 登记管理端点路由规格 |
| `src/agent_gateway/core/config_schema.py` | 修改 | 登记 `storage.backend.*` 配置键 |
| `contracts/storage.json` 等 18 份契约 | 生成 | 由 `--export-contracts` 重导出并逐字节校验 |
| `docs/zh/guides/operations.md`、`docs/en/guides/operations.md` | 修改 | 企业后端配置、运维与恢复步骤（不含内部字段） |
| `utility/Sources/Core/Archive/MemorySnapshot.swift` | 修改 | 快照导出/恢复改调网关管理端点 |
| `utility/Sources/CLI/ArchiveCheckCommand.swift` | 修改 | 归档校验改走网关接口 |
| `tests/test_p2_enterprise_ports.py` | 新建 | 端口行为对照、隔离、超限续跑与迁移测试 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 配置与连接层] --> T2[T2 关系型端口]
    T1 --> T3[T3 向量端口]
    T2 --> T4[T4 文档与对象端口]
    T3 --> T5[T5 其余端口覆盖]
    T4 --> T6[T6 统一管理协议]
    T5 --> T6
    T6 --> T7[T7 utility 改走网关 API]
    T6 --> T8[T8 隔离 VM 端到端与故障验证]
    T7 --> T8
```

任务索引与可勾选清单见 [tasks.md](tasks.md)。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应任务 |
|---|---|---|
| 空批次或空游标 | 返回空结果而非崩溃 | T2、T3 |
| 非法 scope_id / 越权访问 | 返回 `scope_invalid` 与 `trace_id` | T2、T3 |
| Postgres 连接中断 | 事务回滚，返回 `trace_id`，不写半截状态 | T2、T8 |
| 对象存储 404 | 返回明确错误码与可重试标记，不静默生成本地文件 | T4 |
| 旧版本客户端调用新管理端点 | 返回 404 或 `capability_unsupported`，不破坏数据 | T6 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| Postgres/pgvector 在 VM 安装失败 | 阻塞 T8 实跑 | 宿主预下载离线包传入 VM | 删除 VM 内一次性数据库目录（移入废纸篓），保持本地后端配置不变 |
| 企业后端与本地后端行为偏差 | 检索或写入结果不一致 | 每个端口做行为对照测试，先跑合成数据 | 把 `storage.backend.driver` 改回 `local` 并重启，判据为对照测试全绿 |
| utility 切 API 后离线模式不可用 | 归档/快照在无网关时失败 | 保留本地适配器并显式报错说明依赖网关 | 还原 `MemorySnapshot.swift` 与 `ArchiveCheckCommand.swift` 两文件到提交前版本并重新打包 |
| 迁移中断留下半截数据 | 数据不完整 | 整目录备份、按游标续跑、幂等键 | 从 `.bak-p2-migrate-<ts>` 恢复并重新执行迁移 |

## 开放问题

- 无。范围、验证环境与兼容策略已在规划期由用户拍板。

## 批准记录

- 状态：已批准；实施中
- 批准人：用户
- 批准时间：2027-01-01（/goal「开始，改完 review(三轮)，虚拟机端到端，允许真实 LLM 调用」）
