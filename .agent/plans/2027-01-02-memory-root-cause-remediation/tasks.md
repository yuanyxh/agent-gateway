# 任务清单

详见同目录 `plan.md`。所有写操作须单独取得用户授权。

- [x] T1 notes git 提交链与 AGGREGATE_JSON 闭环（依赖：无，规模：M）
- [x] T2 冷层 1971 条 source_file 路径回填（依赖：T1，规模：M）
- [x] T3 anchors 3 条 384 维重算与维度断言（依赖：T2，规模：S）

## 检查点 A（T1–T3）

- [x] notes 迁移链已提交（`dd14108`、`11ad62e`），`.wiki-cache/` 忽略生效；提交后日维护运行产生 4 个 wiki 运行时更新未提交
- [x] 冷层 `alive_source=1868`、`total=1971`、`stale=849`
- [x] anchors 仅 3072B jina 265 条，3 条 `merged_into` 未变

- [x] T4 compress_clusters 线程化与维护预算可执行（依赖：T3，规模：L）
- [x] T5 看门狗容错与 IPC 健康探针解耦（依赖：T4，规模：M）

## 检查点 B（T4–T5）

- [x] 一个完整日维护周期 `status=ok`、无 `budget_exceeded`
- [x] 看门狗误杀与 `ipc request timed out: tool.recall` 归零（1.3.120 部署后 trace 0 命中）

- [x] T6 神经元分组 scope 与分页恢复（依赖：T5，规模：M）
- [x] T7 孤立神经元补边与小分量桥接（依赖：T6，规模：M）
- [x] T8 fact 嵌入增量维护（依赖：T7，规模：S）

## 检查点 C（T6–T8）

- [x] 12-25 后出现新 `neurons.created_at`，无 `personal:<user_id>:ep_*` 重复前缀
- [x] 孤立神经元 ≤100，eligible fact 嵌入 100%（历史核验；本轮生产日维护已跑 `orphan_sweep`/`bridge_write`，未重算孤立率）

- [x] T9 关联臂细分埋点与固定 fixture A/B（依赖：T8，规模：S）
- [x] T10 一致性限流与关联路径裁剪（依赖：T9，规模：L）

## 检查点 D（T9–T10）

- [x] 21 条固定查询串行复测 associated p50 ≤1s（681.28 ms）；gold 集 Recall@5 A/B 未取得可比基线，见 `evidence/vm-e2e.md`
- [x] 全门禁 rc=0，中英文档与契约同步

- [ ] T11 独立 maintenance-worker 进程隔离（依赖：T10，规模：L，可选增强；1.3.120 部署后无看门狗误杀，按计划触发条件未启用）
