# 抽象睡眠协议实施计划

**目标：** 把散落在日任务、周任务里的离线维护与记忆巩固，收进一份统一的睡眠协议；每一步都能看见、能续跑、能单独调试、能加新步骤而不改调度核心。

**背景：** 现有 `consolidate.run_daily`（`services/memory/consolidate.py:766`）与 `run_weekly`（`:1252`）把打分、建边、衰减、矛盾、归档、遗忘混在两个函数里；wiki 的长期备忘、每日记录、定期挑重点与过时清理一行都没实现。用户 2027-01-01 明确「做就做绝，不要考虑有的没的，做抽象睡眠协议，可观测、稳定、可调试、可扩展」，并要求说人话、不做半吊子兼容。

**架构：** 新增第 19 份跨仓契约 `sleep.json` 与 `services/sleep/`：协议层只声明 profile 与 phase 注册表，运行器统一负责租约、幂等、预算、游标、事件与调试快照；两条子管线分别做「睡眠维护」（修复、下调、清理、重建）与「梦境巩固」（收集、打分、晋升、落文档）。`run_daily`/`run_weekly` 改为协议的两个 profile，旧散落实现一次删除，不加运行时开关。

**技术栈：** Python ≥3.12，无新依赖；复用 `core/platform.py` 的 `file_lock`、`core/observability.py` 的 `Event` 与身份字段、`core/conventions.py` 的错误码命名空间、`services/storage/` 的 wiki 读写。

**计划状态：** 待批准

**依据：** `utility/.agent/research.md:246-268,360-396`（睡眠方向结论与两条子管线拆分）、记忆 `475e2344`（日/周任务可抽象为 SleepProtocol 两个 profile）、`.agent/decisions.md` 2026-12-31 P0 五项硬性要求、gateway `CLAUDE.md` 常驻约束 14/15/16/17。

## 非目标

- 不做 NREM/REM 阶段模拟，不照搬睡眠生理名词（依据：`research.md:268` 用户调研结论）。
- 不替换热层（mem0 + Qdrant）与冷层（Qdrant 独立集合）本身（依据：`.agent/decisions.md` P1 三层定义）。
- 不在生产运行本协议；生产写入、部署与提交均需用户另行授权（依据：`CLAUDE.md` 常驻约束 3）。

## 全局约束

- 架构升级一次到位：删除 `run_daily`/`run_weekly` 中旧散落实现，不保留旧路径、不加开关或配置项（`CLAUDE.md:15`）。
- 依赖方向 `core/ ← services/* ← services/mcp/`，`core` 不导入 `services`；AST 测试 `tests/test_architecture.py` 守卫。
- 配置读取只走 `core.config` accessor，新增键登记 `core/config_schema.py`，禁止模块级快照。
- 观测事件必带 `trace_id` 与 `tenant_id`/`user_id`/`scope_id`/`agent_id`（OBS-07/OBS-08）；禁止事件里带记忆正文。
- 面向人文档遵守 DOC-20：只写使用者可观察行为、命令与配置键，不暴露事件名、错误码、内部状态字段。
- 两仓契约逐字节一致：`contracts/*.json` 与 utility `Sources/Gateway/*.json`。
- 删除一律移到废纸篓；私钥与私人信息不写入仓库、测试、文档与日志；禁止 >80 字注释。

## 复杂度追踪

无（本计划遵守 `CLAUDE.md` 全部硬规则）。

## 假设

- 假设 A：现有 `consolidate.py` 的 `run_daily`/`run_weekly` 可被替换为协议驱动，且调用方只依赖其返回 `dict[str, Any]` 与 `scope`/`context` 参数。若不成立，保留同签名适配层并把差异写进 T5 验收。
- 假设 B：wiki 下 `MEMORY.md`、`memory/YYYY-MM-DD.md`、`DREAMS.md`  UTF-8 纯 Markdown 文件（不带 frontmatter），旧版 `wiki.py` 的 `_valid_pages` 会跳过它们，不会破坏现有 7128 条 claim 检索。若不成立，在 T3 前改为带 frontmatter 并同步 `compile_claims` 过滤。
- 假设 C：离线维护与在线写入可以串行，不同 scope 之间互不共享锁与状态文件。若不成立，改为按 scope 独立锁文件并补双租户矩阵测试。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 单份协议 + 两个 profile（daily/weekly），维护与巩固两条独立子管线 | 多一层注册与状态文件 | 真实跑一次 daily/weekly 后阶段耗时占比显示注册开销 > 5% |
| 写 `MEMORY.md` 等纯 Markdown、不带 frontmatter | 这些文件不进 `claims.jsonl` 检索 | 用户要求长期备忘也能被 `wiki_search` 直接命中 |
| 每 scope 独立单锁文件与状态文件 | 磁盘上每个 scope 多 1 个状态文件 | 同 scope 并发写入实测出现锁等待 > 2 s |
| 删除旧 `run_daily`/`run_weekly` 散落实现，不做开关 | 回滚只能靠 git 与备份 | 生产出现无法在 300 s 内定位的维护回归 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T3 | 契约、运行器与 7 项维护动作可独立跑通，可观测、幂等、可续跑、可回滚 |
| 完整版 | T1-T6 | 梦境巩固、日/周改造、CLI 单步调试全通，全量门禁 rc=0 |
| 增强 | T7-T8 | 双语文档、隔离副本故障注入与 VM L3 真实数据规模验证通过 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 在 `<notes>/<scope>/wiki/` 创建 `MEMORY.md`、`memory/YYYY-MM-DD.md`、`DREAMS.md`（空文件），状态写入 `<notes>/<scope>/.wiki-cache/sleep-state.json`（按 `tenant_id\0scope_id` 派生目录，realpath 根内校验） |
| 有旧格式数据 | 现有 796 页与 7128 条 claim 不动；`consolidation_state.json` 保留原路径并只读迁入新状态，旧文件移入 `~/.Trash/sleep-legacy-<时间戳>` |
| 数据文件解码失败 | 损坏的 `sleep-state.json` 改名为 `.corrupt-<秒级时间戳>-<uuid8>`，从最近一次快照重建，并在 `sleep.phase.fail` 事件记 `reason=corrupt_state` |
| 旧版本程序写回 | 旧版不认识 `sleep-state.json` 与三个 Markdown 文件，不会改动它们；若旧版跑 `run_daily`/`run_weekly`，会覆写同一批记忆层维护结果，因此协议运行期间禁止旧版并行写入（与 wiki 回填同一约束） |
| 旧版本读到新数据 | 旧版 `_valid_pages` 跳过无 frontmatter 的 `MEMORY.md`/`memory/*.md`/`DREAMS.md`，检索与 7128 条 claim 不变；回滚命令：先 `mv <notes>/wiki/MEMORY.md ~/.Trash/`、`mv <notes>/wiki/DREAMS.md ~/.Trash/`、`mv <notes>/wiki/memory ~/.Trash/`，再 `git -C <gateway> revert <sleep-merge-commit>` 并还原 utility `Sources/Gateway/sleep.json` |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 单次运行总时长 | daily 300 s / weekly 600 s | 到 2 s 预留后停止新 phase，返回 `next_cursor` 与 `status=paused` | 用 `next_cursor` 续跑，已完成 phase 由幂等键跳过，状态文件汇总累计计数 | 隔离副本连续两次续跑后计数与一次跑完一致 |
| 单 phase 时长 | 60 s | 中断当前批，返回 `next_cursor` | 按游标分批续跑；截断或跳过的项在报告 `truncated_items`/`skipped_items` 显式列出 | 故障注入 60 s 超时后 0 静默丢失 |
| 单 phase 批大小 | 50 条 | 分批处理，不一次全载 | 游标 `offset+processed`，批次间写检查点 | 1000 条样本 20 批完成，0 重复处理 |
| 单文件读取 | 2 MB | 只读前 2 MB，标 `truncated` | 报告列出超限路径，游标继续 | 超限文件不阻塞后续文件 |
| 巩固打分并发 | 2 | 排队，不扩容 | 失败项进 `error_items`，可按游标重跑 | 20 条样本 2 并发 0 错误 |
| 租约 / 心跳 | 180 s / 30 s | 租约过期自动失效，可重入 | 重入后从检查点续跑，旧租约进程写状态前 CAS 失败并退出 | 双进程竞争 1 成功 1 退出 |
| 调试快照 | 最多 3 份，每份 ≤ 50 MB | 最旧一份移入 `~/.Trash/sleep-snapshot-<时间戳>` | 快照含 phase 输入摘要、游标、报告；保留最新 3 份 | 连跑 4 次后快照恰好 3 份 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `contracts/sleep.json` | 新建 | 第 19 份跨仓契约：profile、phase、错误码、观测事件、预算 |
| `src/agent_gateway/cli/sleep_contract.py` | 新建 | 从协议注册表导出 `sleep.json` |
| `src/agent_gateway/services/sleep/protocol.py` | 新建 | profile 声明与 phase 注册表（扩展唯一入口） |
| `src/agent_gateway/services/sleep/runner.py` | 新建 | 租约、幂等、预算、游标、事件、调试快照 |
| `src/agent_gateway/services/sleep/state.py` | 新建 | 状态文件读写、CAS、快照轮转 |
| `src/agent_gateway/services/sleep/maintenance.py` | 新建 | 7 项维护动作：溯源修复、悬空引用修复、弱连接裁剪、分数归一化、过期缓存清理、索引一致性重建、孤儿清理 |
| `src/agent_gateway/services/sleep/dreaming.py` | 新建 | collect → score → promote → document，写三份 Markdown |
| `src/agent_gateway/services/memory/consolidate.py` | 修改 | `run_daily:766`、`run_weekly:1252` 改为协议驱动，删旧散落实现 |
| `src/agent_gateway/cli/minod.py` | 修改 | 新增 `sleep run|dry-run|step|status|rollback` 子命令 |
| `src/agent_gateway/core/conventions.py`、`core/observability.py` | 修改 | `sleep` 错误码命名空间与事件枚举 |
| `src/agent_gateway/cli/contracts.py` | 修改 | 登记 `sleep.json` 第 19 份契约 |
| `docs/{zh,en}/guides/memory.md`、`utility/docs/{zh,en}/guides/ai-memory.md` | 修改 | 面向人的睡眠维护说明（DOC-20） |
| `utility/Sources/Gateway/sleep.json` | 新建 | 与 gateway 契约逐字节一致 |
| `tests/test_sleep_protocol.py`、`tests/test_sleep_maintenance.py`、`tests/test_sleep_dreaming.py` | 新建 | 协议、维护、巩固与故障注入回归 |

## 依赖图

```mermaid
flowchart TD
    T1[任务1: 契约与注册表] --> T2[任务2: 运行器与状态]
    T2 --> T3[任务3: 七项睡眠维护]
    T1 --> T4[任务4: 梦境巩固]
    T2 --> T4
    T3 --> T5[任务5: 日周任务改造]
    T4 --> T5
    T5 --> T6[任务6: CLI 与调试入口]
    T5 --> T7[任务7: 双语文档与契约同步]
    T6 --> T8[任务8: 故障注入与 VM L3 验证]
    T7 --> T8
```

## 任务

任务索引与逐项验收清单见 `tasks.md`。

### 任务 1：契约与 profile 注册表

**文件**：新建 `contracts/sleep.json`、`cli/sleep_contract.py`、`services/sleep/protocol.py`；修改 `cli/contracts.py:48-60,640-655`、`core/conventions.py:171`、`core/observability.py:97`。

**接口**：消费 `ERROR_NAMESPACES`、`Event`、`IDENTITY_FIELDS`；产出 `SLEEP_PROFILES`、`register_phase()`、`sleep_contract()`。

**验收**：`--export-contracts` 产出第 19 份契约，两仓逐字节一致；新增一个 phase 只需调用 `register_phase` 不改 runner。

**验证**：`.venv/bin/agent-gateway --check-contracts` rc=0；`PYTHONPATH=src .venv/bin/python -m unittest tests.test_sleep_protocol -v` OK。

**依赖 / 规模**：无 / M

### 任务 2：运行器、租约、幂等与状态

**文件**：新建 `services/sleep/runner.py`、`services/sleep/state.py`；测试 `tests/test_sleep_protocol.py`。

**接口**：消费 `SLEEP_PROFILES`、`file_lock`、`calibrated_budget`；产出 `async def run_sleep(profile: str, *, context=None, dry_run=False, cursor="", phase="", trace_id="") -> SleepReport`。

**验收**：同幂等键重复调用返回同一报告且不重复写；超时返回 `next_cursor` 且续跑后计数一致；每 phase 发 `sleep.phase.start/finish/skip/fail` 事件且带完整身份字段。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_sleep_protocol -v` OK。

**依赖 / 规模**：T1 / M

### 任务 3：七项睡眠维护

**文件**：新建 `services/sleep/maintenance.py`；测试 `tests/test_sleep_maintenance.py`。

**接口**：消费 `LocalDocumentStore`、`wiki_tools`、`services/memory/` 现有读写；产出 7 个 phase 函数，全部经 `register_phase` 注册。

**验收**：7 项各有独立合成夹具验证修复前后差异；任一项失败不阻断其余项，错误进 `error_items`；`dry_run=True` 0 写入。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_sleep_maintenance -v` OK。

**依赖 / 规模**：T2 / M

### 任务 4：梦境巩固

**文件**：新建 `services/sleep/dreaming.py`；测试 `tests/test_sleep_dreaming.py`。

**接口**：消费 `wiki_search`、`LocalDocumentStore`、`core.config` accessor；产出 `collect`/`score`/`promote`/`document` 四个 phase，写 `MEMORY.md`、`memory/YYYY-MM-DD.md`、`DREAMS.md`。

**验收**：合成记忆样本跑通四阶段，带游标检查点；重复运行不重复晋升；三份文件均为 0 frontmatter 的纯 Markdown，旧版 `wiki_search` 命中数不变。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_sleep_dreaming -v` OK。

**依赖 / 规模**：T1、T2 / M

### 任务 5：日/周任务改造

**文件**：修改 `services/memory/consolidate.py:766-1251,1252-...`；测试 `tests/test_consolidate*.py` 与 `tests/test_memory_*.py` 相关用例。

**接口**：`run_daily`/`run_weekly` 保持原签名与 `dict[str, Any]` 返回，内部调用 `run_sleep("daily"|"weekly", ...)`，删除旧散落实现。

**验收**：原调用方与测试 0 改动通过；daily profile 含 downscale + dreaming，weekly 含 repair + clear + verify；无运行时开关。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` rc=0。

**依赖 / 规模**：T3、T4 / L

### 任务 6：CLI 与单步调试

**文件**：修改 `cli/minod.py`；测试 `tests/test_sleep_protocol.py` 增补 CLI 用例。

**接口**：`agent-gateway sleep run|dry-run|step|status|rollback --profile daily|weekly --cursor ... --phase ...`。

**验收**：`dry-run` 0 写入；`step --phase score` 只跑该阶段并落检查点；`status` 输出最近一次报告摘要；`rollback` 按「存储与迁移」表执行并核对废纸篓路径。

**验证**：隔离 notes 目录逐条实跑 5 个子命令，全 rc=0。

**依赖 / 规模**：T5 / M

### 任务 7：双语文档与契约同步

**文件**：修改 `docs/{zh,en}/guides/memory.md`、`utility/docs/{zh,en}/guides/ai-memory.md`；同步 `utility/Sources/Gateway/sleep.json`。

**接口**：契约即接口；面向人文档遵守 DOC-20。

**验收**：两仓契约逐字节一致；中英文档结构与示例对应；`check_docs` 两仓 rc=0。

**验证**：两仓 `check-docs.py`/`check_docs.py` 与 `check-overfitting.py`/`check_overfitting.py` 全 rc=0。

**依赖 / 规模**：T5 / S

### 任务 8：故障注入与 VM L3 验证

**文件**：证据目录 `.agent/plans/2027-01-01-sleep-protocol/evidence/`。

**接口**：消费 T1-T7 产物；产出 `evidence/{fault-injection.md,vm-l3.md}`。

**验收**：隔离副本全量 daily/weekly 0 错误；注入超时、进程中断、状态损坏、双进程竞争四类故障均可续跑或安全退出；VM 真实规模跑通且生产原件无损。

**验证**：全量门禁 + VM 脚本 rc=0，证据文件落盘。

**依赖 / 规模**：T6、T7 / M

## 检查点

### 检查点 A（T1-T3）

- [ ] 契约导出与两仓一致性通过
- [ ] 运行器幂等、续跑、事件发点测试通过
- [ ] 七项维护各有针对性修复测试

### 检查点 B（T4-T6）

- [ ] 日/周任务改为协议驱动，旧实现已删除，全量 unittest rc=0
- [ ] CLI 五个子命令在隔离目录实跑通过
- [ ] 无运行时开关，架构门禁 rc=0

### 检查点 C（T7-T8）

- [ ] 双语文档与两仓契约同步通过
- [ ] 故障注入与 VM L3 真实规模证据落盘

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 空 wiki 或无记忆 | 返回空报告，不创建空目录以外的文件 | T2、T4 |
| 损坏的 `sleep-state.json` | 改名 `.corrupt-*` 并从最近快照重建，发 `sleep.phase.fail` | T2 |
| 双进程同时启动同一 profile | 租约 CAS 只放行一个，另一个退出且 0 写入 | T2 |
| 单 phase 超时或进程被中断 | 返回 `next_cursor`，续跑后计数与一次跑完一致 | T2、T8 |
| 状态文件跨 scope 路径逃逸 | 抛 `scope_invalid` + `trace_id`，不写盘 | T2 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 维护动作误删有效记忆或边 | 高 | 每项维护先 `dry_run` 报告，写入前留快照；受保护条目沿用 `_is_protected` | `agent-gateway sleep rollback --profile <p>` 把三份 Markdown 与 `sleep-state.json` 移入废纸篓，再 `git -C <gateway> revert <sleep-merge-commit>` |
| 日/周改造破坏现有调用方 | 高 | 保持 `run_daily`/`run_weekly` 签名与返回类型；检查点 B 全量 unittest | `git -C <gateway> checkout HEAD~1 -- src/agent_gateway/services/memory/consolidate.py` 并还原契约 |
| 观测事件携带正文造成隐私泄漏 | 中 | 事件只发计数、耗时、游标、原因码；测试断言无正文 | 删除事件字段并重跑 `check_overfitting` 与事件契约测试 |
| 巩固打分 LLM 失败或超时 | 中 | 失败进 `error_items`，按游标续跑，不阻塞维护子管线 | 清空 `sleep-state.json` 的当前游标并 `agent-gateway sleep step --phase score` 重跑 |

## 开放问题

- 无。

## 批准记录

- 状态：待批准
- 批准人：
- 批准时间：
