# Configuration

This guide covers config file locations, precedence, the main configuration sections, and complete examples. The full key list, defaults, types, and environment mappings live in [contracts/config.json](../../contracts/config.json).

## Config files and locations

| Scope | Location | Notes |
| --- | --- | --- |
| Local tenant config | `$GATEWAY_HOME/agent-gateway.yaml` | `GATEWAY_HOME` defaults to `~/.config/agent-gateway`; set `GATEWAY_CONFIG` to point at another file |
| Cache and logs | `$GATEWAY_CACHE/` | `GATEWAY_CACHE` defaults to `~/.cache/agent-gateway`; the embedding model cache is under `fastembed/` |
| Named tenant config | `<tenant root>/agent-gateway.yaml` | Uses the root from the tenant table or `GATEWAY_TENANT_ROOT` and resolves per tenant |
| Project declaration | `<project root>/.agent-gateway/config.json` | Read-only v2 config with `version: 2` and only `graph.*`, `project`, `ownership`, `memory` |

- The project declaration is a read-only source: credential-like keys (token, secret, password, authorization, api_key, and similar) are rejected, unknown fields are kept, and changes take effect on the next read.

  Project runtime state lives under `<tenant root>/projects/<hash>/`, not in the project directory; see [Project graph](guides/project-graph.md) for registration and path checks.

- Tenant tables, named tenant environment variables, auth modes, and membership are covered in [Multi-tenant and auth](guides/multi-tenant.md).
- On Windows, when `GATEWAY_HOME` and `GATEWAY_CACHE` are unset, the `agent-gateway` subdirectory of the user configuration and local cache directories is used; the trash directory is `.trash` under application data.

  macOS and Linux keep the defaults shown above; on Linux, `XDG_DATA_HOME` overrides the XDG data root used for the trash directory.

## Precedence and loading

Configuration resolves in this order, with higher entries overriding lower ones:

1. Environment variables (only the local tenant reads process-level env; named tenants do not inherit process overrides)
2. `agent-gateway.yaml`
3. Built-in defaults

- YAML keys use camelCase (for example `server.mcp.port`, `memory.qdrantPath`). Environment variables override single keys; JSON environment values use lowercase underscore field names (such as `MODEL_PROXY_PROVIDERS`), and list variables accept CSV or JSON.
- Empty strings, arrays, objects, or missing values usually fall back to defaults or derived paths: `memory.qdrantPath` derives `<GATEWAY_HOME>/data/qdrant`, `notes.dir` derives `<GATEWAY_HOME>/notes`, and `memory.embedder.cacheDir` derives `<GATEWAY_CACHE>/fastembed`.
- File changes take effect on the next read. Values injected into child processes through environment variables are fixed at process start; restart the affected service after changing them. Named tenants must declare `server.auth.mode` in their own config, or requests are rejected closed.
- `server.proxy.clientText` accepts both `replaceDefaults` and `replace_defaults`, mapped to the same switch; `server.proxy.classifierAdapters` uses camelCase in YAML and lowercase underscore fields in environment JSON.
- Keep secrets in environment variables or unversioned config; sensitive fields are redacted in logs and contracts.
- YAML dates and times become ISO strings; non-finite numbers, cyclic aliases, and non-string keys are rejected as configuration errors.

## Verifying configuration and contracts

Run these commands after changing configuration:

```bash
agent-gateway --check
agent-gateway --check-config-schema
agent-gateway --export-contracts
agent-gateway --check-contracts
```

- `--check` checks the config root, config parsing, Python version, runtime directory, and that the MCP and proxy ports are free or healthy.
- `--check-config-schema` scans config read sites and reports keys missing from the config schema.
- After adding or changing config keys, run `--export-contracts` and then `--check-contracts` to confirm `contracts/` matches a fresh export byte for byte.
- For every key, type, constraint, and owner see [contracts/config.json](../../contracts/config.json); for every environment variable see [contracts/env.json](../../contracts/env.json).

## LLM, language, and logging

| Key | Default | Notes |
| --- | --- | --- |
| `llm.model` | `""` | Default model name; env `SUMMARY_MODEL` |
| `llm.timeout` | `120` | Per-call timeout in seconds; non-positive values use 120; env `AI_LLM_TIMEOUT` |
| `language` | `""` | Output and prompt language (`zh-Hans` or `en`); env `GATEWAY_LANG` |
| `logging.maxSize` | `10485760` | Log rotation size in bytes; env `GATEWAY_LOG_MAX_SIZE` |
| `logging.backupCount` | `3` | Rotated backups kept per log; env `GATEWAY_LOG_BACKUP_COUNT` |

Built-in LLM calls configure only a model name and are routed by that name through the local model proxy. Enable `server.proxy` and add the model to a `server.proxy.providers` entry's `models` or `aliases`.

Provider addresses and keys belong only in `server.proxy.providers`; an unmatched model fails instead of falling back to another provider. Model calls, failure classes, and prompts are covered in [LLM and prompts](guides/llm-and-prompts.md).

## MCP service

| Key | Default | Notes |
| --- | --- | --- |
| `server.mcp.enabled` | `false` | Enables the MCP/REST service (`memory-worker`, `scheduler-worker`, `gateway-edge`) |
| `server.mcp.port` | `9001` | MCP/REST port; `0` selects a free port automatically |
| `server.mcp.bind` | `127.0.0.1` | Bind address; non-loopback addresses require `server.mesh.token` or startup is refused |
| `server.mcp.synonyms` | `{}` | Query synonym expansion; matching keys append whitespace-separated words; env `MCP_SYNONYMS` |
| `server.mcp.toolDefaults` | `{}` | Per-tool argument defaults, for example `recall: {limit: 6}`; env `MCP_TOOL_DEFAULTS` |

Endpoints, SSE, and client setup are covered in [MCP service](guides/mcp.md).

## Model proxy

| Key | Default | Notes |
| --- | --- | --- |
| `server.proxy.enabled` | `false` | Enables the model proxy (`token-proxy`) |
| `server.proxy.port` | `8613` | Listen port; `0` selects a free port; local tenants can override with env `MODEL_PROXY_PORT` |
| `server.proxy.classifierModel` | `""` | Model used for safety-classifier requests; env `MODEL_PROXY_CLASSIFIER_MODEL` |
| `server.proxy.providers` | `[]` | Upstream provider list; must not be empty when the proxy is enabled; env `MODEL_PROXY_PROVIDERS` (JSON) |
| `server.proxy.classifierAdapters` | `[]` | Safety-classifier adapter list; env `MODEL_PROXY_CLASSIFIER_ADAPTERS` (JSON) |
| `server.proxy.clientText` | `{}` | Client-injected continuation and summary prefixes and tags; env `MODEL_PROXY_CLIENT_TEXT` (JSON) |
| `server.proxy.outputFilter` | `{}` | Shell tool output slimming settings; env `MODEL_PROXY_OUTPUT_FILTER` (JSON) |
| `server.proxy.toolOutputDedup` | `true` | Folds byte-identical repeated tool results into a short notice; env `MODEL_PROXY_TOOL_OUTPUT_DEDUP` |
| `server.proxy.responseAnnotationEnabled` | `true` | Appends a rewrite summary line to final text replies; env `MODEL_PROXY_RESPONSE_NOTE` |
| `server.proxy.strictRouting` | `false` | Strict routing: returns a 400 error when the routed model matches no `aliases`/`models`, without falling back to the first provider; env `MODEL_PROXY_STRICT_ROUTING` |
| `server.proxy.contextWarnTokens` | `300000` | Suggests a new session once context tokens exceed this value; `0` disables; env `MODEL_PROXY_CONTEXT_WARN` |
| `server.proxy.pricing` | `{}` | Per-upstream-provider-and-model pricing rules with `currencySymbol` (one character, default `¥`) and `models` (`provider`, `model`, `formula` each; rules without `provider` are ignored); used for daily cost and the response-note cost segment |

Fields of each `server.proxy.providers` item:

| Field | Notes |
| --- | --- |
| `name` | Provider name used in logs and model listing |
| `url` | Upstream base URL, without a trailing `/` |
| `apiFormat` | `anthropic`, `openai` or `responses` (OpenAI Responses API); defaults to `anthropic` |
| `apiKey` | Key substituted when forwarding; empty passes through the client key |
| `models` | Models supported by this provider |
| `aliases` | Optional alias-to-real-model map; targets must exist in `models` |

- `classifierAdapters` entry fields:

  | Group | Fields |
  | --- | --- |
  | Identity | `id`, `name`, `builtin`, `enabled`, `apiFormat` (`anthropic` or `openai`) |
  | Matching | `clients` (`name`, `userAgentContains`, `headerPresent`) |
  | Request | `bypassRewrites`, `rewritePrompt`, `localOnly`, `disableThinking`, `minMaxTokens`, `temperature`, `maxMessages`, `allowStream`, `allowTools` |
  | Extraction | `extract` (`messageRole`, `textBlockType`, `transcriptStartTag`, `transcriptEndTag`, `skipKeys`) |
  | Verdict | `response` (`severityTag`, `categoryTag`, `thinkingTag`, `threshold`, `maxSeverity`, `categoryPattern`, `passStopReasons`, `refusalStopReason`, `defaultBlockCategory`) |
  | Optional | `rewriteInstruction` |

  Key behaviors:

  - `rewritePrompt: false` sends the client's original request on escalation without the compact rewrite.
  - `temperature` sets classifier sampling temperature (0 to 1, default `0`).
  - `localOnly: true` lets the local rule engine handle every matched request; unmatched, escalate/ask, unparseable, or engine-error cases return a blocking verdict with the default block category without calling an upstream model (default `false`).


  All adapters share the generic rule directory `<GATEWAY_HOME>/classifier/`.

- `clientText` fields: `continuationPrefixes`, `summaryPrefixes`, `injectedTags`, and `replaceDefaults`; when `true`, only configured values are used without built-in lists.
- `outputFilter` fields: `enabled` (default `true`), `maxBytes` (default `0`, using the built-in limit), `formatCompress` (default `true`), `foldRepeatedLines` (default `false`), `bypassTools`, `shellTools`, and `rules`.
- JSON environment variables use lowercase underscore fields (such as `api_format`, `api_key`); client rewrite settings accept both `replaceDefaults` and `replace_defaults`.

Routing, protocol conversion, content rewrites, and usage endpoints are covered in [Model proxy](guides/token-proxy.md).

## Auth and tenants

| Key | Default | Notes |
| --- | --- | --- |
| `server.auth.mode` | `local` | Auth mode: `local` or `jwt`; named tenants must declare it explicitly or requests fail closed |
| `server.auth.members` | `{}` | Allowed members as a list, comma string, per-tenant map, or `["*"]`; JWT mode requires a non-empty list |
| `server.auth.jwt.issuer` | `""` | Expected `iss`; required in JWT mode |
| `server.auth.jwt.audience` | `""` | Expected `aud`; required in JWT mode |
| `server.auth.jwt.jwksUrl` | `""` | JWKS URL; HTTPS only, or HTTP on loopback |
| `server.auth.jwt.jwksFile` | `""` | Local JWKS file that must resolve inside the tenant root |
| `server.auth.jwt.algorithms` | `["RS256", "ES256"]` | Allowed JWT signing algorithms |
| `server.auth.jwt.tenantClaim` | `tenant_id` | Tenant claim name; related keys are `userClaim` (`sub`), `scopeClaim` (`scope_ids`), `agentClaim` (`agent_id`) |
| `server.auth.jwt.jwksTtlSeconds` | `300` | JWKS fresh-cache TTL in seconds; related keys are `jwksMaxStaleSeconds` (900), `jwksMinRefreshSeconds` (60), `jwksFetchTimeoutSeconds` (3) |
| `server.auth.jwt.clockSkewSeconds` | `30` | Allowed clock skew in seconds (0 to 300) |

- `local` mode accepts loopback requests only and rejects any `Authorization` header; local principals hold every scope available to the tenant. JWT mode validates signature, expiry, issuer, audience, and claims, and rejects requests whose `x-tenant-id` disagrees with the token tenant claim.
- Maintain members atomically with `agent-gateway members list|add|remove`; tenant table env is `GATEWAY_TENANTS`, and single-tenant env is `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and `GATEWAY_USER_ID`.

Scope formats, permission checks, membership management, rate limiting, and metrics are covered in [Multi-tenant and auth](guides/multi-tenant.md).

## Agent Mesh

| Key | Default | Notes |
| --- | --- | --- |
| `server.mesh.enabled` | `true` | Enables Mesh (active when `server.mcp.enabled` is true) |
| `server.mesh.gatewayId` | `""` | Unique gateway ID; derived from the host name when empty |
| `server.mesh.dataDir` | `""` | Service card and message directory; defaults to `mesh/` under the tenant root |
| `server.mesh.token` | `""` | Token for gateway-to-gateway Mesh auth; required for non-loopback bind |
| `server.mesh.heartbeatTtlSeconds` | `120` | Service card heartbeat TTL in seconds |
| `server.mesh.peers` | `[]` | Peer gateways; each item has `name`, `baseUrl`, and optional `token` |
| `server.mesh.advertiseUrl` | `""` | URL advertised to peers; configure a reachable URL when binding non-loopback |

Service cards, message routing, peer forwarding, and security boundaries are covered in [Agent Mesh](guides/mesh.md).

## Memory

| Key | Default | Notes |
| --- | --- | --- |
| `memory.qdrantPath` | `<GATEWAY_HOME>/data/qdrant` | Local Qdrant data directory; env `QDRANT_PATH` |
| `memory.qdrantUrl` | `""` | Shared Qdrant URL; empty uses the local directory; env `QDRANT_URL` |
| `memory.qdrantApiKey` | `""` | Shared Qdrant API key; env `QDRANT_API_KEY` |
| `memory.embedder.model` | `sentence-transformers/all-MiniLM-L6-v2` | Default embedding model; changing it requires reindexing (see the contract and retrieval guide); env `EMBEDDER_MODEL` |
| `memory.embedder.cacheDir` | `<GATEWAY_CACHE>/fastembed` | Embedding model cache directory; env `FASTEMBED_CACHE_PATH` |
| `memory.embedder.idleUnloadSeconds` | `0` | Idle seconds before unloading the embedder; `0` keeps it resident; env `EMBEDDER_IDLE_UNLOAD_SECONDS` |
| `memory.projects` | `[]` | Project names used to infer the project dimension from paths; env `MEMORY_PROJECTS` |
| `memory.protectImportance` | Unset (`0` disables) | Memories at or above this importance are protected from automatic archive or overwrite; env `MEMORY_PROTECT_IMPORTANCE` |
| `memory.consistency.candidateMax` | `50` | Maximum old memory candidates compared in one write consistency check |
| `memory.consistency.batchSize` | `20` | Candidate batch size sent to the model in one judgment call |
| `memory.consistency.minConfidence` | `0.8` | Minimum model confidence (0 to 1) to mark superseded or contradiction automatically |
| `memory.consistency.batchTimeoutSeconds` | `60.0` | Timeout in seconds for one judgment batch; timed-out batches are skipped and later batches continue |
| `memory.consistency.totalBudgetSeconds` | `120.0` | Total time budget in seconds for one write consistency check; on expiry candidate collection or write-back is skipped and truncation is reported |
| `memory.consistency.maxConcurrentTasks` | `2` | Maximum concurrent background consistency checks |
| `memory.consistency.queueMaxSize` | `1000` | Background consistency queue capacity; when full, new checks are dropped with a warning, and only the newest check is kept per memory |
| `memory.buffer.writebackLockTimeoutSeconds` | `2.0` | Seconds to wait for the write lock during working-memory write-back; on timeout the write-back is skipped with a warning and retried on the next recall |
| `memory.maxContentChars` | Unset (`0` unlimited) | Soft per-memory content limit in characters; env `MEMORY_MAX_CONTENT_CHARS` |
| `memory.maxSummaries` | Unset (`0` disables) | Active summary folding cap; env `MEMORY_MAX_SUMMARIES` |
| `memory.maxSummariesPerEpisode` | Unset (`0` disables) | Per-episode summary cap; env `MEMORY_MAX_SUMMARIES_PER_EPISODE` |

### Memory neural net

| Key | Default | Notes |
| --- | --- | --- |
| `memory.neuron.enabled` | `true` | Enables associative retrieval and neural net writes; env `MEMORY_NEURON_ENABLED` |
| `memory.neuron.build` | `true` | Daily edge build task; related key `maintenance` controls maintenance; env `MEMORY_NEURON_BUILD`, `MEMORY_NEURON_MAINTENANCE` |
| `memory.neuron.maxDepth` | `3` | Associative expansion depth (1 to 5) and `beam` candidates per layer; env `MEMORY_NEURON_MAX_DEPTH`, `MEMORY_NEURON_BEAM` |
| `memory.neuron.activationFloor` | see config template | Activation floor for expansion; stops when lower; env `MEMORY_NEURON_ACTIVATION_FLOOR` |
| `memory.neuron.archiveDays` | `180` | Days kept before archive and trash; related key `trashDays` sets days before trash; env `MEMORY_NEURON_ARCHIVE_DAYS`, `MEMORY_NEURON_TRASH_DAYS` |
| `memory.neuron.llmPairs` | `100` | LLM review pairs in the edge build task and `reviewConcurrency`; env `MEMORY_NEURON_LLM_PAIRS`, `MEMORY_NEURON_REVIEW_CONCURRENCY` |
| `memory.neuron.orphanSweep` | `200` | Daily orphan neuron sweep cap (`0` disables); related key `orphanLlmPairs` controls review pairs; env `MEMORY_NEURON_ORPHAN_SWEEP`, `MEMORY_NEURON_ORPHAN_LLM_PAIRS` |
| `memory.brain.pairMode` | `v3` | Memory pairing algorithm (`v2` or `v3`); env `MEMORY_BRAIN_PAIR_MODE` |
| `memory.brain.sparseFloor` | `0.0` | Sparse-code similarity floor; `0` disables; env `MEMORY_BRAIN_SPARSE_FLOOR` |
| `memory.brain.attractor` | `true` | Learning, forgetting, and replay switches: `attractor`, `forgetting`, `buffer`, `replay`, and `semantic` all default to `true`; envs are `MEMORY_BRAIN_*` |
| `memory.backup.retentionDays` | `5` | Days to keep program-created database backups before moving expired ones to trash daily; `0` moves all on the next cleanup |
| `memory.rankSignal.recency` | `0.0` | Ranking weights (0 to 1): `recency` for time, `access` for visit frequency, `quality` for quality; envs `RANK_SIGNAL_*` |

### Memory anchors

| Key | Default | Notes |
| --- | --- | --- |
| `memory.anchors.enabled` | `true` | Enables memory anchors and auto promotion (`autoPromote` defaults to `true`); env `MEMORY_ANCHORS_ENABLED`, `MEMORY_ANCHORS_AUTO_PROMOTE` |
| `memory.anchors.minMentions` | `3` | Minimum mentions for automatic promotion; env `MEMORY_ANCHORS_MIN_MENTIONS` |
| `memory.anchors.minFactDegree` | `2` | Minimum fact degree for automatic promotion; env `MEMORY_ANCHORS_MIN_FACT_DEGREE` |
| `memory.anchors.minImportance` | `7` | Minimum importance for automatic promotion; env `MEMORY_ANCHORS_MIN_IMPORTANCE` |
| `memory.anchors.autoMax` | `200` | Maximum active non-implicit anchors; env `MEMORY_ANCHORS_AUTO_MAX` |
| `memory.anchors.fuzzyMatch` | `true` | Enables alias vector fuzzy matching; env `MEMORY_ANCHORS_FUZZY_MATCH` |
| `memory.anchors.fuzzyFloor` | see config template | Cosine similarity floor for fuzzy matching (0 to 1); env `MEMORY_ANCHORS_FUZZY_FLOOR` |
| `memory.anchors.recall.maxAnchors` | `3` | Maximum anchors injected into recall; env `MEMORY_ANCHORS_RECALL_MAX_ANCHORS` |
| `memory.anchors.recall.maxRelated` | `3` | Related profile count limit and profile character budget `maxChars` (default 2000); env `MEMORY_ANCHORS_RECALL_MAX_RELATED`, `MEMORY_ANCHORS_RECALL_MAX_CHARS` |
| `memory.anchors.recall.maxFacts` | `8` | Maximum strong anchor facts injected into recall; env `MEMORY_ANCHORS_RECALL_MAX_FACTS` |
| `memory.anchors.relevance.lexicalWeight` | `0.35` | Lexical weight in anchor fact coarse ranking; related keys `vectorWeight` (`0.45`), `profileWeight` (`0.20`), and `coreBoost` (`0.25`); `0` disables a signal |
| `memory.anchors.relevance.coreSlots` | `[]` | Case-insensitive slot list for core boost and direct selection; empty disables the signal |
| `memory.anchors.relevance.coreDirectLimit` | `3` | Direct-selection cap for core slot facts; `0` disables it |
| `memory.anchors.relevance.maxCandidates` | `20` | Coarse candidate pool cap (at least 1) |
| `memory.anchors.relevance.embedBatch` / `sqliteChunk` | `64` / `500` | Fact embedding batch size and SQLite query chunk size (at least 1) |
| `sqlite.busyTimeoutMs` / `sqlite.openAttempts` | `5000` / `5` | Local SQLite busy timeout in milliseconds and connection open retry attempts (1–20) |

Anchor validation, profile summaries, and recall injection are covered in [Memory anchors](guides/memory-anchors.md); the neural net and memory graph in [Memory graph](guides/memory-graph.md); memory lifecycle in [Memory](guides/memory.md).

## Notes

| Key | Default | Notes |
| --- | --- | --- |
| `notes.dir` | `<GATEWAY_HOME>/notes` | Notes directory; env `NOTES_DIR` |
| `notes.excludeTags` | `[]` | Tags excluded from summaries and knowledge consolidation; env `SUMMARY_EXCLUDE_TAGS` (CSV) |
| `notes.excludeDirs` | `[]` | Directory names skipped when scanning notes; env `NOTE_EXCLUDE_DIRS` (JSON) |
| `notes.extensions` | Built-in set | Note extensions; empty uses `.md`, `.txt`, `.py`, `.yaml`, `.yml`, `.json`, `.toml`; env `NOTE_EXTENSIONS` (JSON) |

## Search

| Key | Default | Notes |
| --- | --- | --- |
| `search.order` | see config template | Engine order per query language (`cjk` and `latin`); env `GATEWAY_SEARCH_ORDER` |
| `search.engines` | 7 built-in engines and general ad filters | Search engines with fields `enabled`, `endpoint`, `home`, `parser`, `min_interval`, `warmup`; `enabled: false` removes an engine; env `GATEWAY_SEARCH_ENGINES` |
| `search.engines.adFilters` | 4 default ad-domain regexes | General URL filter regex array applied to all engines; env `GATEWAY_SEARCH_ENGINES` |
| `search.providers` | `{}` | External search commands with `command` (string or array supporting `{q}` and `{limit}`) and `timeout`; env `GATEWAY_SEARCH_PROVIDERS` |
| `search.runtime.timeoutSeconds` | `25.0` | Overall time budget for one search (seconds); env `GATEWAY_SEARCH_RUNTIME` |
| `search.runtime.parallel` | `false` | Whether engines run in parallel, plus parallel `concurrency` (default 4); env `GATEWAY_SEARCH_RUNTIME` |

Built-in search engines:

| Engine | parser | min_interval | warmup | Default endpoint |
| --- | --- | --- | --- | --- |
| `bing` | `bing` | `1.2` | `false` | `https://www.bing.com/search?q={q}&count=10` |
| `duckduckgo` | `duckduckgo` | `2.5` | `false` | `https://html.duckduckgo.com/html/?q={q}` |
| `brave` | `brave` | `2.5` | `false` | `https://search.brave.com/search?q={q}` |
| `sogou` | `sogou` | `2.0` | `false` | `https://www.sogou.com/web?query={q}` |
| `so360` | `so360` | `1.5` | `false` | `https://www.so.com/s?q={q}` |
| `baidu` | `baidu` | `2.0` | `true` | `https://www.baidu.com/s?wd={q}&rn=10` |
| `marginalia` | `marginalia` | `1.5` | `false` | `https://old-search.marginalia.nu/search?query={q}` |

In the default order, CJK queries prefer `sogou`, `google`, `so360`, and `baidu`, while Latin queries prefer `bing`, `google`, `marginalia`, `brave`, and `duckduckgo`. Engine usage, cooldowns, and fetching are covered in [Web access](guides/web-access.md).

## Quality scoring

| Key | Default | Notes |
| --- | --- | --- |
| `quality.enabled` | `true` | Enables quality scoring; env `QUALITY_ENABLED` |
| `quality.pipeline` | `["rules", "llm"]` | Default engine pipeline; env `QUALITY_PIPELINE` |
| `quality.profiles` | `{}` | Custom scoring profiles; empty uses the built-in `default`; env `QUALITY_PROFILES` (JSON) |
| `quality.dbPath` | `""` | Cache and stats SQLite path; empty uses `<GATEWAY_CACHE>/quality.sqlite`; env `QUALITY_DB_PATH` |
| `quality.llm.timeout` | `60.0` | Per-call scoring LLM timeout in seconds; env `QUALITY_LLM_TIMEOUT` |
| `quality.llm.maxTokens` | `1024` | Maximum output tokens; env `QUALITY_LLM_MAX_TOKENS` |
| `quality.llm.concurrency` | `4` | LLM concurrency slots; env `QUALITY_LLM_CONCURRENCY` |
| `quality.llm.maxAttempts` | `2` | Maximum attempts per item; env `QUALITY_LLM_MAX_ATTEMPTS` |
| `quality.llm.circuitThreshold` | `5` | Consecutive failures before the circuit opens; related key `circuitCooldown` sets cooldown seconds; env `QUALITY_LLM_CIRCUIT_THRESHOLD`, `QUALITY_LLM_CIRCUIT_COOLDOWN` |
| `quality.rules.minChars` | `200` | Minimum text length after stripping whitespace; env `QUALITY_RULES_MIN_CHARS` |
| `quality.rules.minProseChars` | `400` | Minimum prose characters |
| `quality.rules.minProseRatio` | `0.3` | Prose ratio floor; below it the text is judged to have too little prose and short-circuits |
| `quality.rules.referenceRatio` | `0.45` | Treated as a reference page when the reference ratio reaches it and prose ratio is below `referenceProseCeiling` |
| `quality.rules.nonArticleCap` | `45` | Score cap for non-`article` forms |
| `quality.rules.gateDeficientCap` | `55` | Score cap when fewer than 3 gates are verified |
| `quality.rules.*` | see config template | Remaining rule parameters: `referenceProseCeiling`, `linkHeavyRatio`, `lowVarietyMinLines`, `lowVarietyRatio`, and others in the config contract |
| `quality.cache.enabled` | `true` | Enables scoring cache; env `QUALITY_CACHE_ENABLED` |
| `quality.cache.ttlDays` | `30` | Cache retention days and entry cap: `ttlDays` defaults to 30 and `maxEntries` to 20000; env `QUALITY_CACHE_*` |
| `quality.observe.statsRetentionDays` | `30` | Stats event retention days; env `QUALITY_STATS_RETENTION_DAYS` |

Scoring input must be the original body text, and scores are computed programmatically; see [Quality](guides/quality.md) for profile structure, rules, and error codes.

## Retrieval

| Key | Default | Notes |
| --- | --- | --- |
| `retrieval.mode` | `personal` | Recall scope: `personal`, `authorized`, or `global` |
| `retrieval.pipeline.perArmLimit` | `10` | Per-arm result limit entering the pipeline |
| `retrieval.pipeline.termVariants` | `3` | Variants expanded per query term |
| `retrieval.pipeline.boost.enabled` | `true` | Enables field-hit boosting (step and limits in the contract) |
| `retrieval.pipeline.rerankRescue.enabled` | `true` | Keeps lexical hits rejected by reranking |
| `retrieval.rerank.minScore` | `0.0` | Reranker logit cutoff; scores at or below it count as non-relevant |
| `retrieval.lexical.enabled` | `true` | Enables the lexical recall fallback |
| `retrieval.recall.floorFallback.enabled` | `true` | Enables the relevance-floor fallback for recall |
| `retrieval.recall.hotLiteralCoverage` | `0.5` | Hot-layer literal coverage threshold (other recall keys in the contract) |
| `retrieval.search.candidateTarget` | `15` | Web search candidate target; stops the cascade once reached |
| `retrieval.search.minScore` | see config template | Search relevance floor for Latin queries |
| `retrieval.search.cjkMinScore` | see config template | Search relevance floor for CJK queries |
| `retrieval.search.timeout` | `12` | Per-engine request timeout in seconds; failure threshold and cooldown in the contract |
| `retrieval.associative.maxActivatedNeurons` | `30` | Maximum activated neurons scored in associative expansion; excess are cut by score |
| `retrieval.graphIndex.rebuildSeconds` | `120.0` | Associative graph index cache lifetime in seconds; only one rebuild runs on expiry while others reuse the previous index |
| `retrieval.associative.*` / `attractor.*` / `network.*` | see config template | Associative expansion, attractor diffusion, and neural network recall parameters |

Retrieval tracing and several switches also honor environment variables (such as `RETRIEVAL_TRACE`, `RETRIEVAL_TRACE_DAYS`, `RECALL_RERANK`, and `RECALL_FLOOR_FALLBACK`); see [contracts/env.json](../../contracts/env.json) for the full list.

The pipeline, reranking, relevance floors, and diagnostics are covered in [Retrieval](guides/retrieval.md).

## Web reading

| Key | Default | Notes |
| --- | --- | --- |
| `read.unsupportedHosts` | `[]` | Rejected host names; matches report an unsupported site; env `READ_UNSUPPORTED_HOSTS` |
| `read.urlRewrites` | `[]` | URL rewrite rules |
| `read.minChars` | `200` | Minimum converted body characters; shorter bodies are discarded as `short` |

The host renderer is configured with the `GATEWAY_RENDER_PROVIDER` environment variable as `{"command": [...], "timeout": 30}`; when unset, reading falls back to built-in fetch tiers. Tiers, failure classification, and search are covered in [Web access](guides/web-access.md).

## Summarize

| Key | Default | Notes |
| --- | --- | --- |
| `summary.memoryDays` | `3` | Days of memory considered by the daily summary |
| `summary.memoryLimit` | `200` | Maximum memories read for a summary |
| `summary.minContentLen` | `150` | Minimum content length included in summaries |
| `summary.aggregateBatchThreshold` | `60` | Entry count that triggers batched aggregation (batch size and rounds in the contract) |
| `summary.mergeLookbackChars` | `8000` | Lookback characters when merging existing notes |
| `summary.ruleSummaryMaxChars` | `2000` | Rule summary length cap |
| `summary.dupSimThreshold` | `0.7` | Similarity threshold for summary deduplication |

Other token budgets, aggregation temperature, and quality review parameters are in the config contract; scheduled tasks and the summary pipeline are covered in [Scheduler and summarize](guides/scheduler-and-summarize.md).

## Project graph

| Key | Default | Notes |
| --- | --- | --- |
| `graph.stateDir` | `""` | Project graph state directory, relative to the tenant root and confined to it; env `GATEWAY_PROJECT_DIR` |
| `graph.languages` | `[]` | Languages to index; empty uses all built-in parsers: `python`, `swift`, `javascript`, `typescript`, `java`, `kotlin`, `vue`, `objc` |

Project registration, allowlist isolation, and graph queries are covered in [Project graph](guides/project-graph.md).

## Full examples

### Minimal example

```yaml
server:
  mcp:
    enabled: true
    bind: 127.0.0.1
    port: 9001
llm:
  baseURL: 'https://api.example.com/v1'
  model: 'your-model'
```

### Model proxy example

```yaml
server:
  proxy:
    enabled: true
    port: 8613
    providers:
      - name: example
        url: 'https://api.example.com/v1'
        apiFormat: openai
        apiKey: 'sk-provider-key'
        models: [your-model]
        aliases:
          fast-model: your-model
```

### Quality profile example

```yaml
quality:
  profiles:
    explainer:
      prompt: quality_score
      maxChars: 8000
      dimensions:
        - {name: clarity, weight: 0.4, description: Clear structure and plain language}
        - {name: evidence, weight: 0.3, description: Concrete facts and examples}
```

## Related

- [Getting started](getting-started.md)
- [CLI reference](cli.md)
- [Multi-tenant and auth](guides/multi-tenant.md)
- [Model proxy](guides/token-proxy.md)
- [Contracts](contracts.md)
