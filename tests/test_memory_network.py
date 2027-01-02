"""Tests for the memory network storage layer."""

import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

from pathlib import Path
from types import ModuleType
from typing import Any

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest import mock  # noqa: E402

from agent_gateway.core import config  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    lifecycle,
    network,
    network_build,
    store,
    strength,
)

SLASH_TMP = "/" + "tmp"

NEURON_ENV = {
    "MEMORY_NEURON_ENABLED": "",
    "MEMORY_NEURON_BUILD": "",
    "MEMORY_NEURON_MAINTENANCE": "",
    "MEMORY_NEURON_MAX_DEPTH": "",
    "MEMORY_NEURON_BEAM": "",
    "MEMORY_NEURON_ACTIVATION_FLOOR": "",
    "MEMORY_NEURON_ARCHIVE_DAYS": "",
    "MEMORY_NEURON_TRASH_DAYS": "",
    "MEMORY_NEURON_LLM_PAIRS": "",
}


class _NetworkCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def node(self, node_id: str, **metadata: Any) -> None:
        store.upsert_node(
            node_id,
            layer="hot",
            status="active",
            title=node_id,
            metadata=metadata,
            db_path=self.db,
        )

    def neuron_row(self, neuron_id: str) -> dict[str, Any]:
        neuron = network.get_neuron(neuron_id, db_path=self.db)
        assert neuron is not None
        return neuron

    def activation_row(self, node_id: str) -> dict[str, Any]:
        activation = network.get_activation(node_id, db_path=self.db)
        assert activation is not None
        return activation


class SchemaTest(_NetworkCase):
    def test_network_tables_and_indexes_exist(self) -> None:
        with store.connect(self.db) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            indexes = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
        expected = {
            "neurons",
            "neuron_members",
            "synapses",
            "memory_activation",
            "network_meta",
        }
        self.assertTrue(expected.issubset(tables))
        self.assertIn("idx_neurons_tier", indexes)
        self.assertIn("idx_members_memory", indexes)
        self.assertIn("idx_syn_from", indexes)
        self.assertIn("idx_activation_purge", indexes)

    def test_legacy_database_keeps_data(self) -> None:
        legacy = os.path.join(self._tmp.name, "legacy.sqlite")
        connection = sqlite3.connect(legacy)
        connection.execute(
            "CREATE TABLE memory_nodes (node_id TEXT PRIMARY KEY, "
            "layer TEXT NOT NULL, type TEXT, status TEXT NOT NULL, "
            "content_hash TEXT NOT NULL, title TEXT, source_file TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, metadata TEXT)"
        )
        connection.execute(
            "INSERT INTO memory_nodes VALUES "
            "('old', 'hot', '', 'active', 'h', 'old', '', '2026-01-01', "
            "'2026-01-01', '{}')"
        )
        connection.commit()
        connection.close()
        self.assertIsNotNone(store.get_node("old", db_path=legacy))
        self.assertTrue(network.get_neuron("missing", db_path=legacy) is None)


class NeuronTest(_NetworkCase):
    def test_upsert_get_and_list(self) -> None:
        self.assertTrue(
            network.upsert_neuron(
                {
                    "neuron_id": "ep_1",
                    "episode_id": "ep_1",
                    "title": "first",
                    "centroid": [0.1, 0.2, 0.3],
                    "member_count": 2,
                    "tier": "warm",
                    "metadata": {"project": "agent-gateway"},
                },
                db_path=self.db,
            )
        )
        neuron = self.neuron_row("ep_1")
        self.assertEqual(neuron["title"], "first")
        self.assertEqual(neuron["member_count"], 2)
        self.assertEqual(neuron["metadata"]["project"], "agent-gateway")
        self.assertAlmostEqual(neuron["centroid"][2], 0.3, places=5)
        self.assertEqual(
            [
                item["neuron_id"]
                for item in network.list_neurons(tier="warm", db_path=self.db)
            ],
            ["ep_1"],
        )
        self.assertEqual(network.list_neurons(tier="active", db_path=self.db), [])

    def test_upsert_preserves_created_at_and_updates_rest(self) -> None:
        network.upsert_neuron(
            {"neuron_id": "ep_1", "title": "a", "created_at": "2026-01-01"},
            db_path=self.db,
        )
        network.upsert_neuron(
            {"neuron_id": "ep_1", "title": "b", "tier": "warm"},
            db_path=self.db,
        )
        neuron = self.neuron_row("ep_1")
        self.assertEqual(neuron["title"], "b")
        self.assertEqual(neuron["tier"], "warm")
        self.assertEqual(neuron["created_at"], "2026-01-01")


class MemberTest(_NetworkCase):
    def test_membership_round_trip(self) -> None:
        self.node("m1", fact="one")
        self.node("m2", fact="two")
        network.upsert_neuron({"neuron_id": "ep_1"}, db_path=self.db)
        network.upsert_member("ep_1", "m1", weight=0.9, role="core", db_path=self.db)
        network.upsert_member("ep_1", "m2", weight=0.5, db_path=self.db)
        members = network.members_of("ep_1", db_path=self.db)
        self.assertEqual([item["node_id"] for item in members], ["m1", "m2"])
        self.assertEqual(members[0]["member_role"], "core")
        self.assertEqual(members[0]["metadata"]["fact"], "one")
        self.assertEqual(network.neuron_of("m2", db_path=self.db), "ep_1")
        self.assertEqual(network.refresh_neuron_counts("ep_1", db_path=self.db), 1)
        self.assertEqual(self.neuron_row("ep_1")["member_count"], 2)

    def test_refresh_importance_averages_member_scores(self) -> None:
        self.node("m1", importance=8)
        self.node("m2", importance=2)
        network.upsert_neuron({"neuron_id": "ep_1"}, db_path=self.db)
        network.upsert_member("ep_1", "m1", db_path=self.db)
        network.upsert_member("ep_1", "m2", db_path=self.db)

        network.refresh_importance(db_path=self.db)

        self.assertAlmostEqual(self.neuron_row("ep_1")["importance"], 0.5)

    def test_neuron_of_many_resolves_batch_in_one_connection(self) -> None:
        self.node("m1")
        self.node("m2")
        self.node("m3")
        network.upsert_neuron({"neuron_id": "ep_1"}, db_path=self.db)
        network.upsert_neuron({"neuron_id": "ep_2"}, db_path=self.db)
        network.upsert_member("ep_1", "m1", weight=0.9, db_path=self.db)
        network.upsert_member("ep_2", "m1", weight=0.4, db_path=self.db)
        network.upsert_member("ep_2", "m2", weight=0.8, db_path=self.db)
        original = store.connect
        opened: list[bool] = []

        def _counting(*args: Any, **kwargs: Any) -> Any:
            opened.append(bool(kwargs.get("readonly")))
            return original(*args, **kwargs)

        with mock.patch.object(store, "connect", side_effect=_counting):
            resolved = network.neuron_of_many(["m1", "m2", "m3"], db_path=self.db)
        self.assertEqual(
            resolved,
            {
                "m1": network.neuron_of("m1", db_path=self.db),
                "m2": network.neuron_of("m2", db_path=self.db),
            },
        )
        self.assertEqual(opened, [True])

    def test_remove_member_and_unknown_neuron(self) -> None:
        self.node("m1")
        network.upsert_member("ep_1", "m1", db_path=self.db)
        self.assertEqual(network.remove_member("m1", db_path=self.db), 1)
        self.assertEqual(network.members_of("ep_1", db_path=self.db), [])
        self.assertEqual(network.members_of("", db_path=self.db), [])
        self.assertEqual(network.neuron_of("", db_path=self.db), "")


class SynapseTest(_NetworkCase):
    def test_symmetric_upsert_keeps_max_weight(self) -> None:
        network.upsert_synapse(
            {"from_neuron": "b", "to_neuron": "a", "weight": 0.4},
            db_path=self.db,
        )
        network.upsert_synapse(
            {"from_neuron": "a", "to_neuron": "b", "weight": 0.8},
            db_path=self.db,
        )
        links = network.synapses_of("a", db_path=self.db)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["other"], "b")
        self.assertAlmostEqual(links[0]["weight"], 0.8)
        self.assertEqual(links[0]["base_weight"], 0.8)

    def test_invalid_synapse_ignored(self) -> None:
        self.assertFalse(network.upsert_synapse({"from_neuron": "a", "to_neuron": "a"}))
        self.assertFalse(network.upsert_synapse({"from_neuron": "a"}))

    def test_min_weight_filter(self) -> None:
        network.upsert_synapse(
            {"from_neuron": "a", "to_neuron": "b", "weight": 0.3},
            db_path=self.db,
        )
        network.upsert_synapse(
            {"from_neuron": "a", "to_neuron": "c", "weight": 0.7},
            db_path=self.db,
        )
        links = network.synapses_of("a", min_weight=0.5, db_path=self.db)
        self.assertEqual([item["other"] for item in links], ["c"])


class ActivationTest(_NetworkCase):
    def test_activation_upsert_and_tier_counts(self) -> None:
        self.assertIsNone(network.get_activation("m1", db_path=self.db))
        network.upsert_activation(
            "m1",
            {"strength": 0.6, "tier": "warm", "activation_count": 2},
            db_path=self.db,
        )
        activation = self.activation_row("m1")
        self.assertAlmostEqual(activation["strength"], 0.6)
        self.assertEqual(activation["tier"], "warm")
        self.assertEqual(activation["activation_count"], 2)
        network.upsert_activation(
            "m1", {"tier": "archive", "purge_after": "2027-01-01"}, db_path=self.db
        )
        self.assertEqual(self.activation_row("m1")["tier"], "archive")
        counts = network.tier_counts(db_path=self.db)
        self.assertEqual(counts["archive"], 1)
        self.assertEqual(counts["active"], 0)
        self.assertEqual(set(counts), set(network.TIERS))

    def test_patch_ignores_unknown_keys(self) -> None:
        network.upsert_activation(
            "m1", {"strength": 0.4, "unknown": 1}, db_path=self.db
        )
        self.assertAlmostEqual(self.activation_row("m1")["strength"], 0.4)


class CentroidAndMetaTest(_NetworkCase):
    def test_centroid_round_trip(self) -> None:
        raw = network.encode_centroid([1.0, -2.0, 0.5])
        self.assertAlmostEqual(network.decode_centroid(raw)[1], -2.0)
        self.assertEqual(network.decode_centroid(None), [])

    def test_meta_round_trip(self) -> None:
        self.assertEqual(network.get_meta("migrated_at", db_path=self.db), "")
        network.set_meta("migrated_at", "2026-11-10", db_path=self.db)
        self.assertEqual(network.get_meta("migrated_at", db_path=self.db), "2026-11-10")
        network.set_meta("migrated_at", "2026-11-11", db_path=self.db)
        self.assertEqual(network.get_meta("migrated_at", db_path=self.db), "2026-11-11")


class ConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        with mock.patch.dict(os.environ, NEURON_ENV, clear=False):
            self.assertIsInstance(config.memory_neuron_enabled(), bool)
            self.assertIsInstance(config.memory_neuron_build_enabled(), bool)
            self.assertIsInstance(config.memory_neuron_maintenance_enabled(), bool)
            self.assertGreaterEqual(config.memory_neuron_max_depth(), 1)
            self.assertGreaterEqual(config.memory_neuron_beam(), 1)
            self.assertTrue(0.0 <= config.memory_neuron_activation_floor() <= 1.0)
            self.assertGreater(config.memory_neuron_archive_days(), 0)
            self.assertGreater(config.memory_neuron_trash_days(), 0)
            self.assertGreaterEqual(config.memory_neuron_llm_pairs(), 0)

    def test_overrides_and_clamps(self) -> None:
        overrides = {
            **NEURON_ENV,
            "MEMORY_NEURON_ENABLED": "false",
            "MEMORY_NEURON_MAX_DEPTH": "2",
            "MEMORY_NEURON_BEAM": "3",
            "MEMORY_NEURON_ACTIVATION_FLOOR": "0.4",
            "MEMORY_NEURON_ARCHIVE_DAYS": "7",
            "MEMORY_NEURON_TRASH_DAYS": "3",
            "MEMORY_NEURON_LLM_PAIRS": "15",
        }
        with mock.patch.dict(os.environ, overrides, clear=False):
            self.assertFalse(config.memory_neuron_enabled())
            self.assertEqual(config.memory_neuron_max_depth(), 2)
            self.assertEqual(config.memory_neuron_beam(), 3)
            self.assertAlmostEqual(config.memory_neuron_activation_floor(), 0.4)
            self.assertEqual(config.memory_neuron_archive_days(), 7)
            self.assertEqual(config.memory_neuron_trash_days(), 3)
            self.assertEqual(config.memory_neuron_llm_pairs(), 15)
        extremes = {
            **NEURON_ENV,
            "MEMORY_NEURON_MAX_DEPTH": "9",
            "MEMORY_NEURON_BEAM": "0",
        }
        with mock.patch.dict(os.environ, extremes, clear=False):
            depth = config.memory_neuron_max_depth()
            self.assertGreaterEqual(depth, 1)
            self.assertLess(depth, 9)
            self.assertGreaterEqual(config.memory_neuron_beam(), 1)

    def test_zero_retention_uses_default(self) -> None:
        with mock.patch.dict(os.environ, NEURON_ENV, clear=False):
            default_archive = config.memory_neuron_archive_days()
            default_trash = config.memory_neuron_trash_days()
        overrides = {
            **NEURON_ENV,
            "MEMORY_NEURON_ARCHIVE_DAYS": "0",
            "MEMORY_NEURON_TRASH_DAYS": "-5",
        }
        with mock.patch.dict(os.environ, overrides, clear=False):
            self.assertEqual(config.memory_neuron_archive_days(), default_archive)
            self.assertEqual(config.memory_neuron_trash_days(), default_trash)

    def test_zero_floor_is_explicit(self) -> None:
        overrides = {**NEURON_ENV, "MEMORY_NEURON_ACTIVATION_FLOOR": "0"}
        with mock.patch.dict(os.environ, overrides, clear=False):
            self.assertEqual(config.memory_neuron_activation_floor(), 0.0)


class MigrationTest(_NetworkCase):
    def setUp(self) -> None:
        super().setUp()
        self.node("m1", episode_id="ep_a", importance=8)
        self.node("m2", episode_id="ep_a")
        self.node("m3", episode_id="ep_b")
        self.node("m4")

    def test_dry_run_does_not_write(self) -> None:
        result = network_build.migrate_network(db_path=self.db)
        self.assertEqual(result["nodes"], 4)
        self.assertEqual(result["neurons"], 3)
        self.assertEqual(result["solo"], 1)
        self.assertFalse(result["applied"])
        self.assertEqual(network.list_neurons(db_path=self.db), [])
        self.assertEqual(network.get_meta("migrated_at", db_path=self.db), "")

    def test_apply_is_idempotent(self) -> None:
        first = network_build.migrate_network(db_path=self.db, apply=True)
        network.upsert_activation("m1", {"strength": 0.9}, db_path=self.db)
        network.upsert_neuron({"neuron_id": "ep_a", "tier": "warm"}, db_path=self.db)
        second = network_build.migrate_network(db_path=self.db, apply=True)
        self.assertEqual(first["neurons"], 3)
        self.assertEqual(second["neurons"], 3)
        self.assertEqual(len(network.list_neurons(db_path=self.db)), 3)
        self.assertEqual(len(network.members_of("ep_a", db_path=self.db)), 2)
        self.assertEqual(len(network.members_of("solo:m4", db_path=self.db)), 1)
        self.assertTrue(network.get_meta("migrated_at", db_path=self.db))
        self.assertAlmostEqual(self.activation_row("m1")["strength"], 0.9)
        self.assertEqual(self.neuron_row("ep_a")["tier"], "warm")

    def test_reconcile_removes_ghosts_and_empty_neurons(self) -> None:
        network_build.migrate_network(db_path=self.db, apply=True)
        with store.connect(self.db) as connection:
            connection.execute("DELETE FROM memory_nodes WHERE node_id='m1'")
        network.upsert_neuron({"neuron_id": "empty"}, db_path=self.db)
        network.upsert_synapse(
            {"from_neuron": "empty", "to_neuron": "ep_a", "weight": 0.7},
            db_path=self.db,
        )
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["ghost_members"], 1)
        self.assertEqual(result["empty_neurons"], 1)
        self.assertEqual(len(network.members_of("ep_a", db_path=self.db)), 1)
        self.assertIsNone(network.get_neuron("empty", db_path=self.db))


class StrengthTest(_NetworkCase):
    def test_decay_half_life_and_idempotent(self) -> None:
        now = datetime(2026, 11, 10, 12, 0, 0)
        network.upsert_activation("m1", {"strength": 1.0}, db_path=self.db)
        network.upsert_synapse(
            {"from_neuron": "a", "to_neuron": "b", "weight": 1.0},
            db_path=self.db,
        )
        network.set_meta(
            "last_decay_at", (now - timedelta(days=30)).isoformat(), db_path=self.db
        )
        first = strength.apply_decay(now=now, db_path=self.db)
        self.assertAlmostEqual(self.activation_row("m1")["strength"], 0.9, places=3)
        self.assertAlmostEqual(
            network.synapses_of("a", db_path=self.db)[0]["weight"], 0.7937, places=3
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO memory_activation (node_id, strength, tier) "
                "VALUES ('m2', 1.0, 'active')"
            )
        network.set_meta(
            "last_decay_at", (now - timedelta(days=30)).isoformat(), db_path=self.db
        )
        with mock.patch.object(config, "memory_brain_forgetting", return_value=False):
            strength.apply_decay(now=now, db_path=self.db)
        self.assertAlmostEqual(self.activation_row("m2")["strength"], 0.5, places=3)
        self.assertEqual(first["memory_rows"], 1)
        second = strength.apply_decay(now=now, db_path=self.db)
        self.assertEqual(second["days"], 0.0)
        self.assertAlmostEqual(self.activation_row("m1")["strength"], 0.45, places=3)

    def test_reinforce_memory_and_synapse(self) -> None:
        self.node("m1")
        network.upsert_activation("m1", {"strength": 0.2}, db_path=self.db)
        self.assertAlmostEqual(
            strength.reinforce_memory("m1", db_path=self.db), 0.32, places=5
        )
        self.assertEqual(self.activation_row("m1")["activation_count"], 1)
        network.upsert_synapse(
            {"from_neuron": "a", "to_neuron": "b", "weight": 0.2},
            db_path=self.db,
        )
        synapse_id = network.synapses_of("a", db_path=self.db)[0]["synapse_id"]
        self.assertAlmostEqual(
            strength.reinforce_synapse(synapse_id, db_path=self.db), 0.28, places=5
        )

    def test_reinforce_skips_unknown_node(self) -> None:
        self.assertEqual(strength.reinforce_memory("ghost", db_path=self.db), 0.0)
        self.assertIsNone(network.get_activation("ghost", db_path=self.db))

    def test_reinforce_after_node_delete_leaves_no_orphan(self) -> None:
        self.node("m1")
        network.upsert_activation("m1", {"strength": 0.5}, db_path=self.db)
        with store.connect(self.db) as connection:
            connection.execute("DELETE FROM memory_nodes WHERE node_id='m1'")
            orphans = connection.execute(
                "SELECT COUNT(*) FROM memory_activation a LEFT JOIN memory_nodes n "
                "ON n.node_id=a.node_id WHERE n.node_id IS NULL"
            ).fetchone()[0]
        self.assertEqual(orphans, 1)
        self.assertEqual(strength.reinforce_memory("m1", db_path=self.db), 0.0)
        with store.connect(self.db) as connection:
            remaining = connection.execute(
                "SELECT COUNT(*) FROM memory_activation a LEFT JOIN memory_nodes n "
                "ON n.node_id=a.node_id WHERE n.node_id IS NULL"
            ).fetchone()[0]
            strength_value = connection.execute(
                "SELECT strength FROM memory_activation WHERE node_id='m1'"
            ).fetchone()[0]
        self.assertEqual(remaining, 1)
        self.assertAlmostEqual(strength_value, 0.5, places=5)

    def test_coactivate_creates_then_strengthens(self) -> None:
        self.assertTrue(strength.coactivate("a", "b", db_path=self.db))
        link = network.synapses_of("a", db_path=self.db)[0]
        self.assertEqual(link["relation"], "coactivation")
        before = link["weight"]
        self.assertTrue(strength.coactivate("b", "a", db_path=self.db))
        self.assertGreater(
            network.synapses_of("a", db_path=self.db)[0]["weight"], before
        )

    def test_unbind_weak_archives_old_low_weight(self) -> None:
        now = datetime(2026, 11, 10)
        network.upsert_synapse(
            {
                "from_neuron": "a",
                "to_neuron": "b",
                "weight": 0.1,
                "last_activated_at": (now - timedelta(days=90)).isoformat(),
            },
            db_path=self.db,
        )
        network.upsert_synapse(
            {
                "from_neuron": "a",
                "to_neuron": "c",
                "weight": 0.5,
                "last_activated_at": (now - timedelta(days=90)).isoformat(),
            },
            db_path=self.db,
        )
        self.assertEqual(strength.unbind_weak(now=now, db_path=self.db), 1)
        active = network.synapses_of("a", db_path=self.db)
        self.assertEqual([item["other"] for item in active], ["c"])

    def test_unbind_keeps_fresh_coactivation(self) -> None:
        now = datetime.now()
        self.assertTrue(strength.coactivate("a", "b", now=now, db_path=self.db))
        self.assertEqual(strength.unbind_weak(now=now, db_path=self.db), 0)
        later = now + timedelta(days=61)
        self.assertEqual(
            strength.unbind_weak(now=later, db_path=self.db, dry_run=True), 1
        )
        self.assertTrue(
            any(
                item["other"] == "b"
                for item in network.synapses_of("a", db_path=self.db)
            )
        )
        self.assertEqual(strength.unbind_weak(now=later, db_path=self.db), 1)

    def test_coactivate_recalled_links_top_neurons(self) -> None:
        network.upsert_neuron(
            {"neuron_id": "ep_a", "episode_id": "ep_a"}, db_path=self.db
        )
        network.upsert_neuron(
            {"neuron_id": "ep_b", "episode_id": "ep_b"}, db_path=self.db
        )
        self.node("m1")
        self.node("m2")
        network.upsert_member("ep_a", "m1", db_path=self.db)
        network.upsert_member("ep_b", "m2", db_path=self.db)
        with mock.patch.object(config, "memory_neuron_enabled", return_value=True):
            pairs = strength.coactivate_recalled(
                [{"id": "m1"}, {"id": "m2"}, {"id": "notes:x.md"}],
                db_path=self.db,
            )
        self.assertEqual(pairs, 1)
        links = network.synapses_of("ep_a", db_path=self.db)
        self.assertEqual([item["other"] for item in links], ["ep_b"])

    def test_notes_rows_do_not_create_activation(self) -> None:
        result = strength.reinforce_after_recall(
            [{"id": "notes:foo.md", "layer": "notes"}], db_path=self.db
        )
        self.assertEqual(result["memories"], 0)
        with store.connect(self.db) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM memory_activation WHERE node_id='notes:foo.md'"
            ).fetchone()[0]
        self.assertEqual(count, 0)


class LifecycleTest(_NetworkCase):
    def activation(
        self,
        node_id: str,
        strength: float,
        days_idle: int,
        **metadata: Any,
    ) -> datetime:
        self.node(node_id, **metadata)
        now = datetime(2026, 11, 10, 12, 0, 0)
        network.upsert_member("ep_a", node_id, db_path=self.db)
        network.upsert_activation(
            node_id,
            {
                "strength": strength,
                "last_activated_at": (now - timedelta(days=days_idle)).isoformat(),
                "activation_count": 1 if days_idle < 30 else 0,
            },
            db_path=self.db,
        )
        return now

    def test_protected_stays_active(self) -> None:
        now = self.activation("m1", 0.01, 400, protected=True, importance=9)
        lifecycle.classify_tiers(now=now, db_path=self.db)
        self.assertEqual(self.activation_row("m1")["tier"], "active")

    def test_weak_signal_archived(self) -> None:
        now = self.activation("m1", 0.01, 40, importance=2)
        counts = lifecycle.classify_tiers(now=now, db_path=self.db)
        self.assertEqual(counts["archive"], 1)
        activation = self.activation_row("m1")
        self.assertEqual(activation["tier"], "archive")
        self.assertTrue(activation["purge_after"])

    def test_strength_bands(self) -> None:
        now = self.activation("warm", 0.30, 60)
        self.activation("active", 0.50, 60)
        self.activation("archive", 0.10, 100)
        lifecycle.classify_tiers(now=now, db_path=self.db)
        self.assertEqual(self.activation_row("warm")["tier"], "warm")
        self.assertEqual(self.activation_row("active")["tier"], "active")
        self.assertEqual(self.activation_row("archive")["tier"], "archive")

    def test_classify_dry_run_does_not_write(self) -> None:
        now = self.activation("m1", 0.10, 100)
        counts = lifecycle.classify_tiers(now=now, db_path=self.db, dry_run=True)
        self.assertEqual(counts["archive"], 1)
        self.assertEqual(self.activation_row("m1")["tier"], "active")

    def test_mark_trashed_sets_retention(self) -> None:
        now = datetime(2026, 11, 10, 12, 0, 0)
        self.node("m1")
        lifecycle.mark_trashed("m1", now=now, db_path=self.db)
        activation = self.activation_row("m1")
        self.assertEqual(activation["tier"], "trash")
        self.assertEqual(
            activation["purge_after"], (now + timedelta(days=30)).isoformat()
        )


class _FakeHot:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete(self, memory_id: str) -> None:
        self.deleted.append(memory_id)


class PurgeTest(_NetworkCase):
    def test_purge_deletes_expired_only(self) -> None:
        now = datetime(2026, 11, 10, 12, 0, 0)
        past = (now - timedelta(days=1)).isoformat()
        future = (now + timedelta(days=10)).isoformat()
        for node_id in ("m1", "m2", "m3", "m4"):
            self.node(node_id)
            network.upsert_member("ep_a", node_id, db_path=self.db)
        network.upsert_activation(
            "m1", {"tier": "archive", "purge_after": past}, db_path=self.db
        )
        network.upsert_activation(
            "m2", {"tier": "archive", "purge_after": future}, db_path=self.db
        )
        network.upsert_activation("m3", {"tier": "active"}, db_path=self.db)
        self.node("m4", protected=True)
        network.upsert_activation(
            "m4", {"tier": "archive", "purge_after": past}, db_path=self.db
        )
        hot = _FakeHot()
        with (
            mock.patch.object(lifecycle, "_hot", return_value=hot),
            mock.patch.object(lifecycle, "_qdrant", return_value=None),
        ):
            result = lifecycle.purge_expired(now=now, db_path=self.db)
        self.assertEqual(result["eligible"], 2)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(hot.deleted, ["m1"])
        self.assertIsNone(store.get_node("m1", db_path=self.db))
        self.assertIsNone(network.get_activation("m1", db_path=self.db))
        for node_id in ("m2", "m3", "m4"):
            self.assertIsNotNone(store.get_node(node_id, db_path=self.db))

    def test_missing_hot_store_keeps_graph_rows(self) -> None:
        now = datetime(2026, 11, 10, 12, 0, 0)
        self.node("m1")
        network.upsert_activation(
            "m1",
            {"tier": "archive", "purge_after": (now - timedelta(days=1)).isoformat()},
            db_path=self.db,
        )
        with (
            mock.patch.object(lifecycle, "_hot", return_value=None),
            mock.patch.object(lifecycle, "_qdrant", return_value=None),
        ):
            result = lifecycle.purge_expired(now=now, db_path=self.db)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["failed"], 1)
        self.assertIsNotNone(store.get_node("m1", db_path=self.db))

    def test_dry_run_does_not_delete(self) -> None:
        now = datetime(2026, 11, 10, 12, 0, 0)
        self.node("m1")
        network.upsert_activation(
            "m1",
            {"tier": "archive", "purge_after": (now - timedelta(days=1)).isoformat()},
            db_path=self.db,
        )
        result = lifecycle.purge_expired(now=now, db_path=self.db, dry_run=True)
        self.assertEqual(result["eligible"], 1)
        self.assertEqual(result["deleted"], 0)
        self.assertIsNotNone(store.get_node("m1", db_path=self.db))


class ReconcileTest(_NetworkCase):
    def test_keeps_neuron_with_members_despite_stale_count(self) -> None:
        self.node("m1")
        network.upsert_neuron(
            {"neuron_id": "ep_new", "member_count": 0}, db_path=self.db
        )
        network.upsert_member("ep_new", "m1", db_path=self.db)
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["empty_neurons"], 0)
        self.assertIsNotNone(network.get_neuron("ep_new", db_path=self.db))
        self.assertEqual(network.neuron_of("m1", db_path=self.db), "ep_new")
        self.assertEqual(self.neuron_row("ep_new")["member_count"], 1)

    def test_removes_truly_empty_neuron_with_stale_count(self) -> None:
        network.upsert_neuron(
            {"neuron_id": "ep_old", "member_count": 3}, db_path=self.db
        )
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["empty_neurons"], 1)
        self.assertIsNone(network.get_neuron("ep_old", db_path=self.db))

    def test_removes_member_pointing_to_missing_neuron(self) -> None:
        self.node("m1")
        network.upsert_member("ep_missing", "m1", db_path=self.db)
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["ghost_members"], 1)
        self.assertEqual(network.neuron_of("m1", db_path=self.db), "")
        self.assertEqual(network.stats(db_path=self.db)["orphan_members"], 0)

    def test_removes_orphan_activation_but_keeps_live_rows(self) -> None:
        self.node("m1")
        network.upsert_activation("m1", {"strength": 0.5}, db_path=self.db)
        network.upsert_activation("ghost", {"strength": 0.5}, db_path=self.db)
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["orphan_activation"], 1)
        self.assertIsNotNone(network.get_activation("m1", db_path=self.db))
        self.assertIsNone(network.get_activation("ghost", db_path=self.db))

    def test_removes_neuron_whose_members_are_all_inactive(self) -> None:
        self.node("m1")
        self.node("m2")
        store.set_status("m1", "archived", db_path=self.db)
        network.upsert_neuron({"neuron_id": "ep_gone"}, db_path=self.db)
        network.upsert_neuron({"neuron_id": "ep_live"}, db_path=self.db)
        network.upsert_member("ep_gone", "m1", db_path=self.db)
        network.upsert_member("ep_live", "m2", db_path=self.db)
        network.upsert_synapse(
            {"from_neuron": "ep_gone", "to_neuron": "ep_live", "weight": 0.8},
            db_path=self.db,
        )
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["inactive_neurons"], 1)
        self.assertEqual(result["empty_neurons"], 0)
        self.assertIsNone(network.get_neuron("ep_gone", db_path=self.db))
        self.assertEqual(network.neuron_of("m1", db_path=self.db), "")

    def test_keeps_neuron_with_at_least_one_active_member(self) -> None:
        self.node("m1")
        self.node("m2")
        store.set_status("m2", "archived", db_path=self.db)
        network.upsert_neuron({"neuron_id": "ep_mixed"}, db_path=self.db)
        network.upsert_member("ep_mixed", "m1", db_path=self.db)
        network.upsert_member("ep_mixed", "m2", db_path=self.db)
        result = network_build.reconcile_network(db_path=self.db)
        self.assertEqual(result["inactive_neurons"], 0)
        self.assertIsNotNone(network.get_neuron("ep_mixed", db_path=self.db))
        self.assertEqual(network.neuron_of("m1", db_path=self.db), "ep_mixed")
        self.assertEqual(network.neuron_of("m2", db_path=self.db), "ep_mixed")


class MergeSplitTest(_NetworkCase):
    def test_merge_moves_every_member(self) -> None:
        network.ensure_neuron(
            {"neuron_id": "ep_source", "episode_id": "ep_source"}, db_path=self.db
        )
        network.ensure_neuron(
            {"neuron_id": "ep_target", "episode_id": "ep_target"}, db_path=self.db
        )
        for index in range(205):
            node_id = f"m{index:03d}"
            self.node(node_id)
            network.upsert_member("ep_source", node_id, db_path=self.db)
        result = network_build.merge_neurons("ep_source", "ep_target", db_path=self.db)
        self.assertEqual(result["members"], 205)
        self.assertEqual(
            len(network.members_of("ep_target", limit=1000, db_path=self.db)), 205
        )
        self.assertIsNone(network.get_neuron("ep_source", db_path=self.db))


class GovernanceSyncTest(_NetworkCase):
    def setUp(self) -> None:
        super().setUp()
        self.node("a1", episode_id="ep_a")
        self.node("a2", episode_id="ep_a")
        self.node("b1", episode_id="ep_b")
        self.node("b2", episode_id="ep_b")
        self.node("x1", episode_id="ep_x")
        network_build.migrate_network(db_path=self.db, apply=True)

    def test_sync_episode_change_moves_membership(self) -> None:
        self.assertTrue(
            network_build.sync_episode_change("a1", "ep_a", "ep_b", db_path=self.db)
        )
        self.assertEqual(network.neuron_of("a1", db_path=self.db), "ep_b")
        self.assertEqual(
            [item["node_id"] for item in network.members_of("ep_b", db_path=self.db)],
            ["a1", "b1", "b2"],
        )
        self.assertEqual(
            [item["node_id"] for item in network.members_of("ep_a", db_path=self.db)],
            ["a2"],
        )

    def test_merge_neurons_moves_members_and_synapses(self) -> None:
        network.upsert_synapse(
            {"from_neuron": "ep_b", "to_neuron": "ep_x", "weight": 0.8},
            db_path=self.db,
        )
        result = network_build.merge_neurons("ep_b", "ep_a", db_path=self.db)
        self.assertEqual(result["members"], 2)
        self.assertIsNone(network.get_neuron("ep_b", db_path=self.db))
        self.assertEqual(
            [item["node_id"] for item in network.members_of("ep_a", db_path=self.db)],
            ["a1", "a2", "b1", "b2"],
        )
        self.assertEqual(
            [item["other"] for item in network.synapses_of("ep_a", db_path=self.db)],
            ["ep_x"],
        )

    def test_split_neuron_distributes_external_synapses(self) -> None:
        network.upsert_synapse(
            {"from_neuron": "ep_a", "to_neuron": "ep_x", "weight": 0.8},
            db_path=self.db,
        )
        result = network_build.split_neuron(
            "ep_a",
            {"ep_new1": ["a1"], "ep_new2": ["a2"]},
            db_path=self.db,
        )
        self.assertEqual(result["groups"], 2)
        self.assertIsNone(network.get_neuron("ep_a", db_path=self.db))
        first = network.synapses_of("ep_new1", db_path=self.db)
        second = network.synapses_of("ep_new2", db_path=self.db)
        self.assertEqual([item["other"] for item in first], ["ep_x"])
        self.assertEqual([item["other"] for item in second], ["ep_x"])
        self.assertAlmostEqual(first[0]["weight"], 0.4)
        self.assertAlmostEqual(second[0]["weight"], 0.4)


class _Point:
    def __init__(
        self,
        point_id: str,
        vector: list[float] | None = None,
        score: float | None = None,
    ) -> None:
        self.id = point_id
        self.vector = vector
        self.score = score


class _Result:
    def __init__(self, points: list[_Point]) -> None:
        self.points = points


class _FakeClient:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vectors = vectors

    def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        with_payload: bool,
        with_vectors: bool,
    ) -> list[_Point]:
        return [
            _Point(point_id, vector=self.vectors[point_id])
            for point_id in ids
            if point_id in self.vectors
        ]

    def query_batch_points(
        self, collection_name: str, requests: list[Any]
    ) -> list[_Result]:
        results: list[_Result] = []
        for request in requests:
            scored = []
            for point_id, vector in self.vectors.items():
                dot = sum(a * b for a, b in zip(request.query, vector))
                left = sum(a * a for a in request.query) ** 0.5
                right = sum(b * b for b in vector) ** 0.5
                scored.append((dot / (left * right), point_id))
            scored.sort(reverse=True)
            results.append(
                _Result(
                    [
                        _Point(point_id, score=score)
                        for score, point_id in scored[: request.limit]
                    ]
                )
            )
        return results


class _FakeStore:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.client = _FakeClient(vectors)
        self.collection_name = "mem0"


class _FakeVectorHot:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vector_store = _FakeStore(vectors)


VECTORS = {
    "a1": [1.0, 0.0],
    "a2": [0.9, 0.1],
    "b1": [0.95, 0.05],
    "b2": [0.8, 0.2],
    "c1": [0.0, 1.0],
}


class SynapseBuildTest(_NetworkCase):
    def setUp(self) -> None:
        super().setUp()
        self.node("a1", episode_id="ep_a")
        self.node("a2", episode_id="ep_a")
        self.node("b1", episode_id="ep_b")
        self.node("b2", episode_id="ep_b")
        self.node("c1", episode_id="ep_c")
        network_build.migrate_network(db_path=self.db, apply=True)
        self.hot = _FakeVectorHot(VECTORS)

    def test_candidates_use_centroids_and_floor(self) -> None:
        result = asyncio.run(
            network_build.build_synapse_candidates(
                db_path=self.db, hot=self.hot, llm_limit=0
            )
        )
        pairs = {(item["left_group"], item["right_group"]) for item in result["pairs"]}
        self.assertIn(("ep_a", "ep_b"), pairs)
        self.assertNotIn(("ep_a", "ep_c"), pairs)
        self.assertFalse(result["vector_unavailable"])
        self.assertEqual(result["budget_exhausted"], False)

    def test_since_anchors_compare_across_timezones(self) -> None:
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE memory_nodes SET created_at='2026-11-11T10:00:00+00:00' "
                "WHERE node_id IN ('a1', 'a2')"
            )
        local_naive = (
            datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)
            .astimezone()
            .replace(tzinfo=None)
        )
        result = asyncio.run(
            network_build.build_synapse_candidates(
                db_path=self.db,
                hot=self.hot,
                since=local_naive.isoformat(),
                llm_limit=0,
            )
        )
        pairs = {(item["left_group"], item["right_group"]) for item in result["pairs"]}
        self.assertIn(("ep_a", "ep_b"), pairs)

    def test_orphan_neurons_returns_unlinked(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO synapses "
                "(from_neuron,to_neuron,weight,created_at,updated_at,status) "
                "VALUES ('ep_a','ep_b',0.9,'2026-11-28','2026-11-28','active')"
            )
        self.assertEqual(network_build.orphan_neurons(self.db, 10), ["ep_c"])
        self.assertEqual(network_build.orphan_neurons(self.db, 0), [])

    def test_orphan_neurons_filters_members_and_orders_oldest(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE neurons SET created_at='2026-08-01T00:00:00+00:00' "
                "WHERE neuron_id='ep_c'"
            )
            connection.execute(
                "UPDATE neurons SET created_at='2026-11-01T00:00:00+00:00' "
                "WHERE neuron_id='ep_a'"
            )
            connection.execute(
                "UPDATE neurons SET created_at='2026-11-02T00:00:00+00:00' "
                "WHERE neuron_id='ep_b'"
            )
        self.assertEqual(
            network_build.orphan_neurons(self.db, 10, member_max=1), ["ep_c"]
        )
        self.assertEqual(
            network_build.orphan_neurons(self.db, 2, order="oldest"),
            ["ep_c", "ep_a"],
        )

    def test_orphan_neurons_counts_only_active_members(self) -> None:
        store.upsert_node(
            "c2",
            layer="hot",
            status="archived",
            title="c2",
            metadata={"episode_id": "ep_c"},
            db_path=self.db,
        )
        network.upsert_member("ep_c", "c2", db_path=self.db)
        network.ensure_neuron({"neuron_id": "ep_dead"}, db_path=self.db)
        store.upsert_node(
            "d1",
            layer="hot",
            status="archived",
            title="d1",
            metadata={},
            db_path=self.db,
        )
        network.upsert_member("ep_dead", "d1", db_path=self.db)
        self.assertIn("ep_c", network_build.orphan_neurons(self.db, 10, member_max=1))
        self.assertNotIn("ep_dead", network_build.orphan_neurons(self.db, 10))

    def test_seed_neurons_restrict_anchor_scan(self) -> None:
        result = asyncio.run(
            network_build.build_synapse_candidates(
                db_path=self.db,
                hot=self.hot,
                llm_limit=0,
                seed_neurons=["ep_c"],
            )
        )
        for pair in result["pairs"]:
            self.assertIn("ep_c", (pair["left_group"], pair["right_group"]))

    def test_llm_unconfigured_marks_skipped(self) -> None:
        with mock.patch.object(llm_client, "is_configured", return_value=False):
            result = asyncio.run(
                network_build.build_synapse_candidates(
                    db_path=self.db, hot=self.hot, llm_limit=10
                )
            )
        self.assertTrue(result["llm_skipped"])
        self.assertEqual(result["calls"], 0)
        self.assertEqual(result["parse_failed"], 0)
        self.assertTrue(result["decisions"])

    def test_review_pairs_rejects_cross_batch_ids(self) -> None:
        pairs: list[dict[str, Any]] = [
            {
                "pair_id": f"syn:{name}|{name}x",
                "left_group": name,
                "right_group": f"{name}x",
                "score": 0.6,
                "cosine": 0.6,
                "left_samples": [],
                "right_samples": [],
            }
            for name in ("a", "c")
        ]
        raw = json.dumps(
            {
                "decisions": [
                    {"pair_id": "syn:c|cx", "relation": "same_task", "strength": 0.9}
                ]
            }
        )
        llm = mock.AsyncMock(return_value=raw)
        result = asyncio.run(
            network_build.review_pairs(pairs, llm=llm, batch_size=1, max_calls=2)
        )
        self.assertEqual(
            [item["pair_id"] for item in result["decisions"]], ["syn:c|cx"]
        )

    def test_review_pairs_validates_output(self) -> None:
        pair = {
            "pair_id": "syn:ep_a|ep_b",
            "left_group": "ep_a",
            "right_group": "ep_b",
            "score": 0.8,
            "left_samples": [{"text": "a", "truncated": False}],
            "right_samples": [{"text": "b", "truncated": False}],
        }

        async def valid(prompt: str, **kwargs: Any) -> str:
            return json.dumps(
                {
                    "decisions": [
                        {
                            "pair_id": "syn:ep_a|ep_b",
                            "relation": "same_task",
                            "strength": 0.9,
                        },
                        {
                            "pair_id": "syn:unknown|x",
                            "relation": "same_task",
                            "strength": 0.9,
                        },
                        {
                            "pair_id": "syn:ep_a|ep_b",
                            "relation": "none",
                            "strength": 0.9,
                        },
                    ]
                }
            )

        result = asyncio.run(network_build.review_pairs([pair], llm=valid, max_calls=1))
        self.assertEqual(len(result["decisions"]), 1)
        self.assertEqual(result["decisions"][0]["final_weight"], 0.85)
        self.assertEqual(result["rejected"], 2)

        async def broken(prompt: str, **kwargs: Any) -> str:
            return "not json"

        failed = asyncio.run(
            network_build.review_pairs([pair], llm=broken, max_calls=1)
        )
        self.assertEqual(failed["decisions"], [])
        self.assertEqual(failed["parse_failed"], 1)

    def test_write_synapses_applies_threshold(self) -> None:
        decisions = [
            {
                "left_group": "ep_a",
                "right_group": "ep_b",
                "relation": "same_task",
                "final_weight": 0.7,
            },
            {
                "left_group": "ep_a",
                "right_group": "ep_c",
                "relation": "reference",
                "final_weight": 0.5,
            },
        ]
        self.assertEqual(network_build.write_synapses(decisions, db_path=self.db), 1)
        links = network.synapses_of("ep_a", db_path=self.db)
        self.assertEqual([item["other"] for item in links], ["ep_b"])

    def test_degree_cap_archives_low_weight(self) -> None:
        for index, target in enumerate(("t1", "t2", "t3")):
            network.upsert_synapse(
                {
                    "from_neuron": "hub",
                    "to_neuron": target,
                    "weight": 0.9 - index * 0.1,
                },
                db_path=self.db,
            )
        self.assertEqual(
            network_build.enforce_degree_cap(db_path=self.db, cap=1, dry_run=True),
            2,
        )
        self.assertEqual(len(network.synapses_of("hub", db_path=self.db)), 3)
        self.assertEqual(network_build.enforce_degree_cap(db_path=self.db, cap=1), 2)
        active = network.synapses_of("hub", db_path=self.db)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["other"], "t1")


class RollbackScriptTest(_NetworkCase):
    def _script(self) -> ModuleType:
        path = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "memory_network_rollback.py"
        )
        spec = importlib.util.spec_from_file_location("memory_network_rollback", path)
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_export_import_round_trip_with_blob(self) -> None:
        script = self._script()
        centroid = b"\x00\x01\x02\x03"
        network.upsert_neuron(
            {
                "neuron_id": "ep_a",
                "episode_id": "ep_a",
                "centroid": centroid,
            },
            db_path=self.db,
        )
        self.node("m1")
        network.upsert_member("ep_a", "m1", db_path=self.db)
        target = Path(self._tmp.name) / "export.json"
        result = script._export(self.db, target)
        self.assertEqual(result["tables"]["neurons"], 1)
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("__bytes__", payload["neurons"][0]["centroid"])

        script._drop(self.db)
        with store.connect(self.db) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertIn("neurons", tables)
        self.assertEqual(int(version), store.SCHEMA_VERSION)

        restored = script._import(self.db, target)
        self.assertEqual(restored["tables"]["neuron_members"], 1)
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT centroid FROM neurons WHERE neuron_id='ep_a'"
            ).fetchone()
        self.assertEqual(row[0], centroid)


class PromptTextCompletenessTest(unittest.TestCase):
    def test_neuron_link_samples_keep_full_fact(self) -> None:
        fact = "x" * 5000
        samples = network_build._sample([{"node_id": "n1", "metadata": {"fact": fact}}])
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["id"], "n1")
        self.assertEqual(samples[0]["text"], fact)


class ReviewConcurrencyTest(unittest.TestCase):
    def _pairs(self, count: int) -> list[dict[str, Any]]:
        return [
            {
                "pair_id": f"syn:ep_{index}|ep_{index + 1}",
                "left_group": f"ep_{index}",
                "right_group": f"ep_{index + 1}",
                "score": 0.8,
                "left_samples": [{"id": f"a{index}", "text": "a"}],
                "right_samples": [{"id": f"b{index}", "text": "b"}],
            }
            for index in range(count)
        ]

    def test_concurrent_review_matches_sequential(self) -> None:
        pairs = self._pairs(30)

        async def llm(prompt: str, **kwargs: Any) -> str:
            return json.dumps({"decisions": []})

        sequential = asyncio.run(
            network_build.review_pairs(pairs, llm=llm, concurrency=1, batch_size=10)
        )
        concurrent = asyncio.run(
            network_build.review_pairs(pairs, llm=llm, concurrency=5, batch_size=10)
        )
        self.assertEqual(sequential["calls"], concurrent["calls"])
        self.assertEqual(sequential["parse_failed"], concurrent["parse_failed"])
        self.assertEqual(sequential["rejected"], concurrent["rejected"])

    def test_semaphore_caps_in_flight_batches(self) -> None:
        pairs = self._pairs(40)
        active = 0
        peak = 0

        async def llm(prompt: str, **kwargs: Any) -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return json.dumps({"decisions": []})

        asyncio.run(
            network_build.review_pairs(pairs, llm=llm, concurrency=3, batch_size=10)
        )
        self.assertLessEqual(peak, 3)
        self.assertGreater(peak, 1)


class EventLoopYieldTest(unittest.TestCase):
    def test_build_candidates_yields_to_event_loop(self) -> None:
        ticks = 0

        def slow_group_nodes(db_path: str) -> dict[str, Any]:
            time.sleep(0.15)
            return {}

        async def run() -> None:
            nonlocal ticks

            async def ticker() -> None:
                nonlocal ticks
                while True:
                    ticks += 1
                    await asyncio.sleep(0.01)

            task = asyncio.create_task(ticker())
            with (
                mock.patch.object(
                    network_build, "_group_nodes", side_effect=slow_group_nodes
                ),
                mock.patch.object(network_build, "_try_hot", return_value=None),
            ):
                await network_build.build_synapse_candidates(db_path=f"{SLASH_TMP}/x")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(run())
        self.assertGreater(ticks, 3)


class OrphanSweepBuildTest(_NetworkCase):
    def setUp(self) -> None:
        super().setUp()
        self.node("a1", episode_id="ep_a")
        self.node("a2", episode_id="ep_a")
        self.node("c1", episode_id="ep_c")
        network_build.migrate_network(db_path=self.db, apply=True)
        self.hot = _FakeVectorHot(
            {"a1": [1.0, 0.0], "a2": [0.9, 0.1], "c1": [0.95, 0.05]}
        )

    def test_seed_pulls_orphan_into_candidates(self) -> None:
        result = asyncio.run(
            network_build.build_synapse_candidates(
                db_path=self.db,
                hot=self.hot,
                llm_limit=0,
                since="2030-01-01T00:00:00+00:00",
                seed_neurons=["ep_c"],
                pair_mode="v3",
            )
        )
        pairs = {(pair["left_group"], pair["right_group"]) for pair in result["pairs"]}
        self.assertTrue(any("ep_c" in pair for pair in pairs))

    def test_seed_only_ignores_since_anchors(self) -> None:
        result = asyncio.run(
            network_build.build_synapse_candidates(
                db_path=self.db,
                hot=self.hot,
                llm_limit=0,
                since="2026-01-01T00:00:00+00:00",
                seed_neurons=["ep_c"],
                seed_only=True,
                pair_mode="v3",
            )
        )
        pairs = {(pair["left_group"], pair["right_group"]) for pair in result["pairs"]}
        self.assertTrue(pairs)
        self.assertTrue(all("ep_c" in pair for pair in pairs))

    def test_future_since_without_seed_has_no_pairs(self) -> None:
        result = asyncio.run(
            network_build.build_synapse_candidates(
                db_path=self.db,
                hot=self.hot,
                llm_limit=0,
                since="2030-01-01T00:00:00+00:00",
                pair_mode="v3",
            )
        )
        self.assertEqual(result["pairs"], [])


if __name__ == "__main__":
    unittest.main()
