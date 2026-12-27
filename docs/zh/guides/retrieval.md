# 检索

`recall` 背后是一套开箱即用的混合检索：把热层与冷层语义检索、词面兜底、笔记匹配、实体别名与关联扩散的结果融合、去重、重排后输出。本指南说明召回参数、调优入口、诊断与标定方法；开始前请确认记忆系统可用（见[记忆系统](memory.md)）。

## 混合检索如何工作

| 通路 | 数据来源 | 作用 |
| --- | --- | --- |
| 热层语义 | 热层记忆向量 | 按查询相似度检索活跃记忆 |
| 冷层语义 | 冷层知识向量 | 检索整理后的知识与摘要 |
| 词面兜底 | 活跃记忆原文 | 按关键词与中英文切分匹配，分数低于语义门槛，只做补位 |
| 实体别名 | 实体与别名表 | 查询命中别名时补充直接命中 |
| 笔记 | 配置的笔记目录 | 词面覆盖与语义补位 |
| 关联扩散 | 神经元与突触 | 从种子记忆沿突触多跳扩展关联上下文 |

本地重排默认启用；重排模型不可用或异常时自动降级为融合排序，不影响检索。词面兜底被重排判负时仍可保留并标记 `rerank_rescued`，此时整次状态为 `weak_match`。

## recall 参数与行为

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `keywords` | 必填 | 2 到 5 个关键词或短语，作为主查询 |
| `query` | 空 | 一句话语义补充，第二遍检索后与关键词结果合并 |
| `layers` | 热层与冷层 | 可限制为 `hot`、`cold` 或两者 |
| `include_archived` | false | 是否包含已归档记忆 |
| `include_superseded` | false | 是否包含被替代的历史版本；已删除记忆永不返回 |
| `limit` | 6 | 结果条数上限 |
| `max_chars` | 24000 | 返回 JSON 字符预算，`0` 表示不限制 |

响应要点：

- `status` 取值：`ok` 表示存在语义确认命中且无补位标记；`weak_match` 表示仅词面、关联或补位命中；`candidates_only` 与 `no_match`、`empty` 表示没有确认命中，响应会给出 `candidates` 或原因。
- `truncated`、`truncated_by`、`remaining` 与 `dropped` 说明结果是否被字符预算、条数或相关性裁剪以及剩余数量。
- `anchors` 注入匹配锚点的有界画像与 `anchors_relevance` 观测字段，见[记忆锚点](memory-anchors.md)。
- 过滤维度（`project`、`ticket`、`language`）移除不匹配项；加权维度（`subsystem`、`task`、`task_type`、`role`、`session_id`）只调整排序位置。

## 调优入口

### 同义词

查询同义词只来自用户配置，没有内置词表。键匹配查询中的原始词，值按空白拆分为扩展词。可在 `agent-gateway.yaml` 配置：

```yaml
server:
  mcp:
    synonyms:
      "发布 部署": "release deploy"
```

也可用环境变量 `MCP_SYNONYMS` 覆盖同名 JSON 对象，非法 JSON 会被忽略并记录错误日志。

### 排序信号

`memory.rankSignal.*` 为召回排序增加时间新鲜度、访问频率与质量分权重，默认均为 0 即不改变基线排序。启用前建议先用评测或标注集验证：

```yaml
memory:
  rankSignal:
    recency: 0.10
    access: 0.05
```

### 检索配置分组

| 配置组 | 作用 |
| --- | --- |
| `retrieval.pipeline.*` | 每臂条数、词形变体、字段加权、重排救援开关与停用词 |
| `retrieval.lexical.*` | 词面兜底开关、分数区间与区分度限制 |
| `retrieval.recall.*` | 门槛回退比例、笔记词面覆盖、笔记语义候选数与热度权重 |
| `retrieval.associative.*` | 关联臂跳衰减、访问上限、每神经元边数与分层惩罚 |
| `retrieval.mode` | 默认检索模式：`personal`、`authorized` 或 `global` |

每个信号有独立开关，省略的键保持基线值。完整键、默认值与环境变量见[配置参考](../configuration.md)与[配置契约](../../../contracts/config.json)。

## 诊断与标定

### 统计与诊断

查看近期检索观测统计与最近 trace 摘要：

```bash
curl -sS 'http://127.0.0.1:9001/api/retrieval/stats?limit=20'
```

响应包含 `stats`（`samples`、`by_status`、`by_tool`、`latency_p50`、`latency_p95`、`write_errors`）与已去除敏感字段的 `recent` 数组。

诊断单个查询在当前存储上的嵌入与召回情况：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/diagnose -H 'Content-Type: application/json' -d '{"query":"sample staging backup"}'
```

响应包含 `hot_ready`、`collection`、`points`、`embed_len`、`store_search`、`keyword`、`mem0_search` 与 `rows`。`floors_path` 给出服务实际读取的标定文件位置，`floors` 为当前生效的相关性门槛。

### 更换嵌入模型后的重建

更换 `EMBEDDER_MODEL` 或修改文档／查询前缀后，需要重建向量索引。先修改配置并重启服务，确认新模型可用，再调用重建接口并轮询状态：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/rebuild -H 'Content-Type: application/json' -d '{"target":"all"}'
curl -sS http://127.0.0.1:9001/api/retrieval/rebuild/status
```

`target` 取 `hot`、`cold` 或 `all`（默认），可选 `model` 覆盖默认模型；状态返回 `running`、`target`、`model`、`done`、`total`、`stage` 与 `error`。共享 Qdrant 模式下只重建当前租户集合。若启用了记忆神经网，还需按[记忆图](memory-graph.md)重算质心。

### 相关性标定

相关性分数分布随嵌入模型变化，每个模型（tag）有独立的相关性门槛，因此换模型后需要重新标定，否则会大量误拒或误收。标定结果保存在租户数据目录的 `retrieval_thresholds.json`，读取时即时生效，无需重启。模型首次使用且文件缺失时，后台任务会自动采样标定。

手动触发标定（只测量不写入时把 `write` 设为 false）：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/calibrate -H 'Content-Type: application/json' -d '{"write": true}'
```

基于标注集离线标定：

```bash
PYTHONPATH=src .venv/bin/python scripts/calibrate_thresholds.py \
  --gold gold.jsonl --endpoint http://127.0.0.1:9001/mcp --write
```

脚本另支持 `--limit`、`--tag`、`--out` 与 `--trace-dir`；不加 `--write` 时只输出测量结果。请使用与网关相同的 `GATEWAY_HOME`，否则写入的文件不会被服务读取；用诊断接口的 `floors_path` 确认位置。

## 限制与注意事项

- 没有内置同义词表；跨语言查询请用 `keywords` 或 `query` 直接表达。
- 词面兜底只做补位，纯词面命中的状态为 `weak_match`，不应视为语义确认。
- 重排失败会自动降级为融合排序；结果质量波动时可用诊断接口确认各通路是否正常。
- 重建、标定与诊断接口需要管理员或本地身份，并可能受限流；共享 Qdrant 模式只影响当前租户。
- 检索 trace 含查询文本，仅内部使用，对外只暴露去除受控字段后的统计与摘要；调整 `retrieval.*` 调优键应基于评测或标注集。

## 相关文档

- [记忆系统](memory.md)：写入、生命周期与快照。
- [记忆锚点](memory-anchors.md)：锚点注入与本地相关性。
- [记忆图](memory-graph.md)：神经网与关联臂数据来源。
- [MCP 工具参考](../reference/mcp-tools.md)、[REST 接口参考](../reference/rest-api.md)。
- [运维指南](operations.md)、[故障排查](../troubleshooting.md)。
