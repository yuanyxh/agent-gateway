# 记忆系统

记忆系统为 Agent 提供跨会话的持久记忆：写入事实、按相关性检索、更新或作废旧内容、整理归档，并支持快照备份与恢复。开始前请确认服务已按[快速开始](../getting-started.md)启动，且嵌入模型可用。

## 记忆分层

| 层 | 存放内容 | 说明 |
| --- | --- | --- |
| 热层 | 原始记忆条目：事实正文、上下文、标签与处理标记 | 日常写入与召回的主层 |
| 冷层 | 整理后的知识、摘要与外部知识 | 由整理任务或冷层知识接口写入 |
| 归档层 | 从热层迁出的历史记忆 | 与热层同存储，可按 id 读取或整体回滚 |

热层与冷层使用同一嵌入模型；更换模型后需要重建向量索引，见[检索指南](retrieval.md)。

## Wiki 知识笔记

当前租户或 scope 的笔记根下以 `wiki/` 保存知识笔记，Markdown 页面是唯一事实来源；页面按来源、实体、概念、综合、报告与附件等固定子目录组织。派生编译缓存位于同一笔记根的 `.wiki-cache/claims.jsonl`，按 32 页一批编译并支持游标续跑，不作为手工编辑入口。

历史沉淀文章的出处仅依据笔记仓库的提交记录机械回填，不从正文词句推断可信度；查不到提交记录的条目标为来源不明并排除检索。新沉淀的页面携带源记忆 ID（`memory:<id>`）与上游明确状态，缺少源记忆 ID 或上游状态非有效时同样标为陈旧。

知识笔记提供四类操作：

- 混合检索：结合向量相似度、关键词全文、新鲜度与置信度排序，仅返回当前 scope 归属且状态有效、有出处与证据的页面。
- 按编号或相对路径读取页面，路径必须落在当前租户或 scope 的笔记根内。
- 窄范围修订：只允许更新状态、负责人、访问列表与综合说明，保留页面版本、内容哈希与用户原始正文。
- 质量检查：列出缺少出处、缺少证据或已标记为陈旧的条目，以及同一 claim 编号对应不同正文的冲突。

多企业多租户环境下，所有 wiki 目录、编译缓存与检索结果都按当前租户与 scope 解析，并校验真实路径未越出该根；跨租户或跨 scope 的访问会被拒绝并返回稳定原因码与追踪编号，不同租户之间不共享缓存或全局索引。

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
- 默认只返回当前有效记忆；`include_superseded` 与 `include_archived` 为真时包含被替代版本与已归档记忆，已删除记忆永不返回。
- 结果超出预算或条数时会被裁剪，并告知剩余条数与裁剪原因。结果状态与排序见[检索指南](retrieval.md)。
- 返回结果中的 id 是稳定的节点 id，冷层历史条目也可直接传给 `memory_get` 读取。
- `catch_up` 支持 `since_days`（默认 3）、`limit`（默认 50）、`offset`、`max_chars` 与 `include_superseded`，例如 `{"since_days": 7, "limit": 20}`。

  - `memory_get` 传 `{"node_id": "<memory-id>"}`。
  - `forget` 传 `{"memory_id": "<memory-id>", "layer": "hot"}`（冷层用 `point_id`）。
  - `set_memory_processed` 传 `{"memory_ids": ["<memory-id>"], "bit": 0, "value": 1}`。

## 生命周期与状态

记忆生命周期分为当前有效、被新版本替代、已归档与已删除四种。召回默认只返回当前有效记忆，可选包含被替代或已归档版本，已删除记忆永不返回。

生命周期状态可通过 REST 批量更新；`forget` 对热层即标记为已删除，对冷层按 `point_id` 删除：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/status \
  -H 'Content-Type: application/json' \
  -d '{"memory_ids":["8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01"],"status":"archived"}'
```

响应给出更新、失败与退休数量，并列出未成功的记忆 ID。被替代或删除的记忆会同步更新记忆图与锚点事实，见[记忆图](memory-graph.md)与[记忆锚点](memory-anchors.md)。

## 整理与归档

每日整理合并重复记忆并压缩摘要，每周整理执行矛盾复核与维护任务；可通过 `GET /api/memory/schedules` 查看状态，或手动触发：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/consolidation/run \
  -H 'Content-Type: application/json' \
  -d '{"job":"daily"}'
```

`job` 取 `daily`（默认）或 `weekly`；可传入预览参数只检查不落库（字段见 REST API 参考）；未配置 LLM 时模型步骤会被跳过。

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

通过 `/api/memory/snapshot/export` 与 `/api/memory/snapshot/restore` 触发导出与恢复，快照目录需位于租户根目录内；请求参数见 REST API 参考。

离线环境可使用 `memorySnapshot` 入口，无需启动服务：

```bash
python -m agent_gateway.services.memory.snapshot export --target-dir snapshots/memory/2026-01-15
python -m agent_gateway.services.memory.snapshot validate --source-dir snapshots/memory/2026-01-15
python -m agent_gateway.services.memory.snapshot restore --source-dir snapshots/memory/2026-01-15
```

校验会检查嵌入模型身份、维度与点数，失败不会覆盖现有数据。完整流程与错误处理见[运维指南](operations.md)。

数据库迁移与维护脚本通过统一备份入口在升级前创建带时间戳的快照。系统每天自动清理超过 5 天的程序创建备份，优先移入系统废纸篓（`~/.Trash`），不可用时退回数据目录下的 `.trash` 以便恢复；手工备份与活动数据库不受影响。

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
