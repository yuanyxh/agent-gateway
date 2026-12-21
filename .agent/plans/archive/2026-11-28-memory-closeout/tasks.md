# 记忆体收尾任务清单

- [ ] T1 第二轮改进复验（依赖：无，规模：M）
- [ ] T2 增量建边覆盖诊断与修复（依赖：T1 副本环境，规模：M）
- [ ] T3 关联臂同版本 A/B（依赖：T2，规模：M）
- [ ] T4 分组治理检查点 B（依赖：T3 结论，规模：M）
- [ ] T5 归档迁出评估与阈值（依赖：无，规模：S）

## T1 第二轮改进复验

**文件**

- 新建：`scripts/memory_round2_verify.py`
- 复用：`scripts/memory_network_e2e.py`
- 输出：`tests/eval/memory_round2/2026-11-28/report.md`

**接口**

- 消费：副本 `GATEWAY_HOME` 与副本 Qdrant 目录；`consolidate.run_weekly(now=..., db_path=..., dry_run=True)`；`retrieval` 的 recall handler。
- 产出：`verify(home: str, qdrant: str, out: str) -> dict`，键为 `dry_run_no_write`、`archived_filtered`、`contradiction_latency`、`summary_fold`，每项含 `ok` 与证据。

**验收**

- [ ] dry-run 前后 `memory_graph.sqlite` sha256 与 Qdrant 点数完全一致。
- [ ] 构造一条 `archived=true` 的点，其 query 不进入 recall 主结果。
- [ ] 矛盾近邻候选 p95 ≤ 60 s/批，超预算记录实际值。
- [ ] 超预算摘要折叠后 `level ≤ 3`，存在 `derived_from` 边，旧摘要 `status=archived`。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python scripts/memory_network_e2e.py --copy-prod --port 9013 --keep`
- 命令：`PYTHONPATH=src .venv/bin/python scripts/memory_round2_verify.py --home <副本 home> --qdrant <副本 qdrant> --out tests/eval/memory_round2/2026-11-28`
- 期望：4 项 `ok=true`；生产 `memory_graph.sqlite` mtime 与进程 PID 未变。

**依赖 / 规模**：无 / M

- [ ] 步骤 1：跑 e2e 复制生产库与 Qdrant，记录副本 root 与生产库 sha256。
- [ ] 步骤 2：写 `verify()` 对四项各返回证据，先对副本跑出基线。
- [ ] 步骤 3：折叠项构造超预算场景（设置 `MEMORY_MAX_SUMMARIES` 为 2），确认 level 与边。
- [ ] 步骤 4：归档项插入临时 archived 点，确认 recall 不返回。
- [ ] 步骤 5：重跑生产库 sha256 与进程端口核对，写入报告。

## T2 增量建边覆盖诊断与修复

**文件**

- 新建：`scripts/memory_network_diag.py`
- 可能修改：`src/agent_gateway/services/memory/network_build.py:496-502`（锚点条件）、`:849-911`（`since`/`seed_neurons` 语义）
- 可能修改：`src/agent_gateway/services/memory/consolidate.py:525-533`（日任务传参）
- 测试：`tests/test_memory_network.py`

**接口**

- 消费：`store.connect(db_path)`、`network_build.candidate_pairs()`、`consolidate.run_daily(now=...)`。
- 产出：`diagnose(db_path: str) -> dict`，含 `isolated_total`、`isolated_ratio`、`by_month`、`recent_7d_ratio`、`pair_mode`、`codes_missing`、`candidate_count`、`per_anchor_truncated`、`since_value`。

**验收**

- [ ] 报告给出根因分类（单成员/稀疏码缺失/`since` 窗口/候选上限/写入失败）与对应 `file:line`。
- [ ] 修复后最近 7 天新增神经元有边比例 ≥ 现有整体有边比例（69.8%），整体孤立率不升高。
- [ ] 全量测试与 ruff 通过。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python scripts/memory_network_diag.py --db <副本 graph.sqlite> --out tests/eval/memory_network_diag/2026-11-28`
- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 命令：`ruff check src tests scripts && ruff format --check src tests scripts`
- 期望：诊断 JSON 完整；unittest 全过；ruff 0 条。

**依赖 / 规模**：T1 的副本环境 / M

- [ ] 步骤 1：写只读诊断，输出整体与分月孤立率、最近 7/30 天孤立率。
- [ ] 步骤 2：打印 `memory_brain_pair_mode()`、`codes` 覆盖数、`candidate_pairs` 返回条数与截断标记。
- [ ] 步骤 3：抽样 20 个孤立神经元，查成员数、质心、稀疏码与最近一次日任务日志。
- [ ] 步骤 4：判定根因；若为 `since` 窗口与 `seed_neurons` 不一致，改 `consolidate.py:525-533` 传同一窗口。
- [ ] 步骤 5：若候选上限截断，按锚点分批并记录 `truncated`；若稀疏码缺失，回填后重跑。
- [ ] 步骤 6：在副本上重跑日任务，验证最近 7 天新增神经元有边比例。

## T3 关联臂同版本 A/B

**文件**

- 新建：`scripts/memory_brain_ab.py`
- 输入：`tests/eval/memory_ab/2026-11-28/queries.jsonl`（30 条真实 query）
- 输出：`tests/eval/memory_ab/2026-11-28/{arm_off,arm_on}.jsonl`、`report.md`

**接口**

- 消费：`retrieval` 的 recall handler；`config.memory_neuron_enabled()`。
- 产出：`run(queries: list[str], arm: str, out: str) -> dict`，每条含 `query`、`results`、`related`、`latency_ms`；报告统计 `related_total`、`manual_relevant`、`precision`、`latency_p50/p95`。

**验收**

- [ ] 30 条 query 两臂各跑一次，0 错误，单条 p95 ≤ 2 s。
- [ ] 报告列出关联臂新增条目与人工相关判定，precision 可计算。
- [ ] 关联臂净增益 >0 才建议保留；≤0 则建议默认关闭并写明证据。

**验证**

- 命令：`MEMORY_NEURON_ENABLED=0 PYTHONPATH=src .venv/bin/python scripts/memory_brain_ab.py --queries tests/eval/memory_ab/2026-11-28/queries.jsonl --arm off --out tests/eval/memory_ab/2026-11-28`
- 命令：`MEMORY_NEURON_ENABLED=1 PYTHONPATH=src .venv/bin/python scripts/memory_brain_ab.py --queries tests/eval/memory_ab/2026-11-28/queries.jsonl --arm on --out tests/eval/memory_ab/2026-11-28`
- 期望：两份 jsonl 各 30 行；报告含 precision 与延迟分位。

**依赖 / 规模**：T2 修复后 / M

- [ ] 步骤 1：从检索 trace 导出近 14 天真实 query，去重后取 30 条，写 `queries.jsonl`。
- [ ] 步骤 2：写脚本按 arm 切 env 子进程调用，避免进程内配置缓存污染。
- [ ] 步骤 3：两臂各跑一次，产出 jsonl 与统计。
- [ ] 步骤 4：Agent 逐条初判关联项是否相关，生成人工判读表交用户复核。

## T4 分组治理检查点 B

**文件**

- 修改：`scripts/group_governance_eval.py`（每批写 jsonl、`--resume`）
- 测试：`tests/test_group_governance.py`
- 输出：`tests/eval/group_governance/2026-11-28/`

**接口**

- 消费：`group_governance.decide(candidates, batch_size=5, max_calls=85)`。
- 产出：`decide` 增加 `on_batch: Callable[[list[dict]], None] | None = None`；CLI 增加 `--resume`，从 `suggestions.jsonl` 读已完成 `group_id` 并跳过。

**验收**

- [ ] 每批完成即落盘；中断后 `--resume` 不重复调用已完成批次。
- [ ] 50 组抽检表生成，Agent 初判列与理由齐全，用户复核列留空。
- [ ] gate 四项结论落盘：准确率 ≥85%、解析失败 <5%、单条组占比降 ≥10pp、recall 扩展净增益 >0。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_group_governance`
- 命令：`PYTHONPATH=src .venv/bin/python scripts/group_governance_eval.py --db <副本 graph.sqlite> --out tests/eval/group_governance/2026-11-28 --batch-size 5 --max-calls 85`
- 期望：`suggestions.jsonl` 行数与决策数一致；中断后 `--resume` 只跑剩余批次。

**依赖 / 规模**：T3 结论 / M

- [ ] 步骤 1：给 `decide()` 加批次回调，先写失败测试（中断后不重复）。
- [ ] 步骤 2：CLI 增加 `--resume`，读取已完成 `group_id`。
- [ ] 步骤 3：跑 50 组抽检，Agent 初判并生成表格。
- [ ] 步骤 4：用户复核判定列，计算 gate 四项。
- [ ] 步骤 5：gate 结论写入计划偏移记录；不通过则停在 MVP。

## T5 归档迁出评估与阈值

**文件**

- 新建：`scripts/memory_archive_assess.py`
- 输出：`tests/eval/memory_archive/2026-11-28/report.md`

**接口**

- 消费：Qdrant 热层 collection 的 `archived=true` 计数、`memory_nodes.status='archived'`、检索耗时 trace。
- 产出：`assess(home: str, qdrant: str, db_path: str, out: str) -> dict`，含 `archived_total`、`hot_total`、`ratio`、`estimated_saving`、`recommended_threshold`。

**验收**

- [ ] 输出归档数、热层总数、占比三项数字，注明统计口径。
- [ ] 给出收益测算（存储、检索耗时）与推荐阈值区间。
- [ ] 全程只读，不写热层与图库。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python scripts/memory_archive_assess.py --home /Users/demo-user/.config/utility --qdrant <qdrant 副本> --db <graph 副本> --out tests/eval/memory_archive/2026-11-28`
- 期望：报告生成；命令前后热层点数一致。

**依赖 / 规模**：无 / S

- [ ] 步骤 1：只读统计归档点与热层总量，比较两种口径。
- [ ] 步骤 2：抽样 10 条归档点，确认正文可读、向量存在。
- [ ] 步骤 3：按当前占比与增长速率给出阈值区间与收益测算。
- [ ] 步骤 4：报告交用户确认阈值，不执行迁出。

## 检查点 A（T1-T2）

- [ ] T1 四项断言通过，生产库与进程未变。
- [ ] T2 根因报告与证据行号齐全。
- [ ] 修复项全量测试与 ruff 通过。

## 检查点 B（T3-T4）

- [ ] T3 两臂各 30 条、0 错误，人工判读表完成。
- [ ] T4 gate 四项结论落盘，用户复核确认。
- [ ] 未通过 gate 时不进入完整版治理。

## 检查点 C（T5）

- [ ] 归档占比与收益测算齐全。
- [ ] 推荐阈值区间给出，等待用户确认。

## 执行记录

| 日期 | 任务 | 结果 | 证据 |
| --- | --- | --- | --- |
| 2026-11-28 | T1 复验 | 3/4 通过；矛盾判定 61-96 s 超 60 s 预算 | `tests/eval/memory_round2/2026-11-28/` |
| 2026-11-28 | T2 诊断与修复 | 95.5% 孤立 top1 ≥0.56；孤立补扫已实现，1026 例通过 | `tests/eval/memory_network_diag/2026-11-28/` |
| 2026-11-28 | T3 A/B | 30 条真实 query，新增 45，强相关 35.6% | `tests/eval/memory_ab/2026-11-28-trace/` |
| 2026-11-28 | T4 检查点 B | 34 决策，准确率 94.1%，解析失败 0；gate 未全过 | `tests/eval/group_governance/2026-11-28/gate.md` |
| 2026-11-28 | T5 归档评估 | 2.86%，低于 10% 阈值，维持只评估 | `tests/eval/memory_archive/2026-11-28/` |

## 偏移记录

- 矛盾判定预算：5 对串行 LLM 实测 61-96 s；已改为并发 3，复测 5 对 30.1 s，达标。
- T3 query 口径：trace 无 query 时改用记忆正文（首次），发现关联项多为无关旧条目后改回近 7 天真实 recall query，旧结果保留在 `2026-11-28/` 作对照。
- T4 单条组占比：全量 823 候选演练完成（347 决策、生效 41），模拟应用后 85.67%→86.32%（-0.65pp），gate 停 MVP。近邻诊断（`tests/eval/single_pair/2026-11-28/`）显示 4 条单条对是 `MAX_CANDIDATES=850` 挤压所致，4867/4897 个单条组有合格近邻；设计上限 200 对全生效只降 4.15pp，10pp 需 460-572 次合并。
- 次项：`MEMORY_NEURON_ORPHAN_SWEEP` 需在 utility 宿主两处 env 注入点补登记。

## 2026-11-28 收尾决定

- 用户决定彻底移除分组治理，本计划 T4 的后续（完整版治理任务 5-7）不再执行：
  模块、提示词、日/周任务调用、`MEMORY_GOVERNANCE_APPLY`、评测/模拟/回滚/诊断脚本与宿主字段全部删除，
  分组只由写入侧 `episode_id` 决定；生产已应用的拆分不回滚，`episode_prev` 备份保留。
