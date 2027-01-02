"""Schema v13 owner_user_id migration, backup and legacy shared self handling."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_gateway.core.principal import ScopeFilter
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import anchor_facts, store
from agent_gateway.services.memory.self_migration_v13 import migrate_owner_user_v13


def _v12_schema() -> str:
    schema = store.SCHEMA
    for line in (
        "  owner_user_id TEXT NOT NULL DEFAULT '',\n",
        "CREATE INDEX IF NOT EXISTS idx_entities_owner ON entities(scope_id, owner_user_id);\n",
        "CREATE INDEX IF NOT EXISTS idx_anchors_owner ON anchors(scope_id, owner_user_id);\n",
        "CREATE INDEX IF NOT EXISTS idx_aliases_owner ON entity_aliases(scope_id, owner_user_id);\n",
    ):
        schema = schema.replace(line, "")
    schema = schema.replace(
        "UNIQUE(scope_id, name, owner_user_id)", "UNIQUE(scope_id, name)"
    )
    schema = schema.replace(
        "CREATE TABLE IF NOT EXISTS anchors (\n"
        "  entity_id TEXT NOT NULL,\n"
        "  kind TEXT NOT NULL DEFAULT '',\n",
        "CREATE TABLE IF NOT EXISTS anchors (\n"
        "  entity_id TEXT NOT NULL,\n"
        "  kind TEXT NOT NULL DEFAULT '',\n"
        "  scope TEXT NOT NULL DEFAULT '',\n",
    )
    schema = schema.replace(
        "CREATE TABLE IF NOT EXISTS entity_aliases (\n"
        "  alias_key TEXT NOT NULL,\n"
        "  entity_id TEXT NOT NULL,\n"
        "  alias TEXT NOT NULL,\n"
        "  created_at TEXT NOT NULL,\n"
        "  role TEXT NOT NULL DEFAULT '',\n"
        "  source TEXT NOT NULL DEFAULT '',\n"
        "  scope_id TEXT NOT NULL DEFAULT '',\n",
        "CREATE TABLE IF NOT EXISTS entity_aliases (\n"
        "  alias_key TEXT NOT NULL,\n"
        "  entity_id TEXT NOT NULL,\n"
        "  alias TEXT NOT NULL,\n"
        "  created_at TEXT NOT NULL,\n"
        "  role TEXT NOT NULL DEFAULT '',\n"
        "  source TEXT NOT NULL DEFAULT '',\n"
        "  scope TEXT NOT NULL DEFAULT '',\n"
        "  scope_id TEXT NOT NULL DEFAULT '',\n",
    )
    schema = schema.replace(
        "PRIMARY KEY (entity_id, scope_id, owner_user_id)",
        "PRIMARY KEY (entity_id, scope_id)",
    )
    schema = schema.replace(
        "PRIMARY KEY (alias_key, scope_id, owner_user_id)",
        "PRIMARY KEY (alias_key, scope_id, scope)",
    )
    return schema


class SchemaV13MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db = self.base / "graph.sqlite"
        self.personal = "personal:tenant-a:alice"
        self.shared = "tenant:tenant-a"
        self.legacy_scope = "tenant:tenant-b"
        self.old_personal = anchor_facts.legacy_self_entity_id(self.personal)
        self.old_shared = anchor_facts.legacy_self_entity_id(self.shared)
        self.old_legacy = anchor_facts.legacy_self_entity_id(self.legacy_scope)
        self._build_v12()

    def _build_v12(self) -> None:
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(_v12_schema())
            conn.execute("PRAGMA user_version=12")
            now = "2026-01-01T00:00:00"
            for eid, name, scope in (
                (self.old_personal, "self", self.personal),
                (self.old_shared, "self", self.shared),
                (self.old_legacy, "self#legacy", self.legacy_scope),
                ("person:alice-friend", "alice-friend", self.personal),
                ("person:bob-friend", "bob-friend", self.shared),
                ("person:legacy-fact", "legacy-fact", self.legacy_scope),
            ):
                conn.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at, scope_id) VALUES (?, ?, 'person', '[]', '{}', ?, ?, ?)",
                    (eid, name, now, now, scope),
                )
            for eid, scope_id, scope_label in (
                (self.old_personal, self.personal, "alice"),
                (self.old_shared, self.shared, ""),
                (self.old_legacy, self.legacy_scope, ""),
            ):
                conn.execute(
                    "INSERT INTO anchors (entity_id, kind, scope, priority, status, "
                    "protected, implicit, role, use_count, created_at, updated_at, "
                    "metadata, scope_id) VALUES (?, 'person', ?, 10, 'active', 1, 1, "
                    "'self', 0, ?, ?, '{}', ?)",
                    (eid, scope_label, now, now, scope_id),
                )
                conn.execute(
                    "INSERT INTO entity_aliases (alias_key, scope, entity_id, alias, "
                    "created_at, role, source, scope_id) VALUES ('self', ?, ?, 'self', ?, "
                    "'self_label', 'reserved', ?)",
                    (scope_label, eid, now, scope_id),
                )
            for from_id, to_id, scope in (
                (self.old_personal, "person:alice-friend", self.personal),
                (self.old_shared, "person:bob-friend", self.shared),
                (self.old_legacy, "person:legacy-fact", self.legacy_scope),
            ):
                conn.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "created_at, scope_id) VALUES (?, ?, 'fact', 'likes', ?, ?)",
                    (from_id, to_id, now, scope),
                )
            conn.execute(
                "INSERT INTO memory_nodes (node_id, layer, status, content_hash, "
                "created_at, updated_at, metadata, owner_scope_id, visibility_scope_id) "
                "VALUES ('m-bob', 'hot', 'active', 'hash', ?, ?, ?, ?, ?)",
                (
                    now,
                    now,
                    json.dumps({"projection_user_id": "bob"}),
                    self.shared,
                    self.shared,
                ),
            )
            conn.execute(
                "INSERT INTO entity_mentions (entity_id, memory_id, role, confidence, "
                "created_at) VALUES (?, 'm-bob', 'mention', 1.0, ?)",
                (self.old_shared, now),
            )
            conn.commit()
        finally:
            conn.close()

    def _counts(self) -> dict[str, int]:
        conn = sqlite3.connect(self.db)
        try:
            return {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in (
                    "entities",
                    "anchors",
                    "entity_aliases",
                    "entity_mentions",
                    "memory_edges",
                )
            }
        finally:
            conn.close()

    def test_personal_legacy_ids_preserved_and_backup_written(self) -> None:
        before = self._counts()
        ctx = TenantContext("tenant-a", "alice", str(self.base))
        with bind_tenant_context(ctx), store.connect(str(self.db)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            personal = conn.execute(
                "SELECT entity_id, owner_user_id FROM entities WHERE entity_id=?",
                (self.old_personal,),
            ).fetchone()
            facts = conn.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id=? AND type='fact'",
                (self.old_personal,),
            ).fetchone()[0]
        self.assertEqual(version, 14)
        self.assertEqual(personal, (self.old_personal, "alice"))
        self.assertEqual(facts, 1)
        backups = list(self.base.glob("graph.pre-v13-*.sqlite"))
        self.assertEqual(len(backups), 1)
        backup = sqlite3.connect(backups[0])
        try:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 12)
            self.assertEqual(
                backup.execute(
                    "SELECT COUNT(*) FROM entities WHERE entity_id=?",
                    (self.old_personal,),
                ).fetchone()[0],
                1,
            )
        finally:
            backup.close()
        after = self._counts()
        self.assertEqual(before, after)

    def test_attributable_shared_self_rebuilt_for_owner(self) -> None:
        ctx = TenantContext("tenant-a", "bob", str(self.base))
        new_id = anchor_facts.self_entity_id(self.shared, "bob")
        with bind_tenant_context(ctx), store.connect(str(self.db)) as conn:
            old = conn.execute(
                "SELECT 1 FROM entities WHERE entity_id=?", (self.old_shared,)
            ).fetchone()
            row = conn.execute(
                "SELECT owner_user_id, name FROM entities WHERE entity_id=?",
                (new_id,),
            ).fetchone()
            edges = conn.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id=?",
                (new_id,),
            ).fetchone()[0]
            mentions = conn.execute(
                "SELECT COUNT(*) FROM entity_mentions WHERE entity_id=?",
                (new_id,),
            ).fetchone()[0]
            anchor = conn.execute(
                "SELECT owner_user_id FROM anchors WHERE entity_id=? AND scope_id=?",
                (new_id, self.shared),
            ).fetchone()
            self.assertIsNone(old)
            self.assertEqual(
                row, ("bob", anchor_facts.self_entity_name(self.shared, "bob"))
            )
            self.assertEqual(edges, 1)
            self.assertEqual(mentions, 1)
            self.assertEqual(anchor, ("bob",))

    def test_unattributable_shared_self_degraded_and_hidden(self) -> None:
        ctx = TenantContext("tenant-b", "carol", str(self.base))
        with bind_tenant_context(ctx), store.connect(str(self.db)) as conn:
            row = conn.execute(
                "SELECT name, owner_user_id FROM entities WHERE entity_id=?",
                (self.old_legacy,),
            ).fetchone()
            anchor = conn.execute(
                "SELECT role, implicit FROM anchors WHERE entity_id=?",
                (self.old_legacy,),
            ).fetchone()
            facts = conn.execute(
                "SELECT COUNT(*) FROM memory_edges WHERE from_id=? AND type='fact'",
                (self.old_legacy,),
            ).fetchone()[0]
            self.assertIsNotNone(row)
            self.assertNotEqual(str(row[0]).strip().lower(), "self")
            self.assertEqual(anchor, ("legacy_self", 0))
            self.assertEqual(facts, 1)
            scope_filter = ScopeFilter(
                "tenant-b",
                (self.legacy_scope,),
                self.legacy_scope,
                mode="authorized",
            )
            resolved = anchor_facts.resolve_anchor_row(
                conn, "self", "carol", scope_filter=scope_filter
            )
            self.assertIsNone(resolved)
            from agent_gateway.services.memory import anchors

            listed = anchors.list_anchors(
                "",
                scope_filter,
                include_implicit=True,
                connection=conn,
            )
            self.assertFalse(
                any(item["entity_id"] == self.old_legacy for item in listed)
            )

    def test_migration_is_idempotent_and_resumable(self) -> None:
        before = self._counts()
        conn = sqlite3.connect(self.db)
        try:
            store.ensure_columns_v13(conn)
            conn.commit()
            first = migrate_owner_user_v13(conn)
            conn.commit()
            self.assertEqual(first["updated"], 2)
            self.assertEqual(first["legacy"], 1)
            second = migrate_owner_user_v13(conn)
            conn.commit()
            self.assertEqual(second, {"updated": 0, "rebuilt": 0, "legacy": 0})
        finally:
            conn.close()
        # Simulate resuming after a crash before user_version was bumped.
        with store.connect(str(self.db)) as reopened:
            self.assertEqual(reopened.execute("PRAGMA user_version").fetchone()[0], 14)
            self.assertEqual(self._counts(), before)
        self.assertEqual(len(list(self.base.glob("graph.pre-v13-*.sqlite"))), 1)


class SchemaV13MergeConflictTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db = self.base / "graph.sqlite"
        self.shared = "tenant:tenant-a"
        self.new_id = anchor_facts.self_entity_id(self.shared, "bob")
        self._build_v12()

    def _build_v12(self) -> None:
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(_v12_schema())
            conn.execute("PRAGMA user_version=12")
            now = "2026-01-01T00:00:00"
            for eid, name, aliases, metadata in (
                (
                    anchor_facts.legacy_self_entity_id(self.shared),
                    "self",
                    json.dumps(["alias-old"]),
                    json.dumps({"a": 1}),
                ),
                (
                    "legacy-shared-second",
                    "用户",
                    json.dumps(["alias-second"]),
                    json.dumps({"b": 2}),
                ),
                ("person:friend", "friend", "[]", "{}"),
            ):
                conn.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at, scope_id) VALUES (?, ?, 'person', ?, ?, ?, ?, ?)",
                    (eid, name, aliases, metadata, now, now, self.shared),
                )
            conn.execute(
                "INSERT INTO anchors (entity_id, kind, scope, priority, status, "
                "protected, implicit, role, use_count, embedding, embedding_model, "
                "created_at, updated_at, metadata, scope_id) VALUES "
                "(?, 'person', '', 10, 'active', 1, 1, 'self', 1, ?, 'm1', ?, ?, '{}', ?)",
                (
                    anchor_facts.legacy_self_entity_id(self.shared),
                    b"embed-one",
                    now,
                    now,
                    self.shared,
                ),
            )
            conn.execute(
                "INSERT INTO anchors (entity_id, kind, scope, priority, status, "
                "protected, implicit, role, use_count, embedding, embedding_model, "
                "created_at, updated_at, metadata, scope_id) VALUES "
                "(?, 'person', '', 5, 'inactive', 0, 1, 'self', 2, ?, 'm2', ?, ?, '{}', ?)",
                (
                    "legacy-shared-second",
                    b"embed-two",
                    now,
                    now,
                    self.shared,
                ),
            )
            for eid, alias_key, alias in (
                (anchor_facts.legacy_self_entity_id(self.shared), "self", "self"),
                ("legacy-shared-second", "me", "我"),
            ):
                conn.execute(
                    "INSERT INTO entity_aliases (alias_key, scope, entity_id, alias, "
                    "created_at, role, source, scope_id) VALUES (?, '', ?, ?, ?, "
                    "'self_label', 'reserved', ?)",
                    (alias_key, eid, alias, now, self.shared),
                )
            for eid, supports, evidence, valid_to in (
                (
                    anchor_facts.legacy_self_entity_id(self.shared),
                    1,
                    "m1",
                    None,
                ),
                ("legacy-shared-second", 2, "m2", "2026-02-01T00:00:00"),
            ):
                conn.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, "
                    "created_at, metadata, supports, contradicts, scope_id, valid_to) "
                    "VALUES (?, 'person:friend', 'fact', 'likes', 1.0, ?, ?, ?, 0, ?, ?)",
                    (
                        eid,
                        now,
                        json.dumps({"evidence": [evidence]}),
                        supports,
                        self.shared,
                        valid_to,
                    ),
                )
            edge_ids = [
                int(row[0])
                for row in conn.execute(
                    "SELECT edge_id FROM memory_edges ORDER BY edge_id"
                )
            ]
            for edge_id, vector in zip(edge_ids, (b"v1", b"v2"), strict=True):
                conn.execute(
                    "INSERT INTO fact_embeddings (edge_id, model, dims, text_hash, "
                    "vector, updated_at, scope_id) VALUES (?, 'm', 1, 'h', ?, ?, ?)",
                    (edge_id, vector, now, self.shared),
                )
            conn.execute(
                "INSERT INTO anchor_summaries (anchor_id, lang, content, "
                "facts_snapshot, facts_hash, model, prompt_sha256, fact_count, "
                "status, last_error, attempts, updated_at, scope_id) VALUES "
                "(?, 'en', 'shared summary', '[\"fact\"]', 'h', 'm', 'p', 1, 'ok', "
                "'' , 1, ?, ?)",
                (anchor_facts.legacy_self_entity_id(self.shared), now, self.shared),
            )
            conn.execute(
                "INSERT INTO memory_nodes (node_id, layer, status, content_hash, "
                "created_at, updated_at, metadata, owner_scope_id, visibility_scope_id) "
                "VALUES ('m-bob', 'hot', 'active', 'hash', ?, ?, ?, ?, ?)",
                (
                    now,
                    now,
                    json.dumps({"projection_user_id": "bob"}),
                    self.shared,
                    self.shared,
                ),
            )
            for eid, confidence in (
                (anchor_facts.legacy_self_entity_id(self.shared), 0.6),
                ("legacy-shared-second", 0.9),
            ):
                conn.execute(
                    "INSERT INTO entity_mentions (entity_id, memory_id, role, "
                    "confidence, created_at) VALUES (?, 'm-bob', 'mention', ?, ?)",
                    (eid, confidence, now),
                )
            conn.commit()
        finally:
            conn.close()

    def test_conflicting_rows_are_merged_without_data_loss(self) -> None:
        with store.connect(str(self.db)) as conn:
            entities = conn.execute(
                "SELECT entity_id, owner_user_id, aliases, metadata FROM entities "
                "WHERE entity_id IN (?, 'legacy-shared-second')",
                (self.new_id,),
            ).fetchall()
            self.assertEqual(len(entities), 1)
            self.assertEqual(str(entities[0][0]), self.new_id)
            self.assertEqual(str(entities[0][1]), "bob")
            self.assertEqual(
                set(json.loads(entities[0][2])), {"alias-old", "alias-second"}
            )
            self.assertEqual(json.loads(entities[0][3]), {"a": 1, "b": 2})
            anchor_rows = conn.execute(
                "SELECT use_count, priority, status, embedding, owner_user_id "
                "FROM anchors WHERE entity_id=? AND scope_id=?",
                (self.new_id, self.shared),
            ).fetchall()
            self.assertEqual(len(anchor_rows), 1)
            use_count, priority, status, embedding, owner = anchor_rows[0]
            self.assertEqual(use_count, 3)
            self.assertEqual(priority, 10)
            self.assertEqual(status, "active")
            self.assertIsNotNone(embedding)
            self.assertEqual(owner, "bob")
            edges = conn.execute(
                "SELECT edge_id, supports, metadata, valid_to FROM memory_edges "
                "WHERE from_id=? AND to_id='person:friend'",
                (self.new_id,),
            ).fetchall()
            self.assertEqual(len(edges), 1)
            edge_id, supports, raw_meta, valid_to = edges[0]
            self.assertEqual(supports, 3)
            self.assertIsNone(valid_to)
            self.assertEqual(set(json.loads(raw_meta)["evidence"]), {"m1", "m2"})
            emb = conn.execute(
                "SELECT COUNT(*) FROM fact_embeddings WHERE edge_id=?", (edge_id,)
            ).fetchone()[0]
            self.assertEqual(emb, 1)
            mentions = conn.execute(
                "SELECT COUNT(*), MAX(confidence) FROM entity_mentions WHERE entity_id=?",
                (self.new_id,),
            ).fetchone()
            self.assertEqual(tuple(mentions), (1, 0.9))
            aliases = conn.execute(
                "SELECT alias_key FROM entity_aliases WHERE entity_id=? AND scope_id=? "
                "AND owner_user_id='bob' ORDER BY alias_key",
                (self.new_id, self.shared),
            ).fetchall()
            self.assertEqual([row[0] for row in aliases], ["me", "self"])
            summaries = conn.execute(
                "SELECT COUNT(*) FROM anchor_summaries WHERE anchor_id=?",
                (self.new_id,),
            ).fetchone()[0]
            self.assertEqual(summaries, 1)
        # No leftover references to either legacy id.
        conn = sqlite3.connect(self.db)
        try:
            for table, column in (
                ("entities", "entity_id"),
                ("anchors", "entity_id"),
                ("entity_aliases", "entity_id"),
                ("entity_mentions", "entity_id"),
                ("memory_edges", "from_id"),
                ("anchor_summaries", "anchor_id"),
            ):
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column}=?",
                    ("legacy-shared-second",),
                ).fetchone()[0]
                self.assertEqual(count, 0, f"{table}.{column}")
            constraints = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='anchors'"
            ).fetchone()[0]
            self.assertIn("owner_user_id", constraints.split("PRIMARY KEY")[1])
        finally:
            conn.close()


class SchemaV13PersonalOwnerTest(unittest.TestCase):
    def test_email_user_personal_self_owner_matches_runtime_user(self) -> None:
        from agent_gateway.core.principal import ScopeRef, personal_scope_id
        from agent_gateway.services.memory import anchors

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = base / "graph.sqlite"
            user = "alice@example.com"
            scope_id = personal_scope_id("tenant-a", user)
            entity_id = anchor_facts.legacy_self_entity_id(scope_id)
            now = "2026-01-01T00:00:00"
            conn = sqlite3.connect(db)
            try:
                conn.executescript(_v12_schema())
                conn.execute("PRAGMA user_version=12")
                conn.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                    "created_at, updated_at, scope_id) VALUES (?, 'self', 'person', "
                    "'[]', '{}', ?, ?, ?)",
                    (entity_id, now, now, scope_id),
                )
                conn.execute(
                    "INSERT INTO anchors (entity_id, kind, scope, priority, status, "
                    "protected, implicit, role, use_count, created_at, updated_at, "
                    "metadata, scope_id) VALUES (?, 'person', ?, 10, 'active', 1, 1, "
                    "'self', 0, ?, ?, '{}', ?)",
                    (entity_id, user, now, now, scope_id),
                )
                conn.execute(
                    "INSERT INTO entity_aliases (alias_key, scope, entity_id, alias, "
                    "created_at, role, source, scope_id) VALUES ('self', ?, ?, 'self', "
                    "?, 'self_label', 'reserved', ?)",
                    (user, entity_id, now, scope_id),
                )
                conn.commit()
            finally:
                conn.close()
            with store.connect(str(db)) as connection:
                entity = connection.execute(
                    "SELECT owner_user_id FROM entities WHERE entity_id=?",
                    (entity_id,),
                ).fetchone()
                anchor = connection.execute(
                    "SELECT owner_user_id FROM anchors WHERE entity_id=?",
                    (entity_id,),
                ).fetchone()
                alias = connection.execute(
                    "SELECT owner_user_id FROM entity_aliases WHERE entity_id=?",
                    (entity_id,),
                ).fetchone()
                self.assertEqual(entity[0], user)
                self.assertEqual(anchor, (user,))
                self.assertEqual(alias, (user,))
                anchors.ensure_default_anchors(
                    connection=connection,
                    scope=ScopeRef.personal("tenant-a", user),
                )
                count = connection.execute(
                    "SELECT COUNT(*) FROM anchors WHERE entity_id=? AND scope_id=?",
                    (entity_id, scope_id),
                ).fetchone()[0]
                self.assertEqual(count, 1)


class SchemaV13SelfRepairTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "graph.sqlite"
        self.scope = "personal:tenant-a:alice"
        self.user = "alice"
        self.canonical = anchor_facts.self_entity_id(self.scope, self.user)
        self.legacy = "legacy-self-alice"
        self.friend = "person-alice-friend"
        self.now = "2026-01-01T00:00:00"

    def _seed_v13_buggy_state(self, conn: sqlite3.Connection) -> None:
        now = self.now
        conn.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
            "created_at, updated_at, scope_id, owner_user_id) "
            "VALUES (?, 'self', 'person', '[]', '{}', ?, ?, ?, ?)",
            (self.legacy, now, now, self.scope, self.user),
        )
        conn.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
            "created_at, updated_at, scope_id, owner_user_id) "
            "VALUES (?, 'User', 'person', '[]', ?, ?, ?, ?, ?)",
            (
                "tombstone-user",
                json.dumps({"merged_into": self.legacy}),
                now,
                now,
                self.scope,
                self.user,
            ),
        )
        conn.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
            "created_at, updated_at, scope_id, owner_user_id) "
            "VALUES (?, 'friend', 'person', '[]', '{}', ?, ?, ?, ?)",
            (self.friend, now, now, self.scope, self.user),
        )
        conn.execute(
            "INSERT INTO anchors (entity_id, kind, priority, status, "
            "protected, implicit, role, use_count, created_at, updated_at, "
            "metadata, scope_id, owner_user_id) VALUES "
            "(?, 'person', 10, 'active', 1, 1, 'self', 45, ?, ?, '{}', ?, ?)",
            (self.legacy, now, now, self.scope, self.user),
        )
        conn.execute(
            "INSERT INTO anchors (entity_id, kind, priority, status, "
            "protected, implicit, role, use_count, created_at, updated_at, "
            "metadata, scope_id, owner_user_id) VALUES "
            "(?, 'person', 10, 'active', 1, 1, 'self', 0, ?, ?, '{}', ?, '')",
            (self.canonical, now, now, self.scope),
        )
        conn.execute(
            "INSERT INTO anchors (entity_id, kind, priority, status, "
            "protected, implicit, role, use_count, created_at, updated_at, "
            "metadata, scope_id, owner_user_id) VALUES "
            "(?, 'person', 10, 'active', 1, 1, 'self', 0, ?, ?, '{}', ?, ?)",
            (self.canonical, now, now, self.scope, self.user),
        )
        conn.execute(
            "INSERT INTO entity_aliases (alias_key, entity_id, alias, "
            "created_at, role, source, scope_id, owner_user_id) VALUES "
            "('我', ?, '我', ?, 'self_ref', 'entity_extract', ?, ?)",
            (self.legacy, now, self.scope, self.user),
        )
        conn.execute(
            "INSERT INTO entity_aliases (alias_key, entity_id, alias, "
            "created_at, role, source, scope_id, owner_user_id) VALUES "
            "('self', ?, 'self', ?, 'self_label', 'reserved', ?, '')",
            (self.canonical, now, self.scope),
        )
        conn.execute(
            "INSERT INTO entity_aliases (alias_key, entity_id, alias, "
            "created_at, role, source, scope_id, owner_user_id) VALUES "
            "('self', ?, 'self', ?, 'self_label', 'reserved', ?, ?)",
            (self.canonical, now, self.scope, self.user),
        )
        conn.execute(
            "INSERT INTO anchors (entity_id, kind, priority, status, "
            "protected, implicit, role, use_count, created_at, updated_at, "
            "metadata, scope_id, owner_user_id) VALUES "
            "('tombstone-user', '', 5, 'merged', 0, 0, '', 0, ?, ?, ?, ?, ?)",
            (
                now,
                now,
                json.dumps({"merged_into": self.legacy}),
                self.scope,
                self.user,
            ),
        )
        conn.execute(
            "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
            "created_at, scope_id) VALUES (?, ?, 'fact', 'likes', ?, ?)",
            (self.legacy, self.friend, now, self.scope),
        )
        conn.execute(
            "INSERT INTO entity_mentions (entity_id, memory_id, role, "
            "confidence, created_at) VALUES (?, 'm-1', 'mention', 1.0, ?)",
            (self.legacy, now),
        )
        conn.execute(
            "INSERT INTO anchor_summaries (anchor_id, lang, content, "
            "facts_snapshot, facts_hash, model, prompt_sha256, fact_count, "
            "status, last_error, attempts, updated_at, scope_id) VALUES "
            "(?, 'zh-Hans', 'summary', '[]', 'hash', 'model', 'sha', 1, 'ok', '', 0, ?, ?)",
            (self.legacy, now, self.scope),
        )

    def _assert_repaired(self, conn: sqlite3.Connection) -> None:
        entity = conn.execute(
            "SELECT name, owner_user_id FROM entities WHERE entity_id=?",
            (self.canonical,),
        ).fetchone()
        self.assertEqual(entity, ("self", self.user))
        self.assertIsNone(
            conn.execute(
                "SELECT 1 FROM entities WHERE entity_id=?", (self.legacy,)
            ).fetchone()
        )
        tombstone = conn.execute(
            "SELECT metadata FROM entities WHERE entity_id='tombstone-user'"
        ).fetchone()
        self.assertEqual(json.loads(tombstone[0])["merged_into"], self.canonical)
        anchors = conn.execute(
            "SELECT entity_id, owner_user_id, use_count, role, status FROM anchors "
            "WHERE scope_id=? AND status='active'",
            (self.scope,),
        ).fetchall()
        self.assertEqual(
            anchors,
            [(self.canonical, self.user, 45, "self", "active")],
        )
        merged_anchor = conn.execute(
            "SELECT metadata FROM anchors WHERE entity_id='tombstone-user'"
        ).fetchone()
        self.assertEqual(json.loads(merged_anchor[0])["merged_into"], self.canonical)
        bad_aliases = conn.execute(
            "SELECT COUNT(*) FROM entity_aliases WHERE entity_id=? "
            "AND owner_user_id<>?",
            (self.canonical, self.user),
        ).fetchone()[0]
        self.assertEqual(bad_aliases, 0)
        aliases = conn.execute(
            "SELECT DISTINCT alias FROM entity_aliases WHERE entity_id=? "
            "AND owner_user_id=? ORDER BY alias",
            (self.canonical, self.user),
        ).fetchall()
        self.assertEqual([row[0] for row in aliases], ["self", "我"])
        edges = conn.execute(
            "SELECT from_id, to_id FROM memory_edges WHERE predicate='likes'"
        ).fetchall()
        self.assertEqual(edges, [(self.canonical, self.friend)])
        mentions = conn.execute(
            "SELECT entity_id FROM entity_mentions WHERE memory_id='m-1'"
        ).fetchall()
        self.assertEqual(mentions, [(self.canonical,)])
        summary = conn.execute(
            "SELECT anchor_id FROM anchor_summaries WHERE content='summary'"
        ).fetchall()
        self.assertEqual(summary, [(self.canonical,)])

    def test_store_connect_repairs_existing_v13_state(self) -> None:
        with store.connect(str(self.db)) as conn:
            self._seed_v13_buggy_state(conn)
            conn.commit()
        with store.connect(str(self.db)) as conn:
            self._assert_repaired(conn)
            before = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        with store.connect(str(self.db)) as conn:
            self._assert_repaired(conn)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0],
                before,
            )

    def test_upsert_self_reconciles_before_unique_conflict(self) -> None:
        from agent_gateway.core.principal import ScopeRef
        from agent_gateway.core.scope import bind_identity
        from agent_gateway.core.principal import (
            Principal,
            ScopeFilter,
            personal_scope_id,
        )

        with store.connect(str(self.db)) as conn:
            self._seed_v13_buggy_state(conn)
            conn.commit()
            principal = Principal(
                tenant_id="tenant-a",
                user_id=self.user,
                readable_scope_ids=(self.scope,),
                writable_scope_ids=(self.scope,),
                active_scope_id=self.scope,
                mode="local",
            )
            ref = ScopeRef.personal("tenant-a", self.user)
            filt = ScopeFilter("tenant-a", (self.scope,), self.scope, mode="personal")
            _ = personal_scope_id("tenant-a", self.user)
            with bind_identity(principal, ref, filt):
                from agent_gateway.services.memory import entities

                written = entities.upsert_entities(
                    conn,
                    "m-new",
                    {"entities": [{"name": "self", "role": "self", "aliases": ["我"]}]},
                )
            self.assertEqual(written, 1)
            self._assert_repaired(conn)

    def test_ensure_default_anchors_avoids_orphan_anchor(self) -> None:
        from agent_gateway.core.principal import ScopeRef
        from agent_gateway.services.memory import anchors

        with store.connect(str(self.db)) as conn:
            self._seed_v13_buggy_state(conn)
            conn.commit()
            anchors.ensure_default_anchors(
                connection=conn,
                scope=ScopeRef.personal("tenant-a", self.user),
            )
            self._assert_repaired(conn)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id=?", (self.canonical,)
                ).fetchone()
            )

    def test_fresh_v12_migration_reconciles_legacy_self_id(self) -> None:
        user = "alice"
        scope = self.scope
        legacy = self.legacy
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(_v12_schema())
            conn.execute("PRAGMA user_version=12")
            now = self.now
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id) VALUES (?,'self','person','[]','{}',?,?,?)",
                (legacy, now, now, scope),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id) VALUES (?,'User','person','[]',?,?,?,?)",
                (
                    "tombstone-user",
                    json.dumps({"merged_into": legacy}),
                    now,
                    now,
                    scope,
                ),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id) VALUES (?,'friend','person','[]','{}',?,?,?)",
                (self.friend, now, now, scope),
            )
            conn.execute(
                "INSERT INTO anchors (entity_id, kind, scope, priority, status, "
                "protected, implicit, role, use_count, created_at, updated_at, "
                "metadata, scope_id) VALUES (?,'person','alice',10,'active',1,1,"
                "'self',5,?,?,'{}',?)",
                (legacy, now, now, scope),
            )
            conn.execute(
                "INSERT INTO entity_aliases (alias_key, scope, entity_id, alias, "
                "created_at, role, source, scope_id) VALUES ('我','',?,?,?,'self_ref',"
                "'entity_extract',?)",
                (legacy, "我", now, scope),
            )
            conn.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                "created_at, scope_id) VALUES (?, ?, 'fact', 'likes', ?, ?)",
                (legacy, self.friend, now, scope),
            )
            conn.execute(
                "INSERT INTO entity_mentions (entity_id, memory_id, role, "
                "confidence, created_at) VALUES (?, 'm-1', 'mention', 1.0, ?)",
                (legacy, now),
            )
            conn.commit()
        finally:
            conn.close()
        canonical = anchor_facts.self_entity_id(scope, user)
        with store.connect(str(self.db)) as conn:
            entity = conn.execute(
                "SELECT name, owner_user_id FROM entities WHERE entity_id=?",
                (canonical,),
            ).fetchone()
            self.assertEqual(entity, ("self", user))
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id=?", (legacy,)
                ).fetchone()
            )
            tombstone = conn.execute(
                "SELECT metadata FROM entities WHERE entity_id='tombstone-user'"
            ).fetchone()
            self.assertEqual(json.loads(tombstone[0])["merged_into"], canonical)
            anchors = conn.execute(
                "SELECT entity_id, owner_user_id, use_count FROM anchors "
                "WHERE scope_id=?",
                (scope,),
            ).fetchall()
            self.assertEqual(anchors, [(canonical, user, 5)])
            edges = conn.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='likes'"
            ).fetchall()
            self.assertEqual(edges, [(canonical,)])
            mentions = conn.execute(
                "SELECT entity_id FROM entity_mentions WHERE memory_id='m-1'"
            ).fetchall()
            self.assertEqual(mentions, [(canonical,)])

    def test_ensure_entity_reconciles_before_unique_conflict(self) -> None:
        from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
        from agent_gateway.core.scope import bind_identity
        from agent_gateway.services.memory import entities

        with store.connect(str(self.db)) as conn:
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, 'self', 'person', '[]', '{}', ?, ?, ?, ?)",
                ("legacy-self-conflict", self.now, self.now, self.scope, self.user),
            )
            conn.commit()
            principal = Principal(
                tenant_id="tenant-a",
                user_id=self.user,
                readable_scope_ids=(self.scope,),
                writable_scope_ids=(self.scope,),
                active_scope_id=self.scope,
                mode="local",
            )
            ref = ScopeRef.personal("tenant-a", self.user)
            filt = ScopeFilter("tenant-a", (self.scope,), self.scope, mode="personal")
            with bind_identity(principal, ref, filt):
                key = entities._ensure_entity(
                    conn, "self", self.now, scope_id=self.scope
                )
            self.assertEqual(key, self.canonical)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id=?", (self.canonical,)
                ).fetchone()
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id='legacy-self-conflict'"
                ).fetchone()
            )

    def test_shared_degraded_legacy_self_is_not_absorbed(self) -> None:
        from agent_gateway.core.principal import ScopeRef
        from agent_gateway.services.memory import anchors

        scope = "tenant:acme"
        legacy = anchor_facts.legacy_self_entity_id(scope)
        legacy_name = f"self#legacy:{legacy}"
        friend = "shared-friend"
        with store.connect(str(self.db)) as conn:
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, ?, 'person', '[]', '{}', ?, ?, ?, '')",
                (legacy, legacy_name, self.now, self.now, scope),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, 'friend', 'person', '[]', '{}', ?, ?, ?, '')",
                (friend, self.now, self.now, scope),
            )
            conn.execute(
                "INSERT INTO anchors (entity_id, kind, priority, status, "
                "protected, implicit, role, use_count, created_at, updated_at, "
                "metadata, scope_id, owner_user_id) VALUES "
                "(?, 'person', 5, 'active', 0, 0, 'legacy_self', 3, ?, ?, '{}', ?, '')",
                (legacy, self.now, self.now, scope),
            )
            conn.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                "created_at, scope_id) VALUES (?, ?, 'fact', 'likes', ?, ?)",
                (legacy, friend, self.now, scope),
            )
            conn.commit()
        with store.connect(str(self.db)) as conn:
            canonical = anchors.ensure_default_anchors(
                connection=conn, scope=ScopeRef("acme", scope, "bob")
            )
            legacy_row = conn.execute(
                "SELECT name, owner_user_id FROM entities WHERE entity_id=?",
                (legacy,),
            ).fetchone()
            self.assertEqual(legacy_row, (legacy_name, ""))
            anchor = conn.execute(
                "SELECT entity_id, role, owner_user_id FROM anchors WHERE entity_id=?",
                (legacy,),
            ).fetchall()
            self.assertEqual(anchor, [(legacy, "legacy_self", "")])
            edges = conn.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='likes'"
            ).fetchall()
            self.assertEqual(edges, [(legacy,)])
            canonical_anchor = conn.execute(
                "SELECT role, status, owner_user_id FROM anchors "
                "WHERE entity_id=? AND scope_id=?",
                (canonical, scope),
            ).fetchone()
            self.assertEqual(canonical_anchor, ("self", "active", "bob"))
            self.assertNotIn(
                canonical,
                [
                    str(row[0])
                    for row in conn.execute(
                        "SELECT from_id FROM memory_edges WHERE predicate='likes'"
                    ).fetchall()
                ],
            )

    def test_repair_merges_unanchored_legacy_self_entity(self) -> None:
        canonical = self.canonical
        with store.connect(str(self.db)) as conn:
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, 'self', 'person', '[]', '{}', ?, ?, ?, ?)",
                (canonical, self.now, self.now, self.scope, self.user),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES (?, 'friend', 'person', '[]', '{}', ?, ?, ?, ?)",
                (self.friend, self.now, self.now, self.scope, self.user),
            )
            conn.execute(
                "INSERT INTO anchors (entity_id, kind, priority, status, "
                "protected, implicit, role, use_count, created_at, updated_at, "
                "metadata, scope_id, owner_user_id) VALUES "
                "(?, 'person', 10, 'active', 1, 1, 'self', 0, ?, ?, '{}', ?, ?)",
                (canonical, self.now, self.now, self.scope, self.user),
            )
            conn.execute(
                "INSERT INTO entity_aliases (alias_key, entity_id, alias, "
                "created_at, role, source, scope_id, owner_user_id) VALUES "
                "('self', ?, 'self', ?, 'self_label', 'reserved', ?, ?)",
                (canonical, self.now, self.scope, self.user),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at, scope_id, owner_user_id) "
                "VALUES ('legacy-me', 'self', 'person', '[]', '{}', ?, ?, ?, '')",
                (self.now, self.now, self.scope),
            )
            conn.execute(
                "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                "created_at, scope_id) VALUES ('legacy-me', ?, 'fact', 'likes', ?, ?)",
                (self.friend, self.now, self.scope),
            )
            conn.execute(
                "INSERT INTO entity_mentions (entity_id, memory_id, role, "
                "confidence, created_at) VALUES ('legacy-me', 'm-me', 'mention', 1.0, ?)",
                (self.now,),
            )
            conn.commit()
        with store.connect(str(self.db)) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id='legacy-me'"
                ).fetchone()
            )
            edges = conn.execute(
                "SELECT from_id FROM memory_edges WHERE predicate='likes'"
            ).fetchall()
            self.assertEqual(edges, [(canonical,)])
            mentions = conn.execute(
                "SELECT entity_id FROM entity_mentions WHERE memory_id='m-me'"
            ).fetchall()
            self.assertEqual(mentions, [(canonical,)])
            entity = conn.execute(
                "SELECT name, owner_user_id FROM entities WHERE entity_id=?",
                (canonical,),
            ).fetchone()
            self.assertEqual(entity, ("self", self.user))


if __name__ == "__main__":
    unittest.main()
