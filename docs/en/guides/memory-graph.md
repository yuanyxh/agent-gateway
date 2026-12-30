# Memory Graph and Neural Network

Alongside the vector store, the memory service keeps a relational graph in SQLite with version chains, episode groups, contradictions, sources, fact edges, and synapses.

It lets `memory_graph` inspect relationships, `memory_expand` expand associations, and gives `recall` context beyond semantic similarity. Make sure the memory system is available (see [Memory](memory.md)).

## What it is for

| Capability | Description |
| --- | --- |
| Relationship queries | Traverse version chains, episodes, sources, disputes, mentions, facts, synapses, or associative edges |
| Associative expansion | Start from one memory and quickly find related memories and neurons through the neural network |
| Recall supplement | `recall` adds context beyond semantic hits via the associative arm and attractor activation |
| Facts and entities | Fact edges, entity aliases, and merge records that support [Memory anchors](memory-anchors.md) |

## Querying relationships: memory_graph

`memory_graph` starts from one memory id and follows the edge type given in `edge`:

```json
{"node_id": "8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01", "edge": "supersedes", "direction": "both", "limit": 20}
```

- `edge` accepts `supersedes` (default, version chain), `episode` (same event), `derived_from` (cold knowledge sources, following the full source chain), `disputes`, `relates`, `mentions`, `fact` (fact edges), `synapse` (neighboring neuron synapses), and `associative` (multi-hop propagation).
- `direction` is `up`, `down`, or `both` (default). `limit` defaults to 50 and caps at 500.
- The response returns traversed nodes and edges and states whether nodes are missing or results were truncated; associative expansion also reports activation and visit information.

## Associative expansion: memory_expand

Use `memory_expand` when you already have a memory id and want to spread quickly across the neuron graph. It reads only the in-memory neuron graph and runs no SQL, embedding, or LLM calls:

```json
{"node_id": "8f1c2a7e-4b1d-4e2f-9c3a-6d5b7e8f9a01", "hops": 2, "limit": 20, "budget": 500}
```

- `hops` defaults to 2 and caps at 10; `limit` defaults to 20; `budget` is the maximum neurons visited per call (default 500), and exceeding it truncates results and reports that the budget is exhausted.
- The response returns visited neurons, activation, paths, and visit status; when the node is not in the graph, it clearly reports not found.
- Relation to `recall`: `recall` automatically folds related memories into candidates or weak hits through the associative arm. `memory_expand` is for manually exploring a memory's neighborhood after recall; associative results never bypass the semantic relevance gate.

## How the neural network works

Memories are grouped into neurons by `episode_id`, and neurons are linked by weighted synapses to form a network that can spread, replay, and decay:

| Stage | What happens |
| --- | --- |
| Edge building | The daily job finds similar neighbor neurons, combines sparse similarity with optional LLM review to create synapses, and keeps deterministic candidates when no LLM is configured |
| Recall spreading | Recall spreads from seed memories along weighted synapses for a few hops and adds related memories through attractor activation; results still respect tier and relevance constraints |
| Replay and decay | Nightly replay reinforces important paths and may add low-weight inferred edges; inferred edges not accepted before expiry are archived and stop participating in recall |
| Tier maintenance | The weekly job sorts nodes into active, warm, archive, and trash tiers by strength, physically removes expired tiers, unbinds weak links, and trims high-degree nodes; it also deletes unreferenced entities and runs `VACUUM` |

Main switches and parameters (see [Configuration](../configuration.md) for all keys):

| Default | Config key | Notes |
| --- | --- | --- |
| true | `memory.neuron.enabled` | Master neural network switch |
| true | `memory.neuron.build` | Build synapses during daily consolidation |
| true | `memory.neuron.maintenance` | Daily maintenance and weekly tier cleanup |
| 3 | `memory.neuron.maxDepth` | Maximum propagation depth |
| 5 | `memory.neuron.beam` | Propagation beam width |
| 0.15 | `memory.neuron.activationFloor` | Minimum propagation activation |
| 180 | `memory.neuron.archiveDays` | Days before archive tier cleanup |
| 30 | `memory.neuron.trashDays` | Days before trash tier cleanup |
| v3 | `memory.brain.pairMode` | Synapse pairing mode |
| 0.0 | `memory.brain.sparseFloor` | Sparse similarity lower bound |
| true | `memory.brain.attractor` | Attractor activation switch |
| true | `memory.brain.replay` | Nightly replay switch |
| true | `memory.brain.buffer` | Activation buffer switch |
| true | `memory.brain.semantic` | Semantic entities and aliases switch |

When the neural network is disabled, `memory_graph` relationship queries still work, associative spreading and network jobs stop, and `recall` returns only semantic and lexical results.

Weekly maintenance (outside preview mode) also removes isolated entities no longer referenced by any mention, anchor, alias, or merge record. Entities referenced by merge records are always kept, and database space is reclaimed after cleanup.

Upgrades automatically carry scope information from old anchors and aliases into the new fields and remove the old fields; no manual step is needed.

## Common maintenance operations

### Recompute centroids after changing the embedding model

Neuron centroids must live in the current embedding model space; building synapses fails outright when dimensions or identity do not match. After changing `EMBEDDER_MODEL`, restore the network as follows:

1. Back up `memory_graph.sqlite` in the tenant data directory and confirm the new model's vector index has been rebuilt (see [Retrieval](retrieval.md)).
2. Dry-run and then run centroid recomputation. The script re-embeds members and records the new model identity:

```bash
PYTHONPATH=src .venv/bin/python scripts/memory_centroids.py \
  --db <tenant root>/memory_graph.sqlite --dry-run --batch 64
PYTHONPATH=src .venv/bin/python scripts/memory_centroids.py \
  --db <tenant root>/memory_graph.sqlite --batch 64
```

3. If sparse encodings were backfilled before, regenerate them as needed, then resume scheduled consolidation:

```bash
PYTHONPATH=src .venv/bin/python scripts/memory_brain_backfill.py \
  --db <tenant root>/memory_graph.sqlite --sparse --force
```

### Network migration and rollback

- `scripts/memory_network_migrate.py --db <path> --apply --reconcile` creates or repairs neural network tables and reconciles membership; omit `--apply` for a dry run.
- `scripts/memory_network_rollback.py --db <path> --disable` disables the neural network and backs up configuration. `--export-network <file>` exports the network; `--drop-network --confirm` is required to delete network tables.

### Reviewing inferred edges and entity merges

- `scripts/memory_brain_review.py --db <path> --list` lists low-weight inferred synapses from replay; `--accept <synapse ID>` accepts, `--reject <synapse ID>` rejects, and `--expire-days N` expires old entries.
- `scripts/review_entity_merges.py --db <path> list --limit 50` shows low-confidence entity merge candidates; approve or reject with `approve <merge ID>` / `reject <merge ID>`. Both create a backup before changes.

## Limitations and notes

- Neuron centroids must belong to the current embedding model. After switching models, recompute centroids first, then backfill sparse codes and rebuild the vector index as needed; switching back to an older model requires the same steps again.
- Network building and replay depend on LLM configuration; without one, only deterministic steps run and replay is skipped.
- Inferred edges expire into the archive if not reviewed; accept them manually or let replay reinforce them again to keep them.
- `memory_expand` only reads the in-memory graph and truncates when the budget runs out; it does not guarantee full coverage.
- Graph queries are filtered by the current scope and permissions and never return nodes or neurons across scopes.

## Related documentation

- [Memory](memory.md): writes, lifecycle, archive, and snapshots.
- [Memory anchors](memory-anchors.md): fact judgment, entity aliases, and profiles.
- [Retrieval](retrieval.md): the associative arm and recall pipeline.
- [MCP tools reference](../reference/mcp-tools.md), [Operations](operations.md), [Troubleshooting](../troubleshooting.md).
