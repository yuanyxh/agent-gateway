# Memory Anchors and Profiles

Memory anchors turn entities or self-descriptions with sustained evidence into queryable profiles; strong anchor facts in a profile are injected with recall results. Make sure the memory system is available (see [Memory](memory.md)); all examples use synthetic data.

## What an anchor is

- An anchor is an entity with a name, aliases, and strong anchor facts, such as a long-term person, a preferred object, a lasting project, or a self-description.
- Each user has an implicit self anchor: first-person self-reference in any language is normalized to the canonical name `self`, with original-language forms kept as aliases. It is hidden from `anchor_list` by default.
- Only facts that pass judgment and independent review enter profiles, `anchor_list`, and recall injection. Unjudged facts are not displayed but are kept for normal recall and contradiction handling.
- Anchors resolve by entity id, canonical name, or alias, with exact alias matches taking priority. When fuzzy matching is enabled, vectors from the same embedding model can participate in approximate matching.

## Viewing anchors

`anchor_list` lists or searches active anchors and returns fact counts with summary previews:

```json
{"query": "Sample", "limit": 10, "include_implicit": false}
```

`anchor_get` reads one anchor's strong anchor facts, supporting memories, related profiles, and cached summary:

```json
{"anchor": "Sample Project", "refresh": false}
```

- When `refresh` is true, the summary is refreshed asynchronously and the current cache is returned immediately, and the response states whether a refresh was queued.
- Related anchor profiles expand up to 3 hops through active anchors only; when truncated, the response indicates whether more related content remains.
- Summary results contain sectioned text plus stale and generating status; a missing anchor returns a clear message.
- When `recall` hits anchors, the response carries bounded profiles and relevance information; anchor relevance is computed locally and never calls an LLM.

## How anchors form

With automatic promotion enabled, an entity becomes an active non-implicit anchor when all of these hold:

- mentions reach at least `memory.anchors.minMentions`;
- fact degree reaches at least `memory.anchors.minFactDegree`, or importance reaches at least `memory.anchors.minImportance`;
- the number of active non-implicit anchors stays within `memory.anchors.autoMax`.

Implicit and protected anchors are never demoted because of the cap. Facts judged false do not count toward promotion.

The anchor-worthiness check asks whether the source directly states a stable, cross-situation profile attribute of the subject itself, independent of category or keywords:

- It should be a direct, stable statement about the subject. Example: `The user lives in Shanghai long term.`
- It should not be a one-off situation, a task instruction, or an environment record. Example: `Back up the database before this release.`

Candidates judged true on first pass go through independent review. Missing source text, an empty reason, or an unavailable review leaves the fact unjudged.

Unjudged facts are re-judged automatically in bounded background batches, so no manual script is required; failures stay unjudged and retry with backoff.

## Summaries and refresh

Profile summaries are regenerated incrementally as facts change and cached. Writes, re-judgment, promotion, and merges trigger asynchronous refreshes, as do reads that find a missing or stale summary. Failures keep the previous summary and retry with backoff.

Inspect the read-only refresh queue and cache state:

```bash
curl -sS http://127.0.0.1:9001/api/memory/anchor-summaries
```

The endpoint returns read-only refresh queue and cache statistics, including queued, in-flight, completed, failed, deduplicated, skipped, and dropped counts plus cache database usage. To warm or rebuild summaries manually:

```bash
PYTHONPATH=src .venv/bin/python scripts/backfill_anchor_summaries.py \
  --db <tenant root>/memory_graph.sqlite --status
PYTHONPATH=src .venv/bin/python scripts/backfill_anchor_summaries.py \
  --db <tenant root>/memory_graph.sqlite --apply --limit 20
```

The script is dry-run by default; `--apply` creates a backup first. It also supports `--force`, `--cursor`, and `--anchor`.

## Common configuration

| Default | Config key | Notes |
| --- | --- | --- |
| true | `memory.anchors.enabled` | Master anchor switch |
| true | `memory.anchors.autoPromote` | Automatic promotion switch |
| 3 | `memory.anchors.minMentions` | Mentions required for automatic promotion |
| 2 | `memory.anchors.minFactDegree` | Fact degree required for automatic promotion |
| 7 | `memory.anchors.minImportance` | Importance required for automatic promotion |
| 200 | `memory.anchors.autoMax` | Cap on active non-implicit anchors |
| true | `memory.anchors.fuzzyMatch` | Enable vector fuzzy matching |
| 0.55 | `memory.anchors.fuzzyFloor` | Cosine lower bound for fuzzy matching |
| 3 | `memory.anchors.recall.maxAnchors` | Maximum anchors injected into recall |
| 3 | `memory.anchors.recall.maxRelated` | Maximum related anchors |
| 2000 | `memory.anchors.recall.maxChars` | Character budget for injected profiles |
| 8 | `memory.anchors.recall.maxFacts` | Maximum facts injected into recall (1 to 20) |
| 0.35 | `memory.anchors.relevance.lexicalWeight` | Lexical weight (`0` disables); related keys `vectorWeight`, `profileWeight`, `coreBoost` |
| `[]` | `memory.anchors.relevance.coreSlots` | Core slot list; core boost and direct selection stay disabled when empty |
| 3 | `memory.anchors.relevance.coreDirectLimit` | Core slot direct cap (`0` disables) |
| 20 | `memory.anchors.relevance.maxCandidates` | Coarse candidate pool cap |
| 0.0 | `retrieval.rerank.minScore` | Reranker logit cutoff |

Anchor fact relevance combines lexical, vector, and profile-prior signals with optional `coreSlots` core boost and direct selection, then an optional local reranker.

Each signal weight can be set to `0` to disable it, and core slots are off by default. Before changing ranking parameters, compare top-hit rate and returned context length on the same evaluation set.

For all keys and defaults see [Configuration](../configuration.md) and the [config contract](../../../contracts/config.json).

## Maintenance scripts

These scripts use the project virtual environment and the same `GATEWAY_HOME` / tenant environment. They create a backup before writing; run with `--dry-run` first.

| Script | Purpose and typical arguments |
| --- | --- |
| `scripts/backfill_memory_anchors.py` | Backfill aliases, the default self anchor, promotion, and embeddings: `--db <path> --dry-run` or `--limit 0 --batch 500` |
| `scripts/backfill_memory_facts.py` | Batch re-judge anchor worthiness: `--db <path> --rejudge-anchors --dry-run`; continue with `--limit` and `--cursor` |
| `scripts/reconcile_memory_facts.py` | Reconcile active facts against retired memories and disputes: `--db <path> --dry-run --limit 200` |
| `scripts/backfill_fact_embeddings.py` | Warm or rebuild fact vectors: `--db <path> --apply --batch-size 64` |
| `scripts/migrate_memory_self.py` | Merge split self anchors and aliases: `--db <path> --dry-run --user-id demo-user` |

## Limitations and notes

- Anchor relevance selection and fuzzy matching run locally without an LLM; logs never record queries or fact text.
- Unjudged facts are not shown in profiles, `anchor_list`, or recall injection, but still participate in normal recall and fact conflict handling.
- Automatic re-judgment runs in bounded rounds with backoff; for large historical stores, wait several rounds or use the manual script.
- After changing the embedding model, fact vectors backfill lazily under the new model, and neural network centroids must be recomputed as described in [Memory graph](memory-graph.md).
- Summaries are only a cache: failures do not affect anchor lookup or recall. When the refresh queue is full, new jobs are dropped.

## Related documentation

- [Memory](memory.md): writes, lifecycle, archive, and snapshots.
- [Memory graph](memory-graph.md): fact edges, entity merges, and the neural network.
- [Retrieval](retrieval.md): recall pipeline and anchor injection.
- [MCP tools reference](../reference/mcp-tools.md), [REST API reference](../reference/rest-api.md).
- [Operations](operations.md) and [Troubleshooting](../troubleshooting.md).
