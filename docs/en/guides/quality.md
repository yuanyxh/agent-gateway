# Content quality scoring

Quality scoring gives raw text a score from 0 to 100. The `rules` engine checks structural and prose hard gates first, the `llm` engine scores dimensions for the chosen profile, and the final score is computed by the program.

The endpoints live under `/api/quality/*` on `gateway-edge` and are intended for hosts or workflows judging articles and digests.

## Calling the API

Single score:

```bash
curl -sS -X POST http://127.0.0.1:9001/api/quality/score \
  -H 'Content-Type: application/json' -d '{
    "title": "Example article", "source": "internal", "profile": "default",
    "reason_language": "en", "filter_types": ["tutorial"],
    "text": "This article explains the mechanism, cites measurements, and ends with a usable checklist."
  }'
```

Success returns a final score from 0 to 100 with per-dimension scores and weights, reasons and deduction notes, hint signals, content form and category, and gate and type verification results.

It also reports the engine used plus degraded/cached/truncated flags, the original character count, elapsed time, and a trace ID (also sent as the `X-Trace-Id` header).

Failures usually still return HTTP 200 with a readable error reason.

The request must provide the raw text (do not strip code blocks, links, or paragraphs first); title, source, profile, reason language, character limit, timeout, and custom type labels are optional. See the [REST API reference](../reference/rest-api.md) for public fields.

Batch scoring: `POST /api/quality/score_batch` accepts at most 50 items and 600000 total characters after truncation, rejecting the whole batch when exceeded; batch timeout and concurrency can be configured.

The stats endpoint `GET /api/quality/stats?days=7` (1 to 90 days) reports totals, success/failure/cache/degraded counts, average score and score buckets, latency, failure categories, and breakdowns by profile and dimension for the current tenant and readable scopes.

## Scoring rules

- The `rules` engine checks three hard gates first: short text, reference pages, and too little prose. Any hit returns score 0 and short-circuits without calling the LLM; heavy linking and repeated lines are passed to the LLM as hint signals.
- The `llm` engine scores profile dimensions through the configured prompt (default `quality_score`). The model must supply per-dimension scores, reasons, and deduction notes, with verbatim quotes for gates and type hits.

  Gate and type hits must include verbatim quotes verified against the text; otherwise the gate does not hold or the response is retried as invalid.

- The program computes the weighted score; it does not trust a model-supplied total. Non-`article` forms are capped by `nonArticleCap`; articles with fewer than 3 verified gates are capped by `gateDeficientCap`; fewer than 4 gates adds a hint signal.
- Content form defaults to `article`, and unknown categories and forms fall back to `other`. Custom type labels are entirely request-defined; a matched label counts only with a verified quote from the text.
- Input longer than the character limit is truncated and marked truncated; truncation is part of signals and the cache key, and the model is told not to deduct for truncation. Raise the limit or split the text for a complete evaluation.
- Pipeline order comes from `quality.pipeline` (default `["rules", "llm"]`) and can be overridden per profile with `engines`. A failing or short-circuiting engine stops later engines, and the final score comes from the last successful engine.

  The cache key covers profile, prompt fingerprint, model, dimensions, engines, truncation flag, reason language, title, source, type labels, and text.

## Configuration

| Configuration key | Default | Description |
| --- | --- | --- |
| `quality.enabled` | `true` | Whether scoring is enabled; `QUALITY_ENABLED` |
| `quality.pipeline` | `["rules", "llm"]` | Default engine pipeline; `QUALITY_PIPELINE` (comma-separated) |
| `quality.profiles` | `{}` | Custom profile object; only `default` is built when empty; `QUALITY_PROFILES` (JSON) |
| `quality.dbPath` | empty | Cache and stats SQLite path; defaults to `<GATEWAY_CACHE>/quality.sqlite`; `QUALITY_DB_PATH` |
| `quality.llm.timeout` | `60` | Per-call LLM timeout in seconds; `QUALITY_LLM_TIMEOUT` |
| `quality.llm.maxTokens` | `1024` | Maximum output tokens; `QUALITY_LLM_MAX_TOKENS` |
| `quality.llm.concurrency` | `4` | LLM concurrency slots; `QUALITY_LLM_CONCURRENCY` |
| `quality.llm.maxAttempts` | `2` | Maximum attempts per item; `QUALITY_LLM_MAX_ATTEMPTS` |
| `quality.llm.circuitThreshold` | `5` | Consecutive failures before the circuit opens; `QUALITY_LLM_CIRCUIT_THRESHOLD` |
| `quality.llm.circuitCooldown` | `30` | Circuit cooldown in seconds; `QUALITY_LLM_CIRCUIT_COOLDOWN` |
| `quality.rules.minChars` | `200` | Minimum text length; `QUALITY_RULES_MIN_CHARS` |
| `quality.rules.minProseChars` | `400` | Minimum meaningful prose characters |
| `quality.rules.minProseRatio` | `0.3` | Minimum prose ratio |
| `quality.rules.referenceRatio` | `0.45` | Reference material ratio condition |
| `quality.rules.referenceProseCeiling` | `0.3` | Prose ratio ceiling for the reference-like check |
| `quality.rules.nonArticleCap` | `45` | Cap for non-`article` forms |
| `quality.rules.gateDeficientCap` | `55` | Cap when fewer verified gates pass |
| `quality.rules.linkHeavyRatio` | `0.5` | Link ratio condition for the hint signal |
| `quality.rules.lowVarietyMinLines` | `5` | Minimum lines for the line-variety check |
| `quality.rules.lowVarietyRatio` | `0.5` | Line-variety ratio condition |
| `quality.cache.enabled` | `true` | Whether caching is enabled; `QUALITY_CACHE_ENABLED` |
| `quality.cache.ttlDays` | `30` | Cache retention in days; `QUALITY_CACHE_TTL_DAYS` |
| `quality.cache.maxEntries` | `20000` | Maximum cache entries; `QUALITY_CACHE_MAX_ENTRIES` |
| `quality.observe.statsRetentionDays` | `30` | Stats event retention in days; `QUALITY_STATS_RETENTION_DAYS` |

See the [configuration reference](../configuration.md) for full defaults and constraints. The default profile uses the `quality_score` prompt and five dimensions:

| Dimension | Weight | Description |
| --- | --- | --- |
| `depth` | 25% | Technical depth and implementation detail |
| `originality` | 20% | Original insight and analysis |
| `evidence` | 20% | Concrete facts, data, examples, or code |
| `density` | 20% | Information density without filler |
| `actionability` | 15% | Usable methods or conclusions |

Custom profile example:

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

Profile and dimension names use lowercase letters, digits, and underscores, starting with a letter; weights are non-negative and sum to more than 0; invalid profiles are skipped with a warning and do not affect `default`.

For a custom engine, implement the scoring engine protocol in code, register it, and add the engine name to `quality.pipeline` or a profile's `engines`.

## Limits and notes

- Scoring failures usually still return HTTP 200 with a readable reason; rate limiting returns 429 with a retry wait time.
- The `llm` engine retries up to the configured maximum attempts; each profile has its own circuit breaker that pauses after consecutive failures and resumes after the cooldown.
- Invalid-response warnings log only the reason and attempt count, never the text or raw model response.
- Health checks report whether scoring is enabled, profile count, LLM configuration, cache, storage, and circuit-breaker status.
- Common failures include scoring disabled, empty text or batch items, unknown profile, batch count or character limit exceeded, no usable engine, LLM unconfigured or timed out, truncated output, response validation failure, open circuit, total deadline exceeded, and internal errors.

  The readable error explains the specific cause.

## Related

- [Scheduled maintenance and summarize](scheduler-and-summarize.md)
- [Multi-tenancy and authentication](multi-tenant.md)
- [Agent Mesh](mesh.md)
- [REST API reference](../reference/rest-api.md)
- [Configuration reference](../configuration.md)
- [Troubleshooting](../troubleshooting.md)
