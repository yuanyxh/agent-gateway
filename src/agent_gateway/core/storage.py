"""Persistent data ownership: file names and the contract exported to hosts.

Each gateway-owned data file is declared once here; stores import these names so
the exported `contracts/data.json` stays aligned with what is actually written.
"""

from __future__ import annotations

from agent_gateway.core.conventions import CONFIG_FILE_NAME

MEMORY_GRAPH_DB = "memory_graph.sqlite"
CONSOLIDATION_STATE_FILE = "consolidation_state.json"
COLD_SYNC_DB_FILE = "cold_sync.sqlite"
TOKEN_USAGE_DB = "token_usage.sqlite"
TOOL_OUTPUT_DB = "tool_output.sqlite"
RETRIEVAL_THRESHOLDS_FILE = "retrieval_thresholds.json"
MESH_DIR = "mesh"
SUMMARIZE_LAST_RUN_FILE = "summarize_last_run"
SUMMARIZE_LOCK_FILE = "summarize.lock"
RUNTIME_DIR = "runtime"
RUN_DIR = "run"
MEMORY_SNAPSHOT_DIR = "snapshots/memory"
MEMORY_SYNC_DB = "data/memory_sync.sqlite"
SCHEDULER_STATE_DB = "data/scheduler_state.sqlite"
MEMORY_SCHEMA_VERSION = 14
DATA_CONTRACT_SCHEMA_VERSION = 1


MEMORY_SCHEMA_MIGRATIONS: tuple[dict[str, object], ...] = (
    {
        "version": 1,
        "kind": "base_schema",
        "description": "initial memory graph tables and indexes",
    },
    {
        "version": 3,
        "kind": "columns",
        "columns": {
            "neurons": ["kind", "sparse_code", "context_key", "specificity"],
            "synapses": ["polarity", "stability", "kind", "inferred"],
            "memory_activation": ["stability", "difficulty", "unstable_until"],
            "memory_edges": [
                "valid_from",
                "valid_to",
                "supports",
                "contradicts",
                "predicate",
            ],
        },
    },
    {
        "version": 4,
        "kind": "rebuild_table",
        "table": "memory_edges",
        "description": "move free-text edge predicates out of type; backup pre-v4",
    },
    {
        "version": 5,
        "kind": "tables_and_backfill",
        "tables": ["entities", "entity_mentions", "anchors", "entity_aliases"],
        "backfill": "seed entity_aliases from entities.name and entities.aliases",
        "backup": "pre-v5",
    },
    {
        "version": 6,
        "kind": "columns",
        "columns": {
            "memory_edges": ["category", "slot", "polarity", "confidence"],
        },
        "backup": "pre-v6",
    },
    {
        "version": 7,
        "kind": "columns_and_backfill",
        "columns": {
            "memory_edges": ["anchor_worthy", "anchor_reason", "functional"],
        },
        "backfill": "legacy non-single-value slots marked functional=0",
        "backup": "pre-v7",
    },
    {
        "version": 8,
        "kind": "columns",
        "columns": {
            "anchors": ["role"],
            "entity_aliases": ["role", "source"],
        },
        "backup": "pre-v8",
    },
    {
        "version": 9,
        "kind": "table",
        "tables": ["fact_embeddings"],
        "description": "persisted fact embeddings for local anchor relevance",
        "backup": "pre-v9",
    },
    {
        "version": 10,
        "kind": "table",
        "tables": ["anchor_summaries"],
        "description": "cached LLM summaries per anchor",
        "backup": "pre-v10",
    },
    {
        "version": 11,
        "kind": "index",
        "indexes": ["idx_nodes_episode"],
        "description": "expression index for episode projection edge lookup",
        "backup": "pre-v11",
    },
    {
        "version": 12,
        "kind": "tables_columns_and_backfill",
        "tables": ["scopes", "networks"],
        "columns": {
            "memory_nodes": [
                "owner_scope_id",
                "visibility_scope_id",
                "promoted_from_scope_id",
            ],
            "memory_edges": ["scope_id", "cross_scope"],
            "neurons": ["network_id", "scope_id"],
            "synapses": ["network_id", "scope_id", "cross_scope"],
            "memory_activation": ["scope_id"],
            "activation_buffer": ["scope_id"],
            "replay_runs": ["network_id", "scope_id"],
            "entities": ["scope_id"],
            "anchors": ["scope_id"],
            "entity_aliases": ["scope_id"],
            "fact_embeddings": ["scope_id"],
            "anchor_summaries": ["scope_id"],
            "entity_merges": ["scope_id"],
        },
        "backfill": "legacy rows assigned to the default personal scope",
        "backup": "pre-v12",
    },
    {
        "version": 13,
        "kind": "columns_and_backfill",
        "columns": {
            "entities": ["owner_user_id"],
            "anchors": ["owner_user_id"],
            "entity_aliases": ["owner_user_id"],
        },
        "description": (
            "attribute self entities, anchors and aliases per user; merge personal "
            "legacy self ids onto the scope canonical self with idempotent "
            "connect-time repair; rebuild attributable shared self rows and "
            "degrade unattributable ones to role=legacy_self"
        ),
        "backfill": (
            "personal legacy self rows converge to self_entity_id(scope); shared "
            "self rebuilt per evidence user when attributable, otherwise legacy_self"
        ),
        "backup": "pre-v13",
    },
    {
        "version": 14,
        "kind": "rebuild_table",
        "tables": ["anchors", "entity_aliases"],
        "description": (
            "drop legacy scope columns from anchors and entity_aliases; rebuild "
            "tables with owner_user_id in the primary key and deduplicate aliases"
        ),
        "backfill": (
            "legacy non-empty scope copied into empty scope_id (and into empty "
            "owner_user_id when it is not a scope id)"
        ),
        "backup": "pre-v14",
    },
)

#: Files/directories under GATEWAY_HOME that carry user data the host must back up/migrate.
DATA_FILES: tuple[dict[str, object], ...] = (
    {"name": MEMORY_GRAPH_DB, "owner": "memory", "kind": "sqlite", "archive": True},
    {
        "name": CONSOLIDATION_STATE_FILE,
        "owner": "memory",
        "kind": "json",
        "archive": True,
    },
    {
        "name": MEMORY_SYNC_DB,
        "owner": "memory",
        "kind": "sqlite",
        "archive": True,
    },
    {
        "name": SCHEDULER_STATE_DB,
        "owner": "scheduler",
        "kind": "sqlite",
        "archive": True,
    },
    {
        "name": COLD_SYNC_DB_FILE,
        "owner": "summarize",
        "kind": "sqlite",
        "archive": True,
    },
    {
        "name": SUMMARIZE_LAST_RUN_FILE,
        "owner": "summarize",
        "kind": "state",
        "archive": True,
    },
    {"name": TOKEN_USAGE_DB, "owner": "proxy", "kind": "sqlite", "archive": True},
    {"name": TOOL_OUTPUT_DB, "owner": "proxy", "kind": "sqlite", "archive": True},
    {
        "name": RETRIEVAL_THRESHOLDS_FILE,
        "owner": "retrieval",
        "kind": "json",
        "archive": True,
    },
    {
        "name": CONFIG_FILE_NAME,
        "owner": "host+gateway",
        "kind": "yaml",
        "archive": True,
    },
    {
        "name": "projects.json",
        "owner": "graph",
        "kind": "json",
        "archive": True,
    },
    {"name": "projects.lock", "owner": "graph", "kind": "lock", "archive": False},
    {"name": MESH_DIR, "owner": "mesh", "kind": "dir", "archive": False},
    {
        "name": SUMMARIZE_LOCK_FILE,
        "owner": "summarize",
        "kind": "lock",
        "archive": False,
    },
    {
        "name": "runtime/proxy.json",
        "owner": "runtime",
        "kind": "state",
        "archive": False,
    },
    {
        "name": "runtime/gateway-edge.json",
        "owner": "runtime",
        "kind": "state",
        "archive": False,
    },
    {
        "name": "runtime/memory-worker.json",
        "owner": "runtime",
        "kind": "state",
        "archive": False,
    },
    {
        "name": "runtime/scheduler-worker.json",
        "owner": "runtime",
        "kind": "state",
        "archive": False,
    },
    {"name": RUN_DIR, "owner": "runtime", "kind": "dir", "archive": False},
    {
        "name": MEMORY_SNAPSHOT_DIR,
        "owner": "memory",
        "kind": "dir",
        "archive": True,
    },
)
