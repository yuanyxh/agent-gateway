# Troubleshooting

This page maps common symptoms to checks and fixes. Start by confirming service state and recent logs:

```bash
agent-gateway --check
agent-gateway runtime health --json
agent-gateway runtime status --json
curl -sS http://127.0.0.1:9001/api/runtime/status
```

State files live in `<tenant root>/runtime/` and logs in `GATEWAY_CACHE`; see [Files and Logs](reference/files-and-logs.md) for locations and naming.

In multi-tenant or JWT mode, diagnostic requests need `Authorization: Bearer <token>` and a matching `X-Tenant-Id`. See [Operations](guides/operations.md) for startup, stop, and backup procedures.

## Startup and Health

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Startup fails or port is in use | `--serve` prints `port <port> is already in use`; use `agent-gateway --check` and `lsof -nP -iTCP:9001 -sTCP:LISTEN` to find the holder | Stop the old process or change `server.mcp.port` / `server.proxy.port`; `--check` only accepts an occupied port when its `/health` is healthy |
| Prints `nothing to serve` | Both `server.mcp.enabled` and `server.proxy.enabled` are false | Enable at least one; the proxy also needs providers, otherwise it logs the startup failure and exits 1 |
| Health fails or not ready | `/health` shows the memory or scheduler worker as unavailable; check `<tenant root>/run/*.sock` and `server-*.log` | Restart workers; fix `QDRANT_*`, `EMBEDDER_MODEL`, permissions, or storage locks and restart. `runtime health` still exits 0 when partially available, so trust the readiness flag in the response |
| Named tenant exits 2 | Tenant table has duplicates, nesting, or overlapping roots, or a named tenant lacks `server.auth.mode` | Run `agent-gateway tenants validate`; set `local` or `jwt` explicitly for named tenants |
| Roles keep restarting | Logs show child processes exiting or PIDs keep changing; local Qdrant directory is opened by multiple processes | Fix the exit cause shown in logs; stop scripts or duplicate services holding local Qdrant |

## Configuration and Embeddings

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Configuration parse failure | YAML syntax errors, non-finite numbers, cyclic aliases, or non-string keys are rejected with `BoundaryError` | Fix `agent-gateway.yaml`; dates and times become ISO strings; verify with `agent-gateway --check` |
| Unregistered config key | `--check-config-schema` lists keys read in source but missing from schema | Register the key, owner, and default in `core/config_schema.py`, put defaults in `core/config_defaults.py`, then run `--export-contracts` |
| Project config rejected | `.agent-gateway/config.json` is not v2 or contains secret keys; logs show invalid configuration or rejected secret fields | Use `version: 2` and remove token, secret, apiKey, and similar fields |
| Poor retrieval or dimension mismatch after switching embedding model | Old and new vector spaces differ; logs show embedder identity mismatch, or a snapshot reports an embedder mismatch | Stop writes, run `scripts/memory_centroids.py --dry-run` then recompute centroids, call `POST /api/retrieval/rebuild` and confirm with `GET /api/retrieval/rebuild/status`; inspect results via `POST /api/retrieval/diagnose` |

## Authentication and Permissions

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| 401 authentication failure (local mode with token) | `local` mode allows loopback only and rejects `Authorization` | Remove the header; non-loopback sources are rejected as well, and logs record the reason |
| 401 invalid token (JWT) | Signature, expiry, or claims are invalid; logs record token verification failures or JWKS fetch failure/staleness | Check `server.auth.jwt` `issuer`, `audience`, `jwksUrl`, `algorithms`, claim names, and clock skew; a mismatched `x-tenant-id` is rejected too |
| JWT tenant fails to start or authorize, reporting missing members | JWT mode requires `server.auth.members`; missing config fails closed | List with `agent-gateway members list --tenant <id>` and add with `members add --tenant <id> --user <id>` |
| 403 permission denied | Target scope is not writable, the endpoint needs admin or local, cross-scope permission is missing, or the project path is unregistered or out of bounds | Grant writable scopes at token issue time; use an admin identity for admin endpoints; check `agent-gateway projects list --json` |
| 429 rate limited | High-cost or admin endpoints exceeded limits; response carries `Retry-After` | Back off per `Retry-After`, split batches or reduce concurrency, and look for looping clients |

## Memory, Migrations, and Retrieval

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Snapshot locked or incomplete | Local Qdrant is held by a running service, or export timed out or was interrupted; check with `snapshot validate --source-dir <dir>` and the manifest file | Stop the holder and retry offline, or use the REST endpoint; rerun export with the same target directory until it completes; a point-count mismatch requires a fresh full export |
| Migration interrupted or backfill count above 0 | Check `/metrics` and upgrade logs; confirm the pre-upgrade backup exists | Resume with `scripts/migrate_memory_scope.py --db <path> --apply --user-id <user-id> --cursor <cursor>`; use `migrate_cold_scope.py` for the cold layer; never open an upgraded DB with an old version or edit database tables by hand |
| Projection queue keeps growing | Remaining or quarantined projection queue counts keep rising, or reconciliation reports it is busy | Run `scripts/reconcile_memory_projection.py --dry-run` then `--apply --limit 100`; confirm primary storage is reachable; wait for the scan lease to expire instead of deleting `data/memory_sync.sqlite` |
| Retrieval results are poor | Use `POST /api/retrieval/diagnose` and `GET /api/retrieval/stats` to inspect hits and floors; check `MCP_SYNONYMS` / `server.mcp.synonyms` | Tune `retrieval.*`; calibrate with `scripts/calibrate_thresholds.py --gold <path> --write` using the service's `GATEWAY_HOME`; rebuild with `POST /api/retrieval/rebuild` |
| Anchor profile missing or summaries stale | Unjudged facts remain; the summary queue may skip work due to backoff or missing LLM config | Confirm the scheduler worker runs and the LLM is configured; if needed run `scripts/backfill_memory_facts.py --rejudge-anchors --dry-run` and `scripts/backfill_anchor_summaries.py --apply` |

## Feature Modules

| Symptom | Cause and Check | Fix |
| --- | --- | --- |
| Prompt edits do not take effect | Prompt templates are cached in memory | Call `curl -sS -X POST http://127.0.0.1:9001/api/prompts/reload` (admin or local), and check the override path and front-matter `group` |
| Quality scoring fails | Failure causes include an open circuit, unavailable LLM, invalid response, or no usable engine; logs record the invalid-response reason (such as failed quote verification) and attempt count without content | Check `quality.*`, LLM target, and timeout; retry after circuit cooldown |
| `read_url` fails | Failure causes are a subscription wall (HTTP 402), a site block (HTTP 202/401/403/429), renderer unavailable (render command missing or failed), or empty/short content (below `read.minChars`) | Check `read.unsupportedHosts`, `read.urlRewrites`, `read.minChars`, and `GATEWAY_RENDER_PROVIDER`; paywalls cannot be bypassed; inspect the renderer command log |
| Mesh errors | Service does not exist (no card), target is offline or its heartbeat expired, token is missing or wrong, or the peer is unreachable | Use `service_list` / `service_probe` to check cards and heartbeats; once `server.mesh.token` is set, `/mesh/*` requires Bearer; `service_send` does not retry, callers decide |
| `summarize` exits early | Maintenance lease busy (`maintenance.lock_busy`), host task interval under 6 hours, `llm.model` unset, or no processable memories | Wait for the running instance or run `agent-gateway maintenance rollback --adapter wiki`; check `llm.model`, excluded tags, and quality rules; inspect `<GATEWAY_CACHE>/pipeline_error_log.jsonl` and `summarize*.log` |

## Related Documentation

- [Operations](guides/operations.md)
- [Files and Logs Reference](reference/files-and-logs.md)
- [Configuration Guide](configuration.md)
- [Multi-Tenant Guide](guides/multi-tenant.md)
- [Architecture](architecture.md)
