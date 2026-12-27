# Content quality scoring

Quality scoring gives raw text a score from 0 to 100: the `rules` engine checks structural and prose hard gates first, the `llm` engine scores dimensions for the chosen profile, and the final score is computed by the program. The endpoints live under `/api/quality/*` on `gateway-edge` and are intended for hosts or workflows judging articles and digests.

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

Request fields: `text` is required and must be the raw text (do not strip code blocks, links, or paragraphs first); optional fields are `title`, `source`, `profile` (default `default`), `reason_language`, `max_chars` (500 to 60000, defaults to the profile value), `timeout`, and `filter_types` (request-defined type labels).

Batch scoring: `POST /api/quality/score_batch` accepts `items` (each item may have `id`, `text`, `title`, `source`, `truncated`), `profile`, `reason_language`, `max_chars`, `timeout` (10 to 900 seconds, default 180), `concurrency` (1 to 16), and shared `filter_types`. Limits: at most 50 items and 600000 total characters after truncation; exceeding them rejects the whole batch. The response contains `results` and `stats` (`total`, `ok`, `failed`, `cached`, `degraded`, `elapsed_ms`).

Stats: `GET /api/quality/stats?days=7` (1 to 90 days) returns `total`, `ok`, `failed`, `cached`, `degraded`, `avg_score`, `score_buckets`, `latency_ms`, `error_codes`, `by_profile`, and `dimensions`. Stats cover only the current tenant and readable scopes.

| Field | Description |
| --- | --- |
| `ok` / `error_code` | Success flag and failure error code; failures usually still return HTTP 200 |
| `score` / `dimensions` | Final score from 0 to 100 and per-dimension scores with weights |
| `reasons` / `deduction` | Reason list and required deduction explanation |
| `signals` | Signals such as `too_short`, `link_heavy`, `truncated`, `gate_incomplete` |
| `category` / `kind` / `form` | `text`/`media`/`document`/`other`, `article`/`digest`, and content form |
| `gates` / `types` | Results of the four gates and verified type labels |
| `engine` / `degraded` / `cached` / `truncated` | Engine producing the final score and status flags |
| `chars` / `elapsed_ms` / `trace_id` | Original character count, elapsed time, and trace ID (also sent as `X-Trace-Id`) |

## Scoring rules

- The `rules` engine checks three hard gates first: short text (`too_short`), reference pages (`reference_like`), and too little prose (`little_prose`). Any hit returns score 0 and short-circuits without calling the LLM; `link_heavy` and `low_line_variety` are passed to the LLM as hint signals.
- The `llm` engine scores profile dimensions through the configured prompt (default `quality_score`). The model must return `kind`, `category`, `form`, `gates`, `evidence`, `type_checks`, `type_hits`, `dimensions`, `reasons`, and `deduction`. Gate and type hits must include verbatim quotes verified against the text; otherwise the gate does not hold or the response is retried as `invalid_response`.
- The program computes the weighted score; it does not trust a model-supplied total. Non-`article` forms are capped by `nonArticleCap` and record `non_article_form`; articles with fewer than 3 verified gates are capped by `gateDeficientCap`; fewer than 4 gates adds the `gate_incomplete` signal.
- `kind` defaults to `article`, and unknown `category`/`form` fall back to `other`. `filter_types` are entirely request-defined; a matched label appears in `types` only with a verified quote from the text.
- Input longer than `max_chars` is truncated and marked `truncated`; truncation is part of signals and the cache key, and the model is told not to deduct for truncation. Raise the limit or split the text for a complete evaluation.
- Pipeline order comes from `quality.pipeline` (default `["rules", "llm"]`) and can be overridden per profile with `engines`. A failing or short-circuiting engine stops later engines, and the final score comes from the last successful engine. The cache key covers profile, prompt fingerprint, model, dimensions, engines, `truncated`, reason language, title, source, `filter_types`, and text.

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

For a custom engine, implement the `ScorerEngine` protocol (`name` attribute and an `evaluate(inp, profile, cfg, *, timeout)` method returning `EngineResult`), register it with `register_engine("custom-name", factory)`, and add the name to `quality.pipeline` or a profile's `engines`.

## Limits and error codes

- Failures usually return HTTP 200 with `ok: false` and `error_code`; rate limiting returns 429 `rate_limited` with `Retry-After`.
- The `llm` engine retries according to `quality.llm.maxAttempts`; each profile has its own circuit breaker that opens for `circuitCooldown` seconds after `circuitThreshold` consecutive failures, returning `circuit_open` while open.
- `invalid_response` warnings log `reason` (`json_not_object`, `missing_json_keys`, `invalid_fields`, `evidence_unverified`) and attempt counts without logging the text or raw model response.
- The `quality` object of `GET /health` includes `enabled`, `profiles`, `llm_configured`, `cache_enabled`, `store_ok`, and `circuit_open`.

| Error code | Meaning |
| --- | --- |
| `disabled` | `quality.enabled` is false |
| `empty_text` / `empty_items` | Empty single text / batch `items` is empty or not an array |
| `unknown_profile` | Requested profile does not exist |
| `too_many_items` / `too_many_chars` | Batch item count over limit / total characters after truncation over limit |
| `no_engine` | No usable engine in the pipeline |
| `llm_unavailable` / `llm_timeout` | LLM unconfigured or upstream unavailable / call timed out |
| `truncated_response` | LLM output was truncated |
| `invalid_response` | Response shape or quote verification failed after retries |
| `circuit_open` | The profile's LLM circuit breaker is open |
| `deadline_exceeded` / `internal_error` | Total deadline exceeded / unexpected internal error |

## Related

- [Scheduled maintenance and summarize](scheduler-and-summarize.md)
- [Multi-tenancy and authentication](multi-tenant.md)
- [Agent Mesh](mesh.md)
- [REST API reference](../reference/rest-api.md)
- [Configuration reference](../configuration.md)
- [Troubleshooting](../troubleshooting.md)
