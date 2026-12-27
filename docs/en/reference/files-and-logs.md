# Files, Directories, and Environment Variables

This page lists where `agent-gateway` keeps configuration, data, caches, and logs so you can back up, troubleshoot, and clean up safely. Unless noted otherwise, relative paths are under the current tenant root.

## Root Directories

| Variable | Default | Contents |
| --- | --- | --- |
| `GATEWAY_HOME` | `~/.config/agent-gateway` | Writable state root: configuration, databases, notes, snapshots, and runtime state |
| `GATEWAY_CACHE` | `~/.cache/agent-gateway` | Disposable cache: logs, model caches, and diagnostic artifacts |
| `GATEWAY_CONFIG` | `<GATEWAY_HOME>/agent-gateway.yaml` | Overrides the main configuration file path |

The local tenant root is `GATEWAY_HOME`; each named tenant root comes from the `root` field in `GATEWAY_TENANTS` and has its own configuration and data.

## Configuration and Data

| Path | Contents |
| --- | --- |
| `agent-gateway.yaml` | Tenant configuration; env only overrides, with priority env → YAML → default |
| `<project_root>/.agent-gateway/config.json` | Project declaration configuration; only `version: 2` is accepted |
| `projects.json`, `projects.lock` | Registered project table and file lock |
| `prompts/<feature>.md` | User prompt overrides, language-independent |
| `notes/` | Notes directory, default `<tenant_root>/notes`, overridable with `NOTES_DIR` / `notes.dir` |
| `data/qdrant/` | Local Qdrant directory, overridable with `memory.qdrantPath` / `QDRANT_PATH`; set `QDRANT_URL` for shared Qdrant |
| `memory_graph.sqlite` | Memory graph, entities, facts, anchors, summaries, and neuron network projection |
| `consolidation_state.json` | Consolidation task progress |
| `data/memory_sync.sqlite` | Memory write-intent outbox and projection scan state |
| `data/scheduler_state.sqlite` | Scheduler worker persisted task state |
| `cold_sync.sqlite` | Cold-layer sync state |
| `summarize_last_run`, `summarize.lock` | Summary throttle timestamp and single-instance lock |
| `token_usage.sqlite` | Model proxy usage records |
| `tool_output.sqlite` | Model proxy tool output records |
| `retrieval_thresholds.json` | Calibrated retrieval relevance floors |
| `mesh/` | Service cards and inboxes |
| `runtime/<service>.json` | Live service state (`pid`, `port`, `startedAt`, and similar) |
| `run/<role>.sock` | Unix sockets and run locks between workers and the edge |
| `snapshots/memory/` | Default memory snapshot directory |
| `projects/<first 16 hex chars of sha256(realpath(project_root))>/` | Per-project `graph.sqlite`, `graph.log`, and refresh lock |

The authoritative list of persistent files, owners, and archive flags is `contracts/data.json`. Do not edit live SQLite files or sockets by hand or pack them directly; see [Operations](../guides/operations.md) for backup steps.

## Caches and Logs

- Embedding model cache defaults to `<GATEWAY_CACHE>/fastembed`, overridable with `FASTEMBED_CACHE_PATH` / `memory.embedder.cacheDir`; deleting it re-downloads models on demand.
- Logs live in `GATEWAY_CACHE` and follow `<logger>-<role>-<tenant>.log`: `<role>` comes from the process-injected `GATEWAY_LOG_ROLE` (`gateway-edge`, `memory-worker`, `scheduler-worker`, `token-proxy`) and `<tenant>` is `local` or the tenant id. Without an injected role the suffix is omitted, as in `summarize.log`.

| File | Source |
| --- | --- |
| `server-<role>-<tenant>.log` | Main logs of the gateway edge, workers, and proxy |
| `llm_client-<role>-<tenant>.log` | Structured JSON logs for Python LLM calls (`llm_call_ok`, `llm_call_retry`, `llm_call_failed`) |
| `token_proxy-<role>-<tenant>.log` | Model proxy requests, routing, and usage |
| `quality-<role>-<tenant>.log` | Content quality scoring and `invalid_response` warnings |
| `graph.log` | Project graph indexer log; in the project state directory when a project root is registered, otherwise in `GATEWAY_CACHE` |
| `summarize.log` | Daily summary task log |
| `<notes_dir>/pipeline_error_log.jsonl` | Summary pipeline errors (appended, not rotated) |

Logs rotate by size using `logging.maxSize` (default 10 MB) and `logging.backupCount` (default 3), overridable with `GATEWAY_LOG_MAX_SIZE` and `GATEWAY_LOG_BACKUP_COUNT`.

Useful commands:

```bash
tail -n 100 "$GATEWAY_CACHE"/server-gateway-edge-local.log
tail -n 100 "$GATEWAY_CACHE"/server-memory-worker-local.log
tail -n 100 "$GATEWAY_CACHE"/llm_client-memory-worker-local.log
```

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `GATEWAY_HOME`, `GATEWAY_CACHE` | Override the state root and cache root |
| `GATEWAY_CONFIG` | Override the main configuration file path |
| `GATEWAY_TENANTS` | Multi-tenant table (JSON array; each item has `tenant_id`, `user_id`, `root`) |
| `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, `GATEWAY_USER_ID` | Tenant id, root, and user id for a single-tenant process context |
| `MCP_PORT`, `MODEL_PROXY_PORT` | Override the `gateway-edge` and `token-proxy` listen ports |
| `QDRANT_PATH`, `QDRANT_URL`, `QDRANT_API_KEY` | Local Qdrant path or remote Qdrant URL and key |
| `EMBEDDER_MODEL` | Embedding model identifier |
| `FASTEMBED_CACHE_PATH` | Embedding model cache directory |
| `AI_API_KEY`, `SUMMARY_MODEL`, `SUMMARY_API_URL` | LLM key, model name, and base URL (mapped to `llm.*`) |
| `GATEWAY_RENDER_PROVIDER` | External command configuration for the `read_url` render tier (JSON) |
| `READ_UNSUPPORTED_HOSTS` | Hosts rejected by `read_url` |
| `RETRIEVAL_TRACE` | Enable retrieval tracing |
| `GATEWAY_LOG_MAX_SIZE`, `GATEWAY_LOG_BACKUP_COUNT` | Log rotation size and number of backups |

- Environment variables only override: priority is env → tenant `agent-gateway.yaml` → default. Named tenants do not inherit process-level overrides such as `QDRANT_PATH` or `EMBEDDER_MODEL`; put them in each tenant's configuration.
- The full variable list is in `contracts/env.json` in the repository; see the [Configuration Guide](../configuration.md) for config keys.

## Related Documentation

- [Operations](../guides/operations.md)
- [Troubleshooting](../troubleshooting.md)
- [Configuration Guide](../configuration.md)
- [Architecture](../architecture.md)
