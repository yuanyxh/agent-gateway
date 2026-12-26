# agent-gateway

English | [简体中文](README.zh.md)

[![CI](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A self-hosted AI capability layer for desktop agents. It provides what an agent needs beyond the model itself — durable memory, code intelligence, web access, content quality scoring and a model gateway — behind MCP and plain HTTP.

The package runs as a standalone Python service or as a subprocess of a larger host. It does not depend on a desktop framework; hosts integrate through MCP tools, HTTP endpoints and generated JSON contracts instead of importing internals.

> Status: 0.1.0. The public surface is usable, but interfaces may still change between minor releases.

## Features

### Durable memory

- **Two-tier storage.** The hot layer keeps raw facts in mem0 backed by an embedded Qdrant collection; the cold layer indexes consolidated knowledge in a separate collection. Both share one embedder and one local vector store.
- **Write-time hygiene.** Near-duplicate facts are deduplicated, contradictions are checked, and facts from one episode are grouped so related context is recalled together.
- **Lifecycle control.** Memories move through active, superseded, archived and deleted states. Important entries can be protected, and superseded versions stay traceable instead of being overwritten.
- **Memory graph.** A SQLite graph records version chains, episode membership, derivation, contradictions, related entries, synapses and facts, and exposes them through `memory_graph` and `memory_expand`.
- **Bounded growth.** Scheduled jobs archive stale entries, consolidate summaries and fold summary budgets so the hot layer does not grow without limit.
- **Associative network.** Episode groups become neurons joined by weighted synapses built by a daily vector-neighbour search plus LLM review. Edges use raw cosine with a configurable gate (`retrieval.network.minSynapseWeight`, default 0.62) and sparse engram codes rank candidates. Recall spreads through attractor activation, co-recalled memories reinforce synapses, and nightly replay adds low-weight inferred edges (revoked after 14 days without review). The weekly pass tiers neurons into active, warm, archive and trash with timed physical cleanup.
- **Memory anchors.** Entities with durable evidence are promoted to anchors; one implicit self anchor uses canonical name `self` and a stable id derived by the shared uuid5 entity rule from the legacy entity name (no UUID literal). Runtime resolution reads only stored role/source values; v7 legacy alias classification is frozen inside the migration module, and `ensure_default_anchors` performs no language-based tagging. Fact extraction marks first-person self-reference in any language with `role="self"` and reserved name `self`, preserves the original surface forms verbatim as self-reference aliases, and never depends on a hardcoded pronoun word list; single Han-character self-reference aliases use word-boundary tokenization with a Unicode script-boundary fallback to reject compounds, while generic labels stay exact-resolution-only and are excluded from recall matching. `anchor_worthy` defaults to false and follows an open decision tree: the source core must directly state a general profile attribute the subject keeps across contexts, the proposition must be an attribute sentence rather than a situational sentence, and attribution must belong to the subject itself rather than external environment or non-subject states, lists or affiliations; context-independent profile value and all gates must hold. Source genre does not determine truth, and a source core that corrects or confirms a lasting attribute may qualify. Instructions, rules, style constraints, requirements on assistant behavior and memory-system metadata are not subject profile facts. Second-hand relay or citation of another memory, record, label or another party's conclusion, or citing a preference or evaluation as background, basis or reason for the current task, is not a direct statement by the current source. Long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes; specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject. Configurations, identifiers, lists, affiliations or operation records of external environment, tools, devices, accounts, platforms or project state remain excluded. Where the source describes software, tools, terminals or devices as the current state, availability or list of a machine, system, configuration or operating environment, or infers the subject's use of a tool from a scenario, operation or problem-handling context, it is external environment context and not a subject profile, and is not true merely because the source says only, use or long-term or because the object objectively exists in the subject's environment; such an environment list excludes personal items the source directly states the subject owns or uses long-term, and personal holdings stated across multiple items, as separate parts or with specification details remain lasting attributes. The statement-focus requirement is met only when the source core directly states the subject's own long-term attribute, preference or holding, not machine or scenario state or an operation record; the source genre need not be a profile introduction, and a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context meets that focus. A source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is a situational sentence or current state and must not be upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time. A view, theory, concept, principle or design claim the subject raises about a specific topic, object or matter is topic content or a situational sentence, even when written as the subject's view, philosophy, long-term principle, preference or standard, and is not upgraded by a single sharing or discussion context into a general tendency. A fact about a long-term responsibility or relationship itself, including its start/end time and affiliation details, is part of that lasting attribute and does not automatically become situational because it contains a date, project or relationship name; a long-term responsibility or relationship may still be a lasting attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself. No preset whitelist of domains, attributes, categories, keywords or source-title keywords and no binding between `anchor_worthy` and `category`. Candidates initially judged true go through independent `anchor_validate` semantic review with source memory title/context/fact on both write and rejudge paths, where `anchor_worthy=true` requires source text plus `subject_bound`, `session_independent`, `source_direct`, `source_about_subject`, `personal_attribute`, `stable_general`, `profile_value` and a non-empty traceable `anchor_reason` together, an explicit `anchor_worthy=false` or any required gate explicitly `0` writes false, while missing or `None` gates, an empty reason, missing source text, an incomplete response, or unavailable/failed validation stays unjudged `anchor_worthy=NULL` for automatic retry. Anchors resolve from query text by exact alias first, then same-model vector similarity (cosine ≥ 0.55), and inject bounded profiles into `recall`; `anchor_get` and `anchor_list` expose the full profile and catalogue. Fact extraction and contradiction checks use raw content only.

### Retrieval

- Dense hot memory, dense cold memory, a full-scan lexical memory arm, notes keyword fallback and the associative arm are fused and gated by one pipeline.
- `LexicalMemoryArm` scans active `memory_nodes` rows with IDF-weighted raw terms and CJK bigrams, caps scores at 0.60 and only fills gaps left by semantic candidates. `SemanticArm` also matches `entity_aliases`.
- Recall latency path: hot-layer metadata updates merge the Qdrant payload in place (filtering identity keys and writing UTC `updated_at`) instead of calling mem0 `update`, which re-embeds the full text; mem0 query embeddings reuse the `embed_query` cache, reranking uses `min(8, CPU)` threads, the anchor stage runs alongside the pipeline, and episode expansion runs its four branches in parallel without changing recall thresholds, fusion weights or ranking semantics.
- Relevance floors are calibrated per embedding model and can be re-calibrated when the model changes.
- Pipeline limits, lexical scoring, recall expansion, associative spread, attractor weights, network gates and search ranking thresholds live under `retrieval.*` in `agent-gateway.yaml`; each signal has an independent switch and omitted keys keep baseline values.
- Recall responses are layered: `results` holds confirmed hits only (may be empty), `candidates` holds unconfirmed entry points with a `reason` (`below_floor` or `filter_miss`), and `status` is `ok`, `weak_match`, `candidates_only` or `empty`. Rows the reranker rejects are dropped. A below-floor near miss the reranker accepts takes a free slot with `promoted_candidate` and reports `weak_match`; without a free slot it stays a `below_floor` candidate. Rerank-rejected lexical-memory hits return to `results` with `rerank_rescued`, and rescued rows never outrank rerank-passed rows. Trace metadata joins a result back to its arms; failed web reads record `error_code` as trace `error`.

### Project intelligence

- A resident tree-sitter indexer builds a per-project symbol and call graph for Python, Swift, JavaScript/TypeScript/TSX, Java, Kotlin, Objective-C and Vue.
- `project_lookup` returns definitions with one-hop caller context; `project_impact` walks callers or callees to show what a change touches.
- Project inference for workspace paths uses configured names from `memory.projects` (or the `MEMORY_PROJECTS` JSON variable), falling back to repository directory names.

### Web access

- `websearch_engine` queries configurable search engines (Bing, DuckDuckGo, Brave, Sogou, 360, Baidu, Marginalia); Google can be plugged in through an external command provider. Search caching, per-engine rate limits and optional top-page fetching are built in.
- `read_url` converts pages to Markdown with trafilatura, falls back to a lighter converter for short or empty pages, and discards boilerplate. Extracted Markdown is normalized by resolving relative links against the fetched URL and reattaching detached heading text; the fallback converter preserves code-block indentation and blank lines. It prefers local fetching, then proxy tiers, then the host-injected offscreen renderer (`GATEWAY_RENDER_PROVIDER` only when `/api/read` is called with `render: true`), converting rendered HTML through the same chain.
- Failed reads return `ok: false`, `error_code`, `failure_kind` and `hint`. `failure_kind` is one of `paywall`, `network_ssl`, `network_error`, `fetch_failed`, `renderer_unavailable`, `render_timeout`, `render_failed`, `empty_content`, `login_shell`, `blocked` or `unknown`. Paywall detection scans converted content and HTTP 401/402/403 bodies for subscription markers; HTTP 402 or a marker on 401/403 fails with `paywall`. Plain 401/403/429 stay retryable through proxy tiers and collapse to `blocked` when every tier fails. Hosts rejected with `unsupported_site` come from `read.unsupportedHosts` (or `READ_UNSUPPORTED_HOSTS` JSON); the default list is empty.

### Content quality scoring

- `services/quality` scores raw content through a configurable pipeline: deterministic rule gates followed by a plugin engine chain (`rules`, `llm`; custom engines register by name). The rules engine measures body structure on the original text: short text, link-heavy and low line-variety signals, reference/README-like pages (code, tables and links dominate while continuous prose stays below `quality.rules.referenceProseCeiling`) and pages with too little prose (`minProseChars` / `minProseRatio`). Structural rejects short-circuit with score 0 and never call the LLM.
- Profiles define prompt, max input chars, engine chain and weighted dimensions. The default profile scores depth, originality, evidence, density and actionability as 0–100 integers and aggregates a weighted overall score. The LLM response must also declare content `form` (`article`, `announcement`, `reference`, `news_brief`, `aggregation`, `other`), four quality gates (`analysis`, `mechanism`, `evidence`, `value`) and verbatim `evidence` quotes for every true gate; quotes are verified against the body (missing or paraphrased quotes fail that gate and retry the call). Non-article forms are capped at `nonArticleCap` (default 45); article forms with fewer than three verified gates are capped at `gateDeficientCap` (default 55). `types` contains only configured `filter_types` hits backed by a verbatim body quote, never built-in labels.
- Each item carries `kind` (`article` or `digest`), `category` (`text`, `media`, `document`, `other`), `form`, `gates`, `types`, a required `deduction` string and `reasons`. Truncation is passed as a pre-check signal and part of the cache key.
- Results are isolated per item. Batch requests have a 180 s deadline by default, reject more than 50 items or 600000 total chars, and return partial results with per-item error codes.
- Configuration lives under `quality.*` with `QUALITY_*` env overrides: 60 s per LLM call, concurrency 4, two attempts, circuit breaker at 5 failures for 30 s, content-hash cache TTL 30 days and 30-day event retention in `quality.sqlite`. Observability includes `quality.log`, `GET /api/quality/stats?days=7`, `quality` status in `/health` and a trace id per response. Invalid LLM responses log `reason` (`json_not_object`, `missing_json_keys`, `invalid_fields`, `evidence_unverified`), `attempt/attempts` and safe details (missing keys, fields or gates) without user content or raw model output.

### Model gateway

- The token proxy accepts Anthropic- and OpenAI-shaped traffic on `/v1/*`, with `/open/*` and `/raw/*` aliases; `/raw` is transparent and skips every content rewrite.
- Requests are routed by exact model name across multiple providers; provider `aliases` map a requested alias to a real model (the upstream model is rewritten to the target, `route_reason=alias_match`, and `api_usage.requested_model` is stored separately from `model`). Provider URLs are base URLs without the protocol path, and the proxy appends `v1/messages` or `v1/chat/completions` according to the client and provider formats.
- Streaming responses, `gzip`/`deflate`/`br`/`zstd` decoding, SSE usage extraction and per-request accounting are handled in one place.
- Optional request/response rewrites include rule injection into every real user message, tool-output compaction, repeated skill de-duplication and a per-request annotation of what was rewritten. Request profiles bypass every content rewrite and can override the routing model: the Claude Code safety-classifier profile (allowlisted client, non-streaming, no tools, at most two messages) skips all rewrites and reroutes to the configured classifier model (`server.proxy.classifierModel` / `MODEL_PROXY_CLASSIFIER_MODEL`; empty keeps the requested model) so strict verdict formats stay intact; the classifier profile also raises small `max_tokens` values to 256, retries the upstream once when the verdict is empty, unlabelled, non-text, or malformed JSON, and normalizes a unique unambiguous `<severity>N</severity>` verdict on non-stream 200 responses (unrepairable output passes through unchanged, fail-closed, with shape-only logging), with all Claude-specific logic in `proxy_claude_classifier.py`; structured JSON-only replies also skip the annotation.
- Usage is stored in SQLite and exposed through `/usage/summary`, `/usage/tools` and `/usage/layers`. Every request gets a trace id: the response carries `X-Trace-Id`, and the same id lands in the usage and gateway-log tables.
- Direct LLM calls share one client: the read timeout comes from `llm.timeout` with a short connect cap, while transient failures (timeouts, connection/protocol errors, HTTP 429 and 5xx) retry with exponential backoff up to two total attempts only for background callers; HTTP 400/401/402/403 and other failures never retry. Failures carry structured kinds (`timeout_read`/`timeout_connect`/`timeout_write`/`timeout_pool`, `connection`, `protocol`, `http_auth`/`http_quota`/`http_rate_limit`/`http_client`/`http_server`, `invalid_response`, `no_choices`, `no_content`, `empty`, `truncated`, `unconfigured`, `unknown`) and structured JSON-line logs in `llm_client.log` (`llm_call_ok`/`llm_call_retry`/`llm_call_failed`/`llm_not_configured` with timestamp, label, kind, attempt/attempts, duration and retry delay). The failure taxonomy, retry constants, HTTP status classification and system-prompt fold template are defined once in `core/llm_contract.py` and exported through `contracts/prompts.json` for host-generated constants.

### Service mesh

- Agents can find and message each other across processes and machines through cards stored as JSON files under `server.mesh.dataDir`, exposed as `/mesh/*` REST routes and eight `service_*` MCP tools.
- A card without a heartbeat for `heartbeatTtlSeconds` expires but stays readable until deregistered. Delivery is best-effort: failures return `target_offline` (with `startable`) or `peer_unreachable`.
- When `server.mcp.bind` is not loopback, `server.mesh.token` is required: REST, MCP and `/mesh/*` all demand `Authorization: Bearer <token>`, and the server refuses to start without one.

### Local-first operation

- `agent-gateway.yaml` is the single configuration source; environment variables override individual values.
- Vector data, caches, logs and SQLite databases stay under `GATEWAY_HOME` and `GATEWAY_CACHE`.
- No hosted control plane and no telemetry. The embedding model is downloaded once and then served from the local cache.

## Architecture

```mermaid
flowchart TD
    Client["Desktop agent / MCP client"] -->|MCP streamable HTTP| Edge["services.edge.server"]
    Client -->|HTTP| REST["/api/*"]
    Client -->|Anthropic / OpenAI traffic| Proxy["services.proxy.token_proxy"]

    Edge -->|IPC| Worker["services.memory.worker"]
    Edge -->|IPC| Scheduler["services.scheduler.worker"]
    Edge --> Web["Search / read"]
    Edge --> Mesh["Mesh registry"]
    Worker --> Memory["Hot + cold memory"]
    Worker --> Graph["Code graph / notes"]
    REST --> LLM["llm.client"]
    REST --> Summ["Summarize"]
    REST --> Quality["Quality scorer"]
    Proxy --> Upstream["LLM providers"]

    Memory --> Qdrant[("Qdrant (local)")]
    Memory --> MemGraph[("SQLite memory graph")]
    Graph --> TS["tree-sitter"]
    Web --> Fetch["trafilatura / HTTP"]
```

| Module | Path | Responsibility |
| --- | --- | --- |
| CLI | `src/agent_gateway/cli/` | `agent-gateway` entry, service supervision, contract export |
| Core | `src/agent_gateway/core/` | Config, paths, logging, ports, prompts, l10n, lifecycle constants |
| LLM | `src/agent_gateway/llm/` | One exit point for model calls |
| Edge | `src/agent_gateway/services/edge/` | MCP/REST/Mesh entry, tenant routing, IPC clients |
| Workers | `src/agent_gateway/services/memory/`, `scheduler/`, `runtime/`, `ipc/` | Memory/scheduler worker processes, runtime and IPC |
| Protocol | `src/agent_gateway/services/mcp/`, `protocol/`, `rest/` | Tool handlers and shared REST/tool registries |
| Memory | `src/agent_gateway/services/memory/` | Memory graph, anchors, facts, links, network, retention, consolidation |
| Retrieval | `src/agent_gateway/services/retrieval/` | Pipeline, arms, fusion, gating, calibration, tracing |
| Graph | `src/agent_gateway/services/graph/` | tree-sitter indexer, resolvers, language parsers |
| Search / read | `src/agent_gateway/services/search/`, `read/`, `fetch/`, `markdown/` | Engine registry, page retrieval, Markdown conversion |
| Proxy | `src/agent_gateway/services/proxy/` | Token proxy, provider routing, rewrites, usage accounting |
| Quality | `src/agent_gateway/services/quality/` | Content quality scoring, cache, stats |
| Summarize | `src/agent_gateway/services/summarize/` | Memory summarization pipeline |
| Mesh | `src/agent_gateway/services/mesh/` | Service cards, peer routing, messaging |

`llm.client` is the single model-call exit point. An optional system prompt is folded with the content into one user message (`---system_prompts` … `---system_prompts`, then `---content` … `---content`); an empty system prompt keeps plain content, and no `role=system` message is sent.

## Requirements

- Python 3.12 or newer.
- A local directory for Qdrant data and the embedding model cache.
- No Node.js or JavaScript runtime is required; the graph indexer and all services are pure Python plus tree-sitter grammars.

## Install

From source:

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
. .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

The `memory` extra depends on `mem0ai[nlp]>=2.2,<3.0`, which pulls in spaCy; `requirements.lock` records the resolved dependency set.

Extras are additive; install the ones for the features you use:

| Extra | Installs |
| --- | --- |
| `server` | MCP server, HTTP layer, page extraction |
| `memory` | `mem0ai[nlp]` (pulls in spaCy), fastembed, numpy, Qdrant client |
| `proxy` | aiohttp and Brotli/zstd decoders |
| `dev` | mypy and pip-audit (development only) |

Build a wheel for distribution:

```bash
python -m build
```

The wheel includes prompts and locale files, so a host can install it into an isolated environment without copying source files.

## Quick start

Create a configuration root:

```bash
mkdir -p ~/.config/agent-gateway
export GATEWAY_HOME="$HOME/.config/agent-gateway"
```

Write `~/.config/agent-gateway/agent-gateway.yaml`:

```yaml
server:
  mcp:
    enabled: true
  proxy:
    enabled: false

memory:
  qdrantPath: ~/.config/agent-gateway/data/qdrant
  embedder:
    model: sentence-transformers/all-MiniLM-L6-v2

notes:
  dir: ~/notes
```

Check the environment and start the MCP service:

```bash
agent-gateway --check
agent-gateway --serve --service mcp
```

The first start downloads the embedding model into the cache. The service listens on `http://127.0.0.1:9001`; point an MCP client at the streamable HTTP endpoint:

```json
{
  "mcpServers": {
    "agent-gateway": {
      "url": "http://127.0.0.1:9001/mcp"
    }
  }
}
```

`/health` reports liveness. If `server.mcp.port` is `0`, the CLI probes for a free port and records it under `GATEWAY_HOME/runtime/`. Start both services with `--serve` (default `--service all`).

### Enable the model gateway

Add one or more providers and start the proxy:

```yaml
server:
  proxy:
    enabled: true
    port: 8613
    providers:
      - name: anthropic
        url: https://api.anthropic.com
        apiFormat: anthropic
        apiKey: "your-key"
        models: [claude-sonnet-5-5]
```

```bash
agent-gateway --serve --service proxy
```

Point the client's base URL at `http://127.0.0.1:8613`.

### Configure content quality scoring

The REST endpoints work with built-in defaults. Override them under `quality`:

```yaml
quality:
  enabled: true
  pipeline: [rules, llm]
  llm:
    timeout: 60
    maxTokens: 1024
    concurrency: 4
    maxAttempts: 2
    circuitThreshold: 5
    circuitCooldown: 30
  rules:
    minChars: 200
    minProseChars: 400
    minProseRatio: 0.30
    referenceRatio: 0.45
    referenceProseCeiling: 0.30
    nonArticleCap: 45
    gateDeficientCap: 55
    linkHeavyRatio: 0.5
    lowVarietyMinLines: 5
    lowVarietyRatio: 0.5
  cache:
    enabled: true
    ttlDays: 30
    maxEntries: 20000
  observe:
    statsRetentionDays: 30
  profiles:
    default:
      prompt: quality_score
      maxChars: 12000
      dimensions:
        - {name: depth, weight: 0.25, description: Technical depth}
        - {name: originality, weight: 0.20, description: Original insight}
        - {name: evidence, weight: 0.20, description: Concrete facts}
        - {name: density, weight: 0.20, description: Information density}
        - {name: actionability, weight: 0.15, description: Actionable methods}
```

`quality.enabled`, `pipeline`, `llm`, `cache` and `observe` have `QUALITY_*` env overrides; `quality.rules.*` keys are read from `agent-gateway.yaml` (except `minChars`, which also has `QUALITY_RULES_MIN_CHARS`). To add an engine, implement the `ScorerEngine.evaluate` protocol in `services/quality/engines.py`, register it with `register_engine(name, factory)`, and list the name in `quality.pipeline` or a profile's `engines`.

## MCP tools

The server exposes 16 core tools:

| Tool | Purpose |
| --- | --- |
| `remember` | Write one fact with context, type, sources, importance and lifecycle links |
| `remember_batch` | Write several facts in one call |
| `recall` | Search hot memory, cold knowledge and notes; matched anchors are returned in `anchors` |
| `memory_get` | Read one memory by id, including archived entries |
| `memory_expand` | Walk the in-memory neuron graph from one memory id without SQL, embedding or LLM calls |
| `memory_graph` | Follow version, episode, derivation, dispute, mention, synapse or associative edges |
| `anchor_get` | Read one memory anchor with all anchor-worthy facts, evidence, up to three-hop related anchor profiles and cached summary (`refresh` enqueues async refresh) |
| `anchor_list` | List active memory anchors with summary previews/status; the implicit self anchor is hidden unless requested |
| `catch_up` | Read recent memories since a number of days, with pagination |
| `forget` | Delete a memory or knowledge point |
| `set_memory_processed` | Set or clear processing bits on memories |
| `project_lookup` | Find a symbol or file definition with one-hop callers |
| `project_impact` | Walk callers or callees to estimate change impact |
| `websearch_engine` | Search the web and optionally fetch top pages as Markdown |
| `read_url` | Convert a page to Markdown, with optional proxy tiers and host renderer |
| `tool_resource` | Load a packaged reference or script when instructed |

The eight mesh tools wrap the `/mesh/*` API: `service_register`, `service_deregister`, `service_list`, `service_probe`, `service_send`, `service_inbox`, `service_heartbeat` and `service_start`.

Skills found under `<notes>/MCP/Skills` are also exposed as zero-argument tools.

## HTTP API

The MCP service exposes generic REST capabilities on the same port:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness, including quality status |
| `POST` | `/api/summarize` | Summarize text with an instruction |
| `POST` | `/api/read` | Fetch a URL as Markdown |
| `POST` | `/api/llm/chat` | Run one LLM turn |
| `POST` | `/api/quality/score` | Score one content item |
| `POST` | `/api/quality/score_batch` | Score up to 50 items with per-item results |
| `GET` | `/api/quality/stats` | Quality counters, score buckets, latency, errors |
| `POST` | `/api/memory/add_knowledge` | Add a cold-layer knowledge entry |
| `GET` | `/api/memories/recent` | List recent memories with cursor/offset pagination (`truncated`/`has_more`/`next_offset`); invalid timestamps are skipped and counted |
| `POST` | `/api/memories/processed` | Update memory processing state |
| `POST` | `/api/memories/status` | Set lifecycle status |
| `GET` | `/api/memories/archive` | Archive relocation status (`hot_archived`, `archive_points`) |
| `POST` | `/api/memories/archive` | Trigger archive relocation: `action` is `run` or `rollback` |
| `GET` | `/api/memory/schedules` | Read-only archive/consolidation/replay/reconcile scheduler status with trace fields |
| `POST` | `/api/memory/snapshot/export` | Export cold/hot Qdrant stores to resumable shards and `manifest.json` |
| `POST` | `/api/memory/snapshot/restore` | Validate and atomically restore a snapshot into cold/hot Qdrant roots |
| `POST` | `/api/consolidation/run` | Run consolidation, optionally dry-run |
| `GET` | `/api/retrieval/stats` | Retrieval counters |
| `POST` | `/api/retrieval/rebuild` | Rebuild a vector index |
| `GET` | `/api/retrieval/rebuild/status` | Rebuild progress |
| `POST` | `/api/retrieval/diagnose` | Diagnose retrieval for a query |
| `POST` | `/api/retrieval/calibrate` | Calibrate relevance floors |

Archived hot points are always physically relocated during the archive pass to the sibling archive collection; `POST /api/memories/archive` supports `run` (trigger an archive pass) and `rollback` (move every archived point back to hot). `memory_get` and lifecycle restore read/move points across hot and archive.

Memory snapshots also run fully offline through the `memorySnapshot` module entry (`export`, `restore`, `validate`), so a host Setup can validate or restore before starting the MCP service. The archive-relative snapshot directory is `snapshots/memory`; manifests carry schema/embedder identity, collection vector configs and point counts, and restore validates the full snapshot before swapping staging roots and moving old data to `.trash`. Incomplete snapshots resume from saved shards/cursors (including when the hot root does not exist yet); a failed snapshot re-export archives the old target under `.trash` and rebuilds from source. Offline export succeeds without a running server and returns `snapshot_locked` when another process holds the local Qdrant lock.

The token proxy adds:

| Method | Path | Purpose |
| --- | --- | --- |
| Any | `/v1/{path}` | Anthropic/OpenAI-compatible forwarding |
| Any | `/open/{path}` | Legacy alias |
| Any | `/raw/{path}` | Transparent forwarding without rewrites |
| `GET` | `/health` | Liveness |
| `GET` | `/usage/summary` | Token usage summary |
| `GET` | `/usage/tools` | Per-tool call counts |
| `GET` | `/usage/layers` | Request-level usage records |

### Service mesh routes

The same MCP port serves `/mesh/*`. Cards are JSON files under `server.mesh.dataDir`; a card without a heartbeat for `heartbeatTtlSeconds` expires but stays readable until deregistered.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/mesh/register` | Register or update a card (loopback only) |
| `POST` | `/mesh/deregister` | Move a card to `.trash` (loopback only) |
| `POST` | `/mesh/send` | Deliver a message, forwarding to a peer when owned elsewhere |
| `POST` | `/mesh/heartbeat` | Refresh liveness and optional status |
| `GET` | `/mesh/services` | List cards, merging reachable peers |
| `GET` | `/mesh/services/{id}` | Read one card |
| `GET` | `/mesh/health` | Mesh liveness |

`server.mesh.peers[].name` must equal the peer's own `server.mesh.gatewayId`. When `server.mcp.bind` is not loopback, `server.mesh.token` is required and `server.mesh.advertiseUrl` should be set to the reachable base URL remote clients use, such as `http://192.168.1.10:9001`. The URL must include an `http://` or `https://` scheme; values without a scheme are ignored with a startup warning. It seeds the Host/Origin allowlist; when omitted, it is derived from `server.mcp.bind` (or the hostname for `0.0.0.0`/`::`) and the listening port, and a non-loopback bind logs a startup warning. Host/Origin checks are centralized in the outer security middleware for MCP (`/`, `/mcp`), REST, and mesh routes: requests with a valid token are accepted with any well-formed Host while Origin validation still applies, and loopback requests with an untrusted Host or Origin are still rejected.

```yaml
server:
  mcp:
    bind: 127.0.0.1
  mesh:
    enabled: true
    gatewayId: gw-local
    dataDir: ~/.config/agent-gateway/mesh
    advertiseUrl: http://192.168.1.10:9001
    heartbeatTtlSeconds: 120
    peers:
      - name: gw-b
        baseUrl: http://10.0.0.2:9001
```

## Configuration

`agent-gateway` reads `$GATEWAY_HOME/agent-gateway.yaml` unless `GATEWAY_CONFIG` points to another file. An environment variable always wins over the YAML value; the YAML value wins over the built-in default. All keys listed in `contracts/config.json` — including `QDRANT_PATH`, `QDRANT_URL`, `QDRANT_API_KEY`, `FASTEMBED_CACHE_PATH`, `EMBEDDER_MODEL`, `EMBEDDER_IDLE_UNLOAD_SECONDS`, `MCP_SYNONYMS`, `MCP_TOOL_DEFAULTS` and `MODEL_PROXY_*` — resolve through the single `core.config` entry point; defaults derive from `GATEWAY_HOME`/`GATEWAY_CACHE` (`<GATEWAY_HOME>/data/qdrant`, `<GATEWAY_CACHE>/fastembed`) and the gateway starts without any host-injected values for them; the dense embedder and the Qdrant/bm25 sparse encoder both load from this cache directory. YAML `server.proxy.clientAccel` and `server.proxy.clientText` accept both `replaceDefaults` and `replace_defaults`, mapped to the loader's `replace_defaults` flag (default false).

| Variable | Purpose |
| --- | --- |
| `GATEWAY_HOME` | State root; defaults to `~/.config/agent-gateway` |
| `GATEWAY_CONFIG` | Explicit config file |
| `GATEWAY_CACHE` | Cache root; defaults to `~/.cache/agent-gateway` |
| `GATEWAY_PROJECT_DIR` | Relative project state dir under tenant root; when unset the default resolves to `<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/` |
| `GATEWAY_LANG`, `GATEWAY_LOG_MAX_SIZE`, `GATEWAY_LOG_BACKUP_COUNT` | Language and log rotation |
| `MCP_PORT`, `MODEL_PROXY_PORT` | Service ports |
| `QDRANT_PATH`, `QDRANT_URL`, `QDRANT_API_KEY`, `FASTEMBED_CACHE_PATH`, `EMBEDDER_MODEL`, `EMBEDDER_DOC_PREFIX`, `EMBEDDER_QUERY_PREFIX` | Vector storage and embedder |
| `GATEWAY_TENANTS`, `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, `GATEWAY_USER_ID` | Multi-tenant contexts for edge and worker roles |
| `AI_API_KEY`, `AI_LLM_TIMEOUT`, `SUMMARY_MODEL`, `SUMMARY_API_URL` | Model access |
| `RETRIEVAL_TRACE`, `RETRIEVAL_TRACE_DAYS` | Retrieval tracing |
| `GATEWAY_SEARCH_*` | Engine list, order, providers and runtime limits |
| `QUALITY_*` | Content quality scoring switches, budgets, cache and profiles |
| `MEMORY_PROJECTS` | JSON array of project names used for path-based project inference |
| `MEMORY_ANCHORS_*` | Memory anchor promotion, fuzzy matching and recall injection limits |
| `READ_UNSUPPORTED_HOSTS` | JSON array of hosts rejected by `read_url` (`unsupported_site`) |
| `GATEWAY_RENDER_PROVIDER` | Host-injected offscreen renderer command for `/api/read` |

Setting `EMBEDDER_DOC_PREFIX` or `EMBEDDER_QUERY_PREFIX` changes the embedding input. Deployments that enable either prefix must call `POST /api/retrieval/rebuild` with `target=hot` after upgrading so vectors written without prefixes are re-embedded; deployments with both unset are unaffected.

Setting `memory.qdrantUrl` (or `QDRANT_URL`) switches memory storage to a shared Qdrant service; `memory.qdrantApiKey` (or `QDRANT_API_KEY`) supplies its API key. Shared mode namespaces hot and cold collections per tenant and restricts snapshot export/restore and retrieval rebuild to the current tenant collections; when unset, storage keeps the per-root local Qdrant path and legacy collection names.

Main `agent-gateway.yaml` sections:

| Section | Contents |
| --- | --- |
| `llm` | API key, base URL, model, timeout |
| `language`, `logging` | UI/prompt language and log rotation |
| `server.mcp`, `server.proxy` | Enable switches, ports, providers, client acceleration, classifier model, output filter, tool-output dedup, response annotation |
| `server.auth` | Per-tenant `local`/`jwt` mode, issuer/audience/JWKS/algorithm/clock skew/claim names |
| `server.mesh` | Gateway id, data dir, heartbeat TTL, peers, token |
| `memory`, `notes` | Qdrant, embedder, memory limits, protect threshold, anchors, neuron/brain tuning, note paths and rules |
| `search`, `quality` | Search engines and rate limits; quality pipeline, profiles, LLM, rules, cache and stats |
| `retrieval`, `read`, `summary`, `graph` | Retrieval pipeline and tuning; reader restrictions and markers; summarization; project graph |

Project-level declarative configuration lives in `<project>/.agent-gateway/config.json` (only v2 is accepted: `version: 2` with `graph.*`, `project`, `ownership` and `memory`; v1 top-level keys are rejected; secret-like keys are rejected; unknown fields are preserved; changes hot-reload by stat fingerprint); per-tenant graph state defaults to `<tenant_root>/projects/<sha256(realpath(project_root))[:16]>/` with relative-only `graph.stateDir`/`GATEWAY_PROJECT_DIR`, named tenants must set matching `ownership.tenant`, and `memory.scope` selects personal or an authorized shared scope. Old `<project>/.agent-gateway/graph.sqlite` is not migrated. Projects must be registered in `<tenant_root>/projects.json` or the tenant config `projects` list (`project_id`/`root`/`tenant_id`) via `agent-gateway projects register --project-id <id> --root <path>` (inspect with `agent-gateway projects list [--json]`); `project_lookup`/`project_impact` and graph refresh accept only a `project_id` or registered path, unregistered paths, `..` and symlink escapes return `project_path_denied`, and a corrupt registry is moved to Trash while requests are denied. Provider `aliases` (alias → real model) route requests whose alias is not an exact `models` match, rewriting the upstream model to the real target; `recall` accepts `project_path`/`project_id` and applies the project `memory.retrievalMode` within the caller's authorized scopes. Schema v13 upgrades create `<db>.pre-v13-*` (and earlier version) backups, add `owner_user_id` to self entities/anchors/aliases (personal legacy self entities/anchors/aliases converge to the scope canonical self id with idempotent connect-time repair of existing v13 databases; shared self is per-user; unattributable legacy shared self becomes `role=legacy_self` and is hidden from self queries); v12 scope backfill remains `<db>.pre-v12-*`/`<db>.pre-scope-*`; `scripts/migrate_memory_scope.py --db <path> --dry-run|--apply [--limit N] [--cursor C]` and `scripts/migrate_cold_scope.py --cursor` support bounded resumable backfill; snapshot export accepts `scope_ids="all"`/`full_tenant` and the manifest records `tenant_id`/`scope_ids`. Named tenants must set `server.auth.mode: jwt` explicitly (`local` is only allowed for the local tenant and only accepts loopback); `jwt` verifies `Authorization: Bearer` against `server.auth.jwt.*` (JWKS TTL/stale/min-refresh/fetch-timeout configurable; https or loopback http only) and returns `401 invalid_token`/`401 unauthorized`. JWT `scope_ids` are readable; writes require `writable_scope_ids` (default personal only; an explicit empty array grants zero write access), with `403 scope_forbidden` on denial. JWT mode requires `server.auth.members` (explicit list or `["*"]`); `agent-gateway members list|add|remove` maintains it atomically; `agent-gateway tenants validate` checks tables/config. Multi-tenant workers are launched per tenant via `agent-gateway supervisor run`; direct memory/scheduler workers reject multi-tenant tables with exit 2. Admin-only routes include promotion (`POST /api/memories/promote`, `POST /api/memory/network/promote`, CLI `memories promote`), management endpoints and full-tenant snapshot; high-cost routes are rate limited per `(tenant,user)` with `429 rate_limited` and `Retry-After`. `server.mesh.token` is only for gateway-to-gateway mesh and is mandatory when binding non-loopback with mesh enabled.

Optional tuning keys under `memory.dedupe.*`, `memory.episode.*`, `memory.contradiction.*`, `memory.strength.*`, `memory.forgetting.*`, `summary.*` and `read.*Markers` override built-in defaults when present; omitted keys keep baseline values.

`memory.neuron` configures the associative network: `enabled`, `build` and `maintenance` gates, spread `maxDepth` / `beam` / `activationFloor`, tier retention `archiveDays` / `trashDays`, `llmPairs` per daily build, and `reviewConcurrency` for parallel LLM review batches.

`memory.brain` holds gateway-native switches (`pairMode` defaults to v3, `sparseFloor`, `attractor`, `forgetting`, `buffer`, `replay`, `semantic`). When a host persists `memory.brain` into `agent-gateway.yaml`, edit the user `agent-gateway.yaml` and restart. `neurons.centroid` must share the active `EMBEDDER_MODEL` space: after switching models, run `scripts/memory_centroids.py` (recomputes centroids and records the new `network_meta.embedder_tag`) and then `memory_brain_backfill.py --sparse --force`; synapse builds refuse a stored tag that differs from the active model.

`memory.anchors` controls memory anchors through `MEMORY_ANCHORS_*` overrides: `enabled`, `autoPromote`, `minMentions` (3), `minFactDegree` (2), `minImportance` (7), `autoMax` (200 active non-implicit anchors), `fuzzyMatch`, `fuzzyFloor` (0.55), and `recall.maxAnchors` (3), `recall.maxRelated` (3), `recall.maxChars` (2000), `recall.maxFacts` (8, clamped 1–20). Anchor relevance is fully local and never calls an LLM: active facts are scored by lexical overlap and profile prior in `profile_sort_key` order, coarse-filtered by cosine against persisted fact-level embeddings in `fact_embeddings` (missing or text-hash-changed rows are lazily backfilled with the active `EMBEDDER_MODEL`), core slots `residence`/`spouse` are kept directly up to 3 items, and the top 20 candidates are re-ranked by the local `bge-reranker-base-int8` CrossEncoder, keeping up to `maxFacts` positive scores; when the reranker is unavailable or fails it degrades to the local lexical/profile/vector fusion order. For observability `recall` adds `anchors_relevance` (engine, degraded, per-anchor pool/kept/filtered, vector_ready/missing/embedded, per-candidate edge_id with lexical/vector/profile/pre/rerank scores and stage, latency_ms) and logs an `[anchors] relevance` summary without queries or fact text. The graph schema version is 13 (scope tables, default personal-scope backfill, and per-user `owner_user_id` on self entities/anchors/aliases; pre-v13, pre-v12 and pre-scope backups): `anchors` and `entity_aliases` hold anchors, aliases, anchor `role` and alias `role`/`source` provenance, `memory_edges(type='fact')` adds open `category`/`slot`/`polarity`/`confidence` plus `anchor_worthy`/`anchor_reason`/`functional` with the partial indexes `idx_edges_fact_profile` and `idx_edges_fact_anchor`, `idx_nodes_episode` indexes `metadata.episode_id` for episode projection edges, and `entity_merges` audits resolved merges, while `fact_embeddings(edge_id, model, dims, text_hash, vector, updated_at)` persists anchor-worthy fact embeddings and recomputes them when embedder identity/dims or text hash changes, and `anchor_summaries(anchor_id, lang, content, facts_snapshot, facts_hash, model, prompt_sha256, fact_count, status, last_error, attempts, next_retry_at, updated_at)` caches anchor profile summaries (incremental delta recompute, local pruning of invalidated edges, trigger-based refresh with access fallback and failure backoff, plus scheduled maintenance that enqueues only active anchors with facts whose summaries are missing or stale, including clearing summaries after all facts are removed); `anchor_get` includes `related_profiles` up to three hops through active anchors only (`via_path` traceable, bounded truncation) and the cached summary, with read-only status at `GET /api/memory/anchor-summaries` and `[anchor_summary] refresh` logs. The implicit self anchor is identified by `role="self"`/`implicit=1` and stable entity id, with canonical name `self`; `entity_extract` emits `role="self"` plus original-language surface aliases and code normalizes by role, never by a built-in pronoun list. Only aliases with role `self_ref` participate in self recall matching; legacy generic labels and identity names (for example canonical labels or user ids) remain exact-resolution aliases only. Open descriptors are trimmed and lowercased without a fixed category or slot allowlist; `anchor_worthy` defaults to false and is not bound to category: source genre does not determine truth; the source core must directly state a lasting profile attribute, the proposition must be an attribute sentence rather than a situational one, attribution must belong to the subject itself, and context-independent profile value must hold; `anchor_worthy=true` requires source text non-empty plus `subject_bound`, `session_independent`, `source_direct`, `source_about_subject`, `personal_attribute`, `stable_general`, `profile_value` and a non-empty `anchor_reason` together; instructions/requirements/style constraints and memory-system metadata are false; second-hand relay or citation of another memory/record/label/another party's conclusion, or citing a preference/evaluation as background/basis/reason for the current task, is not a direct statement by the current source; long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes, and specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject; configurations, identifiers, lists, affiliations or operation records of external environment, tools, devices, accounts, platforms or project state remain false; no dimension/keyword/source-title whitelist; candidates initially judged true go through independent `anchor_validate` review on write and rejudge paths with source memory title/context/fact included, an explicit `anchor_worthy=false` or any required gate explicitly `0` resolves to false, while missing or `None` gates, an empty reason, missing source text, an incomplete response, or unavailable/failed validation stays `anchor_worthy=NULL` for automatic retry; the write path reads source from caller-provided memory text or `memory_nodes`, the rejudge path reads source from edge `metadata.evidence`, and large inputs are split into batches without silent truncation; a fact is single-value when it has a non-empty slot or the model marks it `functional`, while multi-value facts coexist. Only `anchor_worthy=true` facts enter profiles, recall and `anchor_list` (`fact_count` counts strong facts, `total_fact_count` counts all active fact edges); unjudged facts are excluded and reported through `unjudged_count`, and evidence-backed negative preferences remain anchor facts. Superseding or retiring memories closes facts supported only by retired evidence, recomputes mixed `supports`, and closes conflicting facts with `contradicts+1`. After upgrading an older graph database, historical NULL facts are automatically and boundedly rejudged by the hourly `consolidation_scheduler` tick: each tick handles at most 80 active fact edges in batches of at most 40 with concurrency at most 2, using `llm.timeout` with at most two total background attempts, calls no LLM when nothing is pending or the client is unconfigured, prioritizes new edges, keeps failed or unknown rows NULL, and stores additive `memory_edges.metadata` retry keys `anchor_rejudge_attempts` / `anchor_rejudge_next_at` with capped exponential backoff (base 3600s, cap 86400s); successful judgments clear the retry keys without touching other metadata. Write paths also keep `anchor_worthy` as NULL when extraction omits it, a true candidate lacks a grounded reason, or independent validation is unavailable, inconclusive or raises; NULL remains out of anchor profiles/recall and is counted in `unjudged_count`. `scripts/backfill_memory_facts.py --rejudge-anchors` reuses the same service implementation for manual paged bulk runs (start with `--dry-run`; a real run creates a `VACUUM INTO` backup). Until judged, old facts still work for normal non-anchor recall and fact conflict handling, are neither shown in anchor profiles/`anchor_list`/anchor recall nor treated as non-anchor, and are counted in `unjudged_count` (the first recall also logs an `anchor_worthy` NULL ratio warning and states that automatic rejudge will process them with bounded retry/backoff). Alias sync, default self anchor creation, legacy compatibility roles, promotion and embeddings can be backfilled with: <!-- overfit-allow: 配置默认值说明 -->

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_memory_anchors.py --db <memory_graph.sqlite> [--dry-run] [--limit N] [--user-id <id>] [--embeddings-only] [--force]
```

A real run first writes `memory_graph.pre-anchor-backfill-<stamp>.sqlite` via `VACUUM INTO`; `--dry-run` is read-only and reports the same counters. `--limit` caps vector updates only; `--embeddings-only` requires schema v5 and only recomputes embeddings.

Anchor fact embeddings can be prewarmed or inspected:

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_fact_embeddings.py --db <memory_graph.sqlite> [--apply] [--force] [--limit N] [--batch-size N]
```

Dry-run is read-only by default; `--apply` backs up `memory_graph.pre-fact-embeddings-<stamp>.sqlite` via `VACUUM INTO` before writing, skips facts already matching the `EMBEDDER_MODEL` identity and text hash, and is idempotent.

Anchor profile summaries can be prewarmed, paged or inspected:

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_anchor_summaries.py --db <memory_graph.sqlite> [--apply] [--force] [--limit N] [--cursor CURSOR] [--anchor NAME_OR_ID] [--status]
```

Dry-run is read-only by default; `--apply` backs up `memory_graph.pre-anchor-summary-<stamp>.sqlite` via `VACUUM INTO` before writing, chooses incremental or full mode from fact differences, and is idempotent.

Split legacy self anchors and aliases (including generic `User` label, the configured/current user id and explicit `--alias` values) are consolidated idempotently by:

```bash
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_self.py --db <memory_graph.sqlite> [--dry-run] [--user-id <id>] [--alias NAME ...] [--limit N] [--cursor CURSOR] [--refresh-embedding]
```

A real run writes `memory_graph.pre-self-migration-<stamp>.sqlite` via `VACUUM INTO` before changing rows; `--dry-run` is read-only. Paging reports `remaining`/`truncated`/`next_cursor`, merges reuse existing entity ids and update alias ownership in place, and re-running converges with no further merges.

Historical fact classification, extraction and entity merges can be backfilled with:

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_memory_facts.py --db <memory_graph.sqlite> [--dry-run] [--reclassify] [--rejudge-anchors] [--active-only] [--anchor-worthy-only] [--extract] [--merge-entities] [--merge-scope all|core] [--min-mentions N] [--rollback-invalid-merges] [--anchor NAME] [--limit N] [--cursor CURSOR] [--offset N] [--batch N] [--classify-batch N] [--concurrency 1..4] [--force]
```

A real run first writes `memory_graph.pre-fact-backfill-<stamp>.sqlite` via `VACUUM INTO`; `--rejudge-anchors` pages fact edges with `remaining`/`truncated`/`next_cursor`, and a failing or unjudged edge is counted without hiding remaining work; candidates initially judged true go through independent `anchor_validate` review, failed or unknown rows keep `anchor_worthy` NULL with retry metadata, and `--active-only` / `--anchor-worthy-only` narrow rejudge scope to active edges currently marked `anchor_worthy=1`; the manual path shares `services/memory/anchor_rejudge.py` with the automatic scheduler tick. Reconcile active facts against retired memories and disputes, including subject conflicts, with:

```bash
PYTHONPATH=src .venv/bin/python scripts/reconcile_memory_facts.py --db <memory_graph.sqlite> [--dry-run] [--limit N] [--cursor CURSOR] [--offset N] [--backup-dir DIR]
```

The reconcile script writes a `VACUUM INTO` backup before applying, is idempotent, and reports `truncated`/`remaining`/`next_cursor`.

Cold-layer graph nodes missing `metadata.fact` can be backfilled from the cold Qdrant `payload.content` with:

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_cold_fact.py --qdrant <qdrant-root> --collection knowledge_base_jinazh768 --db <memory_graph.sqlite> [--apply]
```

The default is a read-only dry run; `--apply` first copies a backup to `<db>.bak-<stamp>`, matches nodes by `metadata.point_id`/`legacy_ids`, skips nodes that already have `fact`, and is idempotent.

`contracts/env.json` is generated from the implementation and lists every environment variable the package reads. `contracts/entries.json` lists the module entry points a host can start, including `memorySnapshot`. `contracts/data.json` declares the persistent data files the gateway owns and whether the host archives them, and adds the memory schema version, migration registry, Qdrant roots/collection identities, embedder identity/catalog and snapshot layout. `contracts/prompts.json` lists every prompt under `prompts/<lang>/` with its `group` front-matter (`translation`/`rss`/`memory_summary`/`memory_brain`/`memory_anchor`/`quality`), placeholders, JSON output keys, languages and real per-language file SHA-256 hashes, plus prompt loader override priority (`<GATEWAY_HOME>/prompts/` is language-independent when `GATEWAY_HOME` points at the host config root), reload behavior, LLM request folding (`---system_prompts`/`---content`), retry/failure constants and `status_classification` from `core/llm_contract.py`, and the locale catalog; `group_metadata` exports each group id, display order and runtime (`swift`/`gateway`) as the single source for host-side generated group declarations. `contracts/graph.json` carries the graph engine version, schema version and language extensions. `contracts/conventions.json` exports the global protocol in `core/conventions.py`: naming/serialization, contract version negotiation, UTC RFC3339 millisecond timestamps, ID and trace rules, the namespaced error-code registry with HTTP status mapping, response envelopes, pagination/truncation fields, config priority and empty semantics, locks/atomic writes, health fields, log fields and listen/auth boundaries. `contracts/config.json` covers every configuration key read by the gateway (`_YAML_FALLBACKS`, `config.get`/`raw`/`yaml_value`, env_builder and tuning reads) with path, type, default, env mapping and serialization, owner (`shared`/`host`/`gateway`), writable scope, enum/constraints and the complete `search.*` tree; `core/config_schema.py` also provides unregistered-key discovery (`agent-gateway --check-config-schema`). `contracts/api.json` exports all HTTP routes across MCP server REST, mesh and proxy (request/response metadata, envelopes, registered error codes, health and streaming/SSE exceptions), including memory schedule status and snapshot endpoints. `contracts/tools.json` is introspected from the live MCP registration: all 24 static tool names, descriptions and input schemas plus defaults shared with `core.tool_defaults.arg_default`; user-installed skill tools are documented as dynamic. `contracts/graph-protocol.json` defines the graph indexer JSONL ops, response fields, registered reason codes, project `config.json` schema and stateDir rules. `contracts/runtime.json` defines `runtime/<service>.json` fields, health/readiness probes, expected health service values (`demo-mcp`/`ok`), ready-signal lines, fixed identifiers, service ports/names and polling fields. `contracts/memory.json` exports lifecycle statuses, processed bits, consolidation fold limits, cold/hot/archive collection names, retrieval thresholds, embedder identity and known-model catalog, scheduler status fields, and snapshot manifest/CLI/error semantics including the snapshot validation field lists (`embedder_identity_fields`, `store_ids`, `collection_required_fields`, `shard_required_fields`, `top_shard_required_fields`, `vector_config_kinds`). `contracts/proxy.json` covers proxy routes, JSON/SSE request-response formats, headers (`X-Trace-Id`), provider schema and usage tables. `contracts/quality.json` covers content categories/forms/gates, engines, request/response, logs/status and errors. `contracts/summarize.json` covers pipeline artifacts, exit/lock/idempotency rules, ledgers and dead letters, CLI entry, output status and file paths. `contracts/mesh.json` covers service-card and message fields, host-used kinds/transports/capabilities/statuses, registry and inbox layouts, transport/auth rules, routes and errors. `contracts/observability.json` is the cross-channel observability single source: 8 channels, 43 proxy events, controlled trace fields (internal-only, never exposed via API/tools), event/channel field uniqueness, trace and error vocabularies, and derived legacy logging fields. Every contract file has top-level `contract_version: 1`; `contracts/manifest.json` lists all seventeen contracts in fixed order (`env`, `entries`, `graph`, `data`, `prompts`, `conventions`, `config`, `api`, `tools`, `graph-protocol`, `runtime`, `memory`, `proxy`, `quality`, `summarize`, `mesh`, `observability`). Consumers can validate against these files instead of scanning source across repositories. See [docs/contracts.md](docs/contracts.md) for contract ownership, the 17-contract manifest order, the synchronization checklist, single-source constants and verification gates. `--check-contracts` compares `contracts/` byte-for-byte with a fresh export:

```bash
agent-gateway --export-contracts --contracts-out contracts
```

## Development

```bash
pip install -e ".[dev,proxy,memory,server]"
pip install ruff build

ruff format --check src tests scripts
ruff check src tests scripts
mypy
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
python -m build
agent-gateway --check
```

The same commands run in GitHub Actions. Enable the local hooks once:

```bash
git config core.hooksPath .githooks
```

`pre-commit` runs formatting, lint, and mypy checks; `commit-msg` enforces `type(scope): summary`. After the host saves a gateway prompt override it calls `POST /api/prompts/reload` to clear the `prompt_loader` in-process cache.

Run tests through the module entry with `PYTHONPATH=src` so `src/sitecustomize.py` and `tests/__init__.py` apply the isolated `GATEWAY_HOME`, `QDRANT_PATH`, and cache overrides; `-t .` is required. A single file can be run as `PYTHONPATH=src .venv/bin/python -m unittest tests.test_x` or `PYTHONPATH=src .venv/bin/python tests/test_x.py`. Bare `python tests/test_x.py` without `PYTHONPATH=src` skips the bootstrap and must not be used.

## Project layout

```text
src/agent_gateway/     package source
  cli/                 command line, service supervision, contract export
  core/                config, paths, logging, lifecycle constants
  llm/                 single model-call exit point
  services/            MCP, memory, retrieval, graph, search, read, proxy, quality, summarize, mesh
  prompts/             prompt templates per language
  locales/             UI strings per language
contracts/             generated JSON contracts for host integration
scripts/               maintenance and evaluation scripts (shared JSON-RPC client in _common.py)
tests/                 unittest suite
```

## Contributing

Issues and pull requests are welcome. Keep changes focused, add tests for behavior changes, and run the development commands above before opening a pull request.

## License

MIT. See [LICENSE](LICENSE).
