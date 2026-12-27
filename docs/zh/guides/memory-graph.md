# 记忆图与记忆神经网

记忆服务在 SQLite 中维护一张与向量库互补的关系图，记录记忆的版本链、episode 分组、矛盾、来源、事实边与突触；它让 `memory_graph` 能查关系、`memory_expand` 能做关联扩展，并为 `recall` 提供语义之外的补充。开始前请确认记忆系统可用（见[记忆系统](memory.md)）。

## 能做什么

| 能力 | 说明 |
| --- | --- |
| 关系查询 | 沿版本链、episode、来源、争议、提及、事实、突触或关联边查询 |
| 关联扩展 | 从一条记忆出发，沿神经网快速找到相关记忆与神经元 |
| 召回补充 | `recall` 在语义结果之外，经关联臂与吸引子补充上下文 |
| 事实与实体 | 支撑[记忆锚点](memory-anchors.md)的事实边、实体别名与归并记录 |

## 查询关系：memory_graph

`memory_graph` 从一个记忆 id 出发，按 `edge` 指定的边类型遍历：

```json
{"node_id": "8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01", "edge": "supersedes", "direction": "both", "limit": 20}
```

- `edge` 可选 `supersedes`（默认，版本链）、`episode`（同一事件）、`derived_from`（冷层知识来源，会遍历完整来源链）、`disputes`（争议）、`relates`、`mentions`、`fact`（事实边）、`synapse`（神经元邻接突触）与 `associative`（多跳关联扩展）。
- `direction` 取 `up`、`down` 或 `both`（默认）；`limit` 默认 50、最大 500。
- 响应包含 `found`、`root`、`nodes`、`edges`、`missing` 与 `truncated`；`associative` 额外返回 `activated`、`visited` 与 `no_neighbor`。

## 关联扩展：memory_expand

`memory_expand` 在已持有记忆 id、需要沿神经网快速扩散时使用；它只读内存中的神经元图，不执行 SQL、不调用嵌入模型或 LLM：

```json
{"node_id": "8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01", "hops": 2, "limit": 20, "budget": 500}
```

- `hops` 默认 2、最大 10；`limit` 默认 20；`budget` 为单次最多访问的神经元数，默认 500，超出时截断并返回 `budget_exhausted`。
- 响应包含 `node_id`、`neuron_id`、`found`、`neurons`（含 `activation` 与 `path`）与 `visited`；节点不在图中时 `found` 为 false。
- 与 `recall` 的关系：`recall` 自动经关联臂把相关记忆并入候选或弱命中，`memory_expand` 适合在召回之后手动展开某条记忆的邻域；关联结果不会绕过语义相关性门槛。

## 神经网如何工作

记忆按 `episode_id` 分组为神经元，神经元之间建立加权突触，形成可扩散、可重放、可衰减的记忆神经网：

| 阶段 | 做什么 |
| --- | --- |
| 建边 | 每日整理为神经元寻找相似邻居，结合稀疏相似度与可选 LLM 审阅生成突触；未配置 LLM 时保留确定性候选 |
| 召回扩散 | 召回命中种子后沿加权突触多跳传播，并用吸引子激活补充相关记忆；结果仍受等级与相关性约束 |
| 重放与衰减 | 夜间重放强化高重要性路径，可写入低权重推断边；长期未接受的推断边到期后归档，不再参与召回 |
| 分层清理 | 每周整理按强度把节点分为活跃、温、归档、回收四层，到期物理清理，并解绑弱连接、裁剪高连接度节点 |

主要开关与参数（完整键见[配置参考](../configuration.md)）：

| 默认值 | 配置键 | 说明 |
| --- | --- | --- |
| true | `memory.neuron.enabled` | 神经网总开关 |
| true | `memory.neuron.build` | 每日整理构建突触 |
| true | `memory.neuron.maintenance` | 每日维护与每周分层清理 |
| 3 | `memory.neuron.maxDepth` | 传播最大深度 |
| 5 | `memory.neuron.beam` | 传播束宽 |
| 0.15 | `memory.neuron.activationFloor` | 传播激活下限 |
| 180 | `memory.neuron.archiveDays` | 归档层清理等待天数 |
| 30 | `memory.neuron.trashDays` | 回收层清理等待天数 |
| v3 | `memory.brain.pairMode` | 突触配对模式 |
| 0.0 | `memory.brain.sparseFloor` | 稀疏相似度下限 |
| true | `memory.brain.attractor` | 吸引子激活开关 |
| true | `memory.brain.replay` | 夜间重放开关 |
| true | `memory.brain.buffer` | 激活缓冲开关 |
| true | `memory.brain.semantic` | 语义实体与别名开关 |

关闭神经网后，`memory_graph` 的图关系查询仍可用，关联扩散与神经网相关任务不再运行，`recall` 只返回语义与词面结果。

## 常用运维操作

### 更换嵌入模型后重算质心

神经元质心必须位于当前嵌入模型空间；维度或身份不匹配时构建突触会直接失败。更换 `EMBEDDER_MODEL` 后按以下步骤恢复：

1. 备份租户数据目录下的 `memory_graph.sqlite`，并确认新模型的向量索引已重建（见[检索指南](retrieval.md)）。
2. 先演练再执行质心重算，脚本会重新嵌入成员并写入新的模型身份：

```bash
PYTHONPATH=src .venv/bin/python scripts/memory_centroids.py \
  --db <tenant_root>/memory_graph.sqlite --dry-run --batch 64
PYTHONPATH=src .venv/bin/python scripts/memory_centroids.py \
  --db <tenant_root>/memory_graph.sqlite --batch 64
```

3. 如曾回填稀疏印迹，可按需重新生成，然后恢复定时整理：

```bash
PYTHONPATH=src .venv/bin/python scripts/memory_brain_backfill.py \
  --db <tenant_root>/memory_graph.sqlite --sparse --force
```

### 网络迁移与回滚

- `scripts/memory_network_migrate.py --db <path> --apply --reconcile`：创建或修复神经网结构并核对成员关系；省略 `--apply` 时为演练。
- `scripts/memory_network_rollback.py --db <path> --disable`：关闭神经网并备份配置；`--export-network <file>` 导出网络，`--drop-network --confirm` 才允许删除网络表。

### 审核推断边与实体合并

- `scripts/memory_brain_review.py --db <path> --list` 列出重放推断的低权重突触，`--accept <synapse_id>` 接受、`--reject <synapse_id>` 拒绝、`--expire-days N` 清理到期项。
- `scripts/review_entity_merges.py --db <path> list --limit 50` 查看低置信度实体归并候选，`approve <merge_id>`／`reject <merge_id>` 审批，操作前会生成备份。

## 限制与注意事项

- 神经元质心必须属于当前嵌入模型；换模型后先重算质心，再按需回填稀疏编码与重建向量索引；切回旧模型时同样需要重复这些步骤。
- 神经网构建与重放依赖 LLM 配置；未配置时只保留确定性步骤，重放跳过。
- 推断边长期未审阅会被归档，不参与召回；需要保留时人工接受或等待重放再次强化。
- `memory_expand` 仅读内存图，预算耗尽时截断并标记 `budget_exhausted`，不保证覆盖全图。
- 图查询受当前范围与权限过滤，不跨范围返回节点或神经元。

## 相关文档

- [记忆系统](memory.md)：写入、生命周期、归档与快照。
- [记忆锚点](memory-anchors.md)：事实判定、实体别名与画像。
- [检索指南](retrieval.md)：关联臂与召回管线。
- [MCP 工具参考](../reference/mcp-tools.md)、[运维指南](operations.md)、[故障排查](../troubleshooting.md)。
