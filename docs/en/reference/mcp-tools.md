# MCP Tools Reference

This page lists the arguments, defaults, and response notes for all 25 static MCP tools exposed by agent-gateway, plus dynamic skill tools. For connection steps, client configuration, and curl examples, see the [MCP access guide](../guides/mcp.md).

## Endpoint and Result Format

| Item | Description |
| --- | --- |
| Endpoint | `http://127.0.0.1:9001/mcp`; the root path `/` is equivalent |
| Transport | MCP Streamable HTTP, JSON-RPC 2.0, SSE responses |
| Tool result | JSON text in `result.content[0].text`; structured output is disabled |
| Protocol check | The request body must be a JSON object; a protocol version mismatch returns `contract_version_mismatch` |
| Authentication | Loopback needs no token; see [Multi-tenant and authentication](../guides/multi-tenant.md) for non-loopback and multi-tenant rules |

## Tool Defaults

The table lists built-in defaults. Override them with `server.mcp.toolDefaults` or `MCP_TOOL_DEFAULTS`; values must be integers:

| Default | Tool | Argument |
| --- | --- | --- |
| `50` | `catch_up` | `limit` |
| `24000` | `catch_up` | `max_chars` |
| `2` | `project_impact` | `depth` |
| `30` | `project_impact` | `limit` |
| `50` | `project_lookup` | `limit` |
| `0` | `read_url` | `max_chars` |
| `6` | `recall` | `limit` |
| `0` | `websearch_engine` | `fetch_top` |
| `5` | `websearch_engine` | `limit` |
| `6000` | `websearch_engine` | `max_chars` |

Defaults for all other arguments appear in the tables below. The machine-readable definition lives in [contracts/tools.json](../../../contracts/tools.json).

## Memory Tools

| Tool | Required | Common optional arguments (default) | Purpose |
| --- | --- | --- | --- |
| `remember` | `content` | `visibility=all`, `importance=5`, `agent_id=unknown` | Store one durable fact |
| `remember_batch` | `memories` | `episode_id`, `project_id` (applied to the batch) | Store several facts at once |
| `recall` | `keywords` | `query`, `limit=6`, `max_chars=24000`, `include_archived=false`, `include_superseded=false`, `layers`, `agent_id=unknown` | Search hot, cold, notes, and anchors |
| `catch_up` | — | `since_days=3`, `limit=50`, `offset=0`, `max_chars=24000`, `include_superseded=false` | Page through recent memories |
| `forget` | — | `memory_id`, `point_id`, `layer=hot` (`hot`, `cold`, `all`) | Permanently delete a memory or cold item |
| `set_memory_processed` | `memory_ids` | `bit=0`, `value=1` | Set or clear a processed bit, idempotently |

Common fields for `remember`:

| Field | Required | Description |
| --- | --- | --- |
| `content` | Yes | The fact itself, without background or reasons |
| `context` | No | Situation, problem, and scope that make the fact understandable |
| `type` | No | Memory type such as `decision`, `preference`, `bug`, or `convention` |
| `importance` | No | Importance from 1 to 10, default `5` |
| `visibility` | No | `all`, `agent-specific`, or `user-only`, default `all`; `agent-specific` needs a non-empty `agent_id` |
| `agent_id` | No | Default `unknown` |
| `tags` / `confidence` | No | Tag array; confidence defaults to `1.0` |
| `source_files` / `source_url` | No | Local file paths or source URL for the fact |
| `supersedes` | No | IDs of memories this fact replaces; old entries retire instead of being deleted |
| `protected` | No | Default `false`; `true` keeps the memory from archiving or weekly retirement |
| `disputed_by` | No | IDs of memories that dispute this fact |

Other dimension fields `episode_id`, `project`, `project_id`, `project_path`, `task`, `subsystem`, `task_type`, `ticket`, `language`, `interaction`, `session_id`, and `role` drive grouping, filtering, and ranking; `project_id` and `project_path` must refer to a registered project.

`recall` accepts the same dimension fields: `project_path` and `project_id` set the retrieval scope, while the rest rank results.

## Anchor and Memory Graph Tools

| Tool | Required | Common optional arguments (default) | Purpose |
| --- | --- | --- | --- |
| `anchor_get` | `anchor` | `refresh=false` | Read one anchor profile, facts, evidence, related profiles, and summary |
| `anchor_list` | — | `query=""`, `limit=20`, `include_implicit=false` | List active anchors with summary previews |
| `memory_get` | `node_id` | — | Read a memory body, lifecycle status, or archived entry |
| `memory_graph` | `node_id` | `edge=supersedes`, `direction=both`, `limit=50` | Walk version, episode, dispute, synapse, and other edges |
| `memory_expand` | `node_id` | `hops=2`, `limit=20`, `budget=500` | Expand quickly along the in-memory neuron graph |

- `anchor` accepts an anchor entity ID, canonical name, or alias; `refresh=true` queues a background summary refresh and returns the current summary immediately.
- `memory_graph` accepts `edge` values `supersedes`, `episode`, `derived_from`, `disputes`, `relates`, `mentions`, `fact`, `synapse`, and `associative`; `direction` is `up`, `down`, or `both`.
- `memory_expand` treats `budget` as the maximum neurons visited per call and truncates the result when exceeded.

## Project Graph and Web Tools

| Tool | Required | Common optional arguments (default) | Purpose |
| --- | --- | --- | --- |
| `project_lookup` | — | `query`, `path`/`project_id`, `file_path`, `kind`, `limit=50`, `include_callers=false` | Locate a symbol or file definition; pass `include_callers=true` to include one-hop callers; omit `query` for an overview or file list |
| `project_impact` | `target` | `direction=callers`, `depth=2`, `limit=30`, `includeStale=false`, `path`/`project_id` | Analyze multi-hop caller or callee impact |
| `websearch_engine` | `query` | `limit=5`, `fetch_top=0`, `max_chars=6000`, `engines` | Search multiple engines; `fetch_top` fetches up to 3 pages |
| `read_url` | `url` | `max_chars=0` (unlimited), `use_proxy=false` | Read a page as Markdown |
| `tool_resource` | `parentName`, `path` | — | Read a file under a skill's `references/` or `scripts/` |
| `usage_cost` | — | `date` (defaults to today in the selected timezone), `timezone` (defaults to the current system timezone), `days=0` (end date only by default; `N` counts back `N` days from the end date inclusive) | Query daily or lookback-range usage and computed cost per upstream provider and model |

- `project_impact` accepts `direction` values `callers`, `callees`, and `both`; `target` can be a symbol name, `Class.method`, file path, or `file:<path>`.
- `read_url` with `use_proxy=true` tries third-party readers only when local extraction fails or hits a login shell, and only for public, non-sensitive URLs. Paywalls, blocking, and render tiers are covered in [Web access](../guides/web-access.md).
- Project graph tools return `status` (`ok`, `no_match`, `error`) and `trace_id`; see the error codes below.

## Mesh Tools

| Tool | Required | Common optional arguments (default) | Purpose |
| --- | --- | --- | --- |
| `service_list` | — | — | List local and peer service cards |
| `service_send` | `sender`, `recipient` | `kind=notify`, `payload=""`, `reply_to` | Send a message; fails immediately when the target is offline |
| `service_inbox` | `service_id` | `limit=20` | Read a service inbox |
| `service_start` | `service_id` | — | Ask a startable service to start |
| `service_heartbeat` | `service_id` | `status` | Refresh a heartbeat and optionally update status |
| `service_probe` | `service_id` | — | Check whether a service is alive |
| `service_register` | `name` | `kind=agent`, `transport=directory`, `endpoint=""`, `capabilities=""`, `metadata=""` | Register or update a service card |
| `service_deregister` | `service_id` | — | Remove a service card |

Mesh tools return `ok`, `error_code`, and `detail`; when Mesh is disabled they return `{"ok": false, "error_code": "mesh_disabled"}`. Service card statuses are `offline`, `starting`, `ready`, `pending`, `busy`, and `blocked`. See [Agent Mesh](../guides/mesh.md) for protocol details.

## Shared Argument Semantics

- Memory write responses use `success`; most query tools and Mesh tools use `ok`, while `recall` reports state in `status`. Failures include `error` or `error_code`, with `error` carrying a text message when no stable code applies.
- `max_chars` and `budget` bound the response size; when exceeded, `truncated=true` with `truncated_by` and `remaining` (or `next_cursor` for pages). Dropped rows are never silently merged back.
- `node_id`, `memory_id`, and anchor arguments accept only valid IDs, anchor names, or aliases, not project names, file paths, or free text.
- `project_id`, `project_path`, and `path` accept only registered projects or real paths inside a registered root; unregistered projects, relative paths, `..`, and symlink escapes return `project_path_denied`.
- Memories with `visibility=agent-specific` need a non-empty `agent_id` to be recalled for that Agent; see [Multi-tenant and authentication](../guides/multi-tenant.md) for `user-only` and tenant permissions.
- In `recall`, `results` are confirmed hits, `candidates` are unconfirmed entry points, `related` is same-episode context, and `anchors` holds matched anchor profiles; the response carries `status`, `truncated`, `remaining`, and `trace_id`.
- Oversized payloads and tool failures are not hidden by SSE; always inspect the JSON fields inside `result.content[0].text`.

## Error Codes

Common error codes by area; see [contracts/conventions.json](../../../contracts/conventions.json) for the full registry and HTTP status mapping:

| Area | Common error codes |
| --- | --- |
| Request and protocol | `invalid_request`, `rate_limited`, `contract_version_mismatch` |
| Project scope | `project_path_denied`, `project_config_invalid` |
| Anchors and memory | `anchor_not_found`, `scope_forbidden`, `scope_invalid` |
| Web reading | `invalid_url`, `paywall`, `blocked`, `unsupported_site`, `unsupported_format` |
| Mesh | `mesh_disabled`, `target_unknown`, `target_offline`, `delivery_failed`, `invalid_card`, `unauthorized` |
| Other | `llm_unavailable`, `internal_error`, `worker_unavailable` |

## Dynamic Skill Tools

Every `**/*.md` file and `SKILL.md` under the notes directory's `MCP/Skills/` registers as a parameterless dynamic tool and is excluded from the static list in [contracts/tools.json](../../../contracts/tools.json).

- **Local tenant**: `<notes root>/MCP/Skills/`
- **Named tenant with a bound active scope**: the matching directory beneath `<notes root>/scopes/`

The tool name comes from front-matter `name` (`-` becomes `_`), the description from `description`, and only an explicit `enable: false` skips registration.

Calls return the skill body; companion files of a directory skill are read through `tool_resource`. For logs and troubleshooting, see [Files and logs](files-and-logs.md).

## Related

- [MCP access guide](../guides/mcp.md)
- [REST API reference](rest-api.md)
- [Memory and retrieval](../guides/memory.md)
- [Web access](../guides/web-access.md)
- [Agent Mesh](../guides/mesh.md)
