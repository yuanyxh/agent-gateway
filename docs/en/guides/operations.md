# Operations

This guide is for people who deploy, operate, back up, and upgrade `agent-gateway`. Every command is ready to copy.

Before starting, complete installation as described in [Getting Started](../getting-started.md) and prepare the tenant root and `agent-gateway.yaml`.

Script commands assume the repository root; if the CLI is installed, use `agent-gateway` directly. See [Files and Logs](../reference/files-and-logs.md) for file and log locations.

## Start and Stop

```bash
agent-gateway --check                 # check Python version, config, and ports
agent-gateway --serve                 # start all enabled roles in the foreground
agent-gateway --serve --service memory-worker
agent-gateway --serve --service gateway-edge
agent-gateway --serve --service proxy
```

- `--service` accepts `all` (default), `memory-worker`, `scheduler-worker`, `gateway-edge`, and `proxy`. `server.mcp.enabled: true` enables the first three; `server.proxy.enabled: true` enables `proxy`. When all are disabled the command prints `nothing to serve` and exits 1.
- Startup order is `memory-worker` → `scheduler-worker` → `gateway-edge` → `proxy`, waiting up to 90 seconds for each role. Default ports are 9001 (`server.mcp.port` / `MCP_PORT`) and 8613 (`server.proxy.port` / `MODEL_PROXY_PORT`); a busy port exits 1.
- Send `SIGTERM`, `SIGINT`, or `SIGHUP` to the launcher to stop; it waits up to 10 seconds, then kills children and clears `runtime/` state files. `--serve` is a foreground launcher without a daemon; production supervision is handled by the host or the supervisor below.

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Normal stop or command success |
| `1` | Port in use, health timeout, no enabled service, proxy without providers, or non-loopback bind without a token |
| `2` | Tenant or argument errors: invalid tenant table, named tenant without an auth mode, starting a single worker with a multi-tenant table |

### Multi-Tenant Startup

```bash
GATEWAY_TENANTS='[{"tenant_id":"tenant-a","user_id":"user-1","root":"/srv/gateway/tenant-a"}]' \
  agent-gateway supervisor run --interval 0.5
agent-gateway tenants validate
agent-gateway members list --tenant tenant-a
```

`supervisor run` starts a separate `memory-worker` and `scheduler-worker` per tenant and restarts them with exponential backoff (starting at 0.5 seconds, capped at 30 seconds); starting a worker directly while a multi-tenant table is configured exits 2.

Named tenants must configure `server.auth.mode` (`local` or `jwt`). `tenants validate` checks the tenant table, auth mode, and members; `members add|remove --tenant <id> --user <id>` maintains JWT members atomically. See the [Multi-Tenant Guide](multi-tenant.md) for details.

## Health Checks and Observability

```bash
agent-gateway runtime health --json
agent-gateway runtime status --json
curl -sS http://127.0.0.1:9001/health
curl -sS http://127.0.0.1:9001/api/runtime/status
curl -sS http://127.0.0.1:9001/metrics
```

`runtime` subcommands accept `--url`, `--port`, `--tenant-id`, and `--token`. Without `--token` they use the current tenant's `server.mesh.token`; `--tenant-id` adds `X-Tenant-Id` when it differs from the local tenant.

The command exits 0 when the service is available or partially available, but partial availability does not mean ready; trust the readiness flag in the response.

| Endpoint | Description |
| --- | --- |
| `GET /health` | Overall status, readiness flag, tenant and auth mode, and component availability; both workers must be available for readiness |
| `GET /api/runtime/status` | Overall status, readiness, components, projection queue remaining and quarantined counts with oldest backlog age, and remaining scope backfill |
| `GET /metrics` | Prometheus text metrics, filtered by the authenticated tenant |
| `GET /mesh/health` | Mesh health check returning status and gateway id |
| `GET /health` on proxy | Model proxy health check; reports only that the service is healthy |

Common metrics cover component liveness and readiness (memory and scheduler workers), projection queue remaining count, quarantined count and oldest age, remaining scope backfill, authentication denials, JWKS age, and rate limiting. Metrics carry no high-cardinality tenant or user labels.

## Backup

| Item | Notes |
| --- | --- |
| `agent-gateway.yaml`, `projects.json` | Runtime configuration and project registry holder; credentials live here, so protect the backup |
| `memory_graph.sqlite` | Memory graph, anchors, facts, and summary projection; include the automatic `memory_graph.pre-*.sqlite` backups beside it |
| `data/` and state files | `data/memory_sync.sqlite`, `data/scheduler_state.sqlite`, `consolidation_state.json`, `cold_sync.sqlite`, `<GATEWAY_HOME>/summarize_last_run`, `token_usage.sqlite`, `tool_output.sqlite`, `retrieval_thresholds.json` |
| Notes and vectors | `notes/`, model caches (re-downloadable), local Qdrant directory `data/qdrant/` or a memory snapshot; shared Qdrant mode backs up only the current tenant's collections |

The authoritative list of persistent files is `contracts/data.json`. Stop services before backing up so SQLite and local Qdrant are not mid-write.

### Memory Snapshots

Export and restore through REST while the service is running:

While the service is running, use `POST /api/memory/snapshot/export` to export and `POST /api/memory/snapshot/restore` to restore; request-body fields are listed in the [REST API reference](../reference/rest-api.md).

- Export can limit the maximum points, time budget, specific scopes, or the whole tenant; the snapshot directory must stay inside the current tenant root.

  Restore requires an admin or local identity and validates the manifest, embedder identity and dimensions, shard checksums, and point counts. Shared Qdrant mode accepts only the current tenant's collections, and a successful restore triggers projection reconciliation.

- Local mode writes to a staging directory and swaps atomically, moving the old directory to `.trash`.

  Common failures include the snapshot being locked, an incomplete snapshot, an embedder mismatch, a point-count mismatch, or timeout. A timeout keeps shards and progress, so rerun export with the same target directory to resume.

Offline export, validation, and restore use the `memorySnapshot` module entry:

```bash
PYTHONPATH=src .venv/bin/python -m agent_gateway.services.memory.snapshot validate \
  --source-dir /path/to/tenant/snapshots/memory/2026-01-01
PYTHONPATH=src .venv/bin/python -m agent_gateway.services.memory.snapshot export \
  --target-dir /path/to/tenant/snapshots/memory/2026-01-01 \
  --qdrant-path /path/to/tenant/data/qdrant \
  --hot-path /path/to/tenant/data/qdrant/mem0 \
  --batch-size 256 --time-budget-seconds 300
PYTHONPATH=src .venv/bin/python -m agent_gateway.services.memory.snapshot restore \
  --source-dir /path/to/tenant/snapshots/memory/2026-01-01 \
  --qdrant-path /path/to/tenant/data/qdrant \
  --hot-path /path/to/tenant/data/qdrant/mem0
```

Stop any service that holds the local Qdrant directory before an offline command; otherwise it fails because the snapshot is locked. JSON goes to stdout on success and stderr on failure; exit codes are 0 success, 1 operation error, and 2 argument error.

### Pre-Upgrade Backup

1. Stop all roles and confirm the PIDs in `runtime/*.json` are gone.
2. Copy `agent-gateway.yaml`, `projects.json`, `memory_graph.sqlite`, `data/`, the state files above, and `notes/`.
3. Back up the local Qdrant directory, or stop services, export a memory snapshot, and run `validate` on it.

## Archive Retention

Expired cleanup no longer deletes source data directly: it exports a SHA-256-verified tar.gz archive and removes the source only after verification. Archives stay for `archive.retentionDays` (365 days by default) before moving to Trash. Archives are isolated per tenant root and resume from a ledger cursor when a round hits its budget. Use `scripts/restore_archive.py --archive <path>` to preview and `--apply --db <path>` to restore allowlisted rows. Verification failures keep the source data and mark the damaged package.

## Data Migration and Upgrade

### Upgrade Steps

1. Stop services and complete the backup above.
2. Install the new wheel or update the working tree, then run `agent-gateway --check`; first run an isolated check with a temporary `GATEWAY_HOME`, then start production tenants.
3. Opening an old database runs the database upgrade automatically and writes a timestamped database backup first; a failed backup aborts the upgrade. The upgrade is idempotent and rolls back on failure.
4. After startup, check `/health`, `/api/runtime/status`, `/metrics`, and logs. Confirm the backfill count reaches zero and the projection queue is not growing.
5. If the embedding model changes too, stop writes, run `scripts/memory_centroids.py` to recompute centroids and persist the new identity, call `POST /api/retrieval/rebuild`, and confirm completion with `GET /api/retrieval/rebuild/status`.

### Migration Scripts

```bash
# v12 scope backfill: inspect first, then page through; writes require an explicit owner
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_scope.py \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_scope.py \
  --db /path/to/tenant/memory_graph.sqlite --apply --user-id <user-id> --limit 500 --cursor ""
# self-anchor consolidation and cold-layer legacy scope backfill
PYTHONPATH=src .venv/bin/python scripts/migrate_memory_self.py \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_cold_scope.py \
  --tenant-id local --tenant-root /path/to/tenant \
  --db /path/to/tenant/memory_graph.sqlite --dry-run
```

All three scripts support `--dry-run`, `--limit`, and `--cursor`; without `--apply` they only report. Writes create a backup first, and an interrupted run resumes from the cursor in the previous output. `migrate_memory_scope.py` requires an explicit `--user-id`, `GATEWAY_USER_ID`, or `--default-scope` to write and never guesses an owner from the local login user.

`migrate_cold_scope.py` needs `--apply` to write, requires `--tenant-root` for named tenants, and expects services stopped first.

### Extracts Legacy Migration

Migration only processes the `Extracts/` directory under the current tenant or scope notes root and never reads another tenant or scope. Every run creates a unique whole-directory backup `.bak-extracts-migration-<timestamp>-<random suffix>` in the same notes root and verifies source/backup hashes before proceeding, failing closed on mismatch; files are migrated in batches of 20 with a 30-second per-batch timeout into `wiki/`, returning a cursor for resumption after interruption.

Entries without git commit provenance are marked stale; stale entries together with per-file validation results are written to a validation report in the same notes root and are excluded from effective knowledge retrieval. The migrator never infers trustworthiness from wording in the body. Migration does not delete source files: the source `Extracts/` and the backup are kept, and the old `Extracts/` is moved to the trash only after manual review of the validation report. To roll back, stop services first, restore `Extracts/` from that backup, and move the migrated `wiki/` and `_ports/` under the same notes root to the trash. A source directory outside the current tenant or scope is rejected with a stable reason code and tracking id.

### Layered Rules and Wiki Retrieval Modes

Layered rule sources (`wiki/Rules/norms_*.rules`, generated by the maintenance protocol rules adapter) are compiled into wiki rule pages `wiki/Rules/norms_*.md`; `MCP/Rules/` is retired; each rule carries its level, scope, and validity window. Retrieval ranks by level authority and validity: lower-authority entries yield without being deleted, and expired entries stay on disk but are excluded from results. Wiki retrieval supports three modes: `personal` reads only the personal scope, `authorized` reads the granted scopes, and `global` reads the shared public scope. Requests outside the granted scopes are denied without widening the range. A query returns at most 20 entries; when the candidate pool exceeds its cap, results carry a truncation flag and a continuation cursor.

Before enabling for the first time, stop services and run a read-only preview:

```bash
PYTHONPATH=src .venv/bin/python scripts/migrate_claim_authority.py \
  --notes-root <notes-root> --wiki-root <notes-root>/wiki --dry-run
PYTHONPATH=src .venv/bin/python scripts/migrate_claim_authority.py \
  --notes-root <notes-root> --wiki-root <notes-root>/wiki --apply --limit 32 --cursor ""
```

The preview writes nothing. `--apply` creates a unique timestamped backup in the same notes root (including wiki pages and the compiled cache), fills defaults in batches of 32 pages with a 30-second batch timeout, and prints a JSON report with a resumption cursor. Interruptions resume from the reported cursor, and repeated runs are idempotent. To roll back, stop services, restore the wiki and compiled cache from that backup, restart, and re-run compilation checks; do not let an older version write back upgraded wiki pages. The runtime status and metrics endpoints report the pending count, which reaches zero when migration completes.

### History cleanup and space reclamation

- Usage history: `agent-gateway usage cleanup --dry-run` only reports; without `--dry-run` it trims request previews and user input to current limits, then compacts the tenant usage database by default.

  Use `--no-vacuum` to skip compaction and `--tenant <id>` for a named tenant. Repeated runs are idempotent and print cleanup stats as JSON.

- Memory graph: manually running the weekly consolidation job (not in preview mode) removes entities with no remaining references and reclaims space; trigger it manually as described in [Memory](memory.md), previewing first.
- Sync database: full projection scans are scheduled every 5 minutes. At scan finalization, only the in-progress scan and the most recent completed scan are kept; older scan records and details are deleted in short transactions with resumable cursors, and completed sync records older than 5 days are removed alongside them. Compaction of the current tenant database runs only when rows were actually removed and at least 24 hours have passed since the last compaction (SQLite backend; the enterprise backend relies on database-automated reclamation).
- Background consistency checks: a single check has a total time budget and a per-batch timeout; when the budget is reached it records the remaining count and leaves unfinished candidates to be re-evaluated on the next write instead of occupying background resources indefinitely.

### Rollback

1. Stop all roles of the new version and confirm the PIDs in `runtime/*.json` are gone. Do not switch back to the older version before stopping services: its note scan reads `wiki/` and treats page frontmatter as note body.
2. For an Extracts migration, restore `Extracts/` from the latest `.bak-extracts-migration-<timestamp>-<random suffix>` in the same notes root and move the migrated `wiki/` and `_ports/` to the trash. Migration keeps both the source `Extracts/` and the backup; source files are moved to the trash only after manual review of the validation report.
3. Restore the pre-upgrade configuration, `memory_graph.sqlite`, `data/`, state files, and Qdrant data (or restore from the memory snapshot), revert only the P1 changes and repackage from the pre-P1 committed baseline `ad3a7f6` (keeping its proxy interoperability fix, never reverting to the P0 contract commit, and avoiding a whole-worktree revert that would discard unrelated uncommitted work), and run `agent-gateway --check`; an old version cannot read a migrated database, so rollback must use the pre-upgrade backup.
4. Check health and logs after startup.

## Maintenance Script Cheat Sheet

Scripts live in `scripts/` and run from the repository root with `PYTHONPATH=src .venv/bin/python scripts/<name>`. Always run read-only or `--dry-run` first and take a backup; stop services before scripts touching local Qdrant.

- `calibrate_thresholds.py --write` writes `<GATEWAY_HOME>/retrieval_thresholds.json`, so it must share the service's `GATEWAY_HOME`.
- `memory_network_migrate.py` only reports unless `--apply` is given; prefer moving deletions to the trash or `.trash`.

Use `--help` for the full option list.

| Script | Purpose | Common options |
| --- | --- | --- |
| `reconcile_memory_projection.py` | Reconcile projection outbox, tombstones, and full scans | `--tenant-id`, `--dry-run`, `--apply`, `--scan`, `--limit`, `--cursor`, `--requeue-quarantine` |
| `reconcile_memory_facts.py` | Close active fact edges supported only by retired or disputed memories | `--db`, `--dry-run`, `--limit`, `--cursor`, `--offset`, `--backup-dir` |
| `repair_memory_graph.py` | Repair dangling edges, provenance, project labels and dispute retirement; hot retirement and metadata/Qdrant sync require `--worker-socket` (`--skip-metadata` defers payload sync), and the protection threshold follows `memory.protectImportance` | `--db`, `--dry-run`, `--apply`, `--trash-dir`, `--worker-socket`, `--projects-file`, `--skip-metadata` |
| `backfill_anchor_summaries.py` | Backfill cached anchor profile summaries | `--db`, `--apply`, `--force`, `--limit`, `--cursor`, `--anchor`, `--status` |
| `backfill_memory_anchors.py` | Backfill anchors and fact embeddings | `--db`, `--dry-run`, `--limit`, `--batch`, `--user-id`, `--embeddings-only`, `--force` |
| `backfill_memory_facts.py` | Backfill, classify, extract, and rejudge fact edges | `--db`, `--dry-run`, `--rejudge-anchors`, `--limit`, `--cursor`, `--offset`, `--concurrency`, `--force` |
| `backfill_fact_embeddings.py` | Persist fact-level embeddings | `--db`, `--apply`, `--force`, `--limit`, `--batch-size` |
| `memory_centroids.py` | Recompute neuron centroids and persist the embedder identity | `--db`, `--dry-run`, `--batch` |
| `calibrate_thresholds.py` | Calibrate retrieval relevance floors from an annotated set | `--gold <path>`, `--endpoint`, `--limit`, `--write`, `--out`, `--trace-dir` |
| `review_entity_merges.py` | Review entity merge candidates | `summary`, `list`, `approve`, `reject`, `reject-blocked`; `--min-score`, `--max-score`, `--include-resolved` |
| `memory_network_migrate.py` | Migrate the memory graph into the neuron network or reconcile membership | `--db`, `--apply`, `--reconcile` |
| `memory_network_rollback.py` | Disable, export, import, or drop network tables | `--db`, `--disable`, `--export-network`, `--import-network`; `--drop-network` also needs `--export-network`, `--disable`, and `--confirm` |
| `migrate_claim_authority.py` | Fill default level and validity values on existing wiki entries | `--notes-root`, `--wiki-root`, `--dry-run`, `--apply`, `--limit`, `--cursor` |

## Enterprise Storage Backend

Setting `storage.backend.driver: enterprise` (or `STORAGE_BACKEND_DRIVER=enterprise`) switches all 13 storage ports to PostgreSQL 16 + pgvector 0.8 and S3-compatible object storage; the default `local` keeps the local reference adapter and never migrates existing files automatically. Connection settings and credentials come only from explicit configuration: `storage.backend.pgDsn`, `storage.backend.bucket`, `storage.backend.s3Endpoint`, `storage.backend.s3Region`, `storage.backend.s3AccessKey`, `storage.backend.s3SecretKey` (matching `STORAGE_*` environment variables). Missing DSN or bucket fails explicitly without falling back to local. A single object is capped at 5 MB; oversize writes are rejected with cursor continuation details.

Apply `enterprise_schema.sql` before first use to create tables, indexes, and row-level security policies. All five administration endpoints require the admin role; non-admin calls return 403 `unauthorized`:

| Endpoint | Purpose |
|---|---|
| `GET /api/storage/health` | Backend health and readiness; 2 s timeout, three consecutive failures mark not ready (503) |
| `GET /api/storage/capabilities` | Capability matrix and budget policy for all 13 ports |
| `POST /api/storage/migrate` | Cursor-based import from local JSONL snapshots; first batch creates a `.bak-p2-migrate-<timestamp>` backup |
| `POST /api/storage/backup` | Cursor-based export of memory records |
| `POST /api/storage/restore` | Idempotent restore with cursor continuation; `items` carries the full list, `cursor` is the current batch offset |

Administrative calls (including 403 denials) emit `storage.admin.audit`; port calls emit `storage.port.call` / `storage.port.reject` / `storage.port.budget_exceeded`. Logs never contain DSNs, credentials, or memory content. To roll back, set `storage.backend.driver` back to `local` and restart; local data directories and the enterprise database never overwrite each other.

## Related Documentation

- [Troubleshooting](../troubleshooting.md)
- [Files and Logs Reference](../reference/files-and-logs.md)
- [Configuration Guide](../configuration.md)
- [Multi-Tenant Guide](multi-tenant.md)
- [Cross-Repository Contracts](../contracts.md)
- [Architecture](../architecture.md)
