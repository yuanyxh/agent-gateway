"""Maintenance cleanup: entity purge, sync vacuum and schema v14 scope drop."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import consolidate, entities, store
from agent_gateway.services.memory.sync_store import SyncStore


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class UnreferencedEntityPurgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "graph.sqlite")

    def _seed(self, conn: sqlite3.Connection) -> None:
        now = "2026-01-01T00:00:00"
        ids = {
            "orphan": "orphan",
            "mentioned": "mentioned",
            "anchored": "anchored",
            "aliased": "aliased",
            "merge_source": "merge-source",
            "merge_target": "merge-target",
            "proposal_source": "proposal-source",
            "proposal_target": "proposal-target",
            "edged": "edged",
        }
        for entity_id in ids.values():
            conn.execute(
                "INSERT INTO entities (entity_id, name, type, aliases, metadata, "
                "created_at, updated_at) VALUES (?, ?, 'person', '[]', '{}', ?, ?)",
                (entity_id, entity_id, now, now),
            )
        conn.execute(
            "INSERT INTO entity_mentions (entity_id, memory_id, role, confidence, "
            "created_at) VALUES ('mentioned', 'm1', 'mention', 1.0, ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO anchors (entity_id, kind, priority, status, created_at, "
            "updated_at) VALUES ('anchored', 'person', 5, 'active', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO entity_aliases (alias_key, entity_id, alias, created_at) "
            "VALUES ('aliased-alias', 'aliased', 'aliased-alias', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO entity_merges (source_id, target_id, decision, merged_at) "
            "VALUES ('merge-source', 'merge-target', 'auto', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO entity_merge_proposals (source_id, target_id, created_at) "
            "VALUES ('proposal-source', 'proposal-target', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO memory_edges (from_id, to_id, type, created_at) "
            "VALUES ('edged', 'mentioned', 'fact', ?)",
            (now,),
        )

    def test_purges_only_entities_without_any_reference(self) -> None:
        with store.connect(self.db) as conn:
            self._seed(conn)
            self.assertEqual(
                entities.purge_unreferenced_entities(conn, dry_run=True), 1
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id='orphan'"
                ).fetchone()
            )
            self.assertEqual(entities.purge_unreferenced_entities(conn), 1)
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id='orphan'"
                ).fetchone()
            )
            remaining = {
                str(row[0])
                for row in conn.execute("SELECT entity_id FROM entities").fetchall()
            }
            self.assertEqual(
                remaining,
                {
                    "mentioned",
                    "anchored",
                    "aliased",
                    "edged",
                    "merge-source",
                    "merge-target",
                    "proposal-source",
                    "proposal-target",
                },
            )
            self.assertEqual(entities.purge_unreferenced_entities(conn), 0)

    def test_merge_referenced_entities_are_never_deleted(self) -> None:
        with store.connect(self.db) as conn:
            self._seed(conn)
            conn.execute("DELETE FROM entity_mentions")
            conn.execute("DELETE FROM anchors")
            conn.execute("DELETE FROM entity_aliases")
            self.assertEqual(
                entities.purge_unreferenced_entities(conn, dry_run=True), 3
            )
            self.assertEqual(entities.purge_unreferenced_entities(conn), 3)
            remaining = {
                str(row[0])
                for row in conn.execute("SELECT entity_id FROM entities").fetchall()
            }
            self.assertEqual(
                remaining,
                {
                    "edged",
                    "mentioned",
                    "merge-source",
                    "merge-target",
                    "proposal-source",
                    "proposal-target",
                },
            )

    def test_weekly_maintenance_purges_and_vacuums(self) -> None:
        with store.connect(self.db) as conn:
            self._seed(conn)
        with (
            mock.patch.object(
                consolidate,
                "detect_contradictions",
                new=mock.AsyncMock(return_value={"pairs": 0, "disputes": 0}),
            ),
            mock.patch.object(consolidate, "forget_expired", return_value=0),
            mock.patch.object(store, "vacuum") as vacuum,
        ):
            result = asyncio.run(consolidate.run_weekly(db_path=self.db))
        self.assertEqual(result["unreferenced_entities"], 1)
        vacuum.assert_called_once()
        with store.connect(self.db) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id='orphan'"
                ).fetchone()
            )

    def test_weekly_dry_run_skips_entity_purge(self) -> None:
        with store.connect(self.db) as conn:
            self._seed(conn)
        with (
            mock.patch.object(
                consolidate,
                "detect_contradictions",
                new=mock.AsyncMock(return_value={"pairs": 0, "disputes": 0}),
            ),
            mock.patch.object(store, "vacuum") as vacuum,
        ):
            result = asyncio.run(consolidate.run_weekly(db_path=self.db, dry_run=True))
        self.assertEqual(result["unreferenced_entities"], 0)
        vacuum.assert_not_called()
        with store.connect(self.db) as conn:
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM entities WHERE entity_id='orphan'"
                ).fetchone()
            )


class SyncStoreVacuumTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = _Clock(1_000_000.0)
        self.ctx = TenantContext("local", "u1", str(self.root))
        self.store = SyncStore(self.ctx, now_fn=self.clock)

    def _insert_history(self, store: SyncStore) -> None:
        scope = store._scope_id()
        store.enqueue_intent("hot", "keep-src", "upsert", 1, "keep")
        old_job = store.enqueue_intent("hot", "old-src", "upsert", 1, "old")
        store.ack(old_job)
        now = self.clock.now
        old = now - 6 * 86400.0
        recent = now - 4 * 86400.0
        with sqlite3.connect(store.path) as conn:
            conn.execute(
                "UPDATE memory_projection_outbox SET updated_at=? WHERE job_id=?",
                (old, old_job),
            )
            conn.executemany(
                "INSERT INTO memory_projection_scans "
                "(scan_id, tenant_id, user_id, scope_id, status, started_at, "
                "updated_at, completed_at) VALUES (?, ?, ?, ?, 'complete', ?, ?, ?)",
                [
                    ("old-scan", store.tenant_id, store.user_id, scope, old, old, old),
                    (
                        "recent-scan",
                        store.tenant_id,
                        store.user_id,
                        scope,
                        recent,
                        recent,
                        recent,
                    ),
                ],
            )
            conn.executemany(
                "INSERT INTO memory_projection_scan_seen "
                "(scan_id, layer, source_id, first_seen_at, last_seen_at) "
                "VALUES (?, 'hot', ?, ?, ?)",
                [
                    ("old-scan", "o1", old, old),
                    ("recent-scan", "r1", recent, recent),
                ],
            )

    def test_prune_defaults_to_five_days_and_vacuums_only_after_deletion(self) -> None:
        self._insert_history(self.store)
        with mock.patch.object(
            SyncStore, "vacuum", autospec=True, return_value=True
        ) as vacuum:
            summary = self.store.prune_history()
            self.assertEqual(
                summary,
                {
                    "scans": 1,
                    "scan_seen": 1,
                    "outbox_done": 1,
                    "truncated": False,
                    "remaining": 0,
                    "next_cursor": "",
                },
            )
            self.assertEqual(vacuum.call_count, 1)
            second = self.store.prune_history()
            self.assertEqual(
                second,
                {
                    "scans": 0,
                    "scan_seen": 0,
                    "outbox_done": 0,
                    "truncated": False,
                    "remaining": 0,
                    "next_cursor": "",
                },
            )
            self.assertEqual(vacuum.call_count, 1)
        with sqlite3.connect(self.store.path) as conn:
            scans = {
                str(row[0])
                for row in conn.execute(
                    "SELECT scan_id FROM memory_projection_scans"
                ).fetchall()
            }
            seen = {
                str(row[0])
                for row in conn.execute(
                    "SELECT source_id FROM memory_projection_scan_seen"
                ).fetchall()
            }
            states = {
                str(row[0])
                for row in conn.execute(
                    "SELECT state FROM memory_projection_outbox"
                ).fetchall()
            }
        self.assertEqual(scans, {"recent-scan"})
        self.assertEqual(seen, {"r1"})
        self.assertEqual(states, {"pending"})

    def test_vacuum_reclaims_space_and_uses_tenant_path(self) -> None:
        other = SyncStore(
            TenantContext("local", "u2", str(self.root / "other")), now_fn=self.clock
        )
        other.enqueue_intent("hot", "other", "upsert", 1, "digest")
        self._insert_history(self.store)
        with sqlite3.connect(self.store.path) as conn:
            conn.executemany(
                "INSERT INTO memory_projection_scan_seen "
                "(scan_id, layer, source_id, payload_digest, first_seen_at, "
                "last_seen_at) VALUES ('recent-scan', 'hot', ?, ?, 0, 0)",
                [(f"big-{i}", "x" * 100_000) for i in range(10)],
            )
        with mock.patch.object(SyncStore, "vacuum", autospec=True, return_value=True):
            self.store.prune_history()
        # Remove the bulky recent rows directly, then vacuum on the tenant file.
        with sqlite3.connect(self.store.path) as conn:
            conn.execute(
                "DELETE FROM memory_projection_scan_seen WHERE source_id LIKE 'big-%'"
            )
        self.assertNotEqual(self.store.path, other.path)
        before = other.path.read_bytes()
        self.assertTrue(self.store.vacuum())
        with sqlite3.connect(self.store.path) as conn:
            freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        self.assertEqual(int(freelist), 0)
        self.assertEqual(str(integrity), "ok")
        self.assertEqual(other.path.read_bytes(), before)

    def test_vacuum_lock_is_skipped_without_raising(self) -> None:
        self.store.enqueue_intent("hot", "src", "upsert", 1, "digest")
        locker = sqlite3.connect(self.store.path)
        try:
            locker.execute("BEGIN IMMEDIATE")
            self.assertFalse(self.store.vacuum())
        finally:
            locker.rollback()
            locker.close()

    def test_prune_batches_with_cursor_and_preserves_running_scan(self) -> None:
        self.store.enqueue_intent("hot", "init", "upsert", 1, "digest")
        scope = self.store._scope_id()
        now = self.clock.now
        day = 86400.0
        with sqlite3.connect(self.store.path) as conn:
            conn.executemany(
                "INSERT INTO memory_projection_scans "
                "(scan_id, tenant_id, user_id, scope_id, status, started_at, "
                "updated_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "running-scan",
                        self.store.tenant_id,
                        self.store.user_id,
                        scope,
                        "running",
                        now,
                        now,
                        None,
                    ),
                    *[
                        (
                            f"old-{i}",
                            self.store.tenant_id,
                            self.store.user_id,
                            scope,
                            "complete",
                            now - (i + 2) * day,
                            now - (i + 2) * day,
                            now - (i + 2) * day,
                        )
                        for i in range(3)
                    ],
                    (
                        "latest-complete",
                        self.store.tenant_id,
                        self.store.user_id,
                        scope,
                        "complete",
                        now - day,
                        now - day,
                        now - day,
                    ),
                ],
            )
            conn.executemany(
                "INSERT INTO memory_projection_scan_seen "
                "(scan_id, layer, source_id, first_seen_at, last_seen_at) "
                "VALUES (?, 'hot', ?, ?, ?)",
                [
                    (scan_id, f"src-{j}", now, now)
                    for scan_id in (
                        "running-scan",
                        "old-0",
                        "old-1",
                        "old-2",
                        "latest-complete",
                    )
                    for j in range(4)
                ],
            )
        with mock.patch.object(SyncStore, "vacuum", autospec=True, return_value=True):
            first = self.store.prune_history(max_batches=1, batch_budget_s=0.0)
            self.assertTrue(first["truncated"])
            self.assertGreater(int(first["remaining"]), 0)
            seen_total = 0
            cursor: str | None = None
            for _ in range(10):
                result = self.store.prune_history(
                    cursor=cursor, max_batches=1, batch_budget_s=0.0
                )
                seen_total += int(result["scan_seen"])
                cursor = str(result["next_cursor"])
                if not result["truncated"]:
                    break
            self.assertFalse(result["truncated"])
            self.assertEqual(seen_total + int(first["scan_seen"]), 12)
        with sqlite3.connect(self.store.path) as conn:
            scans = {
                str(row[0])
                for row in conn.execute(
                    "SELECT scan_id FROM memory_projection_scans"
                ).fetchall()
            }
            seen = {
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT scan_id FROM memory_projection_scan_seen"
                ).fetchall()
            }
        self.assertEqual(scans, {"running-scan", "latest-complete"})
        self.assertEqual(seen, {"running-scan", "latest-complete"})

    def test_vacuum_throttled_within_24h(self) -> None:
        self._insert_history(self.store)
        with mock.patch.object(
            SyncStore, "vacuum", autospec=True, return_value=True
        ) as vac:
            self.store.prune_history()
            self.assertEqual(vac.call_count, 1)
            self.store.prune_history()
            self.assertEqual(vac.call_count, 1)
            self.clock.now += 25 * 86400.0
            old = self.clock.now - 6 * 86400.0
            with sqlite3.connect(self.store.path) as conn:
                conn.execute(
                    "INSERT INTO memory_projection_scans "
                    "(scan_id, tenant_id, user_id, scope_id, status, started_at, "
                    "updated_at, completed_at) VALUES (?, ?, ?, ?, 'complete', ?, ?, ?)",
                    (
                        "old-again",
                        self.store.tenant_id,
                        self.store.user_id,
                        self.store._scope_id(),
                        old,
                        old,
                        old,
                    ),
                )
                conn.execute(
                    "INSERT INTO memory_projection_scan_seen "
                    "(scan_id, layer, source_id, first_seen_at, last_seen_at) "
                    "VALUES (?, 'hot', 'o2', ?, ?)",
                    ("old-again", old, old),
                )
            self.store.prune_history()
            self.assertEqual(vac.call_count, 2)

    def test_prune_isolated_per_scope(self) -> None:
        self.store.enqueue_intent("hot", "init", "upsert", 1, "digest")
        now = self.clock.now
        day = 86400.0
        with sqlite3.connect(self.store.path) as conn:
            conn.executemany(
                "INSERT INTO memory_projection_scans "
                "(scan_id, tenant_id, user_id, scope_id, status, started_at, "
                "updated_at, completed_at) VALUES (?, ?, ?, ?, 'complete', ?, ?, ?)",
                [
                    (
                        "u1-old",
                        "local",
                        "u1",
                        "personal:u1",
                        now - 4 * day,
                        now - 4 * day,
                        now - 4 * day,
                    ),
                    (
                        "u1-latest",
                        "local",
                        "u1",
                        "personal:u1",
                        now - day,
                        now - day,
                        now - day,
                    ),
                    (
                        "u2-old",
                        "local",
                        "u2",
                        "personal:u2",
                        now - 3 * day,
                        now - 3 * day,
                        now - 3 * day,
                    ),
                    (
                        "u2-latest",
                        "local",
                        "u2",
                        "personal:u2",
                        now - 2 * day,
                        now - 2 * day,
                        now - 2 * day,
                    ),
                ],
            )
            conn.executemany(
                "INSERT INTO memory_projection_scan_seen "
                "(scan_id, layer, source_id, first_seen_at, last_seen_at) "
                "VALUES (?, 'hot', 's1', ?, ?)",
                [
                    (scan_id, now, now)
                    for scan_id in ("u1-old", "u1-latest", "u2-old", "u2-latest")
                ],
            )
        with (
            mock.patch.object(SyncStore, "_scope_id", return_value="personal:u1"),
            mock.patch.object(
                SyncStore, "_legacy_scope_migration_allowed", return_value=False
            ),
            mock.patch.object(SyncStore, "vacuum", autospec=True, return_value=True),
        ):
            self.store.prune_history()
        with sqlite3.connect(self.store.path) as conn:
            scans = {
                str(row[0])
                for row in conn.execute(
                    "SELECT scan_id FROM memory_projection_scans"
                ).fetchall()
            }
        self.assertEqual(scans, {"u1-latest", "u2-old", "u2-latest"})
        with (
            mock.patch.object(SyncStore, "_scope_id", return_value="personal:u2"),
            mock.patch.object(
                SyncStore, "_legacy_scope_migration_allowed", return_value=False
            ),
            mock.patch.object(SyncStore, "vacuum", autospec=True, return_value=True),
        ):
            self.store.prune_history()
        with sqlite3.connect(self.store.path) as conn:
            scans = {
                str(row[0])
                for row in conn.execute(
                    "SELECT scan_id FROM memory_projection_scans"
                ).fetchall()
            }
        self.assertEqual(scans, {"u1-latest", "u2-latest"})

    def test_prune_large_scan_in_bounded_chunks(self) -> None:
        self.store.enqueue_intent("hot", "init", "upsert", 1, "digest")
        now = self.clock.now
        day = 86400.0
        with sqlite3.connect(self.store.path) as conn:
            conn.executemany(
                "INSERT INTO memory_projection_scans "
                "(scan_id, tenant_id, user_id, scope_id, status, started_at, "
                "updated_at, completed_at) VALUES (?, ?, ?, ?, 'complete', ?, ?, ?)",
                [
                    (
                        "huge",
                        "local",
                        "u1",
                        "personal:u1",
                        now - 4 * day,
                        now - 4 * day,
                        now - 4 * day,
                    ),
                    (
                        "latest",
                        "local",
                        "u1",
                        "personal:u1",
                        now - day,
                        now - day,
                        now - day,
                    ),
                ],
            )
            conn.executemany(
                "INSERT INTO memory_projection_scan_seen "
                "(scan_id, layer, source_id, first_seen_at, last_seen_at) "
                "VALUES ('huge', 'hot', ?, ?, ?)",
                [(f"s-{i}", now, now) for i in range(5500)],
            )
        scope = self.store._scope_id()
        with (
            mock.patch.object(SyncStore, "_scope_id", return_value=scope),
            mock.patch.object(SyncStore, "vacuum", autospec=True, return_value=True),
        ):
            batches = [
                self.store.prune_history(max_batches=1, batch_budget_s=0.2)
                for _ in range(6)
            ]
        self.assertEqual(
            [int(b["scan_seen"]) for b in batches], [2000, 2000, 1500, 0, 0, 0]
        )
        self.assertEqual(sum(int(b["scans"]) for b in batches), 1)
        self.assertFalse(batches[-1]["truncated"])

    def test_prune_runs_multiple_batches_per_call(self) -> None:
        self.store.enqueue_intent("hot", "init", "upsert", 1, "digest")
        now = self.clock.now
        day = 86400.0
        with sqlite3.connect(self.store.path) as conn:
            conn.executemany(
                "INSERT INTO memory_projection_scans "
                "(scan_id, tenant_id, user_id, scope_id, status, started_at, "
                "updated_at, completed_at) VALUES (?, ?, ?, ?, 'complete', ?, ?, ?)",
                [
                    (
                        f"old-{i}",
                        "local",
                        "u1",
                        "personal:u1",
                        now - (4 - i) * day,
                        now - (4 - i) * day,
                        now - (4 - i) * day,
                    )
                    for i in range(3)
                ]
                + [
                    (
                        "latest",
                        "local",
                        "u1",
                        "personal:u1",
                        now - day,
                        now - day,
                        now - day,
                    ),
                ],
            )
            conn.executemany(
                "INSERT INTO memory_projection_scan_seen "
                "(scan_id, layer, source_id, first_seen_at, last_seen_at) "
                "VALUES (?, 'hot', ?, ?, ?)",
                [
                    (f"old-{i}", f"s-{i}-{j}", now, now)
                    for i in range(3)
                    for j in range(1500)
                ],
            )
        scope = self.store._scope_id()
        with (
            mock.patch.object(SyncStore, "_scope_id", return_value=scope),
            mock.patch.object(SyncStore, "vacuum", autospec=True, return_value=True),
        ):
            result = self.store.prune_history(max_batches=5, batch_budget_s=1.0)
        self.assertEqual(result["scans"], 3)
        self.assertEqual(result["scan_seen"], 4500)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["remaining"], 0)

    def test_connection_does_not_take_write_lock_when_migrated(self) -> None:
        self.store.enqueue_intent("hot", "init", "upsert", 1, "digest")
        locker = sqlite3.connect(self.store.path)
        try:
            locker.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            with self.store._connection() as connection:
                self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            locker.rollback()
            locker.close()


class SchemaV14ScopeDropTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db = str(self.base / "graph.sqlite")

    def _build_legacy_v13(self) -> None:
        with store.connect(self.db):
            pass
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(
                """
                DROP TABLE anchors;
                DROP TABLE entity_aliases;
                CREATE TABLE anchors (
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
                );
                CREATE TABLE entity_aliases (
                  alias_key TEXT NOT NULL,
                  entity_id TEXT NOT NULL,
                  alias TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  role TEXT NOT NULL DEFAULT '',
                  source TEXT NOT NULL DEFAULT '',
                  scope TEXT NOT NULL DEFAULT '',
                  scope_id TEXT NOT NULL DEFAULT '',
                  owner_user_id TEXT NOT NULL DEFAULT '',
                  PRIMARY KEY (alias_key, scope_id, scope, owner_user_id)
                );
                CREATE INDEX idx_anchors_status ON anchors(status, scope);
                """
            )
            now = "2026-01-01T00:00:00"
            for eid, scope, scope_id, owner in (
                ("e-scope", "tenant:legacy", "", ""),
                ("e-label", "alice", "", ""),
                ("e-owner", "ignored", "tenant:keep", "bob"),
            ):
                conn.execute(
                    "INSERT INTO anchors (entity_id, scope, scope_id, owner_user_id, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (eid, scope, scope_id, owner, now, now),
                )
            conn.execute(
                "INSERT INTO entity_aliases (alias_key, entity_id, alias, created_at, "
                "scope, scope_id, owner_user_id) VALUES "
                "('alias1', 'e-scope', 'alias1', ?, 'tenant:legacy', '', '')",
                (now,),
            )
            conn.execute(
                "INSERT INTO entity_aliases (alias_key, entity_id, alias, created_at, "
                "scope, scope_id, owner_user_id) VALUES "
                "('dup', 'blank-row', 'dup', ?, '', 'tenant:x', '')",
                (now,),
            )
            conn.execute(
                "INSERT INTO entity_aliases (alias_key, entity_id, alias, created_at, "
                "scope, scope_id, owner_user_id) VALUES "
                "('dup', 'label-row', 'dup', ?, 'tenant:label', 'tenant:x', '')",
                (now,),
            )
            conn.execute("PRAGMA user_version=13")
            conn.commit()
        finally:
            conn.close()

    def test_v13_migrates_scope_data_and_drops_columns(self) -> None:
        self._build_legacy_v13()
        with store.connect(self.db) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 14)
            anchor_cols = {
                str(row[1]) for row in conn.execute("PRAGMA table_info(anchors)")
            }
            alias_cols = {
                str(row[1]) for row in conn.execute("PRAGMA table_info(entity_aliases)")
            }
            self.assertNotIn("scope", anchor_cols)
            self.assertNotIn("scope", alias_cols)
            rows = conn.execute(
                "SELECT entity_id, scope_id, owner_user_id FROM anchors "
                "ORDER BY entity_id"
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    ("e-label", "alice", "alice"),
                    ("e-owner", "tenant:keep", "bob"),
                    ("e-scope", "tenant:legacy", ""),
                ],
            )
            aliases = conn.execute(
                "SELECT alias_key, entity_id, scope_id FROM entity_aliases "
                "ORDER BY alias_key"
            ).fetchall()
            self.assertEqual(
                aliases,
                [
                    ("alias1", "e-scope", "tenant:legacy"),
                    ("dup", "label-row", "tenant:x"),
                ],
            )
            constraints = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='anchors'"
            ).fetchone()[0]
            self.assertNotIn("scope TEXT", constraints)
        backups = list(self.base.glob("graph.pre-v14-*.sqlite"))
        self.assertEqual(len(backups), 1)
        backup = sqlite3.connect(backups[0])
        try:
            columns = {row[1] for row in backup.execute("PRAGMA table_info(anchors)")}
            self.assertIn("scope", columns)
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 13)
        finally:
            backup.close()
        # Reopening is a no-op and preserves the migrated rows.
        with store.connect(self.db) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM anchors").fetchone()[0], 3
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM entity_aliases WHERE alias_key='dup'"
                ).fetchone()[0],
                1,
            )
        self.assertEqual(len(list(self.base.glob("graph.pre-v14-*.sqlite"))), 1)

    def test_fresh_schema_has_no_legacy_scope_columns(self) -> None:
        with store.connect(self.db) as conn:
            for table in ("anchors", "entity_aliases"):
                columns = {
                    str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")
                }
                self.assertNotIn("scope", columns)
                self.assertIn("scope_id", columns)
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                store.SCHEMA_VERSION,
            )


if __name__ == "__main__":
    unittest.main()
