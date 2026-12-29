# 记忆锚点与画像

记忆锚点把有长期证据的实体或自我描述沉淀为可查询的画像；画像中的强锚点事实会在召回时随结果注入。开始前请确认记忆系统可用（见[记忆系统](memory.md)），示例均为合成数据。

## 什么是锚点

- 锚点是带名称、别名与强锚点事实的实体，例如长期人物、偏好对象、长期项目或自我描述。
- 系统为每个用户维护一个隐式自我锚点：任意语言的第一人称自指都会归一为规范名 `self`，原语种表达保存为别名；默认不在 `anchor_list` 中显示。
- 只有经过判定与复核的强锚点事实进入画像、`anchor_list` 与召回注入；未判定事实不计入展示，但保留给普通召回与矛盾处理。
- 锚点可按实体 id、规范名或别名解析，精确别名匹配优先；开启模糊匹配后，同嵌入模型的向量可参与近似匹配。

## 查看锚点

`anchor_list` 列出或搜索活跃锚点，返回事实计数与摘要预览：

```json
{"query": "Sample", "limit": 10, "include_implicit": false}
```

`anchor_get` 读取单个锚点的全部强锚点事实、支撑记忆、相关画像与缓存摘要：

```json
{"anchor": "Sample Project", "refresh": false}
```

- `refresh` 为真时异步刷新摘要并立即返回当前缓存，并在响应中说明刷新是否已入队。
- 相关锚点画像最多扩展 3 跳且仅经活跃锚点；结果被截断时会提示是否还有更多相关内容。
- 摘要结果包含分段内容与是否过期、是否生成中的状态；找不到锚点时返回明确提示。
- `recall` 命中锚点时，响应附带受字符预算约束的画像与相关性信息，相关性计算完全在本地完成，不调用 LLM。

## 锚点如何形成

开启自动晋升后，实体满足以下条件会成为活跃非隐式锚点：

- 提及次数不少于 `memory.anchors.minMentions`；
- 事实连接数不少于 `memory.anchors.minFactDegree`，或重要性不低于 `memory.anchors.minImportance`；
- 活跃非隐式锚点总数未超过 `memory.anchors.autoMax`。

隐式锚点与受保护锚点不会因上限被降级。已判定为否的事实不参与晋升。

锚点判定（是否值得成为锚点）判断的是“来源是否直接陈述主体自身、可跨情境保持的画像属性”，与类别或关键词无关：

- 应为直接、稳定、关于主体的陈述。示例：`用户长期居住在上海。`
- 不应是一次性情境、任务要求或外部环境记录。示例：`这次发布前需要先备份数据库。`

初次判定为真的事实还要经过独立复核；缺少来源、理由为空或复核不可用时保持未判定。未判定事实由后台任务自动分批重判，不必手动运行脚本；失败的事实保持未判定并在退避后重试。

## 摘要与刷新

画像摘要按事实变化增量重算并缓存。锚点写入、重判、晋升、合并以及访问时发现摘要缺失或过期，都会异步触发刷新；失败时保留旧摘要并退避重试。

查看只读的刷新队列与缓存状态：

```bash
curl -sS http://127.0.0.1:9001/api/memory/anchor-summaries
```

接口返回刷新队列与缓存的只读统计，包括排队、执行中、已完成、失败、去重跳过与丢弃数量以及缓存数据库占用情况。手动预热或重建摘要：

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_anchor_summaries.py \
  --db <租户根目录>/memory_graph.sqlite --status
PYTHONPATH=src .venv/bin/python scripts/backfill_anchor_summaries.py \
  --db <租户根目录>/memory_graph.sqlite --apply --limit 20
```

该脚本默认只读演练，`--apply` 会先生成备份；另支持 `--force`、`--cursor` 与 `--anchor`。

## 常用配置

| 默认值 | 配置键 | 说明 |
| --- | --- | --- |
| true | `memory.anchors.enabled` | 锚点总开关 |
| true | `memory.anchors.autoPromote` | 自动晋升开关 |
| 3 | `memory.anchors.minMentions` | 自动晋升所需提及次数 |
| 2 | `memory.anchors.minFactDegree` | 自动晋升所需事实连接数 |
| 7 | `memory.anchors.minImportance` | 自动晋升所需重要性 |
| 200 | `memory.anchors.autoMax` | 活跃非隐式锚点上限 |
| true | `memory.anchors.fuzzyMatch` | 是否启用向量模糊匹配 |
| 0.55 | `memory.anchors.fuzzyFloor` | 模糊匹配余弦下限 |
| 3 | `memory.anchors.recall.maxAnchors` | 召回注入的锚点数上限 |
| 3 | `memory.anchors.recall.maxRelated` | 相关锚点数上限 |
| 2000 | `memory.anchors.recall.maxChars` | 召回注入画像字符预算 |
| 8 | `memory.anchors.recall.maxFacts` | 召回注入事实数上限（1 到 20） |
| 0.35 | `memory.anchors.relevance.lexicalWeight` | 词面权重（`0` 关闭）；同类键 `vectorWeight`、`profileWeight`、`coreBoost` |
| `[]` | `memory.anchors.relevance.coreSlots` | 核心 slot 列表；默认不启用核心加权与直通 |
| 3 | `memory.anchors.relevance.coreDirectLimit` | 核心 slot 直通上限（`0` 关闭） |
| 20 | `memory.anchors.relevance.maxCandidates` | 粗排候选池上限 |
| 0.0 | `retrieval.rerank.minScore` | 重排 logit 判定门槛 |

锚点事实相关性先按词面、向量与画像先验加权，可选的 `coreSlots` 事实参与核心加权与直通，再交给可选的本地重排器；各信号权重可单独置 `0` 关闭，默认不启用核心 slot。调整排序参数前应在同一评测集对比首位命中率与返回上下文字数。

完整键与默认值见[配置参考](../configuration.md)与[配置契约](../../../contracts/config.json)。

## 维护脚本

以下脚本使用项目虚拟环境与相同的 `GATEWAY_HOME`／租户环境；写入前会先生成备份，建议先加 `--dry-run` 确认数量。

| 脚本 | 用途与典型参数 |
| --- | --- |
| `scripts/backfill_memory_anchors.py` | 回填别名、默认自我锚点、晋升与嵌入：`--db <path> --dry-run` 或 `--limit 0 --batch 500` |
| `scripts/backfill_memory_facts.py` | 批量重判锚点判定：`--db <path> --rejudge-anchors --dry-run`，续跑用 `--limit`、`--cursor` |
| `scripts/reconcile_memory_facts.py` | 对账退休记忆、争议与活跃事实：`--db <path> --dry-run --limit 200` |
| `scripts/backfill_fact_embeddings.py` | 预热或重建事实向量：`--db <path> --apply --batch-size 64` |
| `scripts/migrate_memory_self.py` | 合并分裂的自我锚点与别名：`--db <path> --dry-run --user-id demo-user` |

## 限制与注意事项

- 锚点相关性选择与模糊匹配完全本地执行，不调用 LLM；日志不记录查询或事实正文。
- 未判定事实不展示在画像、`anchor_list` 与召回注入中，但参与普通召回与事实冲突处理。
- 自动重判按轮次与退避运行；历史数据量大时可等待多轮或使用手动脚本。
- 更换嵌入模型后事实向量会按新模型懒回填，神经网质心需按[记忆图](memory-graph.md)重算。
- 摘要只是缓存，失败不影响锚点查询与召回；刷新队列满时会丢弃新任务。

## 相关文档

- [记忆系统](memory.md)：写入、生命周期、归档与快照。
- [记忆图](memory-graph.md)：事实边、实体合并与神经网。
- [检索指南](retrieval.md)：召回管线与锚点注入。
- [MCP 工具参考](../reference/mcp-tools.md)、[REST 接口参考](../reference/rest-api.md)。
- [运维指南](operations.md)与[故障排查](../troubleshooting.md)。
