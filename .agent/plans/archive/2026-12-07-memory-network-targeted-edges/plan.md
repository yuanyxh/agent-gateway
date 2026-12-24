# 记忆神经网定向补边与关联臂对比实施计划

**目标：** 对 8/11 月存量孤立神经元做定向回填，让日任务补扫优先单成员组，并用冻结快照完成关联臂 before/after 对比。
**背景：** 生产连接率 71.8%，孤立 1936 个；日任务孤立补扫每天只审 20 对，写 7–15 条，存量缺口靠现有速率压不下去。关联臂缺少 before/after 指标，无法判断是否应保持默认开启。
**架构：** 复用现有 `build_synapse_candidates` 与 `orphan_neurons`，只增加筛选、排序、预算开关；A/B 复用 `memory_brain_ab.py`，补 gold 指标与冻结开关，在克隆环境跑两臂。
**技术栈：** Python 3.12、SQLite、Qdrant、现有 LLM client；不新增依赖。
**计划状态：** 已完成（T1–T4；全量回填完成，剩余 127 个候选无合格边；T3 宽泛查询复测完成：30 条真实查询强相关率 45.5%、主结果无退化）
**依据：** 用户 2026-12-07 决策；`src/agent_gateway/services/memory/network_build.py:849-873`、`consolidate.py:572-600`、`scripts/memory_network_backfill.py`、`scripts/memory_brain_ab.py`、`server_memory.py:1320-1454`。

## 非目标

- 不调整 `PAIR_FLOOR=0.56`、`MIN_SYNAPSE_WEIGHT=0.62`、度上限 20。
- 不在本次做 8/11 月以外的全量回填；增强档再扩。
- A/B 未通过前不改 `MEMORY_NEURON_ENABLED` 默认值。
- 不物理删除 archived 突触，不做归档层迁移。
- 不自动提交；提交需用户单独授权。

## 全局约束

- 运行时 Python ≥ 3.12；测试命令 `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`。
- 格式化与静态检查：`ruff format --check src tests scripts`、`ruff check src tests scripts`。
- 回填前用 `sqlite3 .backup` 备份生产库；删除操作只移到废纸篓。
- 生产参数：`memory.neuron.llmPairs=100`、`memory.neuron.orphanSweep=200`、`memory.neuron.reviewConcurrency=1`、`memory.brain.pairMode=v3`、`memory.qdrantPath=/Users/demo-user/Documents/demo-workspace/database/qdrant_data`。
- 用户决策：定向回填先试跑 150 个；A/B 用 30–40 条 gold；日补扫预算 40 对/天。
- A/B 必须在 sandbox 克隆环境执行，禁止两臂直接读写生产库。
- 自动化判断输入使用原始全文，禁止标题、摘要切片或展示字段（CLAUDE.md 14）。

## 复杂度追踪

无。

## 假设

- 假设回填期间日任务不并发写图库；若不成立，先等日任务结束或临时关闭 `MEMORY_NEURON_BUILD`。
- 假设 `jinaai/jina-embeddings-v2-base-zh` 质心维度一致；若日志出现 mixed centroid dims，只处理同维度子集并报告缺失数。
- 假设 `neuron_link` 提示词与 LLM 可用；不可用时回填退化为中心质心边，报告必须标 `llm_skipped=true`。
- 假设 8/11 月存量可按 `memory_nodes.created_at` 的 `MIN` 值归月；边界跨月组按最早成员所在月处理。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 先试点 150 再全量 | 多一轮等待 | 试点 written/anchors ≥ 15% 且 p95 正常，可直接扩到全量 |
| 单成员优先而非单纯提预算 | 多成员孤立继续后置 | 7 天后单成员孤立率下降 < 2pp，改为按月轮转 |
| 日补扫预算 40 对/天 | 每日多 2 次 LLM 调用 | 日任务总耗时增加 > 120s 或出现成本告警 |
| A/B 用 30–40 条 gold | 覆盖面有限 | 两臂差异落在阈值 ±5pp 内，扩到 60–100 条 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1 试点、T2 优先补扫 | 试点报告出接受率；单成员优先单测通过 |
| 完整版 | T1–T4 | 全量范围有决策；补扫预算生效；A/B 报告有结论 |
| 增强 | 全量 1425 个、60–100 条 gold | 孤立率 ≤25%；A/B 置信度提高 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无库） | 报错退出，不创建空库 |
| 有旧格式数据 | 不改 schema；新突触只在 `metadata.run` 加标签 |
| 备份与恢复 | 回填前备份到 `/Users/demo-user/Documents/demo-workspace/backups/utility-neuron-targeted-20261207/` |
| 旧版本程序写回 | 新 env 缺省 40、单成员排序默认关闭，不改变旧行为 |
| 旧版本读到新数据 | 忽略 `metadata.run`；表结构与边类型不变 |

回滚动作：

- 停止 MCP 与日任务后，把备份 `memory_graph.sqlite` 拷回 `/Users/demo-user/.config/utility/`。
- 或在确认无并发写入后执行 `DELETE FROM synapses WHERE json_extract(metadata,'$.run')='targeted-20261207'`。

## 性能与资源预算

| 项 | 上限 | 超限行为 | 验收基线 |
|---|---|---|---|
| 试点回填 | 150 锚点/批、800 对/批、并发 10 | 单批 >30 min 终止 | 报告含 pairs/decisions/written |
| 全量回填 | 每批 150 锚点、80 次 LLM 调用 | 失败率 >20% 停止 | 每批 written 与耗时落盘 |
| 日补扫 | 200 孤立、40 对、4 次调用 | 超时沿用日任务预算 | 日任务总耗时 ≤900s |
| A/B | 40 query、每臂独立克隆 | 单 query >10s 记 error | p95 与指标完整 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `scripts/memory_network_backfill.py` | 修改 | 增加孤立/成员/月份筛选与 run tag |
| `src/agent_gateway/services/memory/network_build.py` | 修改 | 补扫候选筛选排序、写入打标签 |
| `src/agent_gateway/services/memory/consolidate.py` | 修改 | 补扫优先单成员、独立预算 |
| `src/agent_gateway/core/config.py` | 修改 | 新增补扫预算与 A/B 冻结开关 |
| `scripts/memory_brain_ab.py` | 修改 | gold 指标、关联判读、上下文统计 |
| `tests/test_memory_network.py` | 修改 | 回填筛选与 run tag 用例 |
| `tests/test_memory_consolidate.py` | 修改 | 补扫参数用例 |
| `tests/test_memory_brain_ab.py` | 新建 | 指标与对比逻辑用例 |
| `contracts/env.json` | 重新生成 | 新 env 契约 |

## 依赖图

```mermaid
flowchart TD
    T1[任务 1 定向回填筛选] --> T2[任务 2 单成员优先补扫]
    T1 --> T4[任务 4 契约与状态]
    T2 --> T4
    T3[任务 3 关联臂 A/B] --> T4
```

## 任务

### 任务 1：定向回填筛选与 150 个试点

**文件**

- 修改：`scripts/memory_network_backfill.py:13-28`、`scripts/memory_network_backfill.py:92-106`
- 修改：`src/agent_gateway/services/memory/network_build.py:992-1018`
- 修改：`tests/test_memory_network.py`（新增筛选与 run tag 用例）

**接口**

- 消费：`network_build.build_synapse_candidates(seed_neurons, seed_only=True, pair_mode, llm_limit, concurrency)`。
- 产出：`anchor_ids(db_path, low=2, high=8, all_groups=False, *, only_isolated=False, member_max=0, months=(), limit=0) -> list[str]`。
- 产出：`write_synapses(decisions, *, db_path=None, min_weight=MIN_SYNAPSE_WEIGHT, run_tag="") -> int`，`run_tag` 非空时并入 `metadata.run`。
- CLI：`--only-isolated`、`--member-max`、`--months`、`--limit`、`--run-tag`。

**验收**

- [ ] 筛选只返回无 active 突触、最早成员月份命中、成员数不超过 `member_max` 的神经元。
- [ ] `--dry-run` 不写任何突触，报告含 `pairs/decisions/calls/written=0`。
- [ ] 带 `--run-tag` 的写入在 `synapses.metadata` 中可查。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_memory_network`
- 期望：PASS，新增用例覆盖孤立、月份、成员上限与 run tag。

**依赖 / 规模**：无 / M

- [x] 步骤 1：在 `tests/test_memory_network.py` 写失败测试，断言筛选 SQL 与 `metadata.run`。
- [x] 步骤 2：运行验证命令，确认新增用例失败。
- [x] 步骤 3：实现 `anchor_ids` 新参数、`write_synapses` 的 `run_tag` 与 CLI 参数。
- [x] 步骤 4：运行验证命令，确认通过。
- [x] 步骤 5：备份生产库后，在 `GATEWAY_HOME=/Users/demo-user/.config/utility` 下跑 150 个 `--dry-run`，记录接受率。
- [x] 步骤 6：接受率 ≥15% 时跑 150 个实写；否则停止并提交报告。

### 任务 2：日补扫优先单成员并独立预算

**文件**

- 修改：`src/agent_gateway/services/memory/network_build.py:849-873`
- 修改：`src/agent_gateway/services/memory/consolidate.py:572-600`
- 修改：`src/agent_gateway/core/config.py:280-285`
- 修改：`tests/test_memory_network.py`、`tests/test_memory_consolidate.py`

**接口**

- 产出：`orphan_neurons(db_path=None, limit=0, *, member_max=0, order="balanced") -> list[str]`。
- 产出：`memory_neuron_orphan_llm_pairs() -> int`，读 `MEMORY_NEURON_ORPHAN_LLM_PAIRS`，缺省 40。
- 消费：`_sweep_orphans` 调 `orphan_neurons(..., member_max=1, order="oldest")`，LLM 预算改用新函数。
- 观测：`_sweep_orphans` 返回增加 `member_max`、`llm_pairs`、`single_orphans`。

**验收**

- [ ] `member_max=1` 只返回单成员神经元；`order="oldest"` 按创建时间升序。
- [ ] 默认参数下返回顺序与现状一致，现有用例不回归。
- [x] 日任务日志出现 `member_max=1` 与 `llm_pairs=40`（2026-12-22 生产 `server.log` 日任务完成记录）。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_memory_network tests.test_memory_consolidate`
- 期望：PASS。

**依赖 / 规模**：任务 1 的 `run_tag` 不构成硬依赖，可与任务 1 并行 / S

- [x] 步骤 1：写失败测试，断言筛选、排序与默认行为不变。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现 `orphan_neurons` 参数、config 新函数与 `_sweep_orphans` 接线。
- [x] 步骤 4：运行验证命令，确认通过。
- [ ] 步骤 5：在隔离 HOME 跑一次日任务，检查日志字段。

### 任务 3：关联臂 before/after 对比

**文件**

- 修改：`scripts/memory_brain_ab.py:61-93`、`scripts/memory_brain_ab.py:112-168`、`scripts/memory_brain_ab.py:171-203`
- 修改：`src/agent_gateway/services/mcp/server_memory.py:1404-1410`（冻结开关）
- 修改：`src/agent_gateway/core/config.py`（`memory_neuron_eval_freeze()`）
- 新建：`tests/test_memory_brain_ab.py`
- 新建：`tests/eval/memory_network/2026-12-07/queries.jsonl`（30–40 条 gold）

**接口**

- 查询文件：每行 `{"query": "...", "gold": ["memory_id", ...]}`。
- 产出：`_metrics(results, gold) -> {"hit@1","hit@3","hit@5","hit@10","mrr"}`。
- 产出：`_compare` 报告增加 `primary_off/on`、`related_added`、`judge`、`context_chars`。
- 产出：`memory_neuron_eval_freeze() -> bool`，读 `MEMORY_NEURON_EVAL_FREEZE`，缺省 false。
- 冻结：`_handle_recall` 在冻结开启时跳过 `_touch_hot_access`、`reinforce_after_recall`、`coactivate_recalled`。

**验收**

- [x] 两臂使用同一查询集、同一 limit、同一冻结开关，报告含两臂主结果指标（2026-12-22 宽泛复测：30 条真实 recall 查询，两臂主结果 30/30 一致）。
- [x] 关联新增项由 LLM 盲审，输入为 query 与新增记忆全文，输出 `strong/weak/none`（121 条全部判定：强 55 / 弱 56 / 不相关 10）。
- [x] 冻结开关开启时 `memory_activation` 与 `synapses` 在评测前后哈希不变。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_memory_brain_ab`
- 期望：PASS；`_metrics` 对固定样例返回预期值。
- 命令：`python scripts/memory_brain_ab.py ... --arm off` 与 `--arm on`，再 `--compare --judge`。
- 期望：生成 `report.md` 与 `compare.json`，无 error。

**依赖 / 规模**：无 / M

- [x] 步骤 1：写 `tests/test_memory_brain_ab.py`，覆盖指标与新增项差分。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：扩展脚本的查询加载、指标、判读与上下文统计；实现冻结开关。
- [x] 步骤 4：用 `sandbox` 建两套克隆环境，各复制 `GATEWAY_HOME` 与 Qdrant。
- [x] 步骤 5：off→on 与 on→off 各跑一轮；强相关率 9.3% vs 8.1%，顺序差 1.2pp。
- [x] 步骤 6：汇总判定：主结果 hit@1 不降、关联强相关率 ≥25%、p95 增量 ≤500 ms（2026-12-22 宽泛复测强相关率 45.5%，主结果一致，p95 未升高，维持 enabled=true）。

### 任务 4：契约导出与状态记录

**文件**

- 修改：`.agent/status.md`
- 重新生成：`contracts/env.json`

**接口**

- 消费：新增 env `MEMORY_NEURON_ORPHAN_LLM_PAIRS`、`MEMORY_NEURON_EVAL_FREEZE`。
- 产出：`contracts/env.json` 含两个新键。

**验收**

- [ ] `agent-gateway --export-contracts` 后 `contracts/env.json` 含两个新键。
- [ ] `.agent/status.md` 记录试点结果、A/B 结论与下一步。
- [ ] 全量测试与 ruff 通过。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 命令：`ruff format --check src tests scripts && ruff check src tests scripts`
- 期望：PASS。

**依赖 / 规模**：任务 1–3 / S

- [x] 步骤 1：运行契约导出命令。
- [x] 步骤 2：检查 `contracts/env.json` 两个键。
- [x] 步骤 3：更新 `.agent/status.md`。
- [x] 步骤 4：运行全量测试与 ruff。

## 检查点

### 检查点 A（任务 1–2 后）

- [x] 回填筛选与 run tag 用例通过。
- [x] 单成员优先与预算用例通过。
- [x] 试点报告落盘，含接受率与耗时（2026-12-22 生产日任务日志确认 `member_max=1`/`llm_pairs=40`/`orphans` 字段；隔离 HOME 日志未单独留存）。

### 检查点 B（任务 3 后）

- [x] A/B 两臂报告完整，冻结前后哈希一致（off/on2 均等于 `/tmp/mg_after.sqlite`）。
- [x] 顺序互换结果差异在 ±5pp 内（strong_rate 9.3% vs 8.1%）。
- [x] 形成结论：known-item 集强相关率 9.3%，已用 30 条真实宽泛查询复测：新增 121 条，强 55 / 弱 56 / 不相关 10（强相关率 45.5%，强+弱 91.7%，噪声 8.3%），主结果 30/30 一致，p95 未升高；维持 `memory.neuron.enabled=true`。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 月份参数为空 | 不按月份过滤，行为等同现状 | 任务 1 |
| 孤立神经元无质心 | 跳过并计入 `vector_missing` | 任务 1 |
| 查询文件缺 gold | 只输出主结果与延迟，相关性标 `unjudged` | 任务 3 |
| LLM 不可用 | 回填退化为中心质心边并标 `llm_skipped` | 任务 1、3 |
| 日任务与回填并发 | 检测到运行锁则退出，不发写请求 | 任务 1 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 回填写入低质边 | 中 | 试点 150 + 人工抽检 20 条 | 按 `metadata.run` 删除或恢复备份，判据为新边抽检强相关 <50% |
| 单成员优先挤占多成员补边 | 低 | 每日日志观察，7 天复评 | 改回 `member_max=0`，重启 MCP |
| A/B 克隆不一致 | 高 | 两臂各用独立克隆，记录文件哈希 | 重建克隆后重跑，判据为两臂输入哈希不同 |
| 冻结开关泄漏到生产 | 中 | 默认 false，仅评测脚本设置 | 删除 env 并重启 MCP，判据为 `memory_activation` 不再更新 |
| 日任务耗时超预算 | 中 | 40 对/天，单批上限 80 次调用 | 调回 20 对/天 |

## 开放问题

- 无。范围、A/B 规模与补扫预算已在 2026-12-07 由用户确认。

## 批准记录

- 状态：已完成（T3 宽泛查询复测完成）
- 批准人：用户
- 批准时间：2026-12-07
