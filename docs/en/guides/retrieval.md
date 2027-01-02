# Retrieval

Behind `recall` is a hybrid retrieval pipeline that works out of the box: it fuses hot and cold semantic search, lexical fallback, notes, entity aliases, and associative spreading, then deduplicates and reranks the results.

This guide covers recall parameters, tuning entry points, diagnosis, and calibration. Make sure the memory system is available (see [Memory](memory.md)).

## How hybrid retrieval works

| Path | Source | Role |
| --- | --- | --- |
| Hot semantics | Hot memory vectors | Similarity search over active memories |
| Cold semantics | Cold knowledge vectors | Search consolidated knowledge and summaries |
| Lexical fallback | Active memory text | Keyword and CJK token matching; scored below the semantic floor and used as fallback only |
| Entity aliases | Entity and alias tables | Direct hits when the query matches an alias |
| Notes | Configured notes directory | Lexical coverage and semantic fallback |
| Associative spreading | Neurons and synapses | Multi-hop expansion from seed memories along synapses |

Local reranking is on by default. When the reranker is unavailable or fails, retrieval falls back to fused ranking without failing. A lexical hit rejected by the reranker can still be kept as a fallback hit, in which case the overall result counts as a weak hit rather than a semantic confirmation.

## recall parameters and behavior

| Parameter | Default | Description |
| --- | --- | --- |
| `keywords` | required | 2 to 5 keywords or short phrases used as the main query |
| `query` | empty | One-sentence semantic supplement searched in a second pass and merged with keyword results |
| `layers` | hot and cold | Restrict to `hot`, `cold`, or both |
| `include_archived` | false | Include archived memories |
| `include_superseded` | false | Include superseded history; deleted memories are never returned |
| `limit` | 6 | Maximum result count |
| `max_chars` | 24000 | JSON character budget; `0` means unlimited |

Response notes:

- Recall results distinguish confirmed semantic hits, lexical or associative fallback hits only, candidates only, and no results; lexical or fallback hits only are not semantic confirmations.
- When results are cut by character budget, count, or relevance, the response reports how much remains and why.
- When anchors match, bounded profiles are injected and anchor relevance is computed locally; see [Memory anchors](memory-anchors.md).
- Filter dimensions (`project`, `ticket`, `language`) remove non-matching entries; boost dimensions (`subsystem`, `task`, `task_type`, `role`, `session_id`) only adjust ranking.

## Tuning entry points

### Synonyms

Query synonyms come only from user configuration; no built-in table exists. Keys match raw query terms, and values are split on whitespace into expansion terms. Configure in `agent-gateway.yaml`:

```yaml
server:
  mcp:
    synonyms:
      "release deploy": "ship publish"
```

The `MCP_SYNONYMS` environment variable can override the same JSON object; invalid JSON is ignored and logged as an error.

### Ranking signals

`memory.rankSignal.*` adds recency, access frequency, and quality weights to recall ranking. All default to 0, leaving baseline ordering unchanged. Validate with an evaluation set before enabling:

```yaml
memory:
  rankSignal:
    recency: 0.10
    access: 0.05
```

### Retrieval configuration groups

| Group | Purpose |
| --- | --- |
| `retrieval.pipeline.*` | Per-arm limits, term variants, field boosts, and rerank rescue switches |
| `retrieval.lexical.*` | Lexical fallback switch, score range, and distinctiveness limits |
| `retrieval.recall.*` | Floor fallback ratio, notes lexical coverage, notes semantic candidates, and heat weight |
| `retrieval.associative.*` | Associative hop decay, visit limits, edges per neuron, and tier penalties |
| `retrieval.mode` | Default retrieval mode: `personal`, `authorized`, or `global` |

Each signal has its own switch and omitted keys keep baseline values. See [Configuration](../configuration.md) and the [config contract](../../../contracts/config.json) for all keys, defaults, and environment variables.

## Diagnosis and calibration

### Stats and diagnosis

Inspect recent retrieval statistics and redacted trace summaries:

```bash
curl -sS 'http://127.0.0.1:9001/api/retrieval/stats?limit=20'
```

The response returns recent retrieval statistics (sample count, distribution by status and tool, latency percentiles, and write-error count) plus recent samples with sensitive fields removed. Samples also include per-stage timings for expansion (embedding, hot layer, cold layer, relation edges, and associative expansion) to help locate slow queries.

Diagnose embedding and recall for one query against the current store:

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/diagnose -H 'Content-Type: application/json' -d '{"query":"sample staging backup"}'
```

The response reports whether the hot layer is ready, collection and document counts, embedding dimensions, per-channel hits and result rows, plus the calibration file the service actually reads and the active relevance floors.

### Rebuilding after changing the embedding model

After changing `EMBEDDER_MODEL` or document/query prefixes, rebuild the vector index. Update configuration and restart the service first, confirm the new model is available, then start a rebuild and poll status:

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/rebuild -H 'Content-Type: application/json' -d '{"target":"all"}'
curl -sS http://127.0.0.1:9001/api/retrieval/rebuild/status
```

`target` is `hot`, `cold`, or `all` (default); optional `model` overrides the configured model. The status endpoint reports whether the rebuild is running, its target scope, current stage, completed and total counts, and an error message when present.

In shared Qdrant mode only the current tenant's collections are rebuilt. If the memory neural network is enabled, also recompute centroids as described in [Memory graph](memory-graph.md).

### Relevance calibration

Relevance score distributions change with the embedding model, and each model (tag) has its own relevance floors. Recalibrate after switching models, otherwise results are over-rejected or over-accepted.

Calibrated values live in `retrieval_thresholds.json` in the tenant data directory and take effect on read without a restart. When a model is first used and the file is missing, a background task calibrates automatically from sampled data.

Trigger calibration manually (`write: false` measures without writing):

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/calibrate -H 'Content-Type: application/json' -d '{"write": true}'
```

Offline calibration against a labeled set:

```bash
PYTHONPATH=src .venv/bin/python scripts/calibrate_thresholds.py \
  --gold gold.jsonl --endpoint http://127.0.0.1:9001/mcp --write
```

The script also supports `--limit`, `--tag`, `--out`, and `--trace-dir`. Without `--write` it only reports measurements. Run it with the same `GATEWAY_HOME` as the gateway so the service reads the written file; confirm the location through the diagnose endpoint.

## Limitations and notes

- There is no built-in synonym table. Express cross-language queries directly through `keywords` or `query`.
- Lexical fallback only fills gaps; pure lexical hits are fallbacks only and should not be treated as semantic confirmation.
- Reranker failures automatically fall back to fused ranking. Use the diagnose endpoint to check individual paths when result quality fluctuates.
- Rebuild, calibration, and diagnose endpoints require admin or local identity and may be rate-limited; shared Qdrant mode only affects the current tenant.
- Retrieval traces contain query text and are internal only; external APIs expose only statistics and summaries with controlled fields removed. Base changes to `retrieval.*` tuning keys on evaluation sets rather than hardcoded values without evidence.

## Related documentation

- [Memory](memory.md): writes, lifecycle, and snapshots.
- [Memory anchors](memory-anchors.md): anchor injection and local relevance.
- [Memory graph](memory-graph.md): neural network and the source of the associative arm.
- [MCP tools reference](../reference/mcp-tools.md), [REST API reference](../reference/rest-api.md).
- [Operations](operations.md), [Troubleshooting](../troubleshooting.md).
