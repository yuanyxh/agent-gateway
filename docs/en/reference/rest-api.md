# REST API Reference

This page lists the HTTP interfaces of agent-gateway: `gateway-edge` (default `http://127.0.0.1:9001`) serves MCP, `/api/*`, Mesh, and health routes, while `token-proxy` (default `http://127.0.0.1:8613`) serves model proxy and usage routes.

Response examples below are trimmed; actual fields depend on configuration and data.

## Conventions

- Requests and responses are UTF-8 JSON; MCP and proxy streaming responses use SSE, while `/api/*` returns a single JSON object.
- Successful responses usually carry `ok: true`; errors look like `{"ok": false, "error_code": "..."}`, with some memory and legacy routes keeping `{"error": "..."}`. Error codes are registered in [contracts/conventions.json](../../../contracts/conventions.json).
- Loopback needs no token. Non-loopback deployments must set `server.mesh.token` and send `Authorization: Bearer <token>`. Admin routes require an admin or local principal; see [Multi-tenant and authentication](../guides/multi-tenant.md) for multi-tenant rules.
- Expensive routes are rate limited per principal and return 429 `rate_limited` with a `Retry-After` header when exceeded.
- Paged routes return `limit`, `offset`, `count`, `total`, `has_more`, `next_offset`, `next_cursor`, and `remaining`; character budget or scan truncation returns `truncated` and `truncated_by`.
- Timestamps use UTC RFC3339 milliseconds. Requests may send `X-Trace-Id`; quality scoring and proxy responses also return the trace ID in the `X-Trace-Id` header.

## Authentication and Tenant Claims

- Single-tenant or local tenants use `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and `GATEWAY_USER_ID` for the tenant id, root, and user; multi-tenant mode uses a `GATEWAY_TENANTS` JSON array whose items have `tenant_id`, `user_id`, and `root`.
- `local` mode accepts loopback requests only and no `Authorization` header; `jwt` mode requires `Authorization: Bearer <token>` and verifies signature, issuer, audience, expiry, and clock skew.
- Public JWT claims:

  | Claim | Purpose |
  | --- | --- |
  | `tenant_id` | Tenant; name via `server.auth.jwt.tenantClaim` |
  | `sub` | User; name via `server.auth.jwt.userClaim` |
  | `agent_id` | Optional; name via `server.auth.jwt.agentClaim` |
  | `scope_ids` | Readable scopes (array or comma/whitespace-separated string); name via `server.auth.jwt.scopeClaim` |
  | `writable_scope_ids` | Writable scopes; defaults to the personal scope only, must be a readable subset; an empty array means read-only |
  | `active_scope_id` | Active scope; must be readable |
  | `roles` | `admin` grants administrator rights |

- When the `x-tenant-id` header is present it must match the token tenant claim; authentication failure, invalid token, permission denial, and rate limiting return 401, 401, 403, and 429 respectively.

## Route Index

### MCP, Health, and Observability

| Method | Path | Purpose |
| --- | --- | --- |
| GET, POST, DELETE | `/` | MCP Streamable HTTP endpoint (equivalent to `/mcp`) |
| GET, POST, DELETE | `/mcp` | MCP Streamable HTTP endpoint |
| GET | `/health` | gateway-edge health check; always 200 with a valid tenant context, `status` is `ok` or `degraded` with `ready` and component status; 400 on invalid tenant context |

### REST Capability Routes

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/prompts/reload` | Clear the in-process prompt template cache (admin) |
| POST | `/api/summarize` | Run a one-shot summary on text |
| POST | `/api/read` | Read a web page as Markdown |
| POST | `/api/llm/chat` | Send a chat request through the unified LLM outlet |
| POST | `/api/quality/score` | Score one article |
| POST | `/api/quality/score_batch` | Score a batch with statistics |
| GET | `/api/quality/stats` | Read quality scoring statistics |
| GET | `/api/storage/health` | Query enterprise backend health and readiness (admin) |
| GET | `/api/storage/capabilities` | Query capabilities and budget policy for 13 ports (admin) |
| POST | `/api/storage/migrate` | Cursor-based import from local snapshots with automatic backup (admin) |
| POST | `/api/storage/backup` | Cursor-based export of memory records (admin) |
| POST | `/api/storage/restore` | Idempotent restore with cursor continuation (admin) |
| POST | `/api/memory/add_knowledge` | Write one knowledge item to the cold layer |
| GET | `/api/memories/recent` | Page through recent memories |
| POST | `/api/memories/processed` | Set or clear processed bits |
| POST | `/api/memories/status` | Update memory lifecycle status |
| GET, POST | `/api/memories/archive` | Read archive counts, run archive or rollback (POST is admin) |
| GET | `/api/memory/schedules` | Read-only scheduler task status |
| GET | `/api/memory/anchor-summaries` | Read-only anchor summary queue and cache status |
| POST | `/api/memories/promote` | Promote memories across scopes (admin) |
| POST | `/api/memory/network/promote` | Promote network synapses across scopes (admin) |
| POST | `/api/memory/snapshot/export` | Export a memory snapshot inside the tenant root |
| POST | `/api/memory/snapshot/restore` | Validate and restore a memory snapshot (admin) |
| POST | `/api/consolidation/run` | Trigger a daily or weekly consolidation run (admin) |
| GET | `/api/retrieval/stats` | Read retrieval trace statistics and recent samples |
| POST | `/api/retrieval/rebuild` | Trigger retrieval vector rebuild (admin) |
| GET | `/api/retrieval/rebuild/status` | Read rebuild progress |
| POST | `/api/retrieval/diagnose` | Run retrieval diagnostics for a query |
| POST | `/api/retrieval/calibrate` | Calibrate relevance floors and write the threshold file (admin) |

### Mesh Routes

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/mesh/register` | Register or update a service card; local origin only |
| POST | `/mesh/deregister` | Remove a service card; local origin only |
| POST | `/mesh/send` | Deliver a Mesh message, forwarding to peers when needed |
| POST | `/mesh/heartbeat` | Refresh a service heartbeat and optionally update status |
| GET | `/mesh/services` | List local and reachable peer service cards |
| GET | `/mesh/services/{service_id}` | Read one service card |
| GET | `/mesh/health` | Mesh gateway health check |
| GET | `/.well-known/agent-card.json` | Return the gateway's own service card |

### Model Proxy Routes

| Method | Path | Purpose |
| --- | --- | --- |
| * | `/health` | token-proxy health check |
| GET | `/usage/summary` | Token usage summary; accepts `days` |
| GET | `/usage/tools` | Tool call counts |
| GET | `/usage/layers` | Per-request usage records; accepts `level`, `limit`, `offset` |
| * | `/v1/{path:.*}` | Native Anthropic/OpenAI compatible forwarding |
| * | `/open/{path:.*}` | Legacy alias with the same rewrites as `/v1` |
| * | `/raw/{path:.*}` | Transparent forwarding; skips content rewrites while routing, protocol conversion, and usage logging still apply |

## Endpoint Examples

### Write memory: `POST /api/memory/add_knowledge`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memory/add_knowledge -H 'Content-Type: application/json' -d '{"content": "The sample-app API uses cursor pagination.", "importance": 7, "tags": ["api"]}'
```

Response: `{"success": true, "layer": "cold"}`.

The optional request field `protected: true` keeps the entry from automatic archiving, purge, or supersede.

### Read memories: `GET /api/memories/recent`

```bash
curl -sS 'http://127.0.0.1:9001/api/memories/recent?limit=2&offset=0'
```

```json
{"results": [{"id": "a50d6987-781b-4e3b-a08a-36475fc1528d", "memory": "The sample-app API uses cursor pagination.", "metadata": {"importance": 7}}], "count": 1, "total": 12, "offset": 0, "limit": 2, "truncated": true, "has_more": true, "truncated_by": "has_more", "next_offset": 1, "next_cursor": "1", "remaining": 11}
```

### Memory status: `POST /api/memories/status`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/status -H 'Content-Type: application/json' -d '{"memory_ids": ["a50d6987-781b-4e3b-a08a-36475fc1528d"], "status": "archived"}'
```

Response: `{"updated": 1, "failed": 0, "retired": 0, "failed_ids": []}`.

### Quality score: `POST /api/quality/score`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/quality/score -H 'Content-Type: application/json' -d '{"text": "A long-form article body ...", "title": "Example", "profile": "default"}'
```

```json
{"id": "", "ok": true, "score": 82, "dimensions": [], "reasons": ["Clear structure"], "deduction": "", "signals": [], "category": "text", "kind": "article", "form": "article", "gates": {"analysis": true, "mechanism": true, "evidence": true, "value": true}, "types": [], "engine": "rules", "degraded": false, "truncated": false, "cached": false, "error_code": "", "chars": 1200, "elapsed_ms": 35, "trace_id": "rt_<date>_<seq>_<rand>"}
```

### LLM chat: `POST /api/llm/chat`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/llm/chat -H 'Content-Type: application/json' -d '{"prompt": "Summarize the release notes in one sentence.", "system": "You are concise.", "max_tokens": 256}'
```

Response: `{"ok": true, "text": "The release adds cursor pagination and fixes snapshot restore."}`. On failure it returns `{"ok": false, "error": "llm_unavailable", "kind": "unconfigured"}`; set `background: true` to enable the background retry policy.

### Read a page: `POST /api/read`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/read -H 'Content-Type: application/json' -d '{"url": "https://example.com/article", "max_chars": 4000}'
```

The response carries `ok`, `id`, `requested_url`, `url`, `title`, `markdown`, `chars`, `truncated`, `tier`, and `attempts`:

```json
{"ok": true, "id": "0a1b2c3d4e5f6071", "requested_url": "https://example.com/article", "url": "https://example.com/article", "title": "Example Article", "markdown": "# Example Article\n\n...", "chars": 4000, "truncated": true, "tier": "local", "attempts": [{"tier": "local", "status": "ok", "chars": 5200}]}
```

Failures return `ok: false`, `error_code`, `failure_kind`, `attempts`, and `hint`, such as `paywall` or `blocked`.

### Run consolidation: `POST /api/consolidation/run`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/consolidation/run -H 'Content-Type: application/json' -d '{"job": "daily", "dry_run": true}'
```

The response includes `job`, `now`, and job results: `{"job": "daily", "now": "2026-12-21T09:00:00", "scored": 0, "pairs": 0, "edges": 0, "clusters": 0, "compressed": {}, "merged": {}, "network": {}, "synapses": {}, "replay": {}}`.

### Retrieval diagnostics: `POST /api/retrieval/diagnose`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/diagnose -H 'Content-Type: application/json' -d '{"query": "cursor pagination"}'
```

The response includes `query`, `hot_ready`, `collection`, `points`, `embed_len`, `store_search`, `keyword`, `mem0_search`, `rows`, `floors_path`, and `floors`:

```json
{"query": "cursor pagination", "hot_ready": true, "collection": "mem0", "points": 120, "embed_len": 384, "store_search": {"hits": 10, "scores": [0.9, 0.8]}, "keyword": {"enabled": true, "hits": 3}, "mem0_search": 10, "rows": [{"score": 0.9, "semantic": 0.8, "archived": false, "status": "active"}], "floors_path": "/path/to/floors.json", "floors": {}}
```

### Snapshot export and restore

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/export -H 'Content-Type: application/json' -d '{"target_dir": "/var/backups/agent-gateway/snapshot-20261221"}'
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/restore -H 'Content-Type: application/json' -d '{"source_dir": "/var/backups/agent-gateway/snapshot-20261221"}'
```

Export response: `{"ok": true, "tenant_id": "local", "schema": "agent-gateway/memory-snapshot/v1", "schema_version": 1, "status": "complete", "point_count": 120, "shard_count": 2, "collection_names": ["mem0"]}`.

A successful restore returns `{"ok": true, "status": "restored", "point_count": 120, "collections": ["mem0"], "reconcile": {"status": "ok"}}` plus fields such as `source_dir`; conflicts such as lock contention return an `error_code` (for example `snapshot_locked`).

### Reload prompts: `POST /api/prompts/reload`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/prompts/reload
```

Response: `{"ok": true, "cleared": 3}`.

## Related

- [Memory and retrieval](../guides/memory.md)
- [Quality scoring](../guides/quality.md)
- [Web access](../guides/web-access.md)
- [Token proxy](../guides/token-proxy.md)
- [Agent Mesh](../guides/mesh.md)
- [LLM and prompts](../guides/llm-and-prompts.md)
- [Multi-tenant and authentication](../guides/multi-tenant.md)
- [Operations](../guides/operations.md)
- [MCP tools reference](mcp-tools.md)
