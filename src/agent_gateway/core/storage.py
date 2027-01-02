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
