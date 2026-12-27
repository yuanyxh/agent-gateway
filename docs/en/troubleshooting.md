# Troubleshooting

This page maps common symptoms to checks and fixes. Start by confirming service state and recent logs:

```bash
agent-gateway --check
agent-gateway runtime health --json
agent-gateway runtime status --json
curl -sS http://127.0.0.1:9001/api/runtime/status
```

State files live in `<tenant_root>/runtime/` and logs in `GATEWAY_CACHE`; see [Files and Logs](reference/files-and-logs.md) for locations and naming. In multi-tenant or JWT mode, diagnostic requests need `Authorization: Bearer <token>` and a matching `X-Tenant-Id`. See [Operations](guides/operations.md) for startup, stop, and backup procedures.

## Startup and Health

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Startup fails or port is in use | `--serve` prints `port <port> is already in use`; use `agent-gateway --check` and `lsof -nP -iTCP:9001 -sTCP:LISTEN` to find the holder | Stop the old process or change `server.mcp.port` / `server.proxy.port`; `--check` only accepts an occupied port when its `/health` is healthy |
| Prints `nothing to serve` | Both `server.mcp.enabled` and `server.proxy.enabled` are false | Enable at least one; the proxy also needs providers, otherwise it logs `startup_failed` and exits 1 |
| Health fails or `ready=false` | `/health` shows `components.memory_worker` / `scheduler_worker` as unavailable; check `<tenant_root>/run/*.sock` and `server-*.log` | Restart workers; fix `QDRANT_*`, `EMBEDDER_MODEL`, permissions, or storage locks and restart. `runtime health` still exits 0 on `partial`, so trust the `ready` field |
| Named tenant exits 2 | Tenant table has duplicates, nesting, or overlapping roots, or a named tenant lacks `server.auth.mode` | Run `agent-gateway tenants validate`; set `local` or `jwt` explicitly for named tenants |
| Roles keep restarting | Logs show `supervisor_worker_exited` or PIDs keep changing; local Qdrant directory is opened by multiple processes | Fix the `exit_code`, `startup_failed`, or `tenant_invalid` event in logs; stop scripts or duplicate services holding local Qdrant |

## Configuration and Embeddings

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Configuration parse failure | YAML syntax errors, non-finite numbers, cyclic aliases, or non-string keys are rejected with `BoundaryError` | Fix `agent-gateway.yaml`; dates and times become ISO strings; verify with `agent-gateway --check` |
| Unregistered config key | `--check-config-schema` lists keys read in source but missing from schema | Register the key, owner, and default in `core/config_schema.py`, put defaults in `core/config_defaults.py`, then run `--export-contracts` |
| Project config rejected | `.agent-gateway/config.json` is not v2 or contains secret keys; logs `project_config_invalid` / `project_config_secret_rejected` | Use `version: 2` and remove token, secret, apiKey, and similar fields |
| Poor retrieval or dimension mismatch after switching embedding model | Old and new vector spaces differ; logs show embedder identity mismatch, or snapshot returns `snapshot_embedder_mismatch` | Stop writes, run `scripts/memory_centroids.py --dry-run` then recompute centroids, call `POST /api/retrieval/rebuild` and confirm with `GET /api/retrieval/rebuild/status`; inspect `hot_ready`, `embed_len`, and `store_search` via `POST /api/retrieval/diagnose` |

## Authentication and Permissions

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| 401 `unauthorized` (local mode with token) | `local` mode allows loopback only and rejects `Authorization`; logs `auth_denied` with `reason=unexpected_authorization` | Remove the header; non-loopback sources log `local_non_loopback` |
| 401 `invalid_token` (JWT) | Signature, expiry, or claims are invalid; logs `invalid_token`, `jwks_fetch_failed`, `jwks_stale`; metric `agent_gateway_jwks_age_seconds` | Check `server.auth.jwt` `issuer`, `audience`, `jwksUrl`, `algorithms`, claim names, and clock skew; a mismatched `x-tenant-id` logs `tenant_mismatch` |
| JWT tenant fails to start or authorize, reporting missing members | JWT mode requires `server.auth.members`; missing config fails closed | List with `agent-gateway members list --tenant <id>` and add with `members add --tenant <id> --user <id>` |
| 403 `scope_forbidden` / `promotion_denied` / `project_path_denied` | Target scope is not in `writable_scope_ids`, the endpoint needs admin or local, cross-scope permission is missing, or the project path is unregistered or out of bounds | Grant writable scopes at token issue time; use an admin identity for admin endpoints; check `agent-gateway projects list --json` |
| 429 `rate_limited` | High-cost or admin endpoints exceeded limits; response carries `Retry-After`; metric `agent_gateway_rate_limited_total` | Back off per `Retry-After`, split batches or reduce concurrency, and look for looping clients |

## Memory, Migrations, and Retrieval

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Snapshot `snapshot_locked` / `snapshot_incomplete` | Local Qdrant is held by a running service, or export timed out or was interrupted; check with `snapshot validate --source-dir <dir>` and `manifest.json` | Stop the holder and retry offline, or use the REST endpoint; rerun export with the same `target_dir` until `status=complete`; `snapshot_point_mismatch` requires a fresh full export |
| Migration interrupted or `scope_backfill_remaining` above 0 | Check `/metrics` and `migration_*` logs; confirm `memory_graph.pre-*` backups exist | Resume with `scripts/migrate_memory_scope.py --db <path> --apply --cursor <next_cursor>`; use `migrate_cold_scope.py` for the cold layer; never open a migrated DB with an old version or edit schema tables by hand |
| Projection queue keeps growing | `queue.remaining` / `quarantine` rises, or reconcile returns `busy` | Run `scripts/reconcile_memory_projection.py --dry-run` then `--apply --limit 100`; confirm primary storage is reachable; wait for the scan lease to expire instead of deleting `data/memory_sync.sqlite` |
| Retrieval results are poor | Use `POST /api/retrieval/diagnose` and `GET /api/retrieval/stats` to inspect hits and floors; check `MCP_SYNONYMS` / `server.mcp.synonyms` | Tune `retrieval.*`; calibrate with `scripts/calibrate_thresholds.py --gold <path> --write` using the service's `GATEWAY_HOME`; rebuild with `POST /api/retrieval/rebuild` |
| Anchor profile missing or summaries stale | Unjudged facts count in `unjudged_count`; `queue.skipped` in `GET /api/memory/anchor-summaries` may reflect backoff or missing LLM config | Confirm the scheduler worker runs and the LLM is configured; if needed run `scripts/backfill_memory_facts.py --rejudge-anchors --dry-run` and `scripts/backfill_anchor_summaries.py --apply` |

## Feature Modules

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Prompt edits do not take effect | `prompt_loader` caches templates in memory | Call `curl -sS -X POST http://127.0.0.1:9001/api/prompts/reload` (admin or local), and check the override path and front-matter `group` |
| Quality scoring fails | Returns `circuit_open`, `llm_unavailable`, `invalid_response`, `no_engine`, and similar; search logs for `quality invalid_response` | Check `quality.*`, LLM target, and timeout; `invalid_response` logs `reason` (such as `evidence_unverified`) and attempt without content; retry after circuit cooldown |
| `read_url` fails | `failure_kind` is `paywall` (subscription wall, local tier stops immediately), `blocked` (ordinary block, proxy tier also failed), or `renderer_unavailable` (render command missing or failed) | Check `read.unsupportedHosts`, `read.urlRewrites`, and `GATEWAY_RENDER_PROVIDER`; paywalls cannot be bypassed; render failures fall back to existing tiers, inspect the command log |
| Mesh errors | `target_unknown` (no card), `target_offline` (offline or expired heartbeat), `unauthorized` (missing or wrong token), `peer_unreachable` | Use `service_list` / `service_probe` to check cards and heartbeats; once `server.mesh.token` is set, `/mesh/*` requires Bearer; `service_send` does not retry, callers decide |
| `summarize` exits early | Lock held (`summarize.lock`), less than 6 hours since last success (`summarize_last_run`), `AI_API_KEY` unset, or no processable memories | Wait for the running instance; check `AI_API_KEY`, excluded tags, and quality rules; inspect `<notes_dir>/pipeline_error_log.jsonl` and `summarize*.log` |

## Related Documentation

- [Operations](guides/operations.md)
- [Files and Logs Reference](reference/files-and-logs.md)
- [Configuration Guide](configuration.md)
- [Multi-Tenant Guide](guides/multi-tenant.md)
- [Architecture](architecture.md)
