"""SQLite node registry behind the memory graph.

Vectors and bodies stay in their own stores; this table carries identity,
lifecycle, and the fields a traversal needs. Node ids are stable business keys:
the Mem0 id for hot rows, ``cold:`` + sha1 for cold points.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_gateway.services.storage.enterprise_connection import EnterpriseDbError
from agent_gateway.services.storage.enterprise_sqlite import (
    is_enterprise_sqlite,
    open_readonly_store,
    store_connection as sqlite_conn,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core import storage
from agent_gateway.services.memory import backup as memory_backup
from agent_gateway.core.paths import gateway_home
from agent_gateway.core.tenant import current_tenant_context

logger = setup_logging("server")

#: Bump whenever SCHEMA gains a table or index; `connect` only replays DDL below it.
SCHEMA_VERSION = storage.MEMORY_SCHEMA_VERSION

#: Controlled edge vocabulary; free-text predicates live in ``predicate``.
CONTROLLED_EDGE_TYPES = (
    "supersedes",
    "episode",
    "derived_from",
    "disputes",
    "relates",
    "mentions",
    "fact",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_nodes (
  node_id TEXT PRIMARY KEY,
  layer TEXT NOT NULL,
  type TEXT,
  status TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  title TEXT,
  source_file TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  metadata TEXT,
  owner_scope_id TEXT NOT NULL DEFAULT '',
  visibility_scope_id TEXT NOT NULL DEFAULT '',
  promoted_from_scope_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_nodes_hash ON memory_nodes(content_hash);
CREATE INDEX IF NOT EXISTS idx_nodes_status ON memory_nodes(status);

CREATE TABLE IF NOT EXISTS memory_edges (
  edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
  from_id TEXT NOT NULL,
  to_id TEXT NOT NULL,
  type TEXT NOT NULL,
  predicate TEXT NOT NULL DEFAULT '',
  weight REAL DEFAULT 1.0,
  created_at TEXT NOT NULL,
  metadata TEXT,
  valid_from TEXT,
  valid_to TEXT,
  supports INTEGER DEFAULT 1,
  contradicts INTEGER DEFAULT 0,
  category TEXT NOT NULL DEFAULT 'other',
  slot TEXT NOT NULL DEFAULT '',
  polarity TEXT NOT NULL DEFAULT '',
  confidence REAL,
  anchor_worthy INTEGER,
  anchor_reason TEXT NOT NULL DEFAULT '',
  functional INTEGER,
  scope_id TEXT NOT NULL DEFAULT '',
  cross_scope INTEGER NOT NULL DEFAULT 0,
  UNIQUE(from_id, to_id, type, predicate)
);
CREATE INDEX IF NOT EXISTS idx_edges_from ON memory_edges(from_id);
CREATE INDEX IF NOT EXISTS idx_edges_to ON memory_edges(to_id);

CREATE TABLE IF NOT EXISTS neurons (
  neuron_id TEXT PRIMARY KEY,
  episode_id TEXT UNIQUE,
  title TEXT,
  summary TEXT,
  centroid BLOB,
  member_count INTEGER NOT NULL DEFAULT 0,
  tier TEXT NOT NULL DEFAULT 'active',
  status TEXT NOT NULL DEFAULT 'active',
  heat REAL NOT NULL DEFAULT 0.0,
  importance REAL NOT NULL DEFAULT 0.0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  metadata TEXT,
  kind TEXT DEFAULT 'episodic',
  sparse_code BLOB,
  context_key TEXT,
  specificity REAL DEFAULT 0,
  network_id TEXT NOT NULL DEFAULT '',
  scope_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_neurons_tier ON neurons(tier);
CREATE INDEX IF NOT EXISTS idx_neurons_status ON neurons(status);

CREATE TABLE IF NOT EXISTS neuron_members (
  neuron_id TEXT NOT NULL,
  memory_id TEXT NOT NULL,
  layer TEXT NOT NULL DEFAULT 'hot',
  weight REAL NOT NULL DEFAULT 1.0,
  role TEXT NOT NULL DEFAULT 'member',
  joined_at TEXT NOT NULL,
  PRIMARY KEY (neuron_id, memory_id)
);
CREATE INDEX IF NOT EXISTS idx_members_memory ON neuron_members(memory_id);

CREATE TABLE IF NOT EXISTS synapses (
  synapse_id INTEGER PRIMARY KEY AUTOINCREMENT,
  from_neuron TEXT NOT NULL,
  to_neuron TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 0.0,
  base_weight REAL NOT NULL DEFAULT 0.0,
  relation TEXT NOT NULL DEFAULT '',
  directed INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  last_activated_at TEXT,
  activation_count INTEGER NOT NULL DEFAULT 0,
  decay_rate REAL NOT NULL DEFAULT 0.0,
  reinforce_rate REAL NOT NULL DEFAULT 0.0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  metadata TEXT,
  polarity INTEGER DEFAULT 1,
  stability REAL DEFAULT 90,
  kind TEXT DEFAULT 'assoc',
  inferred INTEGER DEFAULT 0,
  network_id TEXT NOT NULL DEFAULT '',
  scope_id TEXT NOT NULL DEFAULT '',
  cross_scope INTEGER NOT NULL DEFAULT 0,
  UNIQUE(from_neuron, to_neuron)
);
CREATE INDEX IF NOT EXISTS idx_syn_from ON synapses(from_neuron);
CREATE INDEX IF NOT EXISTS idx_syn_to ON synapses(to_neuron);
CREATE INDEX IF NOT EXISTS idx_syn_status ON synapses(status);

CREATE TABLE IF NOT EXISTS memory_activation (
  node_id TEXT PRIMARY KEY,
  strength REAL NOT NULL DEFAULT 0.0,
  tier TEXT NOT NULL DEFAULT 'active',
  last_activated_at TEXT,
  activation_count INTEGER NOT NULL DEFAULT 0,
  tier_changed_at TEXT,
  purge_after TEXT,
  metadata TEXT,
  stability REAL DEFAULT 30,
  difficulty REAL DEFAULT 5,
  unstable_until TEXT,
  scope_id TEXT NOT NULL DEFAULT '',
  network_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_activation_tier ON memory_activation(tier);
CREATE INDEX IF NOT EXISTS idx_activation_purge ON memory_activation(purge_after);

CREATE TABLE IF NOT EXISTS network_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
  entity_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT,
  aliases TEXT,
  metadata TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  UNIQUE(scope_id, name, owner_user_id)
);

CREATE TABLE IF NOT EXISTS entity_mentions (
  entity_id TEXT NOT NULL,
  memory_id TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'mention',
  confidence REAL DEFAULT 1.0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (entity_id, memory_id, role)
);
CREATE INDEX IF NOT EXISTS idx_mentions_memory ON entity_mentions(memory_id);

CREATE TABLE IF NOT EXISTS anchors (
  entity_id TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 5,
  status TEXT NOT NULL DEFAULT 'active',
  protected INTEGER NOT NULL DEFAULT 0,
  implicit INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT,
  embedding BLOB,
  embedding_model TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  metadata TEXT,
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (entity_id, scope_id, owner_user_id)
);

CREATE TABLE IF NOT EXISTS entity_aliases (
  alias_key TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  alias TEXT NOT NULL,
  created_at TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (alias_key, scope_id, owner_user_id)
);
CREATE INDEX IF NOT EXISTS idx_aliases_entity ON entity_aliases(entity_id);

CREATE TABLE IF NOT EXISTS activation_buffer (
  neuron_id TEXT PRIMARY KEY,
  activation REAL NOT NULL DEFAULT 0.0,
  updated_at TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  network_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS replay_runs (
  run_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  sampled INTEGER DEFAULT 0,
  reinforced INTEGER DEFAULT 0,
  inferred INTEGER DEFAULT 0,
  promoted INTEGER DEFAULT 0,
  cost_tokens INTEGER DEFAULT 0,
  metadata TEXT,
  network_id TEXT NOT NULL DEFAULT '',
  scope_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS entity_merges (
  merge_id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL,
  target_id TEXT NOT NULL,
  decision TEXT NOT NULL DEFAULT 'auto',
  reason TEXT NOT NULL DEFAULT '',
  score REAL,
  merged_at TEXT NOT NULL,
  metadata TEXT,
  scope_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_entity_merges_source ON entity_merges(source_id);
CREATE INDEX IF NOT EXISTS idx_entity_merges_target ON entity_merges(target_id);

CREATE TABLE IF NOT EXISTS entity_merge_proposals (
  proposal_id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL,
  target_id TEXT NOT NULL,
  source_scope_id TEXT NOT NULL DEFAULT '',
  target_scope_id TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  score REAL,
  metadata TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entity_merge_proposals_scope
  ON entity_merge_proposals(source_scope_id, target_scope_id);

CREATE TABLE IF NOT EXISTS fact_embeddings (
  edge_id INTEGER PRIMARY KEY,
  model TEXT NOT NULL,
  dims INTEGER NOT NULL,
  text_hash TEXT NOT NULL,
  vector BLOB NOT NULL,
  updated_at TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS anchor_summaries (
  anchor_id TEXT NOT NULL,
  lang TEXT NOT NULL,
  content TEXT,
  facts_snapshot TEXT NOT NULL DEFAULT '[]',
  facts_hash TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  prompt_sha256 TEXT NOT NULL DEFAULT '',
  fact_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  last_error TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT,
  updated_at TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (anchor_id, scope_id, lang)
);

CREATE TABLE IF NOT EXISTS scopes (
  scope_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  scope_type TEXT NOT NULL DEFAULT 'custom',
  parent_scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  config_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scopes_tenant ON scopes(tenant_id, parent_scope_id);

CREATE TABLE IF NOT EXISTS networks (
  network_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  parent_network_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'scope',
  status TEXT NOT NULL DEFAULT 'active',
  config_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_networks_scope ON networks(tenant_id, scope_id);

CREATE TABLE IF NOT EXISTS promotion_audit (
  promotion_id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_scope_id TEXT NOT NULL DEFAULT '',
  target_scope_id TEXT NOT NULL DEFAULT '',
  source_node_id TEXT NOT NULL DEFAULT '',
  target_node_id TEXT NOT NULL DEFAULT '',
  actor_user_id TEXT NOT NULL DEFAULT '',
  actor_agent_id TEXT NOT NULL DEFAULT '',
  edge_type TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  metadata TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_promotion_audit_scope
  ON promotion_audit(source_scope_id, target_scope_id);
"""

#: Created after `_ensure_columns`, so old tables get their new columns first.
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_neurons_kind ON neurons(kind);
CREATE INDEX IF NOT EXISTS idx_syn_kind ON synapses(kind, polarity);
CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name);
CREATE INDEX IF NOT EXISTS idx_anchors_status ON anchors(status, scope_id);
CREATE INDEX IF NOT EXISTS idx_aliases_entity ON entity_aliases(entity_id);
CREATE INDEX IF NOT EXISTS idx_buffer_updated ON activation_buffer(updated_at);
CREATE INDEX IF NOT EXISTS idx_edges_fact_profile
  ON memory_edges(from_id, category, slot) WHERE type='fact';
CREATE INDEX IF NOT EXISTS idx_edges_fact_anchor
  ON memory_edges(from_id, anchor_worthy) WHERE type='fact';
CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_merges_candidate
  ON entity_merges(source_id, target_id) WHERE decision='candidate';
CREATE INDEX IF NOT EXISTS idx_nodes_episode
  ON memory_nodes(json_extract(metadata, '$.episode_id'))
  WHERE json_valid(metadata);
CREATE INDEX IF NOT EXISTS idx_nodes_owner_scope
  ON memory_nodes(owner_scope_id, layer, status);
CREATE INDEX IF NOT EXISTS idx_nodes_visibility_scope
  ON memory_nodes(visibility_scope_id);
CREATE INDEX IF NOT EXISTS idx_edges_scope ON memory_edges(scope_id, cross_scope);
CREATE INDEX IF NOT EXISTS idx_entities_scope ON entities(scope_id);
CREATE INDEX IF NOT EXISTS idx_anchors_scope_id ON anchors(scope_id);
CREATE INDEX IF NOT EXISTS idx_entities_owner ON entities(scope_id, owner_user_id);
CREATE INDEX IF NOT EXISTS idx_entities_self_name
  ON entities(scope_id, lower(trim(name)));
CREATE INDEX IF NOT EXISTS idx_anchors_owner ON anchors(scope_id, owner_user_id);
CREATE INDEX IF NOT EXISTS idx_aliases_owner ON entity_aliases(scope_id, owner_user_id);
CREATE INDEX IF NOT EXISTS idx_neurons_network ON neurons(network_id, scope_id);
CREATE INDEX IF NOT EXISTS idx_synapses_network ON synapses(network_id, scope_id);
CREATE INDEX IF NOT EXISTS idx_promotion_audit_scope
  ON promotion_audit(source_scope_id, target_scope_id);
"""

NODE_FIELDS = (
    "node_id",
    "layer",
    "type",
    "status",
    "content_hash",
    "title",
    "source_file",
    "created_at",
    "updated_at",
    "metadata",
    "owner_scope_id",
    "visibility_scope_id",
    "promoted_from_scope_id",
)

_UPSERT_NODE_SQL = """
INSERT INTO memory_nodes
  (node_id, layer, type, status, content_hash, title, source_file,
   created_at, updated_at, metadata, owner_scope_id, visibility_scope_id,
   promoted_from_scope_id)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(node_id) DO UPDATE SET
  layer=excluded.layer,
  type=excluded.type,
  status=excluded.status,
  content_hash=excluded.content_hash,
  title=excluded.title,
  source_file=excluded.source_file,
  created_at=CASE
    WHEN memory_nodes.created_at != '' THEN memory_nodes.created_at
    ELSE excluded.created_at END,
  updated_at=excluded.updated_at,
  metadata=excluded.metadata,
  owner_scope_id=CASE WHEN excluded.owner_scope_id != ''
    THEN excluded.owner_scope_id ELSE memory_nodes.owner_scope_id END,
  visibility_scope_id=CASE WHEN excluded.visibility_scope_id != ''
    THEN excluded.visibility_scope_id ELSE memory_nodes.visibility_scope_id END,
  promoted_from_scope_id=CASE WHEN excluded.promoted_from_scope_id != ''
    THEN excluded.promoted_from_scope_id ELSE memory_nodes.promoted_from_scope_id END
"""


def graph_db_path() -> Path:
    """Graph database lives beside the tenant state, separate from the vectors."""
    context = current_tenant_context()
    if context is not None:
        return Path(context.root) / storage.MEMORY_GRAPH_DB
    return gateway_home() / storage.MEMORY_GRAPH_DB


def content_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def cold_node_id(source_file: str, body_hash: str, scope_id: str = "") -> str:
    """Deterministic id for a cold point: the same source and body map to one node."""
    scope_prefix = f"{scope_id}|" if scope_id else ""
    return (
        "cold:"
        + hashlib.sha1(
            f"{scope_prefix}{source_file}|{body_hash}".encode("utf-8")
        ).hexdigest()
    )


_COLD_POINT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "agent-gateway/memory/cold")


def cold_point_id(
    scope_id_or_source: str,
    source_file_or_content: str = "",
    content: str | None = None,
) -> str:
    """Qdrant needs a UUID or an int, so the deterministic id is derived, not the sha1."""
    if content is None:
        scope_id = ""
        source_file = scope_id_or_source
        body = source_file_or_content
    else:
        scope_id = scope_id_or_source
        source_file = source_file_or_content
        body = content
    node_id = cold_node_id(source_file, content_hash(body), scope_id)
    return str(uuid.uuid5(_COLD_POINT_NAMESPACE, node_id))


def table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


#: Columns added after v1; old databases get them via ALTER, new ones already have them.
V3_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "neurons": (
        ("kind", "TEXT DEFAULT 'episodic'"),
        ("sparse_code", "BLOB"),
        ("context_key", "TEXT"),
        ("specificity", "REAL DEFAULT 0"),
    ),
    "synapses": (
        ("polarity", "INTEGER DEFAULT 1"),
        ("stability", "REAL DEFAULT 90"),
        ("kind", "TEXT DEFAULT 'assoc'"),
        ("inferred", "INTEGER DEFAULT 0"),
    ),
    "memory_activation": (
        ("stability", "REAL DEFAULT 30"),
        ("difficulty", "REAL DEFAULT 5"),
        ("unstable_until", "TEXT"),
    ),
    "memory_edges": (
        ("valid_from", "TEXT"),
        ("valid_to", "TEXT"),
        ("supports", "INTEGER DEFAULT 1"),
        ("contradicts", "INTEGER DEFAULT 0"),
        ("predicate", "TEXT NOT NULL DEFAULT ''"),
    ),
}

#: Columns added in v6 for fact classification and entity merge auditing.
V6_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "memory_edges": (
        ("category", "TEXT NOT NULL DEFAULT 'other'"),
        ("slot", "TEXT NOT NULL DEFAULT ''"),
        ("polarity", "TEXT NOT NULL DEFAULT ''"),
        ("confidence", "REAL"),
    ),
}

#: Columns added in v7 for anchor-worthy / functional fact judgment.
V7_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "memory_edges": (
        ("anchor_worthy", "INTEGER"),
        ("anchor_reason", "TEXT NOT NULL DEFAULT ''"),
        ("functional", "INTEGER"),
    ),
}

#: Columns added in v8 for role-tagged self anchors and alias provenance.
V8_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "anchors": (("role", "TEXT NOT NULL DEFAULT ''"),),
    "entity_aliases": (
        ("role", "TEXT NOT NULL DEFAULT ''"),
        ("source", "TEXT NOT NULL DEFAULT ''"),
    ),
}

#: Columns added in v12 to partition memory, anchors and network tables by scope.
V12_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "memory_nodes": (
        ("owner_scope_id", "TEXT NOT NULL DEFAULT ''"),
        ("visibility_scope_id", "TEXT NOT NULL DEFAULT ''"),
        ("promoted_from_scope_id", "TEXT NOT NULL DEFAULT ''"),
    ),
    "memory_edges": (
        ("scope_id", "TEXT NOT NULL DEFAULT ''"),
        ("cross_scope", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "neurons": (
        ("network_id", "TEXT NOT NULL DEFAULT ''"),
        ("scope_id", "TEXT NOT NULL DEFAULT ''"),
    ),
    "synapses": (
        ("network_id", "TEXT NOT NULL DEFAULT ''"),
        ("scope_id", "TEXT NOT NULL DEFAULT ''"),
        ("cross_scope", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "memory_activation": (
        ("scope_id", "TEXT NOT NULL DEFAULT ''"),
        ("network_id", "TEXT NOT NULL DEFAULT ''"),
    ),
    "activation_buffer": (
        ("scope_id", "TEXT NOT NULL DEFAULT ''"),
        ("network_id", "TEXT NOT NULL DEFAULT ''"),
    ),
    "replay_runs": (
        ("network_id", "TEXT NOT NULL DEFAULT ''"),
        ("scope_id", "TEXT NOT NULL DEFAULT ''"),
    ),
    "entities": (("scope_id", "TEXT NOT NULL DEFAULT ''"),),
    "anchors": (("scope_id", "TEXT NOT NULL DEFAULT ''"),),
    "entity_aliases": (("scope_id", "TEXT NOT NULL DEFAULT ''"),),
    "fact_embeddings": (("scope_id", "TEXT NOT NULL DEFAULT ''"),),
    "anchor_summaries": (("scope_id", "TEXT NOT NULL DEFAULT ''"),),
    "entity_merges": (("scope_id", "TEXT NOT NULL DEFAULT ''"),),
}


#: Columns added in v13 for per-user self attribution.
V13_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "entities": (("owner_user_id", "TEXT NOT NULL DEFAULT ''"),),
    "anchors": (("owner_user_id", "TEXT NOT NULL DEFAULT ''"),),
    "entity_aliases": (("owner_user_id", "TEXT NOT NULL DEFAULT ''"),),
}


def ensure_columns_v13(connection: sqlite3.Connection) -> list[str]:
    """Add missing v13 owner_user_id columns to self-aware tables."""
    return _ensure_schema_columns(connection, V13_COLUMNS)


_V13_OWNER_TABLES: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "entities": (
        """CREATE TABLE {name} (
  entity_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT,
  aliases TEXT,
  metadata TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  UNIQUE(scope_id, name, owner_user_id)
)""",
        "unique(scope_id,name,owner_user_id)",
        "CREATE TABLE {name} (",
        (
            "entity_id",
            "name",
            "type",
            "aliases",
            "metadata",
            "created_at",
            "updated_at",
            "scope_id",
            "owner_user_id",
        ),
    ),
    "anchors": (
        """CREATE TABLE {name} (
  entity_id TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 5,
  status TEXT NOT NULL DEFAULT 'active',
  protected INTEGER NOT NULL DEFAULT 0,
  implicit INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT,
  embedding BLOB,
  embedding_model TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  metadata TEXT,
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (entity_id, scope_id, owner_user_id)
)""",
        "primarykey(entity_id,scope_id,owner_user_id)",
        "CREATE TABLE {name} (",
        (
            "entity_id",
            "kind",
            "scope",
            "priority",
            "status",
            "protected",
            "implicit",
            "role",
            "use_count",
            "last_used_at",
            "embedding",
            "embedding_model",
            "created_at",
            "updated_at",
            "metadata",
            "scope_id",
            "owner_user_id",
        ),
    ),
    "entity_aliases": (
        """CREATE TABLE {name} (
  alias_key TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  entity_id TEXT NOT NULL,
  alias TEXT NOT NULL,
  created_at TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (alias_key, scope_id, scope, owner_user_id)
)""",
        "primarykey(alias_key,scope_id,scope,owner_user_id)",
        "CREATE TABLE {name} (",
        (
            "alias_key",
            "scope",
            "entity_id",
            "alias",
            "created_at",
            "role",
            "source",
            "scope_id",
            "owner_user_id",
        ),
    ),
}


def _normalized_table_sql(connection: sqlite3.Connection, table: str) -> str:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if row is None or not row[0]:
        return ""
    return " ".join(str(row[0]).split()).replace(" ", "").lower()


def upgrade_owner_constraints_v13(connection: sqlite3.Connection) -> list[str]:
    """Rebuild legacy tables so unique/primary keys include owner_user_id."""
    rebuilt: list[str] = []
    for table, (template, marker, _, columns) in _V13_OWNER_TABLES.items():
        sql = _normalized_table_sql(connection, table)
        if not sql:
            continue
        if table == "entities":
            if marker in sql:
                continue
        elif "owner_user_id" in _table_primary_key(connection, table):
            continue
        temp = f"{table}_v13"
        connection.execute(f"DROP TABLE IF EXISTS {temp}")
        connection.execute(template.format(name=temp))
        cols = ", ".join(columns)
        connection.execute(f"INSERT INTO {temp} ({cols}) SELECT {cols} FROM {table}")
        connection.execute(f"DROP TABLE {table}")
        connection.execute(f"ALTER TABLE {temp} RENAME TO {table}")
        rebuilt.append(table)
    return rebuilt


def ensure_columns(connection: sqlite3.Connection) -> list[str]:
    """Add missing v3 columns; returns the `table.column` names it created."""
    return _ensure_schema_columns(connection, V3_COLUMNS)


def ensure_columns_v6(connection: sqlite3.Connection) -> list[str]:
    """Add missing v6 fact columns; returns the `table.column` names it created."""
    return _ensure_schema_columns(connection, V6_COLUMNS)


def ensure_columns_v7(connection: sqlite3.Connection) -> list[str]:
    """Add missing v7 fact columns; returns the `table.column` names it created."""
    return _ensure_schema_columns(connection, V7_COLUMNS)


def ensure_columns_v8(connection: sqlite3.Connection) -> list[str]:
    """Add missing v8 self-anchor role and alias provenance columns."""
    return _ensure_schema_columns(connection, V8_COLUMNS)


def ensure_columns_v12(connection: sqlite3.Connection) -> list[str]:
    """Add missing v12 scope columns to legacy tables."""
    return _ensure_schema_columns(connection, V12_COLUMNS)


def _ensure_schema_columns(
    connection: sqlite3.Connection,
    schema_columns: dict[str, tuple[tuple[str, str], ...]],
) -> list[str]:
    tables = table_names(connection)
    added: list[str] = []
    for table, columns in schema_columns.items():
        if table not in tables:
            continue
        existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for name, ddl in columns:
            if name not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                added.append(f"{table}.{name}")
    return added


def _edges_have_predicate_unique(connection: sqlite3.Connection) -> bool:
    for row in connection.execute("PRAGMA index_list(memory_edges)"):
        if not row[2]:
            continue
        columns = [
            info[2] for info in connection.execute(f"PRAGMA index_info({row[1]})")
        ]
        if columns == ["from_id", "to_id", "type", "predicate"]:
            return True
    return False


def backfill_aliases_v5(connection: sqlite3.Connection, now: str | None = None) -> int:
    """Seed entity_aliases from entities.name and entities.aliases JSON."""
    from agent_gateway.services.memory.entities import normalize

    now = now or datetime.now().isoformat()
    written = 0
    rows = connection.execute(
        "SELECT entity_id, name, aliases FROM entities"
    ).fetchall()
    for entity_id, name, raw_aliases in rows:
        aliases = [str(name or "").strip()]
        try:
            parsed = json.loads(raw_aliases) if raw_aliases else []
        except (TypeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            aliases.extend(str(item).strip() for item in parsed if str(item).strip())
        for alias in aliases:
            key = normalize(alias)
            if not key:
                continue
            cursor = connection.execute(
                "INSERT OR IGNORE INTO entity_aliases "
                "(alias_key, entity_id, alias, created_at) "
                "VALUES (?, ?, ?, ?)",
                (key, str(entity_id), alias, now),
            )
            written += cursor.rowcount
    return written


def backfill_functional_v7(connection: sqlite3.Connection) -> int:
    """Mark legacy non-single-value slots as explicit multi-value."""
    if "memory_edges" not in table_names(connection):
        return 0
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(memory_edges)")
    }
    if not {"slot", "functional"} <= columns:
        return 0
    cursor = connection.execute(
        "UPDATE memory_edges SET functional=0, slot='' "
        "WHERE type='fact' AND functional IS NULL "
        "AND lower(trim(slot)) != ''"
    )
    return cursor.rowcount


_FUNCTIONAL_BACKFILL_KEY = "functional_backfill_v7"


def _mark_functional_backfill(connection: sqlite3.Connection) -> None:
    if "network_meta" not in table_names(connection):
        return
    connection.execute(
        "INSERT INTO network_meta (key, value, updated_at) VALUES (?, '1', ?) "
        "ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at",
        (_FUNCTIONAL_BACKFILL_KEY, datetime.now().isoformat()),
    )


def _repair_functional_v7(connection: sqlite3.Connection) -> None:
    if "network_meta" not in table_names(connection):
        backfill_functional_v7(connection)
        return
    marked = connection.execute(
        "SELECT 1 FROM network_meta WHERE key=?", (_FUNCTIONAL_BACKFILL_KEY,)
    ).fetchone()
    if marked is not None:
        return
    backfill_functional_v7(connection)
    _mark_functional_backfill(connection)


def upgrade_edges_v4(connection: sqlite3.Connection) -> bool:
    """Rebuild the edge table so free-text predicates leave ``type``.

    Runs in one transaction: a failure rolls back to the v3 table, and a killed
    process recovers from the WAL. The old table is renamed, never dropped first.
    """
    if "memory_edges" not in table_names(connection):
        return False
    if _edges_have_predicate_unique(connection):
        return False
    controlled = ",".join(f"'{kind}'" for kind in CONTROLLED_EDGE_TYPES)
    connection.executescript(
        f"""
        BEGIN IMMEDIATE;
        ALTER TABLE memory_edges RENAME TO memory_edges_v3;
        CREATE TABLE memory_edges (
          edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
          from_id TEXT NOT NULL,
          to_id TEXT NOT NULL,
          type TEXT NOT NULL,
          predicate TEXT NOT NULL DEFAULT '',
          weight REAL DEFAULT 1.0,
          created_at TEXT NOT NULL,
          metadata TEXT,
          valid_from TEXT,
          valid_to TEXT,
          supports INTEGER DEFAULT 1,
          contradicts INTEGER DEFAULT 0,
          UNIQUE(from_id, to_id, type, predicate)
        );
        INSERT INTO memory_edges
          (from_id, to_id, type, predicate, weight, created_at, metadata,
           valid_from, valid_to, supports, contradicts)
        SELECT from_id, to_id,
               CASE WHEN type IN ({controlled}) THEN type ELSE 'fact' END,
               CASE WHEN type IN ({controlled}) THEN '' ELSE type END,
               weight, created_at, metadata, valid_from, valid_to, supports,
               contradicts
        FROM memory_edges_v3;
        DROP TABLE memory_edges_v3;
        COMMIT;
        """
    )
    return True


_SCOPE_TABLE_REBUILDS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "entities": (
        """CREATE TABLE entities_v12 (
          entity_id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          type TEXT,
          aliases TEXT,
          metadata TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          scope_id TEXT NOT NULL DEFAULT '',
          UNIQUE(scope_id, name)
        )""",
        (
            "entity_id",
            "name",
            "type",
            "aliases",
            "metadata",
            "created_at",
            "updated_at",
            "scope_id",
        ),
        ("name",),
    ),
    "anchors": (
        """CREATE TABLE anchors_v12 (
          entity_id TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT '',
          scope TEXT NOT NULL DEFAULT '',
          priority INTEGER NOT NULL DEFAULT 5,
          status TEXT NOT NULL DEFAULT 'active',
          protected INTEGER NOT NULL DEFAULT 0,
          implicit INTEGER NOT NULL DEFAULT 0,
          role TEXT NOT NULL DEFAULT '',
          use_count INTEGER NOT NULL DEFAULT 0,
          last_used_at TEXT,
          embedding BLOB,
          embedding_model TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          metadata TEXT,
          scope_id TEXT NOT NULL DEFAULT '',
          PRIMARY KEY (entity_id, scope_id)
        )""",
        (
            "entity_id",
            "kind",
            "scope",
            "priority",
            "status",
            "protected",
            "implicit",
            "role",
            "use_count",
            "last_used_at",
            "embedding",
            "embedding_model",
            "created_at",
            "updated_at",
            "metadata",
            "scope_id",
        ),
        ("entity_id",),
    ),
    "entity_aliases": (
        """CREATE TABLE entity_aliases_v12 (
          alias_key TEXT NOT NULL,
          scope TEXT NOT NULL DEFAULT '',
          entity_id TEXT NOT NULL,
          alias TEXT NOT NULL,
          created_at TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT '',
          source TEXT NOT NULL DEFAULT '',
          scope_id TEXT NOT NULL DEFAULT '',
          PRIMARY KEY (alias_key, scope_id, scope)
        )""",
        (
            "alias_key",
            "scope",
            "entity_id",
            "alias",
            "created_at",
            "role",
            "source",
            "scope_id",
        ),
        ("alias_key", "scope"),
    ),
    "anchor_summaries": (
        """CREATE TABLE anchor_summaries_v12 (
          anchor_id TEXT NOT NULL,
          lang TEXT NOT NULL,
          content TEXT,
          facts_snapshot TEXT NOT NULL DEFAULT '[]',
          facts_hash TEXT NOT NULL DEFAULT '',
          model TEXT NOT NULL DEFAULT '',
          prompt_sha256 TEXT NOT NULL DEFAULT '',
          fact_count INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'ok',
          last_error TEXT NOT NULL DEFAULT '',
          attempts INTEGER NOT NULL DEFAULT 0,
          next_retry_at TEXT,
          updated_at TEXT NOT NULL,
          scope_id TEXT NOT NULL DEFAULT '',
          PRIMARY KEY (anchor_id, scope_id, lang)
        )""",
        (
            "anchor_id",
            "lang",
            "content",
            "facts_snapshot",
            "facts_hash",
            "model",
            "prompt_sha256",
            "fact_count",
            "status",
            "last_error",
            "attempts",
            "next_retry_at",
            "updated_at",
            "scope_id",
        ),
        ("anchor_id", "lang"),
    ),
}


def _table_primary_key(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    rows = [
        (int(row[5]), str(row[1]))
        for row in connection.execute(f"PRAGMA table_info({table})")
        if int(row[5])
    ]
    return tuple(name for _order, name in sorted(rows))


def _has_legacy_unique(
    connection: sqlite3.Connection, table: str, columns: tuple[str, ...]
) -> bool:
    for row in connection.execute(f"PRAGMA index_list({table})"):
        if not int(row[2]):
            continue
        index_columns = tuple(
            str(info[2]) for info in connection.execute(f"PRAGMA index_info({row[1]})")
        )
        if index_columns == columns:
            return True
    return False


def upgrade_scope_tables_v12(connection: sqlite3.Connection) -> None:
    """Rebuild legacy tables to scope-aware primary/unique constraints."""
    tables = table_names(connection)
    rebuilt = False
    for table, (create_sql, columns, legacy_key) in _SCOPE_TABLE_REBUILDS.items():
        if table not in tables:
            continue
        primary = _table_primary_key(connection, table)
        legacy = (
            _has_legacy_unique(connection, table, legacy_key)
            if table == "entities"
            else primary == legacy_key
        )
        if not legacy:
            continue
        existing = {
            str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")
        }
        copied = [column for column in columns if column in existing]
        column_sql = ", ".join(copied)
        backup_name = f"{table}_v11"
        new_name = f"{table}_v12"
        connection.execute("SAVEPOINT upgrade_scope_v12")
        try:
            connection.execute(f"ALTER TABLE {table} RENAME TO {backup_name}")
            connection.execute(create_sql)
            connection.execute(
                f"INSERT INTO {new_name} ({column_sql}) "
                f"SELECT {column_sql} FROM {backup_name}"
            )
            connection.execute(f"DROP TABLE {backup_name}")
            connection.execute(f"ALTER TABLE {new_name} RENAME TO {table}")
            connection.execute("RELEASE SAVEPOINT upgrade_scope_v12")
            rebuilt = True
        except BaseException:
            connection.execute("ROLLBACK TO SAVEPOINT upgrade_scope_v12")
            connection.execute("RELEASE SAVEPOINT upgrade_scope_v12")
            raise
    if rebuilt:
        _ = rebuilt


_ANCHORS_V14_SQL = """CREATE TABLE {name} (
  entity_id TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 5,
  status TEXT NOT NULL DEFAULT 'active',
  protected INTEGER NOT NULL DEFAULT 0,
  implicit INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT,
  embedding BLOB,
  embedding_model TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  metadata TEXT,
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (entity_id, scope_id, owner_user_id)
)"""

_ALIASES_V14_SQL = """CREATE TABLE {name} (
  alias_key TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  alias TEXT NOT NULL,
  created_at TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  scope_id TEXT NOT NULL DEFAULT '',
  owner_user_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (alias_key, scope_id, owner_user_id)
)"""

_ANCHORS_V14_COLUMNS = (
    "entity_id",
    "kind",
    "priority",
    "status",
    "protected",
    "implicit",
    "role",
    "use_count",
    "last_used_at",
    "embedding",
    "embedding_model",
    "created_at",
    "updated_at",
    "metadata",
    "scope_id",
    "owner_user_id",
)

_ALIASES_V14_COLUMNS = (
    "alias_key",
    "entity_id",
    "alias",
    "created_at",
    "role",
    "source",
    "scope_id",
    "owner_user_id",
)


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def migrate_scope_columns_v14(
    connection: sqlite3.Connection,
) -> dict[str, int]:
    """Drop legacy ``scope`` columns from anchors and entity_aliases.

    Runs after the v13 owner attribution. Non-empty legacy ``scope`` values are
    first folded into empty ``scope_id`` values (and into empty ``owner_user_id``
    when the value is a user label rather than a scope id), then each table is
    rebuilt without the column. ``entity_aliases`` rows that collide after the
    drop are deduplicated, preferring the row that carried the label.
    """
    stats = {"anchors": 0, "entity_aliases": 0, "aliases_deduped": 0}
    tables = table_names(connection)
    if "anchors" in tables and "scope" in _table_columns(connection, "anchors"):
        anchors_before = int(
            connection.execute("SELECT COUNT(*) FROM anchors").fetchone()[0]
        )
        connection.execute("SAVEPOINT drop_scope_anchors_v14")
        try:
            connection.execute(
                "UPDATE anchors SET scope_id=scope "
                "WHERE scope<>'' AND (scope_id IS NULL OR scope_id='')"
            )
            connection.execute(
                "UPDATE anchors SET owner_user_id=scope "
                "WHERE scope<>'' AND (owner_user_id IS NULL OR owner_user_id='') "
                "AND scope NOT LIKE '%:%'"
            )
            connection.execute("DROP TABLE IF EXISTS anchors_v14")
            connection.execute(_ANCHORS_V14_SQL.format(name="anchors_v14"))
            columns_sql = ", ".join(_ANCHORS_V14_COLUMNS)
            connection.execute(
                f"INSERT INTO anchors_v14 ({columns_sql}) "
                f"SELECT {columns_sql} FROM anchors"
            )
            connection.execute("DROP TABLE anchors")
            connection.execute("ALTER TABLE anchors_v14 RENAME TO anchors")
            connection.execute("RELEASE SAVEPOINT drop_scope_anchors_v14")
            stats["anchors"] = anchors_before
        except BaseException:
            connection.execute("ROLLBACK TO SAVEPOINT drop_scope_anchors_v14")
            connection.execute("RELEASE SAVEPOINT drop_scope_anchors_v14")
            raise
    if "entity_aliases" in tables and "scope" in _table_columns(
        connection, "entity_aliases"
    ):
        aliases_before = int(
            connection.execute("SELECT COUNT(*) FROM entity_aliases").fetchone()[0]
        )
        connection.execute("SAVEPOINT drop_scope_aliases_v14")
        try:
            connection.execute(
                "UPDATE entity_aliases SET scope_id=scope "
                "WHERE scope<>'' AND (scope_id IS NULL OR scope_id='')"
            )
            connection.execute(
                "UPDATE entity_aliases SET owner_user_id=scope "
                "WHERE scope<>'' AND (owner_user_id IS NULL OR owner_user_id='') "
                "AND scope NOT LIKE '%:%'"
            )
            connection.execute("DROP TABLE IF EXISTS entity_aliases_v14")
            connection.execute(_ALIASES_V14_SQL.format(name="entity_aliases_v14"))
            columns_sql = ", ".join(_ALIASES_V14_COLUMNS)
            cursor = connection.execute(
                f"INSERT OR IGNORE INTO entity_aliases_v14 ({columns_sql}) "
                f"SELECT {columns_sql} FROM entity_aliases "
                "ORDER BY CASE WHEN scope='' THEN 1 ELSE 0 END, rowid"
            )
            inserted = int(cursor.rowcount)
            connection.execute("DROP TABLE entity_aliases")
            connection.execute(
                "ALTER TABLE entity_aliases_v14 RENAME TO entity_aliases"
            )
            connection.execute("RELEASE SAVEPOINT drop_scope_aliases_v14")
            stats["entity_aliases"] = aliases_before
            stats["aliases_deduped"] = max(0, aliases_before - inserted)
        except BaseException:
            connection.execute("ROLLBACK TO SAVEPOINT drop_scope_aliases_v14")
            connection.execute("RELEASE SAVEPOINT drop_scope_aliases_v14")
            raise
    return stats


def _migration_event(event: Event, **fields: object) -> None:
    from agent_gateway.core.conventions import format_utc_timestamp
    from agent_gateway.core.observability import Event as _Event

    payload: dict[str, object] = {
        "ts": format_utc_timestamp(),
        "msg": str(event),
        "event": str(_Event(str(event))),
    }
    payload.update(fields)
    logger.info(json.dumps(payload, ensure_ascii=False))


def _backfill_scope_v12(
    connection: sqlite3.Connection,
    *,
    default_scope_id: str | None = None,
    default_scope_name: str | None = None,
) -> None:
    from agent_gateway.core.tenant import TenantContext, current_tenant_context
    from agent_gateway.services.memory.scope_store import migrate_scope_v12

    context = current_tenant_context() or TenantContext.default_local()
    if default_scope_id is None and context.tenant_id != "local":
        from agent_gateway.core import config as gateway_config

        if gateway_config.auth_mode(context) == "jwt":
            _migration_event(
                Event.LEGACY_SCOPE_BACKFILL,
                updated=0,
                tenant_id=context.tenant_id,
                scope_id="",
            )
            return
    cursor: str | None = None
    updated = 0
    for _ in range(100):
        result = migrate_scope_v12(
            connection,
            context.tenant_id,
            context.user_id,
            limit=2_000_000,
            cursor=cursor,
            default_scope_id=default_scope_id,
            default_scope_name=default_scope_name,
        )
        connection.commit()
        updated += int(result.get("updated") or 0)
        if updated:
            _migration_event(
                Event.LEGACY_SCOPE_BACKFILL,
                updated=updated,
                tenant_id=context.tenant_id,
                scope_id=str(result.get("default_scope_id") or ""),
            )
        next_cursor = result.get("next_cursor")
        if not result.get("truncated") or not isinstance(next_cursor, str):
            return
        cursor = next_cursor


def _ensure_wal(connection: sqlite3.Connection) -> None:
    for attempt in range(8):
        try:
            row = connection.execute("PRAGMA journal_mode").fetchone()
            if row is not None and str(row[0]).lower() == "wal":
                return
            connection.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


def _ensure_self_repair_indexes(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' "
        "AND name='idx_entities_self_name'"
    ).fetchone()
    if row is None:
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_entities_self_name "
            "ON entities(scope_id, lower(trim(name)))"
        )


@contextmanager
def _connect_writable(
    path: str,
    *,
    default_scope_id: str | None = None,
    default_scope_name: str | None = None,
    timeout: float | None = None,
) -> Iterator[sqlite3.Connection]:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    from agent_gateway.services.memory import self_migration_v13

    wait_s = 10.0 if timeout is None else max(0.05, float(timeout))
    with sqlite_conn(path, timeout=wait_s, catalog_schema=SCHEMA) as connection:
        connection.execute(f"PRAGMA busy_timeout={max(1, int(wait_s * 1000))}")
        _ensure_wal(connection)
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            try:
                memory_backup.backup_before_upgrade(connection, path, version)
                if 0 < version < 12:
                    memory_backup.backup_via_connection(
                        connection, path, "pre-scope", once=True
                    )
            except BaseException as exc:
                _migration_event(
                    Event.MIGRATION_BACKUP_FAILED, error=type(exc).__name__
                )
                raise
            _migration_event(
                Event.MIGRATION_STARTED,
                tenant_id="",
                mode="full_upgrade",
                from_version=version,
            )
            connection.executescript(SCHEMA)
            ensure_columns(connection)
            upgrade_edges_v4(connection)
            ensure_columns_v6(connection)
            ensure_columns_v7(connection)
            ensure_columns_v8(connection)
            ensure_columns_v12(connection)
            if 0 < version < 12:
                _backfill_scope_v12(
                    connection,
                    default_scope_id=default_scope_id,
                    default_scope_name=default_scope_name,
                )
                upgrade_scope_tables_v12(connection)
            ensure_columns_v13(connection)
            upgrade_owner_constraints_v13(connection)
            if 0 < version < 13:
                stats = self_migration_v13.migrate_owner_user_v13(connection)
                _migration_event(
                    Event.LEGACY_SCOPE_BACKFILL,
                    tenant_id="",
                    mode="owner_user_v13",
                    updated=stats["updated"],
                    remaining=stats["legacy"],
                    rebuilt=stats["rebuilt"],
                    legacy=stats["legacy"],
                )
            _ensure_self_repair_indexes(connection)
            self_migration_v13.repair_self_identity_v13(connection)
            if version < 14:
                scope_v14 = migrate_scope_columns_v14(connection)
                if any(scope_v14.values()):
                    _migration_event(
                        Event.LEGACY_SCOPE_BACKFILL,
                        tenant_id="",
                        mode="drop_legacy_scope_v14",
                        updated=int(scope_v14["anchors"])
                        + int(scope_v14["entity_aliases"]),
                        remaining=0,
                        aliases_deduped=int(scope_v14["aliases_deduped"]),
                    )
            connection.executescript(INDEXES)
            if version < 5:
                backfill_aliases_v5(connection)
            if version < 7:
                backfill_functional_v7(connection)
                _mark_functional_backfill(connection)
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            connection.commit()
            _migration_event(
                Event.MIGRATION_COMPLETED,
                tenant_id="",
                updated=0,
                remaining=0,
            )
        else:
            added_v13 = ensure_columns_v13(connection)
            rebuilt_v13 = upgrade_owner_constraints_v13(connection)
            if added_v13 or rebuilt_v13:
                connection.executescript(INDEXES)
                connection.commit()
            _repair_functional_v7(connection)
            _ensure_self_repair_indexes(connection)
            self_migration_v13.repair_self_identity_v13(connection)
            connection.executescript(
                "CREATE TABLE IF NOT EXISTS entity_merge_proposals ("
                "proposal_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "source_id TEXT NOT NULL, target_id TEXT NOT NULL,"
                "source_scope_id TEXT NOT NULL DEFAULT '',"
                "target_scope_id TEXT NOT NULL DEFAULT '',"
                "reason TEXT NOT NULL DEFAULT '', score REAL, metadata TEXT,"
                "created_at TEXT NOT NULL);"
                "CREATE INDEX IF NOT EXISTS idx_entity_merge_proposals_scope "
                "ON entity_merge_proposals(source_scope_id, target_scope_id);"
                "CREATE TABLE IF NOT EXISTS promotion_audit ("
                "promotion_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "source_scope_id TEXT NOT NULL DEFAULT '',"
                "target_scope_id TEXT NOT NULL DEFAULT '',"
                "source_node_id TEXT NOT NULL DEFAULT '',"
                "target_node_id TEXT NOT NULL DEFAULT '',"
                "actor_user_id TEXT NOT NULL DEFAULT '',"
                "actor_agent_id TEXT NOT NULL DEFAULT '',"
                "edge_type TEXT NOT NULL DEFAULT '',"
                "reason TEXT NOT NULL DEFAULT '',"
                "metadata TEXT,"
                "created_at TEXT NOT NULL);"
                "CREATE INDEX IF NOT EXISTS idx_promotion_audit_scope "
                "ON promotion_audit(source_scope_id, target_scope_id);"
            )
            connection.commit()
        yield connection


@contextmanager
def connect(
    db_path: str | None = None,
    *,
    readonly: bool = False,
    default_scope_id: str | None = None,
    default_scope_name: str | None = None,
    timeout: float | None = None,
) -> Iterator[sqlite3.Connection]:
    path = db_path or str(graph_db_path())
    if readonly:
        connection: Any = None
        try:
            connection = open_readonly_store(path)
            if not is_enterprise_sqlite(path):
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                ready = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='memory_nodes'"
                ).fetchone()
                if version < SCHEMA_VERSION or ready is None:
                    raise sqlite3.DatabaseError("readonly schema requires migration")
        except (FileNotFoundError, OSError, sqlite3.Error, EnterpriseDbError):
            if connection is not None:
                connection.close()
            with _connect_writable(
                path,
                default_scope_id=default_scope_id,
                default_scope_name=default_scope_name,
                timeout=timeout,
            ) as writable:
                yield writable
            return
        try:
            yield connection
        finally:
            connection.close()
        return
    with _connect_writable(
        path,
        default_scope_id=default_scope_id,
        default_scope_name=default_scope_name,
        timeout=timeout,
    ) as writable:
        yield writable


@contextmanager
def readonly_connect(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open an existing graph read-only, including uncheckpointed WAL frames."""
    connection = open_readonly_store(db_path)
    try:
        yield connection
    finally:
        connection.close()


def _decode(row: sqlite3.Row | tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    node = dict(zip(NODE_FIELDS, tuple(row)))
    raw = node.get("metadata")
    try:
        node["metadata"] = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        logger.warning(f"[memory-store] corrupt metadata for {node.get('node_id')}")
        node["metadata"] = {}
    return node


def _effective_scope_filter(scope_filter: Any) -> Any:
    if scope_filter is not None:
        return scope_filter
    from agent_gateway.core.scope import current_scope_filter

    return current_scope_filter()


def _default_scope_ids() -> tuple[str, str]:
    from agent_gateway.core.scope import request_scope_id

    scope_id = request_scope_id()
    return (scope_id, scope_id) if scope_id else ("", "")


def upsert_node(
    node_id: str,
    *,
    layer: str,
    status: str,
    content_hash_value: str = "",
    type: str = "",
    title: str = "",
    source_file: str = "",
    created_at: str = "",
    updated_at: str = "",
    metadata: dict[str, Any] | None = None,
    owner_scope_id: str = "",
    visibility_scope_id: str = "",
    promoted_from_scope_id: str = "",
    scope: Mapping[str, str] | None = None,
    db_path: str | None = None,
) -> None:
    """Insert or refresh one node; an empty created_at keeps the stored value."""
    now = updated_at or datetime.now().isoformat()
    payload = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)
    if scope is not None:
        owner_scope_id = str(scope.get("owner_scope_id") or owner_scope_id)
        visibility_scope_id = str(
            scope.get("visibility_scope_id") or visibility_scope_id
        )
    if not owner_scope_id and not visibility_scope_id:
        owner_scope_id, visibility_scope_id = _default_scope_ids()
    with connect(db_path) as connection:
        connection.execute(
            _UPSERT_NODE_SQL,
            (
                node_id,
                layer,
                type,
                status,
                content_hash_value,
                title,
                source_file,
                created_at or now,
                now,
                payload,
                owner_scope_id,
                visibility_scope_id,
                promoted_from_scope_id,
            ),
        )


def upsert_nodes(nodes: list[dict[str, Any]], db_path: str | None = None) -> int:
    """Batch upsert for backfills; each dict uses the same keys as `upsert_node`."""
    if not nodes:
        return 0
    now = datetime.now().isoformat()
    default_owner, default_visibility = _default_scope_ids()
    rows = []
    for node in nodes:
        owner_scope_id = str(node.get("owner_scope_id", "") or default_owner)
        visibility_scope_id = str(
            node.get("visibility_scope_id", "") or default_visibility
        )
        rows.append(
            (
                node["node_id"],
                node.get("layer", ""),
                node.get("type", ""),
                node.get("status", "active"),
                node.get("content_hash_value", ""),
                node.get("title", ""),
                node.get("source_file", ""),
                node.get("created_at") or now,
                node.get("updated_at") or now,
                json.dumps(
                    node.get("metadata") or {}, ensure_ascii=False, sort_keys=True
                ),
                owner_scope_id,
                visibility_scope_id,
                node.get("promoted_from_scope_id", ""),
            )
        )
    with connect(db_path) as connection:
        connection.executemany(_UPSERT_NODE_SQL, rows)
    return len(rows)


def set_status(node_id: str, status: str, db_path: str | None = None) -> bool:
    """Update lifecycle status only; missing rows are a no-op, not an error."""
    try:
        with connect(db_path) as connection:
            cursor = connection.execute(
                "UPDATE memory_nodes SET status=?, updated_at=? WHERE node_id=?",
                (status, datetime.now().isoformat(), node_id),
            )
            return cursor.rowcount > 0
    except sqlite3.Error as e:
        logger.warning(f"[memory-store] status update failed for {node_id}: {e}")
        return False


def batch_update_metadata(
    updates: list[tuple[str, dict[str, Any]]], db_path: str | None = None
) -> int:
    """Patch many nodes in one transaction; a scoring pass must not open N connections."""
    if not updates:
        return 0
    now = datetime.now().isoformat()
    rows = [
        (json.dumps(payload, ensure_ascii=False), now, node_id)
        for node_id, payload in updates
    ]
    try:
        with connect(db_path) as connection:
            connection.executemany(
                "UPDATE memory_nodes SET metadata=json_patch(metadata, ?), updated_at=? "
                "WHERE node_id=?",
                rows,
            )
        return len(rows)
    except sqlite3.Error as e:
        logger.warning(
            f"[memory-store] batch metadata update failed ({len(rows)} rows): {e}"
        )
        return 0


def vacuum(db_path: str | None = None) -> None:
    """Reclaim space after archival; safe on WAL databases."""
    try:
        with connect(db_path) as connection:
            connection.execute("VACUUM")
    except sqlite3.Error as e:
        logger.warning(f"[memory-store] vacuum failed: {e}")


def get_node(
    node_id: str,
    db_path: str | None = None,
    *,
    scope_filter: Any = None,
) -> dict[str, Any] | None:
    with connect(db_path) as connection:
        row = connection.execute(
            f"SELECT {', '.join(NODE_FIELDS)} FROM memory_nodes WHERE node_id=?",
            (node_id,),
        ).fetchone()
    node = _decode(row)
    effective = _effective_scope_filter(scope_filter)
    if node is not None and effective is not None:
        from agent_gateway.core.scope import node_visible

        if not node_visible(node, effective):
            return None
    return node


def get_nodes(
    node_ids: list[str],
    db_path: str | None = None,
    *,
    scope_filter: Any = None,
) -> dict[str, dict[str, Any]]:
    ids = [node_id for node_id in dict.fromkeys(node_ids) if node_id]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT {', '.join(NODE_FIELDS)} FROM memory_nodes "
            f"WHERE node_id IN ({placeholders})",
            ids,
        ).fetchall()
    nodes = [node for node in (_decode(row) for row in rows) if node]
    effective = _effective_scope_filter(scope_filter)
    if effective is not None:
        from agent_gateway.core.scope import node_visible

        nodes = [node for node in nodes if node_visible(node, effective)]
    return {node["node_id"]: node for node in nodes}


def find_node_by_point_id(
    point_id: str, db_path: str | None = None, *, scope_filter: Any = None
) -> dict[str, Any] | None:
    """Cold rows are addressed by their Qdrant point id in tool results."""
    if not point_id:
        return None
    with connect(db_path) as connection:
        row = connection.execute(
            f"SELECT {', '.join(NODE_FIELDS)} FROM memory_nodes "
            "WHERE json_extract(metadata, '$.point_id')=? "
            "OR json_extract(metadata, '$.legacy_id')=? "
            "OR EXISTS (SELECT 1 FROM json_each(memory_nodes.metadata, '$.legacy_ids') "
            "WHERE json_each.value=?) LIMIT 1",
            (point_id, point_id, point_id),
        ).fetchone()
    node = _decode(row)
    effective = _effective_scope_filter(scope_filter)
    if node is not None and effective is not None:
        from agent_gateway.core.scope import node_visible

        if not node_visible(node, effective):
            return None
    return node


_POINT_LOOKUP_CHUNK = 200


def find_nodes_by_point_ids(
    point_ids: list[str],
    db_path: str | None = None,
    *,
    scope_filter: Any = None,
) -> dict[str, dict[str, Any]]:
    """Resolve Qdrant point, legacy or node ids to canonical cold nodes.

    Cold recall returns the Qdrant point id; callers and graph edges address
    nodes by ``node_id``. One batched lookup maps every alias a point was ever
    stored under, avoiding a connection per hit.
    """
    ids = [point_id for point_id in dict.fromkeys(point_ids) if point_id]
    if not ids:
        return {}
    try:
        with connect(db_path, readonly=True) as connection:
            rows: list[sqlite3.Row] = []
            for start in range(0, len(ids), _POINT_LOOKUP_CHUNK):
                chunk = ids[start : start + _POINT_LOOKUP_CHUNK]
                marks = ",".join("?" for _ in chunk)
                rows.extend(
                    connection.execute(
                        f"SELECT {', '.join(NODE_FIELDS)} FROM memory_nodes "
                        "WHERE layer='cold' AND ("
                        f"node_id IN ({marks}) OR (json_valid(metadata) AND ("
                        f"json_extract(metadata, '$.point_id') IN ({marks}) OR "
                        f"json_extract(metadata, '$.legacy_id') IN ({marks}) OR "
                        "EXISTS (SELECT 1 FROM json_each(memory_nodes.metadata, "
                        "'$.legacy_ids') WHERE json_each.value IN (" + marks + ")))))",
                        (*chunk, *chunk, *chunk, *chunk),
                    ).fetchall()
                )
    except (OSError, sqlite3.Error):
        return {}
    effective = _effective_scope_filter(scope_filter)
    scope_check = None
    if effective is not None:
        from agent_gateway.core.scope import node_visible

        scope_check = node_visible
    requested = set(ids)
    resolved: dict[str, dict[str, Any]] = {}
    for row in rows:
        node = _decode(row)
        if node is None:
            continue
        if scope_check is not None and not scope_check(node, effective):
            continue
        meta = node.get("metadata")
        aliases: list[Any] = [
            node.get("node_id"),
            meta.get("point_id") if isinstance(meta, dict) else None,
            meta.get("legacy_id") if isinstance(meta, dict) else None,
        ]
        if isinstance(meta, dict):
            legacy = meta.get("legacy_ids")
            if isinstance(legacy, list):
                aliases.extend(legacy)
        for alias in aliases:
            text = str(alias or "")
            if text and text in requested:
                resolved[text] = node
    return resolved


def list_nodes(
    *,
    layer: str = "",
    status: str = "",
    limit: int = 500,
    offset: int = 0,
    readonly: bool = False,
    db_path: str | None = None,
    scope_filter: Any = None,
) -> list[dict[str, Any]]:
    sql = f"SELECT {', '.join(NODE_FIELDS)} FROM memory_nodes WHERE 1=1"
    params: list[object] = []
    if layer:
        sql += " AND layer=?"
        params.append(layer)
    if status:
        sql += " AND status=?"
        params.append(status)
    effective = _effective_scope_filter(scope_filter)
    if effective is not None:
        from agent_gateway.core.scope import legacy_unscoped_visible

        allowed = list(effective.readable_scope_ids)
        marks = ",".join("?" for _ in allowed)
        scope_cond = (
            f"(owner_scope_id IN ({marks}) OR visibility_scope_id IN ({marks}))"
        )
        params.extend([*allowed, *allowed])
        if legacy_unscoped_visible():
            scope_cond += (
                " OR ((owner_scope_id IS NULL OR owner_scope_id='') "
                "AND (visibility_scope_id IS NULL OR visibility_scope_id=''))"
            )
        sql += f" AND ({scope_cond})"
    sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    path = db_path or str(graph_db_path())
    opener = readonly_connect if readonly else connect
    with opener(path) as connection:
        rows = connection.execute(sql, params).fetchall()
    nodes = [node for node in (_decode(row) for row in rows) if node]
    effective = _effective_scope_filter(scope_filter)
    if effective is not None:
        from agent_gateway.core.scope import node_visible

        nodes = [node for node in nodes if node_visible(node, effective)]
    return nodes


def count_nodes(db_path: str | None = None) -> int:
    with connect(db_path) as connection:
        return int(
            connection.execute("SELECT COUNT(*) FROM memory_nodes").fetchone()[0]
        )


def anchor_judgment_stats(db_path: str | None = None) -> dict[str, Any]:
    """Count active fact edges whose v7 anchor judgment is still missing."""
    try:
        with connect(db_path) as connection:
            row = connection.execute(
                "SELECT COUNT(*), "
                "SUM(CASE WHEN anchor_worthy IS NULL THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN anchor_worthy=1 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN anchor_worthy=0 THEN 1 ELSE 0 END) "
                "FROM memory_edges WHERE type='fact' AND valid_to IS NULL"
            ).fetchone()
    except Exception as e:  # noqa: BLE001 - diagnostics must not break recall
        logger.warning(f"[memory-store] anchor judgment stats failed: {e}")
        return {
            "total": 0,
            "unjudged": 0,
            "judged": 0,
            "anchor_worthy": 0,
            "non_anchor": 0,
            "ratio": 0.0,
            "needs_backfill": False,
        }
    total = int(row[0] or 0)
    unjudged = int(row[1] or 0)
    worthy = int(row[2] or 0)
    non_anchor = int(row[3] or 0)
    return {
        "total": total,
        "unjudged": unjudged,
        "judged": max(0, total - unjudged),
        "anchor_worthy": worthy,
        "non_anchor": non_anchor,
        "ratio": round(unjudged / total, 4) if total else 0.0,
        "needs_backfill": unjudged > 0,
    }
