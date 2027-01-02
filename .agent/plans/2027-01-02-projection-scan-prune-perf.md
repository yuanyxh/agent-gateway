# 投影扫描与历史清理性能优化实施计划

**目标：** 消除 memory-worker 看门狗重启与在飞 `tool.recall` IPC 取消，并收敛 recall 定位盲区、websearch 观测缺口与上游 500 透传。

**背景：** 生产只读实测 `memory_projection_scan_seen` 10,059,938 行（2.45GB `memory_sync.sqlite`），来自 5 天内 866 次全量 `projection_scan` × 约 11,890 行/次（8.32 分钟一次，约 206 万行/天）。`prune_history(keep_days=5)` 当前只命中 1 个过期 scan（11,369 行），历史行几乎删不掉；其大事务与同库并发写撞锁，事件循环上的同步写等待 5.23s、loop lag 5228ms，连续 3 次 2s health 探针失败即触发 SIGTERM。另实测 12-29 起 recall 全 arm 单位成本上升 3–86 倍而扫描规模未变、单次 `_consistency_check` 达 733s、websearch 无引擎/URL 级日志、12-29 上游 deepseek 106×`UpstreamHTTP500` 直接透传。隔离 L3 已复现 1800 万行合成库 DELETE 7.042s、竞争写者等待 5.454s、同步写 loop lag 5228ms，并证伪一致性异步负载阻塞事件循环（max lag 5.32ms）。

**架构：** P0 收缩 `scan_seen` 保留窗口、分批短事务游标续跑、批量写入与扫描降频，消除 SQLite 长锁与事件循环写阻塞；P1 给 `_consistency_check` 加总时限与同步写线程化；P2 给 `expand_episodes` 加分项耗时埋点并复用 query embedding；P3 补 websearch 引擎/URL 诊断日志与上游 500 退避重试/熔断。无 schema 变更，只改行为、默认常量与可观测性。

**技术栈：** Python ≥3.12，sqlite3 WAL（`busy_timeout=5000ms`）与企业 Postgres 方言桥，四角色中的 `memory-worker`/`scheduler-worker`/`token-proxy`，pytest / ruff / mypy；日志遵守 OBS-07/OBS-08 身份维度与 DOC-20。

**计划状态：** 待批准

**依据：** 生产只读统计与 trace（2027-01-02 14:18 CST，`/Users/yuanyxh/.config/utility/data/memory_sync.sqlite` 与 `/Users/yuanyxh/.config/utility/trace/memory-worker/*.jsonl`）；隔离取证 `.agent/sandbox.md`「2027-01-02 性能待验证项隔离取证（结果）」；记忆 `b9d3347b`、`7ef17a96`、`e83740b5`、`82751ad5`、`1ff9aba9`；`CLAUDE.md` 常驻约束 15/16/17 与 `docs/zh/architecture.md:36,58`；`services/storage/enterprise_sqlite.py:26-37,109-115,360-367,717-746`。

**范围变更记录：** 2027-01-02 初版误把 P1/P2/P3 写成非目标并伪称「用户本轮明确限定」；用户当日明确纠正并确认扩展范围至 P1/P2/P3，同时明确排除 ToolSearch 提示词约束。本版按此修正，原 T5 门禁顺延为 T10。

## 非目标

- ToolSearch 提示词约束：用户 2027-01-02 明确排除，不改提示词、不改 `_meta` 白名单。
- 不修改 SQLite schema、不新增配置键、不做新旧保留策略开关（遵循 `CLAUDE.md` 常驻约束 15「架构升级一次到位」）。
- 不在本次计划内直接操作生产库或提交；生产存量清理与部署需单独授权（见 T10）。

## 全局约束

- 单一事实源：进度只写 `.agent/status.md`，执行细节只写本计划，决策只写 `.agent/decisions.md`。
- 授权边界：提交、推送、生产部署与生产库清理必须另行取得用户明确授权；本计划不含提交动作。
- 依赖方向 `core/ ← services/* ← services/mcp/`；AST 守卫 `tests/test_architecture.py`。
- 配置读取唯一入口 `core.config` accessor，禁止模块级配置/路径快照与配置值默认参数（`tests/test_config_reload_guard.py`）。
- 逻辑改动同步中英文档（`docs/zh/`、`docs/en/`），面向人文档遵守 DOC-20：不暴露数据库表/列、内部字段与内部统计键；实现细节留在 Agent 文档或代码注释。
- 日志事件遵守 OBS-07/OBS-08 身份维度（`core/identity.py`），不得覆盖正文身份字段。
- 删除可恢复：清理/备份文件优先移到废纸篓；损坏 SQLite 仅在确认损坏时移入废纸篓重建（`docs/zh/architecture.md:58`）；备份统一 `VACUUM INTO`。
- 不写超过 80 字的无用注释，文件操作一律绝对路径。
- 后端边界：企业 Postgres 路径不执行 `PRAGMA journal_mode=WAL` 与 SQLite `VACUUM`，T1 的 vacuum 节流与 T2 的 `_configure` 去重仅针对 SQLite 路径，不得把 SQLite 锁假设写进企业后端。

## 复杂度追踪

无。

## 后端适用范围

生产取证（1004 万行、5s `busy_timeout`、loop lag 5228ms、看门狗 SIGTERM）针对 local 单租户 SQLite 后端。代码改动本身后端无关：`SyncStore`、`projection.py`、`jobs.py` 在多企业多租户下（每租户独立 Postgres schema `gw_<sha1[:12]>` 或独立 SQLite 文件）同样每轮全量写约 11,890 行、按租户累积，同样适用 T1–T8。

| 路径 | 判定 | 适用任务 |
|---|---|---|
| SQLite（`durable_connect`） | `is_enterprise_sqlite(path)` 为 False（local 默认或未启用企业后端） | T1–T10 全部；5s 锁等待事件链仅此路径 |
| 企业 Postgres（`EnterpriseSQLiteConnection`） | `EnterpriseConnection.from_config().driver == DRIVER_ENTERPRISE` 且 `memory_sync.sqlite` 属八库 `SQLITE_FILES` | T1–T8 通用逻辑与 T10 门禁；T1 的 `vacuum()` 节流与 T2 的 `_configure` 去重不适用（`VACUUM` 翻译为 `SELECT 1` 靠 PG autovacuum，`PRAGMA` 走方言翻译，无 WAL 文件锁冲突） |

## 假设

- 假设 `_finalize_orphans`（`services/memory/projection.py:1471`）只读当前 `scan_id` 的 `seen`，历史 scan 行除对账回溯外无业务用途；若不成立，改为只保留固定天数并重新评估窗口。
- 假设 5s `busy_timeout` 来自 `sqlite.busyTimeoutMs` 默认值（`core/db.py:_busy_timeout_ms`），生产未覆盖；若生产已覆盖为更小值，持锁阈值按实际值重算。
- 假设 `maintenance_projection_scan` 已在 `asyncio.to_thread`（`services/memory/service.py:2731`），`scan_pages` 内的 `prune_history` 不直接占用事件循环；事件循环阻塞来自同进程其他同步 SQLite 写撞锁。
- 假设 P2 的 `query_vec` 可在 `Pipeline.run_query` 内注入 `expand_episodes`；若调用链拿不到，退化为在 `expand_episodes` 内单次 embed 并只做分项埋点。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 保留窗口从 5 天缩到「当前 running + 最近 1 个 complete scan」 | 放弃跨 5 天的历史 scan 回溯，对账只能依据最近一次完整 scan 与 outbox | 出现需要按历史 scan_id 复核 orphan 的实际运维事件 |
| `prune_history` 分批 200ms/批、单轮总预算 1s，返回 `truncated` + 游标续跑 | 一次调度可能清不完，需多轮；清理完成时间从一次变多轮 | 连续 10 轮 `truncated=true` 且存量不降 |
| `projection_scan` 周期 60s → 300s、`pages` 5 → 15 | orphan 发现延迟从约 8.32 分钟增至约 20–30 分钟 | 出现 orphan 检测时效的业务投诉或契约要求 |
| `record_scan_seen` 改每页 `executemany` | 单页事务从逐记录变单事务，页内部分失败需整页回滚重试（幂等 UPSERT 可安全重放） | 单页 512 条写入反而超过 20ms |
| `core/db.py:_configure` 避免重复 `PRAGMA journal_mode=WAL` | 多一次只读 pragma；非 WAL 库仍会切换一次 | 只读 pragma 在持锁时仍被阻塞（则改为连接级缓存标记） |
| `_consistency_check` 总时限 120s、单批 30s | 大量候选时主动截断，未判定批次留待下次写入重算 | 出现必须一次判完全部候选的一致性要求 |
| 上游 500 退避重试 ≤2 次 + 按 provider 熔断 | 500 突发时增加 ≤2s 延迟；已输出流不可重放，仅非流式/未输出前重试 | 非幂等请求出现重复副作用 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | 任务 1-3 | P0 保留窗口收缩、分批续跑、批量写入；存量开始下降，单批 DELETE <200ms，可独立验收 |
| 完整版 | 任务 1-9 | P0 全量 + P1 一致性时限 + P2 recall 埋点与复用 + P3 websearch 诊断与上游 500 治理，自动化验证全过 |
| 增强 | 任务 10 及部署后 | L3 合成库回归、全部门禁、生产存量一次性受控清理并观测 24h 看门狗/锁冲突归零（需单独部署授权） |

## 存储与迁移

无 schema 变更；涉及既有生产数据清理与降级兼容。

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | `SyncStore` 按 `SCHEMA` 建空表；`prune_history` 无过期 scan 时返回全 0 且 `truncated=false` |
| 有旧格式数据 | 当前生产库为同一 schema、仅行数膨胀；部署后由 T10 在用户单独授权下先 `VACUUM INTO` 备份到 `~/.Trash/` 再分批清理，旧文件不删 |
| 数据文件解码失败 | `sqlite3.DatabaseError` 按 `_is_corruption` 判定；仅确认损坏时移入废纸篓重建并记日志，不把锁冲突当损坏 |
| 旧版本程序写回 | 回滚代码后旧版按 5 天保留继续写 `scan_seen`，主键 `(scan_id, layer, source_id)` 不变，当前/最近 scan 完整，不会写坏；但存量会重新累积 |
| 旧版本读到新数据 | 旧版 `prune_history` 与 `scan_seen(scan_id)` 只依赖当前表结构与 active/complete scan 行；新清理不删当前 running scan 与最近 1 个 complete scan，读取结果正常；恢复备份的具体命令见「风险与回滚」 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 单批 DELETE | 50 个 scan_id 或 2000 行，且 200ms | 达到任一上限即 `COMMIT` 并停批，返回 `truncated=true` 与 `next_cursor` | 游标 `(completed_at, scan_id)`，下次 `prune_history(cursor=...)` 续跑；返回累计计数与 `remaining` | 1800 万行合成库单批 <200ms、竞争写者 0 次 `database is locked` |
| 单轮 prune 总预算 | 1s（5 批 × 200ms） | 停批返回 `truncated=true` | `memory_projection_state` 持久化 `prune.cursor`，重启后续跑 | 单轮不触发 health 探针超时 |
| `record_scan_seen_batch` | 512 条/页 | 单事务 `executemany`；失败整页回滚并由游标重试 | UPSERT 幂等，重试不重复计数；返回实际写入条数 | 单页 <20ms，单 scan 连接开关 11890→约 24 次 |
| `vacuum()` | 1.0s 超时、24h 最小间隔（仅 SQLite） | 记 `memory_sync_vacuum_skipped` 跳过 | 下次 prune 且满足间隔时重试；仅 `truncated=false` 且有删除时触发 | 不出现在 DELETE 同一事务 |
| `projection_scan` 调度 | 300s 周期、`pages=15`、`page_size=512` | 单轮未完成沿用原 `scan_id` 游标续跑 | 游标编码不变，跑至 `complete` 后再 prune | 单次 scan ≤30 分钟，覆盖率不下降 |
| `_consistency_check` | 总 120s、单批 LLM 30s、并发仍 ≤5 | 超总时限 `break`，`stats["truncated"]=True`、`remaining`=未判候选数 | 已完成批次关系已落盘，未判批次由下次写入触发新一轮重算，无丢失写入 | 单批 35s 时 ≤120s 返回，事件循环 max lag <50ms |
| `expand_episodes` | `query_vec` 复用后每 recall 1 次 embed；分项埋点 ≤5 个数值 | 拿不到 `query_vec` 时仅做分项埋点，保持原 embed 次数 | 结果集合与基线一致，trace 带 `expand_breakdown` | 重复 embed 调用 2→1（或 0 增量），`test_recall_latency.py` PASS |
| websearch 诊断日志 | 单条 ≤4KB，URL 截断 200 字符、错误文本 300 字符 | 超出即截断并标 `truncated` | 总预算仍 `SEARCH_BUDGET+25s`、每页 `min(15s, remaining)`，预算耗尽记 `budget_exhausted` | 慢引擎/慢 URL mock 下日志含引擎 status 与每页耗时 |
| 上游 500 重试/熔断 | 退避 ≤2 次（0.5s/1.5s，附加 ≤2s）；窗口 60s 连续 5 次 500 熔断 30s | 超限快速失败并记 `proxy_error`，告警每 provider 每窗口最多 1 次 | 冷却 30s 后半开 1 次探测恢复；总超时仍 300s；流式已输出后不重试 | 2 次 500 后 200 成功；5 次 500 后 30s 内不发上游请求 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/memory/sync_store.py` | 修改 | `prune_history` 分批短事务与游标续跑；新增 `record_scan_seen_batch`；`vacuum` 节流 |
| `src/agent_gateway/services/memory/projection.py` | 修改 | 用 `record_scan_seen_batch` 替换两处逐记录写入循环 |
| `src/agent_gateway/services/scheduler/jobs.py` | 修改 | `projection_scan` 默认周期 60→300s、`pages` 5→15 |
| `src/agent_gateway/core/db.py` | 修改 | `_configure` 仅在 `PRAGMA journal_mode` 非 `wal` 时执行切换（仅 SQLite） |
| `src/agent_gateway/services/memory/hot.py` | 修改 | `_consistency_check` 总时限/单批超时/截断标记，`_apply_consistency_relations` 线程化 |
| `src/agent_gateway/services/retrieval/arms/recall.py` | 修改 | `expand_episodes` 分项耗时埋点与可选 `query_vec` 复用 |
| `src/agent_gateway/services/memory/service.py` | 修改 | `_build_recall_pipeline` 注入 `query_vec` 到 `expander` |
| `src/agent_gateway/services/search/web_search.py` | 修改 | `websearch` 输出引擎/URL 诊断日志，复用 `search_report` 已有 report |
| `src/agent_gateway/services/proxy/proxy_rewrite.py` | 修改 | 上游 500 退避重试与按 provider 熔断 |
| `src/agent_gateway/services/proxy/proxy_state.py` | 修改 | 熔断状态与告警节流（复用现有窗口机制） |
| `tests/` 对应测试文件 | 修改 | 每任务红绿回归用例 |
| `docs/zh/guides/operations.md`、`docs/en/guides/operations.md` 等对应页 | 修改 | 同步运维行为与可观测性说明（遵守 DOC-20） |

## 依赖图

```mermaid
flowchart TD
    T1[任务 1 保留窗口与分批续跑] --> T2[任务 2 批量写入]
    T1 --> T3[任务 3 调度降频]
    T2 --> T4[任务 4 连接配置与事件循环写隔离]
    T3 --> T4
    T4 --> T5[任务 5 一致性时限与同步写线程化]
    T5 --> T6[任务 6 recall 埋点与 query_vec 复用]
    T6 --> T7[任务 7 websearch 诊断日志]
    T7 --> T8[任务 8 上游 500 重试与熔断]
    T1 --> T9[任务 9 中英文档同步]
    T8 --> T9
    T9 --> T10[任务 10 L3 回归与全部门禁]
```

## 改动后架构图

```mermaid
flowchart TD
    Scheduler[services/scheduler/jobs.py projection_scan 300s] --> Worker[services/memory/service.py maintenance_projection_scan]
    Worker -->|asyncio.to_thread| ScanPages[services/memory/projection.py scan_pages]
    ScanPages --> Batch[SyncStore.record_scan_seen_batch executemany 512 条/页]
    Batch --> DB[(memory_sync.sqlite WAL)]
    ScanPages -->|complete| Finalize[_finalize_orphans 读当前 scan_id]
    Finalize -->|短事务| Prune[SyncStore.prune_history 分批 200ms 游标续跑]
    Prune -->|每批 COMMIT 让出写锁| DB
    Prune --> Decision{truncated 且未达 1s?}
    Decision -->|是 带 next_cursor 续跑| Prune
    Decision -->|否 且删除大于0且超24h| Vacuum[SyncStore.vacuum 独立 1s 超时]
    Vacuum --> DB
    EventLoop[memory-worker 事件循环] -->|仅 SQLite 路径 core/db.py _configure 读 journal_mode 仅必要时切 WAL| DB
    EventLoop -->|其他同步写改 asyncio.to_thread| DB
    Health[UDS health 2s 探针] --> EventLoop
    ScanPages -->|企业后端 每租户独立 schema| PG[EnterpriseSQLiteConnection Postgres]
    PG -->|VACUUM 翻译为 SELECT 1 无 WAL 文件锁冲突| AutoVacuum[PG autovacuum]
    EventLoop --> Consistency[hot._consistency_check 总 120s 单批 30s]
    Consistency -->|asyncio.to_thread| Apply[_apply_consistency_relations]
    Apply --> DB
    Recall[Pipeline.run_query] --> Expand[recall.expand_episodes query_vec 复用]
    Expand --> Trace[trace.record expand_breakdown]
    WebSearch[web_search.websearch] --> SearchReport[engines.search_report 已有 report]
    SearchReport --> Diag[结构化诊断日志 引擎与每页耗时]
    Proxy[proxy_rewrite.py 500 退避重试与熔断] --> State[proxy_state.py 窗口与告警节流]
    Proxy --> Upstream[上游 provider]
    ScanPages -->|放弃方案| Old[逐记录 record_scan_seen 每次开关连接 11890 次 代价 8.32 分钟/scan]
```

## 逻辑与取舍图

```mermaid
flowchart TD
    Start[prune_history cursor 入参] --> Select[按 completed_at 选过期 scan 上限50个]
    Select --> Budget{单批 200ms 或 2000 行?}
    Budget -->|未达| Commit[COMMIT 更新游标]
    Budget -->|已达| StopBatch[COMMIT 返回 truncated=true 与 next_cursor]
    StopBatch --> RoundBudget{单轮累计 1s?}
    RoundBudget -->|否| Select
    RoundBudget -->|是| ReturnTruncated[返回 truncated=true 保留 state 游标]
    Commit --> Remaining{还有过期 scan?}
    Remaining -->|是 且未达单轮1s| Select
    Remaining -->|否| ReturnDone[返回 truncated=false 与各表删除计数]
    ReturnDone --> VacuumGate{删除大于0 且距上次 vacuum 超24h?}
    VacuumGate -->|是| Vacuum[执行 vacuum 1s 超时跳过]
    VacuumGate -->|否| End[结束]
    Vacuum --> End
    CStart[_consistency_check] --> CLimit{累计耗时达 120s?}
    CLimit -->|否 且候选未空| CBatch[单批 LLM 30s 超时后 to_thread 落盘关系]
    CBatch --> CLimit
    CLimit -->|是| CTrunc[break 记 truncated=true 与 remaining]
    PStart[上游响应 500] --> PRetry{退避次数小于2 且未输出流?}
    PRetry -->|是| PBackoff[等待 0.5s 或 1.5s 后重放]
    PRetry -->|否| PCircuit{60s 窗口连续 5 次 500?}
    PCircuit -->|是| POpen[熔断 30s 快速失败并记 proxy_error]
    PCircuit -->|否| PPassthrough[透传错误并记 UpstreamHTTP500]
```

## 任务

### 任务 1：收缩 `scan_seen` 保留窗口并改 `prune_history` 分批短事务续跑

**文件**

- 修改：`src/agent_gateway/services/memory/sync_store.py:826-870`（`prune_history`）、`:872-908`（`vacuum`）
- 测试：`tests/test_memory_cleanup.py:241,284`

**接口**

- 消费：`SyncStore._connection()`、`self.now_fn()`、`self._scope_id()`、`self._legacy_scope_migration_allowed()`、`durable_connect`（现有签名）
- 产出：`prune_history(*, keep_days: float = 5.0, cursor: str | None = None, max_batches: int = 5, batch_budget_s: float = 0.2) -> dict[str, int | bool | str]`；返回 `scans`、`scan_seen`、`outbox_done`、`truncated`、`next_cursor`、`remaining`；游标编码 `_encode_prune_cursor(completed_at, scan_id)` / `_decode_prune_cursor(cursor)`；游标持久化到 `memory_projection_state` 键 `prune.cursor`

**验收**

- [ ] 保留当前 `running` scan 与最近 1 个 `complete` scan，其余 complete scan 及其 `scan_seen` 行全部可清理；`running` scan 行数前后不变
- [ ] 单批达 50 scan 或 2000 行或 200ms 即提交让出写锁，返回 `truncated=true` 与 `next_cursor`，按游标续跑至 `truncated=false`
- [ ] 仅 SQLite 路径：`vacuum()` 在 `truncated=false`、有实际删除且距上次超过 24h 时执行，超时 1.0s 记日志跳过；企业 Postgres 路径 `VACUUM` 已被翻译为 `SELECT 1`，不纳入此项验收

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_memory_cleanup.py -q`
- 期望：全部 PASS，含游标续跑、running 保护、vacuum 节流用例

**依赖 / 规模**：无 / M

- [ ] 步骤 1：新增失败测试，断言 `running` scan 不被删、超 2000 行分批返回 `truncated=true` 且游标可续跑
- [ ] 步骤 2：运行验证命令确认红
- [ ] 步骤 3：实现游标编解码与分批 `prune_history`，持久化游标
- [ ] 步骤 4：给 `vacuum()` 加 24h 间隔状态与 1.0s 超时保护
- [ ] 步骤 5：运行验证命令确认绿

### 任务 2：`record_scan_seen` 改每页批量写入

**文件**

- 修改：`src/agent_gateway/services/memory/sync_store.py:1030-1049`（保留原方法供单条调用）、`src/agent_gateway/services/memory/projection.py:1819-1820` 及 `_finish_scan` 对应页循环
- 测试：`tests/test_memory_projection.py`

**接口**

- 消费：`_scan_primary_locked` 的 `layer_records: list[ProjectedRecord]`（含 `node_id`、`digest`）
- 产出：`SyncStore.record_scan_seen_batch(scan_id: str, layer: str, records: Sequence[tuple[str, str]]) -> int`，单连接 `executemany` 执行原 UPSERT SQL，返回写入条数

**验收**

- [ ] 单个 512 条 page 只开关一次连接，写入条数等于 `len(layer_records)`，重复执行幂等
- [ ] 分页游标续跑后，`scan_seen(scan_id)` 与逐条写入基线集合完全一致
- [ ] 单页 512 条 UPSERT 在合成库耗时 <20ms

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_memory_projection.py tests/test_memory_sync_store.py -q`
- 期望：全部 PASS

**依赖 / 规模**：任务 1 / S

- [ ] 步骤 1：新增批量写入与幂等、游标续跑一致性测试
- [ ] 步骤 2：运行验证命令确认红
- [ ] 步骤 3：实现 `record_scan_seen_batch` 并替换两处逐记录循环
- [ ] 步骤 4：运行验证命令确认绿

### 任务 3：投影扫描降频

**文件**

- 修改：`src/agent_gateway/services/scheduler/jobs.py:101-106`
- 测试：`tests/test_scheduler_regression.py`、`tests/test_scheduler_worker.py`

**接口**

- 消费：`JOB_NAMES`、`SchedulerJobSpec` 构造（现有签名不变）
- 产出：`projection_scan` 默认 `interval=300.0`、`initial_delay=60.0`、`kwargs={"pages": 15}`；`page_size=512` 不变（`service.py:2736`）

**验收**

- [ ] `projection_scan` 默认周期 300s、每轮 15 页 × 512 条
- [ ] 单轮只推进游标，未完成时下一轮沿用同一 `scan_id` 续跑

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_scheduler_regression.py tests/test_scheduler_worker.py -q`
- 期望：全部 PASS

**依赖 / 规模**：无 / S

- [ ] 步骤 1：更新调度默认规格断言
- [ ] 步骤 2：修改 `jobs.py` 默认常量
- [ ] 步骤 3：运行验证命令确认绿

### 任务 4：`core/db.py` 连接配置去重与事件循环写隔离（仅 SQLite 路径）

**文件**

- 修改：`src/agent_gateway/core/db.py:241-253`（`_configure`）、`src/agent_gateway/services/memory/` 中经审计确认仍在 `async def` 内直接调用 `durable_connect`/`open_store` 的同步写点
- 测试：`tests/test_db_durable.py`

**接口**

- 消费：`durable_connect` 与 `enterprise_sqlite.open_store`（local 模式路由到 `durable_connect`）
- 产出：`_configure` 仅在 `PRAGMA journal_mode` 返回值非 `wal` 时执行 `PRAGMA journal_mode=WAL`；事件循环上同步写经 `asyncio.to_thread` 执行

**验收**

- [ ] 仅 SQLite 路径：WAL 库上 `durable_connect` 在另一连接持 `BEGIN IMMEDIATE` 时，不因连接阶段 `PRAGMA journal_mode=WAL` 撞锁（连接阶段 <50ms）；企业 Postgres 路径走 `EnterpriseSQLiteConnection`，不经过 `_configure`，不纳入此项
- [ ] 事件循环上同步写等待 5s 锁期间，loop lag <50ms

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_db_durable.py -q`
- 期望：全部 PASS

**依赖 / 规模**：任务 1 / M

- [ ] 步骤 1：审计 `services/memory/` 的 `async def` 同步写点并列出具体文件行号
- [ ] 步骤 2：新增 `_configure` 去重与锁等待 loop lag 测试，确认红
- [ ] 步骤 3：修改 `_configure` 与审计出的同步写点
- [ ] 步骤 4：运行验证命令确认绿

### 任务 5（P1）：`_consistency_check` 总时限与同步写线程化

**文件**

- 修改：`src/agent_gateway/services/memory/hot.py:2509-2642`（`_consistency_check`）、`:2428-2474`（`_apply_consistency_relations`）
- 测试：`tests/test_memory_consistency.py`

**接口**

- 消费：`_tuning(context)`、`_entity_candidates`、`_vector_candidates`、`_check_consistency`、`_apply_consistency_relations`、`_emit_consistency_event`、`_MAX_CONTRADICTION_TASKS=5`（`hot.py:2040` 保持不变）
- 产出：常量 `CONSISTENCY_TOTAL_BUDGET_S = 120.0`、`CONSISTENCY_BATCH_TIMEOUT_S = 30.0`；批次循环（`:2622`）受总时限约束并 `asyncio.wait_for(_check_consistency(...), timeout=30.0)`；`_apply_consistency_relations` 经 `asyncio.to_thread` 调用；超总时限 `stats["truncated"]=True`、`stats["remaining"]=未判候选数`、`stats["budget_exceeded"]=True`

**验收**

- [ ] mock LLM 每批 35s 时，单次 `_consistency_check` ≤120s 返回且 `truncated=true`、`remaining>0`，已完成批次关系已落盘
- [ ] `_apply_consistency_relations` 在事件循环外执行，5s 锁等待期间 loop lag <50ms
- [ ] `tests/test_memory_consistency.py` 全 PASS

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_memory_consistency.py -q`
- 期望：全部 PASS

**依赖 / 规模**：任务 4 / M

- [ ] 步骤 1：新增总时限截断与单批超时失败测试，确认红
- [ ] 步骤 2：实现总预算判断、`wait_for` 与 `to_thread` 写入
- [ ] 步骤 3：运行验证命令确认绿

### 任务 6（P2）：`expand_episodes` 分项耗时埋点与 query embedding 复用

**文件**

- 修改：`src/agent_gateway/services/retrieval/arms/recall.py:1011-1091`（`expand_episodes`）、`src/agent_gateway/services/memory/service.py:1267`（`expander` lambda）、`src/agent_gateway/services/retrieval/trace.py:112`（`record`）
- 测试：`tests/test_recall_latency.py`、`tests/test_memory_episode.py`

**接口**

- 消费：`server_embed.embed_query`（`core/embedder.py:306`）、`_submit_expand`、`trace_mod.record`
- 产出：`expand_episodes(..., query_vec: Sequence[float] | None = None) -> list[RetrievedItem]`；trace payload 增 `expand_breakdown` 字典，含 `embed`、`hot`、`cold`、`edges`、`associated` 五个耗时数值；`_build_recall_pipeline` 在可获取 `query_vec` 时传给 `expander`

**验收**

- [ ] 同一次 recall 中 `server_embed.embed_query` 调用次数减 1 或保持不变（拿不到 `query_vec` 时），`related` 结果集合与基线一致
- [ ] trace 含 `expand_breakdown` 五项数值，无新增网络往返
- [ ] `tests/test_recall_latency.py`、`tests/test_memory_episode.py` 全 PASS

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_recall_latency.py tests/test_memory_episode.py -q`
- 期望：全部 PASS

**依赖 / 规模**：无 / M

- [ ] 步骤 1：审计 `Pipeline.run_query` 是否可注入 `query_vec`，写失败测试断言分项埋点与复用次数
- [ ] 步骤 2：运行验证命令确认红
- [ ] 步骤 3：实现 `expand_breakdown` 计时与 `query_vec` 可选参数
- [ ] 步骤 4：运行验证命令确认绿

### 任务 7（P3）：websearch 引擎/URL 级诊断日志

**文件**

- 修改：`src/agent_gateway/services/search/web_search.py:98-160`（`websearch`）
- 测试：`tests/test_search_runtime.py`

**接口**

- 消费：`search_report(query, engines, min_results)` 已返回的 `report["engines"]`、`attempted`、`stopped_at`、`all_failed`（`engines.py:502-510`）；`fetch_markdown` 返回与异常
- 产出：单条结构化日志 `[websearch] diagnostics`，含 `engine_status`、`attempted`、`stopped_at`、`budget_exhausted`、`pages[].{url, elapsed_ms, chars, error}`、`total_elapsed_ms`；遵守身份维度（OBS-07/OBS-08）

**验收**

- [ ] mock 慢引擎/慢 URL 下日志逐引擎给出 status 与每页耗时/错误，单条 ≤4KB 且 URL/错误按预算截断
- [ ] `SEARCH_BUDGET+25s` 总预算与每页 `min(15s, remaining)` 行为不变，无新增网络往返
- [ ] `tests/test_search_runtime.py` 全 PASS

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_search_runtime.py -q`
- 期望：全部 PASS

**依赖 / 规模**：无 / S

- [ ] 步骤 1：新增诊断日志断言（慢引擎、慢 URL、预算耗尽三场景）
- [ ] 步骤 2：运行验证命令确认红
- [ ] 步骤 3：在 `websearch` 内利用已有 `report` 输出诊断日志与页级计时
- [ ] 步骤 4：运行验证命令确认绿

### 任务 8（P3）：上游 500 退避重试与按 provider 熔断

**文件**

- 修改：`src/agent_gateway/services/proxy/proxy_rewrite.py:330-414`（重试循环）、`:630`、`:840`（`UpstreamHTTP{status}` 记账）、`src/agent_gateway/services/proxy/proxy_state.py:235`（告警窗口机制）
- 测试：`tests/test_token_proxy.py`、`tests/test_proxy_upstream_model.py`

**接口**

- 消费：现有 `llm_client.DEFAULT_RETRY_503_MAX`/`DEFAULT_RETRY_503_DELAY`、`state.policy.response_retry`、`retry_guard`、`proxy_error` 记账
- 产出：上游 500 退避重试（≤2 次，0.5s/1.5s，仅未输出流且策略允许，日志 `proxy_retry` `reason=upstream_http_500`）；按 provider 熔断（60s 窗口连续 5 次 500 → 冷却 30s，期间快速失败并记 `proxy_error` 与每秒/每窗口最多 1 次告警；冷却结束半开 1 次探测）

**验收**

- [ ] mock 上游连续 2 次 500 后第 3 次 200 时客户端得 200，`proxy_retry` 记 `reason=upstream_http_500`
- [ ] 60s 内连续 5 次 500 后，30s 内不再向上游发请求且快速失败；冷却后半开 1 次可恢复
- [ ] 流式已输出内容后遇 500 不重放；总超时仍 300s 不变

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_token_proxy.py tests/test_proxy_upstream_model.py -q`
- 期望：全部 PASS

**依赖 / 规模**：无 / M

- [ ] 步骤 1：新增 500 退避成功、熔断与半开、流式不重放三项失败测试
- [ ] 步骤 2：运行验证命令确认红
- [ ] 步骤 3：实现 500 退避分支与 `proxy_state.py` 熔断窗口
- [ ] 步骤 4：运行验证命令确认绿

### 任务 9：中英文档同步

**文件**

- 修改：`docs/zh/guides/operations.md`、`docs/en/guides/operations.md`、`docs/zh/guides/retrieval.md`、`docs/en/guides/retrieval.md`、`docs/zh/guides/web-access.md`、`docs/en/guides/web-access.md`、`docs/zh/guides/token-proxy.md`、`docs/en/guides/token-proxy.md`（按实际触及行为同步对应页）
- 测试：`scripts/check_docs.py`

**接口**

- 消费：任务 1-8 的实际行为与默认常量
- 产出：中英结构、标题、示例与链接对应的文档更新；不暴露数据库表/列与内部字段（DOC-20）

**验收**

- [ ] 每个改动行为在中英对应页同步，无内部表/列与内部统计键泄露
- [ ] `scripts/check_docs.py` rc=0

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python scripts/check_docs.py`
- 期望：rc=0，0 违规

**依赖 / 规模**：任务 1-8 / S

- [ ] 步骤 1：逐项对照任务 1-8 的行为变化列出需同步页面
- [ ] 步骤 2：同步中英文档
- [ ] 步骤 3：运行验证命令确认 rc=0

### 任务 10：L3 隔离回归与全部门禁

**文件**

- 测试：隔离验证脚本置于临时目录（结束后移入废纸篓，不入库）
- 修改：`.agent/sandbox.md`、`.agent/status.md`

**接口**

- 消费：任务 1-9 产出的全部函数、默认常量与日志字段
- 产出：隔离取证结论与门禁退出码记录

**验收**

- [ ] 1800 万行合成库复跑：单批 DELETE <200ms、竞争写者 0 次 `database is locked`、锁等待期间 loop lag <50ms（基线 5228ms）；一致性 50 批 max lag <50ms
- [ ] 全量测试与门禁全 rc=0
- [ ] 生产库只读指纹在规划与实现期间未变（size/mtime/sha256 前缀）

**验证**

- 命令（在 `agent-gateway` 根目录）：
  - `.venv/bin/python -m pytest -q`
  - `.venv/bin/ruff format --check src tests scripts && .venv/bin/ruff check src tests scripts`
  - `.venv/bin/mypy src tests scripts`
  - `.venv/bin/python scripts/check_overfitting.py && .venv/bin/python scripts/check_docs.py && .venv/bin/python scripts/check_ports.py`
  - `.venv/bin/python -c "from agent_gateway.cli.minod import main; raise SystemExit(main())" --check-contracts --check-config-schema`
- 期望：全 rc=0

**依赖 / 规模**：任务 1-9 / S

- [ ] 步骤 1：在临时隔离目录用合成库跑 L3 锁、lag 与一致性回归
- [ ] 步骤 2：逐条跑全部门禁命令并记录退出码
- [ ] 步骤 3：把结果与限制写入 `.agent/sandbox.md`、进度写入 `.agent/status.md`
- [ ] 步骤 4：等待用户测试与部署授权；不提交

## 检查点

### 检查点 A（任务 1-4 后，P0 完整）

- [ ] `test_memory_cleanup.py`、`test_memory_projection.py`、`test_memory_sync_store.py`、`test_scheduler_regression.py`、`test_scheduler_worker.py`、`test_db_durable.py` 全 PASS
- [ ] 分批游标续跑、批量写入一致性、事件循环写隔离均有用例覆盖

### 检查点 B（任务 5-6 后，P1+P2 完整）

- [ ] `test_memory_consistency.py`、`test_recall_latency.py`、`test_memory_episode.py` 全 PASS
- [ ] 一致性总时限截断与 `expand_breakdown` 埋点均通过隔离回归

### 检查点 C（任务 7-8 后，P3 完整）

- [ ] `test_search_runtime.py`、`test_token_proxy.py`、`test_proxy_upstream_model.py` 全 PASS
- [ ] websearch 诊断日志与上游 500 退避/熔断/半开均有用例覆盖

### 检查点 D（任务 9-10 后）

- [ ] 中英文档 `check_docs.py` rc=0，无内部表/列泄露
- [ ] L3 合成库回归与全部门禁 rc=0，生产库只读指纹未变

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 空库或 0 个过期 scan | 返回全 0、`truncated=false`，不触发 vacuum | 任务 1 |
| 只有 `running` scan、无 complete scan | 不删任何行，不触发 vacuum | 任务 1 |
| 游标指向已被外部删除的 scan | 按 `completed_at > cursor` 继续，不报错、不重复计数 | 任务 1 |
| 512 条 page 内 UPSERT 冲突 | 幂等更新 `payload_digest`/`last_seen_at`，行数不翻倍 | 任务 2 |
| `VACUUM` 撞锁或超时 1s | 记 `memory_sync_vacuum_skipped` 跳过，不影响 prune 结果 | 任务 1 |
| 非 WAL 库首次打开 | `_configure` 切换到 WAL 一次 | 任务 4 |
| 一致性单批 LLM 超时或总预算耗尽 | 跳过失败批并记录 `llm_errors`，总预算到即 `break` 记 `truncated`/`remaining` | 任务 5 |
| `expand_episodes` 拿到空 `items` | 直接返回 `[]`，不调用 embed（保持现有 `test_empty_items_returns_empty_without_embedding`） | 任务 6 |
| websearch 所有引擎 cooldown 或预算耗尽 | 诊断日志给出 `all_failed`/`budget_exhausted`，不抛异常 | 任务 7 |
| 上游 500 发生在流式首块之后 | 不重试、不重放，直接透传错误并记账 | 任务 8 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 保留窗口收缩后历史 orphan 无法跨 5 天回溯 | 中：对账可观测性下降 | 保留最近 1 个 complete scan 与完整 outbox；部署前 `VACUUM INTO` 备份到 `~/.Trash/` | 停止 `memory-worker` 后将备份复制回原库路径，并 `git checkout --` 任务 1-4 涉及文件后重启；判据为对账需回溯历史 scan |
| 扫描降频导致 orphan 发现延迟变大 | 低：延迟约 20–30 分钟 | 单轮 `pages=15` 保住吞吐；观测 `projection_scan` 完成间隔 | 改回 `jobs.py:101-106` 的 `60.0`/`{"pages": 5}`，重启 `scheduler-worker`；判据为 orphan 积压上升 |
| 一致性总时限截断降低单轮判定覆盖 | 低：未判批次下次写入重算 | 事件记 `truncated`/`remaining`/`budget_exceeded` | 调高 `CONSISTENCY_TOTAL_BUDGET_S` 至原无上限语义（移除 120s 判断），判据为截断率 >20% 且 recall 竞争未缓解 |
| 上游 500 熔断误伤恢复中的 provider | 中：30s 内快速失败 | 冷却结束半开 1 次探测；按 provider 隔离熔断状态 | 移除 `proxy_rewrite.py` 熔断分支，保留 503 退避重试；判据为熔断导致正常请求失败率上升 |
| 生产存量清理期间再次撞锁 | 高：复发看门狗重启 | 分批 200ms + 单轮 1s，先 L3 合成库回归，生产清理单独授权 | 立即停止清理任务，恢复 `prune_history` 默认 `keep_days` 调用；如数据库损坏按 `docs/zh/architecture.md:58` 移入废纸篓并从 `VACUUM INTO` 备份恢复 |

## 开放问题

- 无。

## 批准记录

- 状态：已批准（2027-01-02 用户 /goal「开始，改完 review(两轮)，虚拟机端到端验证，生产数据复制过去，实际跑！允许 LLM 调用」）
- 批准人：用户
- 批准时间：2027-01-02

## 实施与验收记录（2027-01-02）

- T1–T10 代码、中英文档、契约与测试均已落地；两轮独立审查的阻断/应修项已修完；全门禁 rc=0（2837 tests OK, skipped=1）。
- L3 VM 端到端（生产 `memory_sync.sqlite`、`memory_graph.sqlite`、Qdrant 与 fastembed 一致副本 + 真实 LLM）通过，证据见 `.agent/plans/2027-01-02-projection-scan-prune-perf/evidence/vm-e2e.md`：生产副本 104 轮游标续跑清空 1003 万行、单轮 ≤0.278s；真实 MCP `recall` 命中 4 条生产副本结果且 `retrieval_trace` 含五项 `expand_breakdown`；真实 websearch 返回 3 条结果且诊断日志合法 JSON。
- 计划中未逐项达成的验收口径（如实记录，不勾选对应条目）：
  - 1800 万行合成库与事件循环 loop lag <50ms 专项压测未做；本轮改用生产规模副本 1003 万行与定向锁等待实测（0.001s）。
  - `proxy_retry` 事件 `reason=upstream_http_500` 未新增，500 重试走既有退避分支与熔断告警日志；单测与 VM 依赖覆盖层已覆盖 HTTP 行为。
  - 「生产库只读指纹未变」不成立：宿主生产 `memory_sync.sqlite` 由运行中 gateway 的自身扫描从 10,059,938 增至 10,067,335 行；本轮只读 backup 与 VM 副本未写入生产，`memory_projection_state` 中无本轮游标键，生产 `agent-gateway.yaml` 哈希未变。
