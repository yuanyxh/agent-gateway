"""Isolated scenario tests for memory anchors and backfill."""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import numpy as np  # noqa: E402

from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core import models  # noqa: E402
from agent_gateway.core.settings import StorageLayout  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402
from agent_gateway.services.memory import anchors, anchor_facts, entities, store  # noqa: E402
from agent_gateway.services.memory import anchor_recall  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_memory_anchors", ROOT / "scripts" / "backfill_memory_anchors.py"
)
assert _SPEC is not None and _SPEC.loader is not None
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)


def _insert_entity(
    connection: sqlite3.Connection,
    name: str,
    aliases: list[str] | None = None,
    entity_id: str | None = None,
) -> str:
    entity_id = entity_id or entities.entity_id(name)
    connection.execute(
        "INSERT OR IGNORE INTO entities "
        "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
        "VALUES (?, ?, '', ?, '{}', 't', 't')",
        (
            entity_id,
            name,
            json.dumps(aliases or [], ensure_ascii=False),
        ),
    )
    return entity_id


def _seed_legacy(db_path: str) -> None:
    with store.connect(db_path):
        pass
    connection = sqlite3.connect(db_path)
    try:
        for node_id, fact in (
            ("m1", "我住在青禾"),
            ("m2", "用户住在青禾"),
            ("m3", "从青禾到云岭看雾凇"),
        ):
            connection.execute(
                "INSERT INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) VALUES "
                "(?, 'hot', '', 'active', ?, ?, '', 't', 't', ?)",
                (
                    node_id,
                    node_id,
                    node_id,
                    json.dumps({"fact": fact, "importance": 5}, ensure_ascii=False),
                ),
            )
        self_legacy = _insert_entity(connection, "u-test")
        user_canonical = _insert_entity(
            connection, "self", ["自己"], entity_id=anchor_facts.SELF_ENTITY_ID
        )
        qinghe = _insert_entity(connection, "青禾")
        wuzhifeng = _insert_entity(connection, "云岭")
        for memory_id, entity_id in (
            ("m1", self_legacy),
            ("m2", user_canonical),
            ("m3", wuzhifeng),
            ("m1", qinghe),
            ("m2", qinghe),
            ("m3", qinghe),
        ):
            connection.execute(
                "INSERT INTO entity_mentions "
                "(entity_id, memory_id, role, confidence, created_at) "
                "VALUES (?, ?, 'mention', 1.0, 't') "
                "ON CONFLICT(entity_id, memory_id, role) DO NOTHING",
                (entity_id, memory_id),
            )
        facts = (
            (self_legacy, qinghe, "lives_in", {"evidence": ["m1"]}),
            (user_canonical, qinghe, "lives_in", {"evidence": ["m2"]}),
            (qinghe, wuzhifeng, "route_to", {"evidence": ["m3"]}),
        )
        for from_id, to_id, predicate, metadata in facts:
            connection.execute(
                "INSERT INTO memory_edges "
                "(from_id, to_id, type, predicate, weight, created_at, metadata, "
                "valid_from, supports, contradicts, category, polarity, confidence) "
                "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, 't', 1, 0, 'profile', "
                "'positive', 0.9)",
                (
                    from_id,
                    to_id,
                    predicate,
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )
        connection.execute(
            "UPDATE memory_edges SET anchor_worthy=1 "
            "WHERE predicate IN ('lives_in', 'route_to')"
        )
        connection.execute("DROP TABLE anchors")
        connection.execute("DROP TABLE entity_aliases")
        connection.execute("PRAGMA user_version=4")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
    finally:
        connection.close()


def _vectors(texts: list[str]) -> list[np.ndarray]:
    vectors = []
    for text in texts:
        vectors.append(
            np.asarray([0.0, 1.0] if "青禾" in text else [1.0, 0.0], dtype=np.float32)
        )
    return vectors


def _fake_embed(texts: list[str], _layout: object = None) -> list[np.ndarray]:
    return _vectors(texts)


class AnchorScenarioTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "memory_graph.sqlite")
        _seed_legacy(self.db)
        base = StorageLayout.from_config(TenantContext.default_local())
        layout = replace(
            base,
            embedder_model="test-model",
            embedder_spec=models.model_spec("test-model", 2),
            embedder_dims=2,
        )
        self._patches: list[mock._patch[Any]] = [
            mock.patch.object(StorageLayout, "from_config", return_value=layout),
            mock.patch.object(server_embed, "embed_texts", side_effect=_fake_embed),
            mock.patch.object(server_embed, "embedder_loaded", return_value=False),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _counts(self) -> dict[str, int]:
        connection = sqlite3.connect(self.db)
        try:
            return {
                table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in (
                    "entities",
                    "entity_mentions",
                    "memory_edges",
                    "memory_nodes",
                )
            }
        finally:
            connection.close()

    def test_dry_run_is_readonly_and_matches_real_summary(self) -> None:
        before = self._counts()
        dry = backfill.run(self.db, dry_run=True, user_id="u-test")
        self.assertEqual(self._counts(), before)
        first = backfill.run(self.db, user_id="u-test")
        for key in (
            "aliases_added",
            "entities_scanned",
            "promoted",
            "demoted",
            "embeddings_updated",
            "merged_self_entities",
        ):
            self.assertEqual(first[key], dry[key], key)
        self.assertEqual(dry["promoted"], 1)
        self.assertEqual(dry["merged_self_entities"], 1)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(first["dry_run"])

        backup = Path(first["backup"])
        self.assertTrue(backup.is_file())
        backup_connection = sqlite3.connect(str(backup))
        try:
            self.assertEqual(
                backup_connection.execute("PRAGMA user_version").fetchone()[0], 4
            )
            table = backup_connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anchors'"
            ).fetchone()
            self.assertIsNone(table)
        finally:
            backup_connection.close()

        with store.connect(self.db) as connection:
            anchors_rows = connection.execute(
                "SELECT a.entity_id, a.status, a.protected, a.implicit, e.name "
                "FROM anchors a JOIN entities e ON e.entity_id=a.entity_id "
                "WHERE a.status='active'"
            ).fetchall()
            self.assertEqual(len(anchors_rows), 2)
            self.assertIn(
                (anchor_facts.SELF_ENTITY_ID, "active", 1, 1, "self"),
                anchors_rows,
            )
            alias_row = connection.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias_key='自己' AND owner_user_id=''"
            ).fetchone()
            self.assertEqual(alias_row[0], anchor_facts.SELF_ENTITY_ID)
            merged_edges = connection.execute(
                "SELECT metadata, supports FROM memory_edges "
                "WHERE from_id=? AND to_id=? AND predicate='lives_in'",
                (anchor_facts.SELF_ENTITY_ID, entities.entity_id("青禾")),
            ).fetchall()
            self.assertEqual(len(merged_edges), 1)
            evidence = set(json.loads(merged_edges[0][0])["evidence"])
            self.assertEqual(evidence, {"m1", "m2"})
            self.assertGreaterEqual(int(merged_edges[0][1] or 0), 2)
            embeddings = connection.execute(
                "SELECT COUNT(*) FROM anchors WHERE embedding_model='test-model' "
                "AND embedding IS NOT NULL"
            ).fetchone()[0]
            self.assertEqual(embeddings, 2)

        second_dry = backfill.run(self.db, dry_run=True, user_id="u-test")
        second = backfill.run(self.db, user_id="u-test")
        self.assertEqual(second["aliases_added"], 0)
        self.assertEqual(second["promoted"], 0)
        self.assertEqual(second["demoted"], 0)
        self.assertEqual(second["merged_self_entities"], 0)
        self.assertEqual(second["embeddings_updated"], 0)
        self.assertEqual(second_dry["merged_self_entities"], 0)
        self.assertEqual(second_dry["promoted"], 0)
        self.assertEqual(second_dry["embeddings_updated"], 0)

    def test_recall_profile_and_fuzzy_match_after_backfill(self) -> None:
        backfill.run(self.db, user_id="u-test")
        with store.connect(self.db) as connection:
            anchors.record_self_alias(
                connection,
                anchor_facts.SELF_ENTITY_ID,
                "自己",
                role=anchors.ALIAS_ROLE_SELF_REF,
                source=anchors.ALIAS_SOURCE_EXTRACT,
            )
        profiles, _ = anchor_recall.recall_anchors(
            "自己准备从青禾去看云岭雾凇",
            user_id="u-test",
            fuzzy=False,
            db_path=self.db,
        )
        by_name = {profile["name"]: profile for profile in profiles}
        self.assertIn("self", by_name)
        self.assertEqual(by_name["self"]["matched_alias"], "自己")
        facts = by_name["self"]["facts"]
        self.assertEqual(
            [(item["predicate"], item["object"]) for item in facts],
            [("lives_in", "青禾")],
        )
        self.assertEqual(
            {item["id"] for item in by_name["self"]["memories"]}, {"m1", "m2"}
        )
        self.assertEqual([item["id"] for item in by_name["青禾"]["memories"]], ["m3"])
        query = np.asarray([0.0, 1.0], dtype=np.float32)
        with mock.patch.object(server_embed, "embed_query", return_value=query):
            fuzzy = anchors.resolve_anchors(
                "浦东", fuzzy=True, fuzzy_floor=0.55, db_path=self.db
            )
        self.assertEqual(fuzzy[0]["name"], "青禾")
        self.assertEqual(fuzzy[0]["match_kind"], "fuzzy")

    def test_embeddings_only_requires_v5_schema(self) -> None:
        with self.assertRaises(ValueError):
            backfill.run(self.db, embeddings_only=True)

    def test_dry_run_excludes_implicit_self_and_matches_real_count(self) -> None:
        connection = sqlite3.connect(self.db)
        try:
            for entity_id in (
                anchor_facts.SELF_ENTITY_ID,
                entities.entity_id("u-test"),
            ):
                for memory_id in ("m1", "m2", "m3"):
                    connection.execute(
                        "INSERT OR IGNORE INTO entity_mentions "
                        "(entity_id, memory_id, role, confidence, created_at) "
                        "VALUES (?, ?, 'mention', 1.0, 't')",
                        (entity_id, memory_id),
                    )
                connection.execute(
                    "INSERT OR IGNORE INTO memory_edges "
                    "(from_id, to_id, type, predicate, weight, created_at, metadata, "
                    "valid_from, supports, contradicts, category, confidence) VALUES "
                    "(?, ?, 'fact', 'route_to', 1.0, 't', '{\"evidence\": [\"m3\"]}', "
                    "'t', 1, 0, 'profile', 0.9)",
                    (entity_id, entities.entity_id("云岭")),
                )
            connection.commit()
        finally:
            connection.close()
        dry = backfill.run(self.db, dry_run=True, user_id="u-test")
        self.assertEqual(dry["promoted"], 1)
        real = backfill.run(self.db, user_id="u-test")
        self.assertEqual(real["promoted"], dry["promoted"])
        self.assertEqual(real["embeddings_updated"], dry["embeddings_updated"])

    def test_embeddings_only_dry_run_matches_real_on_v5(self) -> None:
        backfill.run(self.db, user_id="u-test")
        dry = backfill.run(
            self.db, dry_run=True, user_id="u-test", embeddings_only=True
        )
        real = backfill.run(self.db, user_id="u-test", embeddings_only=True)
        self.assertEqual(dry["promoted"], 0)
        self.assertEqual(dry["aliases_added"], 0)
        self.assertEqual(dry["merged_self_entities"], 0)
        self.assertEqual(dry["embeddings_updated"], real["embeddings_updated"])
        self.assertEqual(real["default_anchor"], anchor_facts.SELF_ENTITY_ID)

    def test_dry_run_force_matches_real_force(self) -> None:
        backfill.run(self.db, user_id="u-test")
        dry = backfill.run(self.db, dry_run=True, user_id="u-test", force=True)
        real = backfill.run(self.db, user_id="u-test", force=True)
        self.assertEqual(real["embeddings_updated"], 2)
        self.assertEqual(dry["embeddings_updated"], real["embeddings_updated"])

    def test_cli_dry_run_without_qdrant_path(self) -> None:
        env = {key: value for key, value in os.environ.items() if key != "QDRANT_PATH"}
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "backfill_memory_anchors.py"),
                "--db",
                self.db,
                "--dry-run",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["promoted"], 1)


if __name__ == "__main__":
    unittest.main()
