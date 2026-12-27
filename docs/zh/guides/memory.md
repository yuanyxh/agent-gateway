# 记忆系统

记忆系统为 Agent 提供跨会话的持久记忆：写入事实、按相关性检索、更新或作废旧内容、整理归档，并支持快照备份与恢复。开始前请确认服务已按[快速开始](../getting-started.md)启动，且嵌入模型可用。

## 记忆分层

| 层 | 存放内容 | 说明 |
| --- | --- | --- |
| 热层 | 原始记忆条目：事实正文、上下文、标签与处理标记 | 日常写入与召回的主层 |
| 冷层 | 整理后的知识、摘要与外部知识 | 由整理任务或冷层知识接口写入 |
| 归档层 | 从热层迁出的历史记忆 | 与热层同存储，可按 id 读取或整体回滚 |

热层与冷层使用同一嵌入模型；更换模型后需要重建向量索引，见[检索指南](retrieval.md)。

## 写入与检索

| 工具 | 用途 |
| --- | --- |
| `remember` / `remember_batch` | 写入一条或一批事实，可携带上下文、标签、重要性与替代关系 |
| `recall` | 分层检索热层、冷层与关联项，返回确认命中、候选与锚点画像 |
| `memory_get` | 按节点 id 读取完整正文与生命周期状态，支持归档与冷层条目 |
| `catch_up` | 分页拉取最近若干天写入的记忆 |
| `forget` / `set_memory_processed` | 作废记忆 / 更新处理位 |

`remember` 参数示例：

```json
{"content": "The sample project runs release checks before tagging a version.", "context": "Confirmed while reviewing the release checklist.", "importance": 6, "tags": ["release", "process"], "episode_id": "ep-2026-01-release"}
```

- `content` 只写事实本身，一条记忆只陈述一个事实；背景、触发场景与适用范围放进 `context`。
- `importance` 取 1 到 10，默认 5；`tags` 用于筛选分类；`supersedes` 传旧记忆 id，新记忆生效且旧记忆标记为被替代，不会删除。
- `visibility` 取 `all`、`agent-specific` 或 `user-only`；取 `agent-specific` 时必须提供非 `unknown` 的 `agent_id`。
- `episode_id` 把同组记忆关联起来，召回时作为上下文一起返回；`project`、`task`、`ticket` 等维度用于过滤或排序。
- `remember_batch` 接收同样结构的 `memories` 数组，顶层 `episode_id`、`project` 等应用到未单独设置这些字段的条目。

`recall` 参数示例：

```json
{"keywords": ["release", "checklist"], "query": "Which checks run before tagging a release?", "limit": 5, "layers": ["hot", "cold"]}
```

- `keywords` 是主查询，`query` 是一句话语义补充，两路结果合并后去重排序。
- 默认只返回 `active` 记忆；`include_superseded` 与 `include_archived` 为真时包含被替代版本与已归档记忆，已删除记忆永不返回。
- `truncated` 与 `remaining` 表示结果是否被预算或条数裁剪以及剩余条数；`truncated_by` 给出原因。结果状态与排序见[检索指南](retrieval.md)。
- `catch_up` 支持 `since_days`（默认 3）、`limit`（默认 50）、`offset`、`max_chars` 与 `include_superseded`，例如 `{"since_days": 7, "limit": 20}`；`memory_get` 传 `{"node_id": "<memory-id>"}`；`forget` 传 `{"memory_id": "<memory-id>", "layer": "hot"}`（冷层用 `point_id`）；`set_memory_processed` 传 `{"memory_ids": ["<memory-id>"], "bit": 0, "value": 1}`。

## 生命周期与状态

| 状态 | 含义 | 召回可见性 |
| --- | --- | --- |
| `active` | 当前有效记忆 | 默认返回 |
| `superseded` | 被新版本替代 | 仅 `include_superseded` 为真时返回 |
| `archived` | 已归档 | 仅 `include_archived` 为真时返回 |
| `deleted` | 已删除 | 永不返回 |

状态可通过 REST 批量更新；`forget` 对热层即标记 `deleted`，对冷层按 `point_id` 删除：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/status \
  -H 'Content-Type: application/json' \
  -d '{"memory_ids":["8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01"],"status":"archived"}'
```

响应返回 `updated`、`failed`、`retired` 与 `failed_ids`。被替代或删除的记忆会同步更新记忆图与锚点事实，见[记忆图](memory-graph.md)与[记忆锚点](memory-anchors.md)。

## 整理与归档

每日整理合并重复记忆并压缩摘要，每周整理执行矛盾复核与维护任务；可通过 `GET /api/memory/schedules` 查看状态，或手动触发：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/consolidation/run \
  -H 'Content-Type: application/json' \
  -d '{"job":"daily","dry_run":true}'
```

`job` 取 `daily`（默认）或 `weekly`；`dry_run` 只预览不落库；未配置 LLM 时模型步骤会被跳过。

超过保留天数的热层记忆由定时任务迁入归档层，策略固定为复制、校验、删除，无配置开关。查看状态或手动执行：

```bash
curl -sS http://127.0.0.1:9001/api/memories/archive
curl -sS -X POST http://127.0.0.1:9001/api/memories/archive \
  -H 'Content-Type: application/json' -d '{"action":"run"}'
```

`action` 取 `run` 迁出或 `rollback` 把归档条目搬回热层。已归档记忆可用 `memory_get` 读取；恢复为 `active` 时连同向量搬回热层并校验。

记忆元数据中的 `processed` 位图供上游流程记录处理进度，支持位 0 到 7，操作幂等：

| 位 | 掩码 | 含义 |
| --- | --- | --- |
| 0 | 1 | 已摘要 |
| 1 | 2 | 已退休 |

使用 `set_memory_processed` 或 `POST /api/memories/processed` 设置，请求体为 `memory_ids`、`bit`、`value`。

## 快照与备份

快照把热层与冷层向量数据导出为带校验与游标的分片目录，可在迁移或升级前备份、恢复：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/export -H 'Content-Type: application/json' -d '{"target_dir":"snapshots/memory/2026-01-15"}'
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/restore -H 'Content-Type: application/json' -d '{"source_dir":"snapshots/memory/2026-01-15"}'
```

离线环境可使用 `memorySnapshot` 入口，无需启动服务：

```bash
python -m agent_gateway.services.memory.snapshot export snapshots/memory/2026-01-15
python -m agent_gateway.services.memory.snapshot validate snapshots/memory/2026-01-15
python -m agent_gateway.services.memory.snapshot restore snapshots/memory/2026-01-15
```

校验会检查嵌入模型身份、维度与点数，失败不会覆盖现有数据。完整流程与错误处理见[运维指南](operations.md)。

## 常用配置

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `memory.qdrantPath` | `<GATEWAY_HOME>/data/qdrant` | 本地向量存储目录，环境变量 `QDRANT_PATH` |
| `memory.archive.days` | 90 | 超过该天数的热层记忆进入归档候选 |
| `memory.maxContentChars` | 不限制 | 单条记忆内容长度上限 |
| `memory.protectImportance` | 不限制 | 重要性达到该值跳过自动矛盾检查 |

完整键、环境变量与默认值见[配置参考](../configuration.md)与[配置契约](../../../contracts/config.json)。

## 限制与注意事项

- 写入按事实粒度设计，一条记忆只陈述一个事实；混入多个事实会降低去重、矛盾检查与召回质量。
- 删除不可恢复；需要保留历史时优先使用 `supersedes` 或归档。`visibility=agent-specific` 的记忆必须携带非 `unknown` 的 `agent_id` 才能被检索到。
- 归档、整理与摘要等定时任务依赖后台服务运行，可在 `/api/memory/schedules` 观察状态。

## 相关文档

- [记忆锚点](memory-anchors.md)：实体画像、事实判定与锚点摘要。
- [记忆图](memory-graph.md)：版本链、episode、事实边与记忆神经网。
- [检索指南](retrieval.md)：混合检索、调优、诊断与标定。
- [MCP 工具参考](../reference/mcp-tools.md)、[REST 接口参考](../reference/rest-api.md)、[故障排查](../troubleshooting.md)。
