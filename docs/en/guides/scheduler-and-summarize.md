# Scheduled maintenance and summarize

Agent Gateway has two background capabilities: the scheduler worker runs memory maintenance tasks on a schedule, and the summarize service turns recent unprocessed memories into note articles written back to the notes directory. Both are launched by the host or by `agent-gateway supervisor`.

## Scheduled maintenance

The scheduler worker module is `agent_gateway.services.scheduler.worker` with a synchronous `main()` entry point:

```bash
python -c "import sys; from agent_gateway.services.scheduler.worker import main; sys.exit(main())"
```

- A single-tenant process reads identity from `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and `GATEWAY_USER_ID` (the local tenant uses `local`); use `agent-gateway supervisor run` for multiple tenants.
- Only one scheduler worker may be alive per tenant; it acquires an exclusive lock on startup and writes runtime state under the tenant's `runtime/` directory.
- Each job acquires a lease before running and skips the round when it is already held (`lease_busy`); it renews the lease while running and aborts the job on renewal failure (`lease_lost`). Jobs run serially and one failure does not affect the others.

| Job | Purpose | Interval |
| --- | --- | --- |
| `archive` | Archive memories by relocating eligible hot-layer entries | `memory.archive.intervalHours` hours; runs once after startup when set to 0 |
| `consolidation` | Daily memory consolidation (includes `replay` reinforcement) | 24 hours |
| `replay` | Replay sequences and reinforce stable paths; reports its own status under daily consolidation | Runs with `consolidation` |
| `pending_reconcile` | Replay pending graph reconciliations | 1800 seconds |
| `rss_sampler` | Record the process RSS peak | `MCP_RSS_SAMPLE_SECONDS` seconds (default 600); runs once when non-positive |
| `warm_hot` | Warm the hot layer on startup | Once after startup |
| `auto_calibrate` | Auto-calibrate retrieval on startup | Once after startup |
| `anchor_refresh` | Queue refreshes for missing or stale anchor summaries | 3600 seconds |
| `auto_rejudge` | Bounded automatic re-judgment of unjudged anchor facts | 3600 seconds |
| `projection_drain` | Drain the graph projection queue | 30 seconds |
| `projection_reconcile` | Reconcile graph projections | 120 seconds |
| `projection_scan` | Paged graph projection scan | 60 seconds |

Check schedule status:

```bash
curl -sS http://127.0.0.1:9001/api/memory/schedules
```

```json
{
  "ok": true,
  "schedules": {
    "archive": {
      "task": "archive",
      "status": "ok",
      "enabled": true,
      "last_started_at": "2026-01-01T00:00:05.000Z",
      "last_finished_at": "2026-01-01T00:00:07.250Z",
      "last_duration_ms": 2250,
      "last_error": "",
      "last_trace_id": "rt_20260101_000005_ab12cd",
      "last_result": {"hot_archived": 3},
      "next_run_at": "2026-01-02T00:00:07.250Z",
      "interval_seconds": 86400
    }
  }
}
```

| Field | Description |
| --- | --- |
| `task` / `status` | Job name and status: `idle`, `running`, `ok`, `timeout`, `error`, `skipped`, `disabled` |
| `enabled` | Whether the job is enabled |
| `last_started_at` / `last_finished_at` / `last_duration_ms` | Latest start and end times (UTC) and duration in milliseconds |
| `last_error` / `last_trace_id` | Latest error text and trace ID |
| `last_result` / `next_run_at` / `interval_seconds` | Latest result, next scheduled run, and interval in seconds |

`archive`, `consolidation`, `replay`, and `pending_reconcile` are fixed base tasks; other tasks appear after the scheduler worker starts. Each finish writes a structured `schedule_run` log; the `conventions` field lists status values and the log event name.

## Daily summarize

The summarize service aggregates and refines recent unprocessed memories into articles under `<notes_dir>/Extracts/`, writes rule-like memories to `<notes_dir>/MCP/Rules/`, and finally runs a git commit in the notes directory.

The trigger is a synchronous `main()` with no command-line arguments; full success and early skips return exit code 0, while uncaught exceptions return non-zero:

```bash
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

Prerequisites:

- `AI_API_KEY` (or `llm.apiKey` in YAML); the LLM endpoint and model come from `llm.baseURL`/`llm.model` (environment variables `SUMMARY_API_URL`/`SUMMARY_MODEL`).
- `MEMORY_SERVER_URL` points to a reachable gateway REST endpoint such as `http://127.0.0.1:9001`.
- `NOTES_DIR` or `notes.dir` selects the notes directory (default `<GATEWAY_HOME>/notes`); it should be a git repository, otherwise commit errors are written to the error log.

Pipeline:

1. Acquire the single-instance lock `<GATEWAY_HOME>/summarize.lock` and skip if busy; check the AI key (log `CONFIG` and skip if missing); skip if less than 6 hours have passed since the last full success (`<GATEWAY_HOME>/summarize_last_run`).
2. Retry pending cold-layer syncs and report dead letters, then page through `/api/memories/recent` (lookback `summary.memoryDays` days, `summary.memoryLimit` per page).
3. Filter out processed, non-`active`, non-public memories, those matching `notes.excludeTags`, and those failing quality checks.
4. Aggregate into groups (multiple merge rounds), then per group generate keywords, search existing notes, decide merge or new, and generate content.
5. Write or append `<notes_dir>/Extracts/<slug>.md`; when every group has an explicit outcome and no pending cold sync blocks, mark consumed memories processed bit 0.
6. Extract rule-like memories to `<notes_dir>/MCP/Rules/`, run git add/commit in `<notes_dir>`, then write `summarize_last_run` at the end of the run and print the report.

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

- Articles live under the notes directory's `Extracts/` and rules under `MCP/Rules/`; stdout includes one `REFINE_STATS=<json>` line.
- The error log is `<notes_dir>/pipeline_error_log.jsonl`, with one JSON object per line containing `code`, `message`, and `timestamp` (UTC).
- The success timestamp is `<GATEWAY_HOME>/summarize_last_run`; the lock file is `<GATEWAY_HOME>/summarize.lock`.
- A partial group failure leaves memories unprocessed so the next run retries them; a git failure does not roll back written articles and writes the error to the error log.

Manual run example:

```bash
export GATEWAY_HOME="$HOME/.agent-gateway"
export MEMORY_SERVER_URL="http://127.0.0.1:9001"
export AI_API_KEY="your-api-key"
export NOTES_DIR="$HOME/.agent-gateway/notes"
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

| Symptom | Action |
| --- | --- |
| Outputs `A summarize instance is already running` | Another instance holds the lock; wait or check the running process |
| Outputs `AI_API_KEY not set` | Configure `AI_API_KEY` or `llm.apiKey` |
| Does not run again within 6 hours | The throttle window is fixed; delete `summarize_last_run` to rerun immediately |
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
