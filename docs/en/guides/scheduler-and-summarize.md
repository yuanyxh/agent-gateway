# Scheduled maintenance and summarize

Agent Gateway has two background capabilities: the scheduler worker runs memory maintenance tasks on a schedule, and the summarize service turns recent unprocessed memories into note articles written back to the notes directory. Both are launched by the host or by `agent-gateway supervisor`, and both share the unified maintenance protocol with four adapters (daily, weekly, rules, and memory-to-wiki summarize).

## Scheduled maintenance

The scheduler worker module is `agent_gateway.services.scheduler.worker` with a synchronous `main()` entry point:

```bash
python -c "import sys; from agent_gateway.services.scheduler.worker import main; sys.exit(main())"
```

- A single-tenant process reads identity from `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and `GATEWAY_USER_ID` (the local tenant uses `local`); use `agent-gateway supervisor run` for multiple tenants.
- Only one scheduler worker may be alive per tenant; it acquires an exclusive lock on startup and writes runtime state under the tenant's `runtime/` directory.
- Each job acquires a lease before running and skips the round when it is already held; it renews the lease while running and aborts the job on renewal failure, logging the event. Jobs run serially and one failure does not affect the others.

| Job | Purpose | Interval |
| --- | --- | --- |
| Memory archive | Archive memories by relocating eligible hot-layer entries | `memory.archive.intervalHours` hours; runs once after startup when set to 0 |
| Daily consolidation | Daily memory consolidation (includes replay reinforcement) | 24 hours |
| Replay reinforcement | Replay sequences and reinforce stable paths; reports its own status under daily consolidation | Runs with daily consolidation |
| Graph reconciliation replay | Replay pending graph reconciliations | 1800 seconds |
| Memory peak sampling | Record the process RSS peak | `MCP_RSS_SAMPLE_SECONDS` seconds (default 600); runs once when non-positive |
| Hot layer warm-up | Warm the hot layer on startup | Once after startup |
| Auto-calibration | Auto-calibrate retrieval on startup | Once after startup |
| Anchor summary refresh | Queue refreshes for missing or stale anchor summaries | 3600 seconds |
| Anchor fact re-judgment | Bounded automatic re-judgment of unjudged anchor facts | 3600 seconds |
| Projection queue drain | Drain the graph projection queue | 30 seconds |
| Projection reconciliation | Reconcile graph projections | 120 seconds |
| Projection scan | Paged graph projection scan | 60 seconds |

Check schedule status:

```bash
curl -sS http://127.0.0.1:9001/api/memory/schedules
```

The endpoint returns each job's enabled flag, current status, latest start and finish times with duration, latest error and trace identifier, latest result, next scheduled run, and interval in seconds. Each finished job writes a structured run log.

## Unified maintenance protocol

The daily, weekly, rules, and memory-to-wiki summarize jobs are all adapters of the maintenance protocol; a unified runner executes their registered phases in order. Phases fall into four categories: `sleep` organizes, downscales, prunes, and cleans up (contradiction sealing, weak-link unbinding, expiry cleanup, synapse decay); `dream` consolidates dreams and writes notes; `reinforce` builds and strengthens synapses (relevance scoring, link building, bridging, cluster compression, replay); `sediment` produces rule and memory articles. Connections strengthen while the agent is awake, and maintenance sorts useful from useless memories; building and strengthening therefore belong to the `reinforce` side, not `sleep`.

```bash
agent-gateway maintenance run --adapter daily
agent-gateway maintenance dry-run --adapter weekly
agent-gateway maintenance step --adapter daily --phase dream_promote
agent-gateway maintenance status --adapter rules
agent-gateway maintenance rollback --adapter wiki
```

The runner shares an exclusive lease, per-phase and total budgets, a cursor, and an optional idempotency key per adapter. Each phase emits start, finish, skip, and fail events; a single phase failure records `partial` and continues with the remaining phases. State and snapshots live under the tenant state's `maintenance/` directory; a corrupt state file is renamed and recovered from the latest snapshot, and `rollback` moves the state file to the trash.

## Daily summarize

The summarize service aggregates and refines recent unprocessed memories into articles under `<notes dir>/wiki/`, writes rule-like memories to `<notes dir>/wiki/Rules/norms_*.rules` and compiles `<notes dir>/wiki/Rules/norms_*.md`, then runs a git commit in the notes directory. The legacy `MCP/Rules/` directory is retired and no longer read or written; migrate existing rules once with the command below, which copies them to the new path, recompiles rule pages, and moves the old directory to the trash:

```bash
agent-gateway maintenance migrate-rules --from <legacy rules dir> --to <notes dir>/wiki/Rules --wiki-root <notes dir>/wiki
```

The trigger is a synchronous `main()` with no command-line arguments; an invalid tenant environment returns exit code 2, otherwise it returns 0 and prints the runner reports:

```bash
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

Prerequisites:

- `llm.model` (environment variable `SUMMARY_MODEL`); LLM calls are routed through the local model proxy, so enable `server.proxy` and configure a provider matching that model.
- `MEMORY_SERVER_URL` points to a reachable gateway REST endpoint such as `http://127.0.0.1:9001`.
- `NOTES_DIR` or `notes.dir` selects the notes directory (default `<GATEWAY_HOME>/notes`).

  The process binds tenant identity from `GATEWAY_HOME`, `GATEWAY_USER_ID`, `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and related variables without binding an active scope, so it always uses `<notes root>/` (never a `scopes/` subdirectory).

  The directory should be a git repository, otherwise commit errors are written to the error log.

Pipeline:

1. Check the LLM model (log `CONFIG` and skip if missing), then run the `wiki` and `rules` adapters in order through the unified maintenance runner; a `wiki` failure stops the round before `rules`.
2. Retry pending cold-layer syncs and report dead letters, then page through `/api/memories/recent` (lookback `summary.memoryDays` days, `summary.memoryLimit` per page).
3. Filter out processed, non-`active`, non-public memories, those matching `notes.excludeTags`, and those failing quality checks.
4. Aggregate into groups (multiple merge rounds), then per group generate keywords, search existing notes, decide merge or new, and generate content.
5. Write or append `<notes dir>/wiki/<slug>.md`; when every group has an explicit outcome and no pending cold sync blocks, mark consumed memories as processed.
6. Extract rule-like memories to `<notes dir>/wiki/Rules/norms_*.rules` and compile rule pages, run git add/commit in `<notes dir>`, and print `WIKI_ADAPTER=` and `RULES_ADAPTER=` reports.

Common configuration (full defaults in the [configuration reference](../configuration.md)):

| Configuration key | Default | Description |
| --- | --- | --- |
| `summary.memoryDays` | `3` | Lookback days |
| `summary.memoryLimit` | `200` | Maximum memories fetched per call |
| `summary.minContentLen` | `150` | Minimum content length filter |
| `summary.gitTimeout` | `30` | Git operation timeout in seconds |
| `summary.aggregateMaxRounds` | `3` | Maximum merge rounds |
| `summary.aggregateBatchThreshold` / `summary.aggregateBatchSize` | `60` | Batching trigger and batch size for aggregation |
| `summary.aggregateLlmTemperature` | `0.2` | Temperature for aggregation calls |
| `summary.keywordMaxTokens` / `summary.judgeMaxTokens` | `8192` | Maximum output tokens for keyword and judge stages |
| `summary.genMaxTokens` | `16384` | Maximum output tokens for generation |
| `summary.factsMaxChars` | `20000` | Maximum characters for fact text |
| `summary.dupSimThreshold` | `0.7` | Duplicate similarity condition |
| `summary.memoryQuality.minLen` | `15` | Minimum length for memory quality filtering |
| `notes.dir` | empty | Notes root; defaults to `<GATEWAY_HOME>/notes`; environment variable `NOTES_DIR` |
| `notes.excludeTags` | `[]` | Excluded tags; environment variable `SUMMARY_EXCLUDE_TAGS` (comma-separated) |
| `notes.excludeDirs` | `[]` | Directory names skipped while scanning; `NOTE_EXCLUDE_DIRS` (JSON array) |
| `notes.extensions` | `[]` | Scanned extensions; defaults to `.md`; `NOTE_EXTENSIONS` (JSON array) |

Outputs and troubleshooting:

- Articles live under the notes directory's `wiki/` (with page frontmatter), rule sources under `wiki/Rules/norms_*.rules`, and compiled rule pages under `wiki/Rules/norms_*.md`; stdout prints machine-readable `WIKI_ADAPTER=` and `RULES_ADAPTER=` reports.
- The error log is `<notes dir>/pipeline_error_log.jsonl`, with one timestamped error record per line (UTC).
- Runner state and snapshots live in the tenant state's `maintenance/` directory with its lease lock; use `agent-gateway maintenance rollback` to recover.
- A partial group failure leaves memories unprocessed so the next run retries them; a git failure does not roll back written articles and writes the error to the error log.

Manual run example:

```bash
export GATEWAY_HOME="$HOME/.agent-gateway"
export MEMORY_SERVER_URL="http://127.0.0.1:9001"
export NOTES_DIR="$HOME/.agent-gateway/notes"
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

| Symptom | Action |
| --- | --- |
| Outputs `lock_busy` | Another instance holds the maintenance lease; wait or check the running process |
| Outputs `LLM model not configured` | Configure `llm.model` or `SUMMARY_MODEL` |
| State needs recovery | Run `agent-gateway maintenance rollback --adapter wiki` or `--adapter rules` to move the state to the trash |
| Reports memory fetch failure | Check `MEMORY_SERVER_URL` and whether the gateway and memory worker are ready |
| Reports no new or no usable memories, or all groups fail or are too short | Check lookback days, processed flags, excluded tags, quality filtering, and LLM configuration |
| Git commit fails | Confirm the notes directory is a git repository and can commit; the error goes to the error log and written articles remain |

## Related

- [Memory system](memory.md)
- [Quality scoring](quality.md)
- [Agent Mesh](mesh.md)
- [Multi-tenancy and authentication](multi-tenant.md)
- [REST API reference](../reference/rest-api.md)
- [Configuration reference](../configuration.md)
- [Troubleshooting](../troubleshooting.md)
