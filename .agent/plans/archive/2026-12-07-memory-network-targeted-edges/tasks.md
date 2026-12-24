# 记忆神经网定向补边与关联臂对比任务清单

- [x] T1 定向回填筛选与 150 个试点（依赖：无，规模：M）
- [x] T1b 全量回填 8/11 月单成员孤立（1121 锚点、1946 边，剩余 127 个无合格边）
- [x] T2 日补扫优先单成员并独立预算（依赖：无，规模：S）
- [x] T3 关联臂 before/after 对比（依赖：无，规模：M；两向顺序各跑一轮）
- [x] T4 契约导出与状态记录（依赖：T1-T3，规模：S）

## 检查点 A（T1-T2）

- [x] 回填筛选、run tag、单成员优先与预算用例全部通过
- [x] 试点报告落盘，含 anchors/pairs/decisions/written/elapsed
- [x] 生产日任务日志出现 `single_orphans=200`、`member_max=1` 与 `llm_pairs=40`（2026-12-07 20:40 完成，written=38、calls=4）

## 检查点 B（T3）

- [x] 两臂使用独立克隆，冻结开关前后图库哈希一致
- [x] 报告含主结果 hit@1/hit@3/hit@5/hit@10/MRR 与关联强相关率
- [x] 顺序互换差异在 ±5pp 内（9.3% vs 8.1%）

## 检查点 C（T4）

- [x] `contracts/env.json` 含 `MEMORY_NEURON_ORPHAN_LLM_PAIRS` 与 `MEMORY_NEURON_EVAL_FREEZE`
- [x] 全量测试与 ruff 通过
- [x] `.agent/status.md` 已更新
- [x] utility 宿主配置、env 契约与文档同步（`orphanLlmPairs`），swift build 与 85 例通过
