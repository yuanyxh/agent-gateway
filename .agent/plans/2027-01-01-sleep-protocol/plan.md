# 维护协议与四适配层实施计划

**目标：** 把离线维护与沉淀链路统一到「维护协议 + 统一运行器」，下设睡眠抽象协议（只承载整理/下调/修剪/丢弃类 phase）与四个适配层（日任务、周任务、规则沉淀、记忆沉淀 wiki）。
**背景：** `run_daily`/`run_weekly`（`services/memory/consolidate.py:766,1252`）与 `summarize.py:107` 各自管理单实例锁、节流、状态与日志，规则沉淀（`summary_rules.py:524`）与记忆沉淀 wiki（`writer.py:318`）混在 `summarize._run_main` 线性流程里，无法单步调试、续跑或统一观测。P3 已完成分层规则与 wiki 三模式检索，P4 按用户口径重构离线侧。
**架构：** 新建 `services/maintenance/` 作为维护协议与统一运行器，统一租约、幂等、预算、游标、事件与调试快照；`services/sleep/` 作为维护协议下的睡眠抽象协议，**只承载整理/下调/修剪/丢弃类 phase**（七项睡眠维护、日任务 `apply_decay`、周任务解绑/裁剪/遗忘/矛盾封存）；增强类 phase（日任务 `write_synapses`/`write_bridges`/`_sweep_orphans`/`sample_relations`/`replay`、在线 `reinforce_memory`、规则沉淀、记忆沉淀 wiki）与梦境巩固（collect → score → promote → document）挂在维护协议下，不归入睡眠子协议。四个适配层按触发频率与沉淀目标组合上述 phase，外部入口签名不变。
**技术栈：** Python ≥3.12、无新增依赖；复用 `core/platform.py:file_lock`、`core/observability.py`、`core/conventions.py`、`services/storage/wiki_rules.py`、`services/storage/wiki.py`；契约逐字节同步 `utility/Sources/Gateway/`。
**计划状态：** 待批准（本文件按用户 2027-01-01 口径重写旧 `2027-01-01-sleep-protocol` 范围；目录名保留以维持既有引用稳定）
**依据：** `utility/.agent/research.md:246-268,360-396,399-408`；用户提供的睡眠原文「神经突触在醒着的时候无时不刻不在加强，反而是睡眠的时候去整理有效记忆、无效记忆、丢弃记忆等等」；用户 2027-01-01 拍板「七项睡眠维护与梦境巩固 & summary 重构不冲突，保留；维护协议下有睡眠抽象协议；维护协议+适配层：日任务、周任务、规则沉淀、记忆沉淀 wiki；统一运行器」，并追加「旧 `MCP/Rules` 不再使用，写入/读取都不再使用」（撤销 P3 计划 `plan.md:19` 中保留 `MCP/Rules/*.md` 产物格式的非目标）。

## 非目标

- 不做 NREM/REM 生理阶段模拟（`research.md:268` 用户调研结论）。
- 不替换热层（mem0 + Qdrant）与冷层（Qdrant 独立集合）本身（`.agent/decisions.md` P1 三层定义）。
- 不在生产运行本协议；生产写入、部署与提交需用户另行授权（`CLAUDE.md` 常驻约束 3）。
- 不改 `summarize` 的 LLM 抽取逻辑与提示词（用户 P3 口径延续）。
- 旧 `notes/MCP/Rules` 完全停用：写入与读取都不再指向该目录，存量 7 份 `norms_*.md` 迁入 `wiki/Rules/` 为单一规则源，旧目录移入废纸篓（用户 2027-01-01 修正 P3 非目标后的最新口径）。
- 不做 Memorilla 独立实验（P5，排在 P4 之后）。

## 全局约束

- 架构升级一次到位：删除 `run_daily`/`run_weekly`/`summarize._run_main` 中的散落编排与单实例锁，不保留旧路径、不加运行时开关（`CLAUDE.md` 常驻约束 11）。
- 依赖方向 `core/ ← services/* ← services/mcp/`，`core` 不导入 `services`；`tests/test_architecture.py` AST 守卫。
- 配置读取只走 `core.config` accessor，新增键登记 `core/config_schema.py` 并同步 utility 配置生成器与双语文档。
- 观测事件必带 `trace_id` 与 `tenant_id`/`user_id`/`scope_id`/`agent_id`（OBS-07/OBS-08）；禁止事件里带记忆正文。
- 契约 `contracts/` 为生成产物，禁止手改；`--check-contracts` 逐字节通过；单文件 ≤256 KB；与 utility 逐字节一致。
- 面向人文档遵守 DOC-20：只写使用者可观察行为、命令与配置键，不暴露内部表/列/字段/事件名。
- 删除一律移到废纸篓；私密信息不入库；禁止 >80 字注释。

## 复杂度追踪

无。

## 假设

- 假设 A：`consolidate.run_daily`/`run_weekly` 的调用方（`services/memory/service.py:2333,2335,2660,2661`、`consolidation_scheduler:1374,1438`）只依赖原签名与 `dict[str, Any]` 返回。若不成立，在 T5 前列出差异并调整适配层。
- 假设 B：`summarize._run_main` 的输入过滤、Phase 1/2、Phase 3 可按「记忆沉淀 wiki」与「规则沉淀」两个适配层拆分，且 `_mark_processed` 与 `git_commit` 保留在 wiki 适配层尾部。若不成立，T4 改为两个适配层共享一次提交阶段。
- 假设 D：规则源文件迁至 `wiki/Rules/norms_<level>.rules`（扩展名避开 `wiki_tools._valid_pages` 的 `*.md` 扫描，避免被当作损坏 wiki 页），编译产物仍为 `wiki/Rules/norms_<level>.md` 与 `claims.jsonl`；`source` 字段由 `MCP/Rules/...` 改为 `wiki/Rules/...`。若不成立，T4 改为在 `_valid_pages` 中显式排除规则源子目录。
- 假设 C：睡眠抽象协议写入的 `MEMORY.md`、`memory/YYYY-MM-DD.md`、`DREAMS.md` 为不带 frontmatter 的纯 Markdown，旧版 `wiki.py` 的 `_valid_pages` 会跳过，不破坏现有 7438 条 claim 检索。若不成立，T3 前改为带 frontmatter 并同步 `compile_claims` 过滤。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 顶层命名「维护协议」，睡眠抽象协议为其下子协议 | 多一层抽象与注册开销 | 实测注册开销 > 5% 阶段耗时 |
| 四个适配层共享统一运行器，外部入口签名不变 | 运行器需兼容同步 CLI 入口与异步 consolidate 入口 | 出现无法在统一运行器内表达的入口参数 |
| 睡眠抽象协议只收整理/下调/丢弃类 phase，增强类与梦境巩固留在维护协议 | 协议注册表需要区分 phase 类别，适配层编排跨两类 | 真实 daily/weekly 耗时超过现有预算，或某 phase 无法明确归类 |
| 单份 `maintenance.json` 契约同时登记适配层与睡眠 phase | 契约文件较大，需控制 ≤256 KB | 契约导出超 256 KB，需拆为两份 |
| 规则源迁至 `wiki/Rules/norms_<level>.rules`，与编译页同目录不同扩展名 | 源文件与编译页共存于 `wiki/Rules/`，需明确区分扩展名 | `_valid_pages` 误扫 `.rules` 或 `wiki_lint` 报溯源异常 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T3 | 维护协议契约、统一运行器、睡眠抽象协议七项维护与梦境巩固可独立验收 |
| 完整版 | T1-T7 | 四适配层接入、旧编排删除、CLI 单步调试、双语文档与契约同步，全量门禁 rc=0 |
| 增强 | T8 | 故障注入与 VM L3 真实规模证据落盘；不阻塞完整版验收 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无状态文件） | 创建 `maintenance-state.json` 与空 `maintenance-snapshots/` 目录，不写 wiki 内容 |
| 有旧格式数据 | `run_daily`/`run_weekly`/`summarize` 的既有状态与 processed 位沿用，不迁移；首次运行新状态文件按初始空报告建立；存量 7 份 `MCP/Rules/norms_*.md` 复制到 `wiki/Rules/norms_*.rules`，重编译规则页与缓存后把旧目录移入废纸篓 |
| 状态文件解码失败 | 改名 `.corrupt-<时间戳>`，从最近一次快照重建并记 `maintenance.phase.fail` |
| 旧版本程序写回 | 旧版不认识新状态文件与 `maintenance.json`；禁止旧版写回，操作顺序固定为「停服 → 状态文件与快照移入废纸篓 → 回滚版本 → 重启」 |
| 旧版本读到新数据 | 旧版忽略 `maintenance-state.json`，仍能按原 `run_daily`/`run_weekly`/`summarize` 入口运行，但无统一续跑与调试能力；恢复命令见「风险与回滚」 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 单适配层总预算 | 300 s（daily/weekly）、600 s（rules/wiki） | 达 `calibrated_budget` 即停并落 `next_cursor` | 返回 `next_cursor` 与 `truncated=true`，按游标续跑至 `cursor=""` | 合成数据全量 0 丢弃 |
| 单 phase 预算 | 120 s | 记 `maintenance.phase.fail` 并写入 `error_items`，不阻断其余 phase | 续跑时跳过已完成 phase，仅重跑该 phase | 单 phase 超时后其余 phase 完成 |
| 事件与调试快照 | 单快照 ≤2 MB、最多保留 5 份 | 超限轮转最旧快照 | 新快照落盘后返回 `truncated=true`，不影响状态 | 快照目录 ≤10 MB |
| 梦境巩固打分批 | 20 条 / 批、LLM 并发 3 | 达预算返回游标 | 返回 `next_cursor`，重复运行不重复晋升 | 合成样本重复运行计数一致 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `contracts/maintenance.json` | 新建 | 第 19 份跨仓契约：适配层、睡眠 phase、错误码、事件、预算 |
| `cli/maintenance_contract.py` | 新建 | 从注册表导出 `maintenance.json` |
| `src/agent_gateway/services/maintenance/protocol.py` | 新建 | 四适配层与睡眠抽象协议 phase 注册表（扩展唯一入口） |
| `src/agent_gateway/services/maintenance/runner.py` | 新建 | 统一运行器：租约、幂等、预算、游标、事件、调试快照 |
| `src/agent_gateway/services/maintenance/state.py` | 新建 | 状态文件读写、CAS、快照轮转 |
| `src/agent_gateway/services/maintenance/adapters/daily.py` | 新建 | 日任务适配层，挂接 `consolidate.run_daily` |
| `src/agent_gateway/services/maintenance/adapters/weekly.py` | 新建 | 周任务适配层，挂接 `consolidate.run_weekly` |
| `src/agent_gateway/services/maintenance/adapters/rules.py` | 新建 | 规则沉淀适配层，挂接 `_run_phase3` 与 `compile_rules_to_wiki` |
| `src/agent_gateway/services/maintenance/adapters/wiki.py` | 新建 | 记忆沉淀 wiki 适配层，挂接 `summarize._run_main` 的 Phase 1/2 与 `_write_articles_v2` |
| `src/agent_gateway/services/sleep/maintenance.py` | 新建 | 七项睡眠维护：溯源修复、悬空引用修复、弱连接裁剪、分数归一化、过期缓存清理、索引一致性重建、孤儿清理 |
| `src/agent_gateway/services/sleep/dreaming.py` | 新建 | collect → score → promote → document，写三份 Markdown |
| `src/agent_gateway/services/memory/consolidate.py` | 修改 | `run_daily:766`、`run_weekly:1252`、`consolidation_scheduler:1374` 改为协议调用，删旧散落编排 |
| `src/agent_gateway/services/summarize/summarize.py` | 修改 | `_run_main:107` 改为协议调用，删单实例锁与线性编排 |
| `src/agent_gateway/services/summarize/summary_rules.py` | 修改 | `mcp_dir:45`、`skills_rules_dir:49`、`_load_rules_entries:374`、`_run_phase3_impl:669` 读写改指 `wiki/Rules/norms_<level>.rules`，删除旧 `MCP/Rules` 路径 |
| `src/agent_gateway/services/storage/wiki_rules.py` | 修改 | `_collect_items:124,142` 读 `norms_<level>.rules`，`source` 改为 `wiki/Rules/norms_<level>.rules` |
| `src/agent_gateway/services/summarize/runtime.py` | 修改 | `_acquire_single_instance:15`、`_throttle_ai_run:27`、`_mark_run_success:52` 由统一运行器取代 |
| `tests/test_p3_claim_authority.py`、`tests/test_consolidation_scope.py`、`tests/test_observability_identity.py` | 修改 | 规则源夹具与 `claim.source` 断言由 `MCP/Rules/*.md` 改为 `wiki/Rules/*.rules` |
| `src/agent_gateway/cli/minod.py` | 修改 | 新增 `maintenance run\|dry-run\|step\|status\|rollback` 子命令 |
| `src/agent_gateway/core/conventions.py`、`core/observability.py` | 修改 | `maintenance` 错误码命名空间与事件枚举 |
| `src/agent_gateway/cli/contracts.py` | 修改 | `CONTRACT_FILES:38-57` 登记 `maintenance.json` |
| `docs/{zh,en}/guides/memory.md`、`docs/{zh,en}/guides/scheduler-and-summarize.md`、`docs/{zh,en}/guides/operations.md`、`utility/docs/{zh,en}/guides/ai-memory.md`、`utility/docs/{zh,en}/reference/files-and-logs.md` | 修改 | 面向人的维护协议与规则源迁至 `wiki/Rules` 说明（DOC-20） |
| `utility/Sources/Gateway/maintenance.json` | 新建 | 与 gateway 契约逐字节一致 |
| `tests/test_maintenance_protocol.py`、`tests/test_sleep_maintenance.py`、`tests/test_sleep_dreaming.py`、`tests/test_maintenance_adapters.py` | 新建 | 协议、维护、巩固、四适配层与故障注入回归 |

## 依赖图

```mermaid
flowchart TD
    T1[任务1: 契约与注册表] --> T2[任务2: 统一运行器与状态]
    T2 --> T3[任务3: 睡眠抽象协议]
    T1 --> T4[任务4: 规则沉淀与记忆沉淀 wiki 适配层]
    T2 --> T4
    T3 --> T5[任务5: 日任务与周任务适配层]
    T4 --> T5
    T5 --> T6[任务6: CLI 与单步调试]
    T5 --> T7[任务7: 双语文档与契约同步]
    T6 --> T8[任务8: 故障注入与 VM L3]
    T7 --> T8
```

## 任务

任务索引与逐项验收清单见 `tasks.md`。

### 任务 1：契约与适配层注册表

**文件**：新建 `contracts/maintenance.json`、`cli/maintenance_contract.py`、`services/maintenance/protocol.py`；修改 `cli/contracts.py:38-57`、`core/conventions.py:171`、`core/observability.py:97`。

**接口**：消费 `ERROR_NAMESPACES`、`Event`、`IDENTITY_FIELDS`；产出 `MAINTENANCE_ADAPTERS`、`SLEEP_PHASES`、`register_phase()`、`maintenance_contract()`。

**验收**：`--export-contracts` 产出第 19 份契约且两仓逐字节一致；新增一个 phase 只需调用 `register_phase` 不改 runner。

**验证**：`.venv/bin/agent-gateway --check-contracts` rc=0；`PYTHONPATH=src .venv/bin/python -m unittest tests.test_maintenance_protocol -v` OK。

**依赖 / 规模**：无 / M

### 任务 2：统一运行器、租约、幂等与状态

**文件**：新建 `services/maintenance/runner.py`、`services/maintenance/state.py`；测试 `tests/test_maintenance_protocol.py`。

**接口**：消费 `MAINTENANCE_ADAPTERS`、`file_lock`、`calibrated_budget`；产出 `async def run_maintenance(adapter: str, *, context=None, dry_run=False, cursor="", phase="", trace_id="") -> MaintenanceReport`。

**验收**：同幂等键重复调用返回同一报告且不重复写；超时返回 `next_cursor` 且续跑后计数一致；每 phase 发 `maintenance.phase.start/finish/skip/fail` 事件且带完整身份字段。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_maintenance_protocol -v` OK。

**依赖 / 规模**：T1 / M

### 任务 3：睡眠抽象协议（整理/下调/丢弃类 phase）与梦境巩固

**文件**：新建 `services/sleep/maintenance.py`、`services/sleep/dreaming.py`；测试 `tests/test_sleep_maintenance.py`、`tests/test_sleep_dreaming.py`。

**接口**：消费 `LocalDocumentStore`、`wiki_tools`、`services/memory/` 现有读写；产出 7 个睡眠维护 phase（含 `apply_decay`、`unbind_weak`、`purge_expired`、`enforce_degree_cap`、`forget_expired` 的协议化封装）与 4 个梦境巩固 phase，全部经 `register_phase` 注册并标记类别（`sleep` / `dream` / `reinforce` / `sediment`），供适配层按触发频率组合。

**验收**：7 项各有独立合成夹具验证修复前后差异；梦境巩固四阶段带游标且重复运行不重复晋升；任一项失败不阻断其余项，`dry_run=True` 0 写入。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_sleep_maintenance tests.test_sleep_dreaming -v` OK。

**依赖 / 规模**：T2 / L

### 任务 4：规则沉淀与记忆沉淀 wiki 适配层

**文件**：新建 `services/maintenance/adapters/rules.py`、`services/maintenance/adapters/wiki.py`；修改 `services/summarize/summarize.py:107-265`、`services/summarize/runtime.py:15-60`、`services/summarize/summary_rules.py:45-50,374,532,669`、`services/storage/wiki_rules.py:124,142`；修改 `tests/test_p3_claim_authority.py`、`tests/test_consolidation_scope.py`、`tests/test_observability_identity.py`；测试 `tests/test_maintenance_adapters.py`。

**接口**：消费 `_run_phase3`（`summary_rules.py:524`）、`compile_rules_to_wiki`（`wiki_rules.py:302`）、`_run_aggregate_v2`、`_run_refine`、`_write_articles_v2`（`writer.py:318`）、`_mark_processed`；产出 `rules` 与 `wiki` 两个适配层注册项。规则源统一为 `wiki/Rules/norms_<level>.rules`，`source` 字段同步为 `wiki/Rules/norms_<level>.rules`。

**验收**：`wiki` 适配层保持 `git_commit` 与 `_mark_processed` 的既有成功判据；`rules` 适配层保持规则页与权威 claim 编译结果一致；全仓（含 `tests/` 与 `docs/`）零 `MCP/Rules` 读写引用；存量 7 份规则迁入 `wiki/Rules/norms_*.rules` 后旧目录移入废纸篓，`wiki_lint` 0 冲突 0 过期；单步调用两适配层可独立运行且不重复提交。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_maintenance_adapters tests.test_p3_claim_authority tests.test_summarize_truncation -v` OK；`rg -n 'MCP/Rules|skills_rules_dir|mcp_dir' src tests docs` 0 命中。

**依赖 / 规模**：T1、T2 / L

### 任务 5：日任务与周任务适配层

**文件**：新建 `services/maintenance/adapters/daily.py`、`services/maintenance/adapters/weekly.py`；修改 `services/memory/consolidate.py:766-1251,1252-1450`；测试 `tests/test_consolidate*.py`、`tests/test_memory_*.py` 相关用例。

**接口**：`run_daily`/`run_weekly` 保持原签名与 `dict[str, Any]` 返回，内部调用 `run_maintenance("daily"|"weekly", ...)`，删除 `_run_daily_impl`/`_run_weekly_impl` 散落编排。

**验收**：原调用方与测试 0 改动通过；daily 适配层编排增强类 phase（`write_synapses`/`write_bridges`/`_sweep_orphans`/`sample_relations`/`replay`）+ 睡眠下调（`apply_decay`）+ 梦境巩固，weekly 适配层编排矛盾封存与裁剪清理；无运行时开关。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` rc=0。

**依赖 / 规模**：T3、T4 / L

### 任务 6：CLI 与单步调试

**文件**：修改 `cli/minod.py`；测试 `tests/test_maintenance_protocol.py` 增补 CLI 用例。

**接口**：`agent-gateway maintenance run|dry-run|step|status|rollback --adapter daily|weekly|rules|wiki --cursor ... --phase ...`。

**验收**：`dry-run` 0 写入；`step --phase <name>` 只跑该阶段并落检查点；`status` 输出最近一次报告摘要；`rollback` 按「存储与迁移」表执行并核对废纸篓路径。

**验证**：隔离 notes 目录逐条实跑 5 个子命令，全 rc=0。

**依赖 / 规模**：T5 / M

### 任务 7：双语文档与契约同步

**文件**：修改 `docs/{zh,en}/guides/memory.md`、`utility/docs/{zh,en}/guides/ai-memory.md`；同步 `utility/Sources/Gateway/maintenance.json`。

**接口**：契约即接口；面向人文档遵守 DOC-20。

**验收**：两仓契约逐字节一致；中英文档结构与示例对应；两仓文档与过拟合门禁 rc=0。

**验证**：`python3 scripts/check-docs.py`、`python3 scripts/check-overfitting.py` 与 gateway 对应命令全 rc=0。

**依赖 / 规模**：T5 / S

### 任务 8：故障注入与 VM L3 验证

**文件**：证据目录 `.agent/plans/2027-01-01-sleep-protocol/evidence/`。

**接口**：消费 T1-T7 产物；产出 `evidence/{fault-injection.md,vm-l3.md}`。

**验收**：隔离副本四适配层 0 错误；注入超时、进程中断、状态损坏、双进程竞争四类故障均可续跑或安全退出；VM 真实规模跑通且生产原件无损。

**验证**：全量门禁 + VM 脚本 rc=0，证据文件落盘。

**依赖 / 规模**：T6、T7 / M

## 检查点

### 检查点 A（T1-T3）

- [x] 契约导出与两仓一致性通过
- [x] 统一运行器幂等、续跑、事件发点测试通过
- [x] 七项维护与梦境巩固各有针对性修复测试

### 检查点 B（T4-T6）

- [x] 四个适配层接入，日/周/summary 旧编排已删除，全量 unittest rc=0
- [x] 旧 `MCP/Rules` 读写清零，存量迁入 `wiki/Rules/norms_*.rules`，旧目录已移入废纸篓
- [x] CLI 五个子命令在隔离目录实跑通过
- [x] 无运行时开关，架构门禁 rc=0

### 检查点 C（T7-T8）

- [x] 双语文档与两仓契约同步通过
- [x] 故障注入与 VM L3 真实规模证据落盘

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 空 wiki 或无记忆 | 返回空报告，不创建空目录以外的文件 | T2、T3、T4 |
| 损坏的 `maintenance-state.json` | 改名 `.corrupt-*` 并从最近快照重建，发 `maintenance.phase.fail` | T2 |
| 双进程同时启动同一适配层 | 租约 CAS 只放行一个，另一个退出且 0 写入 | T2 |
| 单 phase 超时或进程被中断 | 返回 `next_cursor`，续跑后计数与一次跑完一致 | T2、T8 |
| 状态文件跨 scope 路径逃逸 | 抛 `scope_invalid` + `trace_id`，不写盘 | T2 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 维护动作误删有效记忆或边 | 高 | 每项维护先 `dry_run` 报告，写入前留快照；受保护条目沿用 `_is_protected` | `agent-gateway maintenance rollback --adapter weekly` 把三份 Markdown 与 `maintenance-state.json` 移入废纸篓，再 `git -C <gateway> revert <merge-commit>` |
| 日/周/summary 改造破坏现有调用方 | 高 | 保持三处入口签名与返回类型；检查点 B 全量 unittest | `git -C <gateway> checkout HEAD~1 -- src/agent_gateway/services/memory/consolidate.py src/agent_gateway/services/summarize/summarize.py` 并还原契约 |
| 规则源迁移后 wiki 检索或注入失效 | 高 | 迁移前复制 7 份规则，重编译规则页与缓存并跑 `wiki_lint` / `wiki_search` / `resolve_rules` 对照 | 从废纸篓恢复 `MCP/Rules` 与旧 `wiki/Rules` 规则页，还原 `summary_rules.py`/`wiki_rules.py` 并重建 `.wiki-cache/claims.jsonl` |
| 观测事件携带正文造成隐私泄漏 | 中 | 事件只发计数、耗时、游标、原因码；测试断言无正文 | 删除事件字段并重跑 `check_overfitting` 与事件契约测试 |
| 巩固打分 LLM 失败或超时 | 中 | 失败进 `error_items`，按游标续跑，不阻塞维护子管线 | 清空 `maintenance-state.json` 的当前游标并 `agent-gateway maintenance step --adapter daily --phase score` 重跑 |

## 开放问题

- 无。

## 批准记录

- 状态：已批准（2027-01-01 用户 /goal「开始吧，改完 review(三轮)，虚拟机端到端隔离验证，生产数据复制过去跑，触发真实任务，允许真实 LLM 调用」）
- 批准人：用户
- 批准时间：2027-01-01
