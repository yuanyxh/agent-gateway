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

```json
{
  "ok": true, "score": 72.5,
  "dimensions": [{"name": "depth", "score": 74, "weight": 0.25}],
  "reasons": ["Concrete implementation details"],
  "deduction": "Originality is weaker than the evidence section.",
  "signals": ["gate_incomplete"], "category": "text", "kind": "article", "form": "article",
  "gates": {"analysis": true, "mechanism": true, "evidence": true, "value": false},
  "types": ["tutorial"], "engine": "llm", "degraded": false, "truncated": false,
  "cached": false, "error_code": "", "chars": 104, "elapsed_ms": 412,
  "trace_id": "rt_20260101_000001_ab12cd"
}
```

请求字段：`text` 必填且必须是原始正文（不要先剥离代码块、链接或段落）；可选 `title`、`source`、`profile`（缺省 `default`）、`reason_language`、`max_chars`（500 到 60000，缺省使用画像值）、`timeout` 与 `filter_types`（请求自定义类型标签列表）。

批量评分：`POST /api/quality/score_batch`，请求字段 `items`（每项可含 `id`、`text`、`title`、`source`、`truncated`）、`profile`、`reason_language`、`max_chars`、`timeout`（10 到 900 秒，缺省 180）、`concurrency`（1 到 16）与共享的 `filter_types`。限制：最多 50 条、截断后总字符数不超过 600000，超限整批拒绝。响应包含 `results` 与 `stats`（`total`、`ok`、`failed`、`cached`、`degraded`、`elapsed_ms`）。

统计：`GET /api/quality/stats?days=7`（1 到 90 天），返回 `total`、`ok`、`failed`、`cached`、`degraded`、`avg_score`、`score_buckets`、`latency_ms`、`error_codes`、`by_profile` 与 `dimensions`。统计只覆盖当前租户与可读 scope。

| 字段 | 说明 |
| --- | --- |
| `ok` / `error_code` | 是否成功与失败错误码；失败也通常返回 HTTP 200 |
| `score` / `dimensions` | 0 到 100 的最终分数与各维度得分、权重数组 |
| `reasons` / `deduction` | 理由列表与必填扣分说明 |
| `signals` | 信号列表，如 `too_short`、`link_heavy`、`truncated`、`gate_incomplete` |
| `category` / `kind` / `form` | `text`/`media`/`document`/`other`，`article`/`digest` 与内容形态 |
| `gates` / `types` | 四项门槛结果与已核验的类型标签 |
| `engine` / `degraded` / `cached` / `truncated` | 产出最终分数的引擎与状态标记 |
| `chars` / `elapsed_ms` / `trace_id` | 原始字符数、耗时与追踪 ID（响应头同时带 `X-Trace-Id`） |

## 评分规则概览

- `rules` 引擎先检查短文本（`too_short`）、参考页（`reference_like`）与正文过少（`little_prose`）三类硬门槛，命中任一项直接返回 0 分并短路，不调用 LLM；`link_heavy` 与 `low_line_variety` 作为提示信号传给 LLM。
- `llm` 引擎通过指定提示词（缺省 `quality_score`）按画像维度打分，模型必须返回 `kind`、`category`、`form`、`gates`、`evidence`、`type_checks`、`type_hits`、`dimensions`、`reasons` 与 `deduction`。门槛与类型命中必须附正文逐字引文并通过核验，否则该门槛不成立或按 `invalid_response` 重试。
- 分数由程序按维度加权计算，不采用模型直接给出的总分：非 `article` 形态受 `nonArticleCap` 封顶并记录 `non_article_form`；通过核验的门槛少于 3 项时受 `gateDeficientCap` 封顶；少于 4 项附带 `gate_incomplete` 信号。
- `kind` 缺省按 `article`，未知 `category`/`form` 回退 `other`；`filter_types` 完全由请求定义，命中标签需有正文引文才出现在 `types`。
- 输入超过 `max_chars` 会被截断并标记 `truncated`，截断标记进入信号与缓存键，模型也被要求不得因截断扣分；需要完整评估时提高上限或拆分文本。
- 管线顺序由 `quality.pipeline` 决定（缺省 `["rules", "llm"]`），画像可用 `engines` 覆盖；引擎失败或短路时停止后续引擎，最终分数取最后一个成功引擎的结果。缓存键包含画像、提示词指纹、模型、维度、引擎、`truncated`、理由语言、标题、来源、`filter_types` 与正文。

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

需要自定义引擎时，实现 `ScorerEngine` 协议（`name` 属性与 `evaluate(inp, profile, cfg, *, timeout)` 方法，返回 `EngineResult`），再调用 `register_engine("自定义名", factory)` 登记；把引擎名加入 `quality.pipeline` 或画像的 `engines` 即可启用。

## 限制与错误码

- 评分失败通常返回 HTTP 200 与 `ok: false`、`error_code`；触发限流返回 429 `rate_limited` 与 `Retry-After`。
- `llm` 引擎按 `quality.llm.maxAttempts` 重试；每个画像独立熔断器，连续失败达到 `circuitThreshold` 后打开 `circuitCooldown` 秒，期间返回 `circuit_open`。
- `invalid_response` 告警日志记录 `reason`（`json_not_object`、`missing_json_keys`、`invalid_fields`、`evidence_unverified`）与尝试次数，不记录正文或模型原始响应。
- `GET /health` 的 `quality` 字段包含 `enabled`、`profiles`、`llm_configured`、`cache_enabled`、`store_ok` 与 `circuit_open`。

| 错误码 | 含义 |
| --- | --- |
| `disabled` | `quality.enabled` 为 false |
| `empty_text` / `empty_items` | 单条正文为空 / 批量 `items` 为空或不是数组 |
| `unknown_profile` | 请求的画像不存在 |
| `too_many_items` / `too_many_chars` | 批量条目超过上限 / 截断后总字符数超过上限 |
| `no_engine` | 管线中没有可用引擎 |
| `llm_unavailable` / `llm_timeout` | LLM 未配置或上游不可用 / 调用超时 |
| `truncated_response` | LLM 输出被截断 |
| `invalid_response` | 响应结构或引文校验不通过且重试耗尽 |
| `circuit_open` | 该画像的 LLM 熔断器处于打开状态 |
| `deadline_exceeded` / `internal_error` | 总截止时间耗尽 / 内部异常 |

## 相关文档

- [定时维护与摘要](scheduler-and-summarize.md)
- [多租户与鉴权](multi-tenant.md)
- [Agent Mesh](mesh.md)
- [REST API 参考](../reference/rest-api.md)
- [配置参考](../configuration.md)
- [故障排查](../troubleshooting.md)
