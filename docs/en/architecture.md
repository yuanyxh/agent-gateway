# Architecture

`agent-gateway` is a self-contained Python (>=3.12) AI capability layer that provides MCP memory, LLM gateway, model proxy, project graph, and desktop automation services to hosts and clients.

This page is for contributors who plan to modify or extend it. It covers process roles, module boundaries, and long-lived invariants; see the feature guides for user workflows and [Cross-Repository Contracts](contracts.md) for protocol fields and synchronization.

## Process Roles

| Role | Module entry | Responsibilities | Transport |
| --- | --- | --- | --- |
| `memory-worker` | `agent_gateway.services.memory.worker` | Memory hot/cold/archive layers, retrieval, graph projection, snapshots, anchors, and summary refresh | Tenant UDS |
| `scheduler-worker` | `agent_gateway.services.scheduler.worker` | Scheduled maintenance tasks, leases, heartbeats, and scheduler state persistence | Tenant UDS, calls `memory-worker` |
| `gateway-edge` | `agent_gateway.services.edge.server` | External MCP, REST, and Mesh entry, tenant resolution, auth, and observability endpoints | HTTP loopback (configurable bind) |
| `token-proxy` | `agent_gateway.services.proxy.token_proxy` | Model proxy, protocol conversion, classifier, output handling, and usage recording | HTTP loopback |

On-demand entries: `summarize` (`agent_gateway.services.summarize.summarize`), `graphIndexer` (`agent_gateway.services.graph.indexer`), and `memorySnapshot` (`agent_gateway.services.memory.snapshot`).

The host launches processes by module name; each entry exposes a synchronous `main()`, with async logic in `async def serve()`. The full list is in `contracts/entries.json`.

```mermaid
flowchart TD
    Client["MCP / REST / Mesh clients"] --> Edge["gateway-edge"]
    ModelClient["Model clients"] --> Proxy["token-proxy"]
    Host["Host / CLI"] --> Edge
    Host --> Proxy
    Edge -->|"UDS IPC"| Memory["memory-worker"]
    Edge -->|"UDS IPC"| Scheduler["scheduler-worker"]
    Scheduler -->|"UDS IPC"| Memory
    Memory --> Qdrant["Qdrant hot / archive / cold"]
    Memory --> Graph["memory_graph.sqlite"]
    Proxy --> Upstream["Upstream LLM service"]
    Proxy --> Usage["usage SQLite"]
```

Startup order is `memory-worker` → `scheduler-worker` → `gateway-edge`; `token-proxy` starts independently. The edge and `token-proxy` connect to workers through IPC clients. Single-process entry points have been removed; all external HTTP capabilities go through `gateway-edge`.

## Data Flow and Storage

- **Qdrant is the memory primary store**: the hot layer holds raw memory entries, the cold layer holds organized knowledge and summaries, and the archive layer is a `<hot>_archive` collection in the same store.

  The default is the local directory `data/qdrant/`, or a remote `QDRANT_URL`. Metadata updates modify the stored payload directly to avoid re-embedding.

- **`memory_graph.sqlite` is the graph projection**: entities, facts, anchors, summaries, and the neuron network. Write intents enter the `data/memory_sync.sqlite` outbox and are projected by background tasks or reconciliation scripts; SQLite backups use `VACUUM INTO`.
- **Notes and summaries**: the `notes/` directory is the input and output location for note retrieval, dynamic skills, rule injection, and daily summaries.

  The local tenant uses it directly, while named tenants with a bound active scope use the matching directory beneath `<notes root>/scopes/`. Summary errors append to `pipeline_error_log.jsonl`.

- **Usage and quality**: `token_usage.sqlite` and `tool_output.sqlite` record model proxy usage and tool output; quality and trace data are isolated per tenant.
- **13 domain ports and local reference adapters**: `services/storage/` implements all 13 ports declared in `contracts/storage.json`, and note retrieval and wiki reads and writes go through the document port. Cursor ports return a resume cursor and a truncation signal when a budget is exceeded; non-cursor ports reject the request. All paths resolve under the current tenant and scope notes root with a real-path containment check; cross-tenant or cross-scope access returns a scope-invalid reason with a trace identifier. Call, rejection, and budget-exceeded events carry identity fields. wiki Markdown pages are the single source of truth for the document store; derived indexes and claim caches stay isolated per tenant and scope. Six of the ports additionally use backend-delegating adapters: the local reference semantics stay intact while delegation methods connect to the existing mem0, Qdrant, SQLite, and fastembed backends, record call, rejection, and budget-exceeded events with identity fields, and enforce budget validation. Memory, scheduler, and quality services access ports through the local storage port registry; checkpoint C's goal of zero direct backend calls in domain services is met with unchanged production data shapes and semantics.

## Dependency Direction and Configuration

- Dependency direction is `core/ ← services/* ← services/mcp/`: `core` must not import `services`, and domain services must not import `services.mcp`. `cli/` only builds contracts and provides command entry points; domain services must not import `cli`. AST tests guard these rules.
- Type boundaries use the boundary types and validation helpers in `core/types.py`; configuration, REST/MCP, snapshot, and mesh/proxy inputs must not keep unexplained type casts or type ignores.
- The single configuration entry is the `core/config.py` accessor layer with priority env → tenant YAML → default and a `context` parameter; the loader reloads by file fingerprint.

  Module-level configuration, tenant, or path snapshots and configuration values as default arguments are forbidden (AST guard).

- All configuration keys are statically registered in `core/config_schema.py`, and retrieval, search, and quality defaults live in `core/config_defaults.py`. Model specs are in `core/models.py`, the embedder in `core/embedder.py`, and persistent files and migration tables in `core/storage.py`.

## Multi-Tenant and Auth Boundaries

- `core/tenant.py` defines frozen `TenantContext` / `RequestContext` and resolvers; roots are normalized with path escapes rejected and invalid tenant configuration rejected consistently.

  Named tenants load configuration from `<root>/agent-gateway.yaml`; process-level env overrides apply only to the local tenant.

- Authentication in `core/auth.py` follows each tenant's `server.auth.mode`.

  - `local` allows loopback only and rejects non-empty `Authorization`.
  - `jwt` verifies signatures and claims, isolates the JWKS cache by tenant and issuer, and fails closed when `server.auth.members` is missing.

  Unauthenticated or invalid-token requests are rejected.

- `core/principal.py` defines identities and scope references (tenant, public tenant, and personal scopes) plus writable scopes; `core/access.py` enforces write permissions and returns 403 on violation. Admin and high-cost endpoints are rate limited by `core/rate_limit.py` (429 with `Retry-After`).
- `server.mesh.token` is only for gateway-to-gateway Mesh requests; once configured, a wrong token never falls back to loopback, and non-loopback bind with Mesh requires a token. `TenantProcessSupervisor` launches per-tenant workers with state under each tenant root.
- Metrics and traces are filtered or sharded by authenticated tenant; high-cardinality tenant or user labels are forbidden.

## Memory Consistency and Snapshots

- Writes land in Qdrant first and project into SQLite through the outbox. Projection tasks hold leases with heartbeat renewal; failed tasks enter quarantine and can be requeued or full-scanned by reconciliation scripts.

  Corrupted SQLite files are moved to the trash and rebuilt only when confirmed corrupt.

- Anchor judgment is tri-state (true, false, NULL): candidates first judged true must pass an independent `anchor_validate` check of all required gates and a traceable reason; inconclusive results stay NULL for bounded automatic rejudge with exponential backoff.

  Only validated strong-anchor facts enter profiles and recall.

- Anchor relevance is computed locally (fact embedding prefilter plus optional local rerank, falling back to fused ranking when unavailable); profile summaries refresh from fact deltas, keeping the old summary and retrying with backoff on failure.
- The memory snapshot manifest is `agent-gateway/memory-snapshot/v1`, stored as JSONL shards with sha256 checks; timed-out exports keep shards and cursor to resume.

  Restore validates embedder identity/dimensions and point counts, then swaps atomically from staging in local mode. In shared Qdrant mode it operates only on the current tenant's collections. It triggers projection reconciliation.

## Key Invariants

- **LLM transport**: never sends `role=system`; system prompts and content are folded into a single user message.

  Only transient failures retry, with at most 2 total attempts, single attempt by default, explicitly enabled for background tasks, and never stacked with caller retry loops; read timeout comes from `llm.timeout`.

  Failure kinds, retry constants, and folding templates come from `core/llm_contract.py` and are exported to the host via `contracts/prompts.json`.

- **Prompts**: packaged in `src/agent_gateway/prompts/<lang>/`, with a required `group` in front-matter. Long-lived processes read through `prompt_loader.prompt()` to inherit cache invalidation; call `POST /api/prompts/reload` after saving overrides.
- **Quality scoring**: input must be the original body text, never display fields such as titles or snippets.

  The `rules` engine short-circuits on original structure; LLM responses must provide the structured scoring evidence, including verbatim quotes for gates and types, dimension scores, and deduction notes, retrying invalid responses on validation failure.

  Scores are computed programmatically and truncation enters the cache key as a `truncated` signal.

- **Mesh**: file-directory registry with no database, no delivery guarantees or retries, and gateway-as-proxy with liveness probing before forwarding; reverse registration accepts only cards from authenticated peers.
- **Retrieval**: every ranking signal has its own switch; query synonyms come only from user configuration; no fitted thresholds without evaluation evidence may be added.
- **Layered rules and wiki retrieval**: layered rule files are compiled into wiki rule pages; each rule carries its level, scope, and validity window. Authority tiers come from the single rule-level configuration source, and existing claims are filled with fixed defaults behind a unique backup by the migration script. Retrieval applies validity windows and authority ordering (stable by score and identifier within a tier, lexicographic level-name tie-break with a log entry on equal order), supports personal, authorized, and shared public scope modes, and denies out-of-grant requests without widening the range. The candidate pool is capped at 500 and results at 20, with truncation and a cursor on overflow.

## Module Layout

| Directory | Responsibilities | Related docs |
| --- | --- | --- |
| `core/` | Types, config, tenant and auth, principal, storage and migrations, prompt catalog, LLM protocol constants, observability spec | [Configuration Guide](configuration.md) |
| `cli/` | `agent-gateway` commands, launch environment builder, runtime status, and contract builders | [CLI Reference](cli.md) |
| `llm/` | LLM client, target resolution, retries, and system prompt folding | [LLM and Prompts](guides/llm-and-prompts.md) |
| `services/edge/` | `gateway-edge` entry, tenant resolution, auth middleware, and observability endpoints | [REST API](reference/rest-api.md) |
| `services/rest/`, `services/mcp/`, `services/protocol/` | Shared route specs, edge handlers, tool handlers, and registries | [MCP Tools](reference/mcp-tools.md) |
| `services/memory/` | Hot/cold/archive memory, projection, anchors and facts, summary cache, snapshots, worker, and runtime | [Memory](guides/memory.md), [Memory Anchors](guides/memory-anchors.md) |
| `services/retrieval/` | Retrieval pipeline, rerank, tracing, rebuild, and floor calibration | [Memory](guides/memory.md) |
| `services/scheduler/`, `services/runtime/` | Scheduler worker, leases, scheduled tasks, and runtime helpers | [Operations](guides/operations.md) |
| `services/proxy/` | Model proxy, protocol adapters and conversion (`protocols/` isolates protocols behind a neutral IR), provider routing, output handling, and usage | [Model Proxy](guides/token-proxy.md) |
| `services/usage/` | Configurable pricing formula evaluation and daily usage/cost aggregation (shared by proxy and edge) | [Model Proxy](guides/token-proxy.md) |
| `services/quality/` | Quality engines, service, cache, and statistics | [Configuration Guide](configuration.md) |
| `services/summarize/` | Daily summary pipeline, lock, and throttle | [Operations](guides/operations.md) |
| `services/graph/` | Project symbol and call graph indexing, parsers, and queries | [Project Graph](guides/project-graph.md) |
| `services/read/`, `services/fetch/`, `services/search/`, `services/markdown/` | Tiered web reading, fetching, search, and article normalization | [Web Access](guides/web-access.md) |
| `services/mesh/` | Mesh card registry, message routing, and API | [MCP Tools](reference/mcp-tools.md) |
| `services/supervisor/`, `services/ipc/` | Multi-tenant process supervision, UDS/HTTP framing, and connection pools | [Multi-Tenant Guide](guides/multi-tenant.md) |

## Known Boundaries and Before You Change

- This repository is the capability layer only; the server and agent loop live in the workspace repository and must not be added here. Dependencies ship only through wheel extras (`proxy`, `memory`, `server`); no `requirements.txt` is published.
- Local Qdrant is single-writer; offline scripts and a running worker cannot open the same directory. Stop services or use REST endpoints instead.
- Before changing code, confirm the relevant invariants and sync checklist:

  - Config keys need schema and defaults.
  - Routes and tools need spec modules, handlers, and contracts; error codes are registered in `core/conventions.py` first.
  - Schema migrations update the migration table and backup semantics; prompts maintain groups and host copies.

  See [Cross-Repository Contracts](contracts.md) and [Development Guide](development.md) for the workflow.

## Related Documentation

- [Cross-Repository Contracts](contracts.md)
- [Development Guide](development.md)
- [Operations](guides/operations.md)
- [Troubleshooting](troubleshooting.md)
- [Configuration Guide](configuration.md)
