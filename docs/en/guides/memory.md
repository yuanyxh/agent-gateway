# Memory

The memory system gives agents persistent memory across sessions: write facts, retrieve them by relevance, update or retire old entries, consolidate and archive, and export or restore snapshots.

Make sure the service is running as described in [Getting started](../getting-started.md) and that an embedding model is available.

## Memory tiers

| Tier | Contents | Notes |
| --- | --- | --- |
| Hot | Raw memory entries: fact text, context, tags, and processing flags | Primary layer for writes and recall |
| Cold | Consolidated knowledge, summaries, and external knowledge | Written by consolidation jobs or the cold knowledge API |
| Archive | Historical memories moved out of hot | Same storage as hot; readable by id and rollback-able as a whole |

Hot and cold share the same embedding model. After changing the model, rebuild the vector index as described in [Retrieval](retrieval.md).

## Wiki Knowledge Notes

Knowledge notes live under `wiki/` in the current tenant or scope notes root. Markdown pages are the single source of truth, organized into fixed subdirectories for sources, entities, concepts, syntheses, reports, and attachments. The derived compilation cache `.wiki-cache/claims.jsonl` sits in the same notes root, compiles 32 pages per batch with a resumable cursor, and is not an editing entry point.

Provenance for historical distilled articles is resolved mechanically from the notes repository commit history only, never inferred from wording in the body; articles without a matching commit are marked as unknown source and excluded from search. Newly distilled pages carry source memory IDs (`memory:<id>`) and an explicit upstream status; pages without source memory IDs or with a non-active upstream status are also marked stale.

Four operations are available for knowledge notes:

- Hybrid search: ranks results by vector similarity, full-text keywords, freshness, and confidence, returning only active pages in the current scope that have provenance and evidence.
- Read a page by id or relative path, provided the resolved path stays inside the current tenant or scope notes root.
- Narrow metadata patching: updates only status, owner, access list, and synthesis notes while keeping page version, content hash, and original body intact.
- Quality checks: list entries missing provenance or evidence, entries marked stale, and conflicts where one claim ID maps to different bodies.

In multi-enterprise deployments, every wiki directory, compilation cache, and search result is resolved for the current tenant and scope, with a real-path check that prevents escaping that root. Cross-tenant or cross-scope access is rejected with a stable reason code and tracking id; caches and global indexes are never shared between tenants.

## Writing and retrieving

| Tool | Purpose |
| --- | --- |
| `remember` / `remember_batch` | Write one or many facts, optionally with context, tags, importance, and supersession |
| `recall` | Search hot, cold, and related entries; returns confirmed hits, candidates, and anchor profiles |
| `memory_get` | Read the full text and lifecycle status by node id; archived and cold entries are supported |
| `catch_up` | Page through memories written in the last few days |
| `forget` / `set_memory_processed` | Retire memories / update processing bits |

Example `remember` arguments:

```json
{"content": "The sample project runs release checks before tagging a version.", "context": "Confirmed while reviewing the release checklist.", "importance": 6, "tags": ["release", "process"], "episode_id": "ep-2026-01-release"}
```

- `content` holds only the fact; keep one fact per memory. Put background, trigger, and scope in `context`.
- `importance` ranges from 1 to 10 (default 5). `tags` support filtering and grouping. Pass old memory ids in `supersedes`: the new fact becomes active and the old entry is marked superseded instead of deleted.
- `visibility` is `all`, `agent-specific`, or `user-only`. `agent-specific` requires an `agent_id` other than `unknown`.
- `episode_id` groups related memories so they are returned together as context during recall. Dimensions such as `project`, `task`, and `ticket` are used for filtering or ranking.
- `remember_batch` takes a `memories` array with the same shape as `remember`; top-level `episode_id`, `project`, and similar dimensions apply to entries that do not set their own.

Example `recall` arguments:

```json
{"keywords": ["release", "checklist"], "query": "Which checks run before tagging a release?", "limit": 5, "layers": ["hot", "cold"]}
```

- `keywords` is the main query and `query` adds a one-sentence semantic query; both are merged, deduplicated, and ranked.
- Only current memories are returned by default. `include_superseded` and `include_archived` add superseded history and archived entries respectively; deleted memories are never returned.
- Results cut by budget or count report how many remain and why they were trimmed. See [Retrieval](retrieval.md) for statuses and ranking.
- Result ids are stable node ids; cold-tier historical entries can be passed directly to `memory_get`.
- `catch_up` takes `since_days` (default 3), `limit` (default 50), `offset`, `max_chars`, and `include_superseded`, for example `{"since_days": 7, "limit": 20}`.

  - `memory_get` takes `{"node_id": "<memory-id>"}`.
  - `forget` takes `{"memory_id": "<memory-id>", "layer": "hot"}` (or `point_id` for cold).
  - `set_memory_processed` takes `{"memory_ids": ["<memory-id>"], "bit": 0, "value": 1}`.

## Lifecycle and status

Memories are current, superseded by a newer revision, archived, or deleted. Recall returns only current memories by default, can include superseded or archived revisions when requested, and never returns deleted memories.

Update lifecycle status in bulk over REST. For hot memories `forget` marks them deleted; for cold memories it deletes by `point_id`:

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/status \
  -H 'Content-Type: application/json' \
  -d '{"memory_ids":["8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01"],"status":"archived"}'
```

The response reports updated, failed, and retired counts and lists failed memory IDs. Superseded or deleted memories update the memory graph and anchor facts as well; see [Memory graph](memory-graph.md) and [Memory anchors](memory-anchors.md).

## Consolidation and archive

The daily job merges and compresses duplicate memories and summaries; the weekly job runs contradiction review and maintenance. Check state at `GET /api/memory/schedules`, or trigger a run manually:

```bash
curl -sS -X POST http://127.0.0.1:9001/api/consolidation/run \
  -H 'Content-Type: application/json' \
  -d '{"job":"daily"}'
```

`job` is `daily` (default) or `weekly`. A preview option checks without writing (field names in the REST API reference). Model-dependent steps are skipped when no LLM is configured.

Hot memories older than the retention window move to the archive tier by a scheduled job using a fixed copy, verify, delete sequence with no configuration switch. Inspect or trigger it manually:

```bash
curl -sS http://127.0.0.1:9001/api/memories/archive
curl -sS -X POST http://127.0.0.1:9001/api/memories/archive \
  -H 'Content-Type: application/json' -d '{"action":"run"}'
```

`action` is `run` to archive or `rollback` to move archived entries back to hot. Archived memories remain readable with `memory_get`; restoring one to `active` moves it and its vector back to hot with verification.

The `processed` bitmap on memory metadata lets upstream workflows track progress. Bits 0 through 7 are supported and updates are idempotent:

| Bit | Mask | Meaning |
| --- | --- | --- |
| 0 | 1 | Summarized |
| 1 | 2 | Retired |

Set bits with `set_memory_processed` or `POST /api/memories/processed` with a body of `memory_ids`, `bit`, and `value`.

## Snapshots and backups

A snapshot exports hot and cold vector data into a sharded directory with checksums and resumable cursors, useful before migrations or upgrades:

Trigger export and restore through `/api/memory/snapshot/export` and `/api/memory/snapshot/restore`; the snapshot directory must stay inside the tenant root. See the REST API reference for request parameters.

For offline use, the `memorySnapshot` entry works without a running service:

```bash
python -m agent_gateway.services.memory.snapshot export --target-dir snapshots/memory/2026-01-15
python -m agent_gateway.services.memory.snapshot validate --source-dir snapshots/memory/2026-01-15
python -m agent_gateway.services.memory.snapshot restore --source-dir snapshots/memory/2026-01-15
```

Validation checks embedder identity, dimensions, and point counts; a failed check does not overwrite existing data. See [Operations](operations.md) for the full procedure and error handling.

Database migrations and maintenance scripts create timestamped snapshots through the shared backup helper.

Program-created backups older than 5 days are cleaned up daily, moving into the system trash (`~/.Trash`) or falling back to `.trash` under the data directory when unavailable. Manual backups and active databases are left untouched.

## Common configuration

| Config key | Default | Notes |
| --- | --- | --- |
| `memory.qdrantPath` | `<GATEWAY_HOME>/data/qdrant` | Local vector storage directory; env `QDRANT_PATH` |
| `memory.archive.days` | 90 | Hot memories older than this become archive candidates |
| `memory.maxContentChars` | unlimited | Maximum length of a single memory's content |
| `memory.protectImportance` | unlimited | Importance at or above this value skips automatic contradiction checks |

For all keys, environment variables, and defaults see [Configuration](../configuration.md) and the [config contract](../../../contracts/config.json).

## Limitations and notes

- Write at fact granularity: one fact per memory. Mixing several facts hurts deduplication, contradiction checks, and recall quality.
- Deletion is permanent; prefer `supersedes` or archiving when you need history. `visibility=agent-specific` memories are only retrievable with a non-`unknown` `agent_id`.
- Archive, consolidation, and summary jobs depend on the background services; inspect them at `/api/memory/schedules`.

## Related documentation

- [Memory anchors](memory-anchors.md): entity profiles, fact judgment, and anchor summaries.
- [Memory graph](memory-graph.md): version chains, episodes, fact edges, and the memory neural network.
- [Retrieval](retrieval.md): hybrid retrieval, tuning, diagnosis, and calibration.
- [MCP tools reference](../reference/mcp-tools.md), [REST API reference](../reference/rest-api.md), [Troubleshooting](../troubleshooting.md).
