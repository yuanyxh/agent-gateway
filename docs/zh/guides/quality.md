# 内容质量评分

质量评分给一段原始正文打 0 到 100 分：`rules` 引擎先做结构与正文硬门槛检查，`llm` 引擎按画像维度评分，最终分数由程序计算。接口位于 `gateway-edge` 的 `/api/quality/*`，适合宿主或工作流判断文章与摘要内容质量。

## 调用接口

单条评分：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/quality/score \
  -H 'Content-Type: application/json' -d '{
    "title": "Example article", "source": "internal", "profile": "default",
    "reason_language": "en", "filter_types": ["tutorial"],
    "text": "This article explains the mechanism, cites measurements, and ends with a usable checklist."
  }'
```

成功时返回 0 到 100 的最终分数、各维度得分与权重、理由与扣分说明、提示信号、内容形态与分类、门槛与类型核验结果、所用引擎与降级/缓存/截断标记、原始字符数、耗时与追踪 ID（响应头同时带 `X-Trace-Id`）。失败时通常仍返回 HTTP 200，并给出可读错误原因。

请求中必须提供原始正文（不要先剥离代码块、链接或段落）；标题、来源、画像、理由语言、字符上限、超时与自定义类型标签均可选，公开字段见 [REST API 参考](../reference/rest-api.md)。

批量评分：`POST /api/quality/score_batch` 最多接受 50 条，截断后总字符数不超过 600000，超限整批拒绝；可设置单批超时与并发数。统计接口 `GET /api/quality/stats?days=7`（1 到 90 天）返回当前租户与可读范围的总数、成功/失败/缓存/降级计数、平均分与分数区间、耗时、失败类别、按画像与维度的统计。

## 评分规则概览

- `rules` 引擎先检查短文本、参考页与正文过少三类硬门槛，命中任一项直接返回 0 分并短路，不调用 LLM；链接过多与行重复会作为提示信号传给 LLM。
- `llm` 引擎通过指定提示词（缺省 `quality_score`）按画像维度打分，模型必须给出各维度得分、理由与扣分说明，并为门槛与类型命中提供逐字引文。门槛与类型命中必须附正文逐字引文并通过核验，否则该门槛不成立或按响应非法重试。
- 分数由程序按维度加权计算，不采用模型直接给出的总分：非 `article` 形态受 `nonArticleCap` 封顶；通过核验的门槛少于 3 项时受 `gateDeficientCap` 封顶；少于 4 项会额外给出提示信号。
- 内容形态缺省按 `article`，未知分类与形态回退 `other`；自定义类型标签完全由请求定义，命中标签需有正文引文才计为有效。
- 输入超过字符上限会被截断并标记截断，截断标记进入信号与缓存键，模型也被要求不得因截断扣分；需要完整评估时提高上限或拆分文本。
- 管线顺序由 `quality.pipeline` 决定（缺省 `["rules", "llm"]`），画像可用 `engines` 覆盖；引擎失败或短路时停止后续引擎，最终分数取最后一个成功引擎的结果。缓存键包含画像、提示词指纹、模型、维度、引擎、截断标记、理由语言、标题、来源、类型标签与正文。

## 配置

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `quality.enabled` | `true` | 是否启用评分；环境变量 `QUALITY_ENABLED` |
| `quality.pipeline` | `["rules", "llm"]` | 默认引擎管线；`QUALITY_PIPELINE`（逗号分隔） |
| `quality.profiles` | `{}` | 自定义画像对象，缺省只构建 `default`；`QUALITY_PROFILES`（JSON） |
| `quality.dbPath` | 空 | 缓存与统计 SQLite 路径，空时取 `<GATEWAY_CACHE>/quality.sqlite`；`QUALITY_DB_PATH` |
| `quality.llm.timeout` | `60` | 单次 LLM 超时秒数；`QUALITY_LLM_TIMEOUT` |
| `quality.llm.maxTokens` | `1024` | 最大输出 token；`QUALITY_LLM_MAX_TOKENS` |
| `quality.llm.concurrency` | `4` | LLM 并发槽位；`QUALITY_LLM_CONCURRENCY` |
| `quality.llm.maxAttempts` | `2` | 单条最大尝试次数；`QUALITY_LLM_MAX_ATTEMPTS` |
| `quality.llm.circuitThreshold` | `5` | 熔断连续失败次数；`QUALITY_LLM_CIRCUIT_THRESHOLD` |
| `quality.llm.circuitCooldown` | `30` | 熔断冷却秒数；`QUALITY_LLM_CIRCUIT_COOLDOWN` |
| `quality.rules.minChars` | `200` | 最短正文长度；`QUALITY_RULES_MIN_CHARS` |
| `quality.rules.minProseChars` | `400` | 最少正文有效字符 |
| `quality.rules.minProseRatio` | `0.3` | 正文占比下限 |
| `quality.rules.referenceRatio` | `0.45` | 参考资料占比条件 |
| `quality.rules.referenceProseCeiling` | `0.3` | 参考类判定的正文占比上限 |
| `quality.rules.nonArticleCap` | `45` | 非 `article` 形态封顶分 |
| `quality.rules.gateDeficientCap` | `55` | 通过核验门槛不足时的封顶分 |
| `quality.rules.linkHeavyRatio` | `0.5` | 链接占比提示信号条件 |
| `quality.rules.lowVarietyMinLines` | `5` | 行多样性最少行数 |
| `quality.rules.lowVarietyRatio` | `0.5` | 行多样性比例条件 |
| `quality.cache.enabled` | `true` | 是否启用缓存；`QUALITY_CACHE_ENABLED` |
| `quality.cache.ttlDays` | `30` | 缓存保留天数；`QUALITY_CACHE_TTL_DAYS` |
| `quality.cache.maxEntries` | `20000` | 缓存最大条目数；`QUALITY_CACHE_MAX_ENTRIES` |
| `quality.observe.statsRetentionDays` | `30` | 统计事件保留天数；`QUALITY_STATS_RETENTION_DAYS` |

完整默认值与约束见[配置参考](../configuration.md)。默认画像使用提示词 `quality_score` 与五个维度：

| 维度 | 权重 | 说明 |
| --- | --- | --- |
| `depth` | 25% | 技术深度与实现细节 |
| `originality` | 20% | 独立见解与分析 |
| `evidence` | 20% | 具体事实、数据、示例或代码 |
| `density` | 20% | 无注水的内容密度 |
| `actionability` | 15% | 可执行的方法或结论 |

自定义画像示例：

```yaml
quality:
  profiles:
    explainer:
      prompt: quality_score
      maxChars: 8000
      dimensions:
        - {name: clarity, weight: 0.4, description: Clear structure and plain language}
        - {name: evidence, weight: 0.3, description: Concrete facts and examples}
        - {name: actionability, weight: 0.3, description: Practical takeaways}
```

画像名与维度名使用小写字母、数字与下划线且以字母开头；权重为非负数且总和大于 0；无效画像会被跳过并记录告警，不影响 `default`。

需要自定义引擎时，按代码中的评分引擎协议实现并登记，再把引擎名加入 `quality.pipeline` 或画像的 `engines` 即可启用。

## 限制与注意事项

- 评分失败通常仍返回 HTTP 200 并说明原因；触发限流返回 429 与重试等待时间。
- `llm` 引擎按最大尝试次数重试；每个画像独立熔断，连续失败达到阈值后暂停一段时间再恢复。
- 响应非法告警只记录原因与尝试次数，不记录正文或模型原始响应。
- 健康检查会报告评分启用状态、画像数量、LLM 配置、缓存、存储与熔断状态。
- 常见失败包括评分未启用、正文或批量条目为空、画像不存在、批量超出条数或字符上限、没有可用引擎、LLM 未配置或超时、输出被截断、响应校验失败、熔断中、超时耗尽与内部异常；响应中的可读错误会说明具体原因。

## 相关文档

- [定时维护与摘要](scheduler-and-summarize.md)
- [多租户与鉴权](multi-tenant.md)
- [Agent Mesh](mesh.md)
- [REST API 参考](../reference/rest-api.md)
- [配置参考](../configuration.md)
- [故障排查](../troubleshooting.md)
