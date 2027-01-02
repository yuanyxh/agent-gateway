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
| `<project root>/.agent-gateway/config.json` | Project declaration configuration; only `version: 2` is accepted |
| `projects.json`, `projects.lock` | Registered project table and file lock |
| `prompts/<feature>.md` | User prompt overrides, language-independent |
| `<GATEWAY_HOME>/classifier/` | Optional generic safety classifier rule directory (`commands/`, `shapes/`, `policy/`, `providers.yaml`, `rewrite.yaml`); see [Safety classifier rules](../guides/classifier-rules.md) |
| `notes/` | Notes directory, default `<tenant root>/notes`, overridable with `NOTES_DIR` / `notes.dir`; the local tenant uses it directly, named tenants with a bound active scope use the matching directory beneath `<notes root>/scopes/` |
| `data/qdrant/` | Local Qdrant directory, overridable with `memory.qdrantPath` / `QDRANT_PATH`; set `QDRANT_URL` for shared Qdrant |
| `memory_graph.sqlite` | Memory graph, entities, facts, anchors, summaries, and neuron network projection |
| `consolidation_state.json` | Consolidation task progress |
| `data/memory_sync.sqlite` | Memory write sync and projection scan state; completed scans, scan details, and completed sync records are retained 5 days by default |
| `data/scheduler_state.sqlite` | Scheduler worker persisted task state |
| `cold_sync.sqlite` | Cold-layer sync state |
| `<GATEWAY_HOME>/summarize_last_run`, `summarize.lock` | Summary throttle timestamp and single-instance lock |
| `token_usage.sqlite` | Model proxy usage records (including session id); 90-day retention; historical previews are trimmed to current limits |
| `tool_output.sqlite` | Model proxy tool output records (including tool round-trip latency); 5-day retention; keeps the unfiltered raw output text |
| `retrieval_thresholds.json` | Calibrated retrieval relevance floors |
| `mesh/` | Service cards and inboxes |
| `runtime/<service>.json` | Live service state |
| `run/<role>.sock` | Unix sockets and run locks between workers and the edge |
| `snapshots/memory/` | Default memory snapshot directory |
| `projects/<first 16 hex chars of the project root realpath hash>/` | Per-project `graph.sqlite`, `graph.log`, and refresh lock |

The authoritative list of persistent files, owners, and archive flags is `contracts/data.json`. Do not edit live SQLite files or sockets by hand or pack them directly; see [Operations](../guides/operations.md) for backup steps.

## Maintenance and cleanup

- `data/memory_sync.sqlite`: history pruning after projection scans removes completed scans, scan details, and completed sync records older than 5 days. When rows are deleted, it attempts to compact the current tenant database; a lock conflict skips that pass and logs it.
- `token_usage.sqlite`: new writes cap request previews at 1000 characters and user input at 2000 characters (truncated with an appended `…`), and only normally completed core turns store user input.

  Historical rows are cleaned idempotently by `agent-gateway usage cleanup [--tenant <id>] [--dry-run] [--no-vacuum]` using the same rules. The database is compacted by default on its own connection; lock conflicts are skipped without raising. It prints cleanup statistics as JSON.

- `tool_output.sqlite`: keeps the unfiltered raw tool output (no client-tag or injected-rule stripping, preserving fidelity for shape analysis); there is currently no filtering path.
- `memory_graph.sqlite`: weekly maintenance (not in preview mode) deletes unreferenced entities and reclaims space in the current graph database; entities referenced by merge records are never deleted. Opening an old graph performs the data upgrade automatically and writes a backup first.

## Caches and Logs

- Embedding model cache defaults to `<GATEWAY_CACHE>/fastembed`, overridable with `FASTEMBED_CACHE_PATH` / `memory.embedder.cacheDir`; deleting it re-downloads models on demand.
- Logs live in `GATEWAY_CACHE` and follow `<logger>-<role>-<tenant>.log`: `<role>` comes from the process-injected `GATEWAY_LOG_ROLE` (`gateway-edge`, `memory-worker`, `scheduler-worker`, `token-proxy`) and `<tenant>` is `local` or the tenant id.

  Without an injected role the suffix is omitted, as in `summarize.log`.

| File | Source |
| --- | --- |
| `server-<role>-<tenant>.log` | Main logs of the gateway edge, workers, and proxy |
| `llm_client-<role>-<tenant>.log` | Structured JSON logs for Python LLM calls |
| `token_proxy-<role>-<tenant>.log` | Model proxy requests, routing, and usage |
| `quality-<role>-<tenant>.log` | Content quality scoring logs |
| `graph.log` | Project graph indexer log; in the project state directory when a project root is registered, otherwise in `GATEWAY_CACHE` |
| `summarize.log` | Daily summary task log |
| `pipeline_error_log.jsonl` | Summary pipeline errors in `GATEWAY_CACHE` (appended, not rotated) |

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
| `SUMMARY_MODEL` | LLM model name (mapped to `llm.model`) |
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
