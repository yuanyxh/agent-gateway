"""Synthetic tests for anchor summary caching, triggers and observability."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar, cast
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from mcp.types import TextContent  # noqa: E402

from agent_gateway.core import prompt_loader  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.mcp import server_anchor_tools  # noqa: E402
from agent_gateway.services.memory.service import MemoryService  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchor_embeddings,
    anchor_summary_generate,
    anchor_summary_refresh,
    anchor_summary_store,
    anchors,
    entities,
    store,
    anchor_facts,
)

REDACTED = "[REDACTED]"
ROOT = Path(__file__).resolve().parents[1]
_T = TypeVar("_T")


async def _resolve(awaitable: Awaitable[_T]) -> _T:
    return await awaitable


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill_summaries = _load_script("backfill_anchor_summaries")
_ID_RE = re.compile(r"^(\d+) \|", re.MULTILINE)


def _ids_from_prompt(prompt: str) -> list[int]:
    return [int(value) for value in _ID_RE.findall(prompt)]


def _summary_reply(prompt: str) -> str:
    ids = _ids_from_prompt(prompt)
    chunks: list[list[int]] = []
    for index in range(0, len(ids), 10):
        chunks.append(ids[index : index + 10])
    sections = [
        {
            "title": f"section-{index}",
            "points": [{"text": f"synthetic point {index}", "edge_ids": chunk}],
        }
        for index, chunk in enumerate(chunks)
    ]
    return json.dumps({"sections": sections}, ensure_ascii=False)


class SummaryFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            for node_id in ("m1", "m2"):
                connection.execute(
                    "INSERT OR REPLACE INTO memory_nodes "
                    "(node_id, layer, type, status, content_hash, title, source_file, "
                    "created_at, updated_at, metadata) "
                    "VALUES (?, 'hot', '', 'active', ?, ?, '', "
                    "'2025-01-01T00:00:00', '2025-01-01T00:00:00', ?)",
                    (
                        node_id,
                        node_id,
                        node_id,
                        json.dumps({"fact": f"synthetic evidence {node_id}"}),
                    ),
                )
            self.alpha = self._anchor(connection, "Alpha")
            self.beta = self._anchor(connection, "Beta")
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _anchor(self, connection: sqlite3.Connection, name: str) -> str:
        eid = entities.entity_id(name)
        connection.execute(
            "INSERT OR IGNORE INTO entities "
            "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
            "VALUES (?, ?, '', '[]', '{}', 't', 't')",
            (eid, name),
        )
        connection.execute(
            "INSERT OR IGNORE INTO anchors "
            "(entity_id, kind, owner_user_id, priority, status, protected, implicit, role, "
            "use_count, created_at, updated_at, metadata) "
            "VALUES (?, '', '', 5, 'active', 0, 0, '', 0, 't', 't', '{}')",
            (eid,),
        )
        return eid

    def _entity(self, connection: sqlite3.Connection, name: str) -> str:
        eid = entities.entity_id(name)
        connection.execute(
            "INSERT OR IGNORE INTO entities "
            "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
            "VALUES (?, ?, '', '[]', '{}', 't', 't')",
            (eid, name),
        )
        return eid

    def _fact(
        self,
        subject: str,
        predicate: str,
        obj: str,
        *,
        evidence: list[str] | None = None,
        worthy: int | None = 1,
        valid_to: str | None = None,
        supports: int = 1,
    ) -> int:
        with store.connect(self.db) as connection:
            left = self._entity(connection, subject)
            right = self._entity(connection, obj)
            connection.execute(
                "INSERT OR REPLACE INTO memory_edges "
                "(edge_id, from_id, to_id, type, predicate, weight, created_at, "
                "metadata, valid_from, valid_to, supports, contradicts, category, "
                "slot, polarity, confidence, anchor_worthy, anchor_reason, functional) "
                "SELECT NULL, ?, ?, 'fact', ?, 1.0, 't', ?, "
                "'2025-01-01T00:00:00', ?, ?, 0, '', '', '', 0.9, ?, '', 0 "
                "WHERE NOT EXISTS (SELECT 1 FROM memory_edges WHERE from_id=? "
                "AND to_id=? AND type='fact' AND predicate=?)",
                (
                    left,
                    right,
                    predicate,
                    json.dumps(
                        {"evidence": evidence if evidence is not None else ["m1"]}
                    ),
                    valid_to,
                    supports,
                    worthy,
                    left,
                    right,
                    predicate,
                ),
            )
            row = connection.execute(
                "SELECT edge_id FROM memory_edges WHERE from_id=? AND to_id=? "
                "AND type='fact' AND predicate=?",
                (left, right, predicate),
            ).fetchone()
            connection.commit()
        assert row is not None
        return int(row[0])

    def _close_fact(self, edge_id: int) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE memory_edges SET valid_to='2025-06-01T00:00:00' WHERE edge_id=?",
                (edge_id,),
            )
            connection.commit()

    def _patch_llm(self, reply: Callable[[str], str] | None) -> Any:
        stack = []

        def chat(prompt: str, **_kwargs: object) -> str | None:
            if reply is None:
                return None
            return reply(prompt)

        patches = [
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "model_identity", return_value="test-model"),
            mock.patch.object(llm_client, "chat", side_effect=chat),
        ]
        for patch in patches:
            patch.start()
            stack.append(patch)

        def stop() -> None:
            for patch in reversed(stack):
                patch.stop()

        self.addCleanup(stop)


class SchemaMigrationTests(SummaryFixture):
    def test_fresh_schema_is_current_with_anchor_summaries(self) -> None:
        with store.connect(self.db) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            indexes = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertIn("anchor_summaries", tables)
        self.assertIn("idx_nodes_episode", indexes)

    def test_v9_upgrade_creates_pre_v10_and_pre_v11_backup_once(self) -> None:
        path = os.path.join(self._tmp.name, "legacy.sqlite")
        with store.connect(path) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) "
                "VALUES ('keep', 'hot', '', 'active', 'keep', 'keep', '', 't', 't', '{}')"
            )
            connection.execute("DROP TABLE anchor_summaries")
            connection.execute("PRAGMA user_version=9")
            connection.commit()
        with store.connect(path) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            kept = connection.execute(
                "SELECT COUNT(*) FROM memory_nodes WHERE node_id='keep'"
            ).fetchone()[0]
            has_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='anchor_summaries'"
            ).fetchone()
        self.assertEqual(version, store.SCHEMA_VERSION)
        self.assertEqual(int(kept), 1)
        self.assertIsNotNone(has_table)
        for prefix in ("pre-v10", "pre-v11"):
            backups = list(Path(self._tmp.name).glob(f"legacy.{prefix}-*.sqlite"))
            self.assertEqual(len(backups), 1)
        with store.connect(path):
            pass
        for prefix in ("pre-v10", "pre-v11"):
            backups = list(Path(self._tmp.name).glob(f"legacy.{prefix}-*.sqlite"))
            self.assertEqual(len(backups), 1)


class SummaryGenerationTests(SummaryFixture):
    def test_full_summary_cache_hit_and_view(self) -> None:
        first = self._fact("Alpha", "lives_in", "CityA")
        second = self._fact("Alpha", "works_at", "OrgA")
        self._patch_llm(lambda prompt: _summary_reply(prompt))
        result = anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "full")
        self.assertEqual(result["llm_calls"], 1)
        row = anchor_summary_store._load_row(
            self.alpha, prompt_loader.current_lang(), self.db
        )
        assert row is not None
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["fact_count"], 2)
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["model"], "test-model")
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        self.assertFalse(view["stale"])
        self.assertEqual(view["status"], "ok")
        sections = view["sections"]
        cited = {
            int(edge)
            for section in sections
            for point in section["points"]
            for edge in point["edge_ids"]
        }
        self.assertEqual(cited, {first, second})
        preview, truncated = anchor_summary_store.preview_text(view)
        self.assertTrue(preview)
        self.assertFalse(truncated)
        again = anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        self.assertEqual(again["skipped"], "fresh")
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        self.assertEqual(view["fact_count"], 2)

    def test_incremental_add_and_remove_then_pure_removal(self) -> None:
        first = self._fact("Alpha", "lives_in", "CityA")
        second = self._fact("Alpha", "works_at", "OrgA")
        prompts: list[str] = []

        def reply(prompt: str) -> str:
            prompts.append(prompt)
            return _summary_reply(prompt)

        self._patch_llm(reply)
        first_result = anchor_summary_generate.generate_summary(
            self.alpha, db_path=self.db
        )
        self.assertEqual(first_result["mode"], "full")
        third = self._fact("Alpha", "drinks", "TeaA")
        self._close_fact(first)
        second_result = anchor_summary_generate.generate_summary(
            self.alpha, db_path=self.db
        )
        self.assertTrue(second_result["ok"])
        self.assertEqual(second_result["mode"], "incremental")
        self.assertEqual(second_result["delta_added"], 1)
        self.assertEqual(second_result["delta_removed"], 1)
        prompt = prompts[-1]
        self.assertIn(str(first), prompt)
        self.assertIn(f"{third} | Alpha | drinks | TeaA", prompt)
        self.assertNotIn(f"{third} | Alpha | lives_in", prompt)
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        cited = {
            int(edge)
            for section in view["sections"]
            for point in section["points"]
            for edge in point["edge_ids"]
        }
        self.assertEqual(cited, {second, third})
        calls_before = len(prompts)
        self._close_fact(second)
        removal = anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        self.assertTrue(removal["ok"])
        self.assertEqual(removal["mode"], "incremental")
        self.assertEqual(removal["llm_calls"], 0)
        self.assertEqual(len(prompts), calls_before)
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        self.assertFalse(view["stale"])
        cited = {
            int(edge)
            for section in view["sections"]
            for point in section["points"]
            for edge in point["edge_ids"]
        }
        self.assertEqual(cited, {third})

    def test_incremental_rejects_bad_or_unrelated_output(self) -> None:
        first = self._fact("Alpha", "lives_in", "CityA")
        second = self._fact("Alpha", "works_at", "OrgA")
        self._patch_llm(lambda prompt: _summary_reply(prompt))
        anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        self._fact("Alpha", "drinks", "TeaA")
        bad = json.dumps(
            {
                "sections": [
                    {
                        "title": "s",
                        "points": [{"text": "old only", "edge_ids": [first, second]}],
                    }
                ]
            }
        )
        with mock.patch.object(llm_client, "chat", return_value=bad):
            result = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "invalid_response")
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        self.assertTrue(view["stale"])
        self.assertEqual(view["status"], "error")
        with mock.patch.object(llm_client, "chat", return_value="not json"):
            result = anchor_summary_generate.generate_summary(
                self.alpha, force=True, db_path=self.db
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "invalid_response")

    def test_chunked_full_generation_preserves_every_edge_id(self) -> None:
        for index in range(350):
            self._fact(
                "Alpha",
                f"predicate_field_number_{index:03d}",
                f"object-field-with-a-long-synthetic-description-{index:03d}",
            )
        self._patch_llm(lambda prompt: _summary_reply(prompt))
        result = anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["chunks"], 2)
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        cited = {
            int(edge)
            for section in view["sections"]
            for point in section["points"]
            for edge in point["edge_ids"]
        }
        facts = anchor_facts.summary_facts(self.alpha, db_path=self.db)
        self.assertEqual(cited, {int(fact["edge_id"]) for fact in facts})

    def test_failure_backoff_unconfigured_and_model_change(self) -> None:
        self._fact("Alpha", "lives_in", "CityA")
        self._patch_llm(None)
        failed = anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "llm_call_failed")
        row = anchor_summary_store._load_row(
            self.alpha, prompt_loader.current_lang(), self.db
        )
        assert row is not None
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["attempts"], 1)
        self.assertIsNone(row["content"])
        self.assertTrue(row["next_retry_at"])
        with mock.patch.object(
            llm_client, "chat", side_effect=AssertionError("must not call")
        ):
            backed_off = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
        self.assertEqual(backed_off.get("skipped"), "backoff")
        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE anchor_summaries SET next_retry_at='2000-01-01T00:00:00+00:00' "
                "WHERE anchor_id=?",
                (self.alpha,),
            )
            connection.commit()
        with mock.patch.object(
            llm_client, "chat", side_effect=lambda prompt, **_: _summary_reply(prompt)
        ):
            recovered = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
        self.assertTrue(recovered["ok"])
        row = anchor_summary_store._load_row(
            self.alpha, prompt_loader.current_lang(), self.db
        )
        assert row is not None
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["attempts"], 0)
        with mock.patch.object(
            llm_client, "model_identity", return_value="other-model"
        ):
            view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        self.assertTrue(view["stale"])
        self._fact("Beta", "lives_in", "CityB")
        with (
            mock.patch.object(llm_client, "is_configured", return_value=False),
            mock.patch.object(
                llm_client, "chat", side_effect=AssertionError("must not call")
            ),
        ):
            unconfigured = anchor_summary_generate.generate_summary(
                self.beta, db_path=self.db
            )
        self.assertFalse(unconfigured["ok"])
        self.assertEqual(unconfigured["error_code"], "llm_unconfigured")
        self.assertIsNone(
            anchor_summary_store._load_row(
                self.beta, prompt_loader.current_lang(), self.db
            )
        )

    def test_no_facts_summary_and_preview_truncation(self) -> None:
        self._patch_llm(None)
        with (
            mock.patch.object(llm_client, "is_configured", return_value=False),
            mock.patch.object(
                llm_client, "chat", side_effect=AssertionError("must not call")
            ),
        ):
            result = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["llm_calls"], 0)
        view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
        assert view is not None
        self.assertEqual(view["sections"], [])
        self.assertFalse(view["stale"])
        long_views: dict[str, Any] = {
            "sections": [
                {"title": "s", "points": [{"text": "x" * 200, "edge_ids": [1]}]}
            ]
        }
        preview, truncated = anchor_summary_store.preview_text(long_views)
        self.assertTrue(truncated)
        self.assertEqual(len(preview), anchor_summary_store.PREVIEW_MAX_CHARS)

    def test_logs_do_not_contain_fact_text(self) -> None:
        self._fact("Alpha", "uses_synthetic_marker", "SecretObjectMarker")
        self._patch_llm(lambda prompt: _summary_reply(prompt))
        with self.assertLogs("server", level="INFO") as captured:
            anchor_summary_generate.generate_summary(self.alpha, db_path=self.db)
        joined = "\n".join(captured.output)
        self.assertIn("[anchor_summary] refresh", joined)
        self.assertNotIn("SecretObjectMarker", joined)
        self.assertNotIn("uses_synthetic_marker", joined)

    def test_rejects_truncated_json_and_out_of_chunk_ids(self) -> None:
        truncated = '{"sections":[{"title":"s","points":[{"text":"t","edge_ids":[1]'
        self.assertIsNone(anchor_summary_store.parse_summary_sections(truncated, {1}))
        unrelated = json.dumps(
            {"sections": [{"title": "s", "points": [{"text": "t", "edge_ids": [2]}]}]}
        )
        self.assertEqual(
            anchor_summary_store.parse_summary_sections(
                unrelated, {1}, required_any_of={1}
            ),
            [],
        )

    def test_incremental_changed_fact_drops_old_point_reference(self) -> None:
        merged = anchor_summary_store.merge_incremental(
            [{"title": "s", "points": [{"text": "old", "edge_ids": [1, 2]}]}],
            [{"title": "s", "points": [{"text": "new", "edge_ids": [1]}]}],
            {1, 2},
            changed_ids={1},
        )
        points = [point for section in merged for point in section["points"]]
        self.assertEqual(
            sorted(tuple(point["edge_ids"]) for point in points),
            [(1,), (2,)],
        )


class SummaryTriggerTests(SummaryFixture):
    def test_entities_hook_notifies_changed_anchors(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        with (
            mock.patch.object(runtime, "notify_changed") as notify,
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=False
            ),
            anchor_summary_refresh.bind_refresh_runtime(runtime),
        ):
            entities._refresh_changed_anchors({self.alpha}, self.db)
        notify.assert_called_once()
        args, kwargs = notify.call_args
        self.assertEqual(set(args[0]), {self.alpha})
        self.assertEqual(kwargs["db_path"], self.db)

    def test_promote_hook_notifies_summary(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        with (
            mock.patch.object(runtime, "notify_changed") as notify,
            anchor_summary_refresh.bind_refresh_runtime(runtime),
        ):
            promoted = anchors.promote_entity(
                self.alpha,
                explicit=True,
                db_path=self.db,
                refresh_embedding=False,
            )
        self.assertTrue(promoted)
        notify.assert_called_once()
        args, _kwargs = notify.call_args
        self.assertEqual(list(args[0]), [self.alpha])

    def test_write_hook_without_runtime_is_noop(self) -> None:
        self.assertIsNone(anchor_summary_refresh.current_refresh_runtime())
        with mock.patch.object(
            anchor_embeddings, "refresh_anchor_embedding", return_value=False
        ):
            entities._refresh_changed_anchors({self.alpha}, self.db)

    def test_status_snapshot_and_db_stats_shape(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        snapshot = runtime.status()
        self.assertIn("queue", snapshot)
        for key in (
            "size",
            "max",
            "dropped",
            "enqueued",
            "completed",
            "failed",
            "deduped",
            "skipped",
        ):
            self.assertIn(key, snapshot["queue"])
        stats = anchor_summary_store.db_summary_stats(self.db)
        for key in ("rows", "ok", "error", "stale", "missing"):
            self.assertIn(key, stats)
        self.assertIn("oldest_stale_updated_at", stats)


class MaintenanceRefreshTests(SummaryFixture):
    async def test_scheduled_refresh_clears_summary_after_facts_removed(self) -> None:
        edge_id = self._fact("Alpha", "lives_in", "CityA")
        self._patch_llm(lambda prompt: _summary_reply(prompt))
        generated = anchor_summary_generate.generate_summary(
            self.alpha, db_path=self.db
        )
        self.assertTrue(generated["ok"])
        self._close_fact(edge_id)
        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        scheduled_ids: list[str] = []

        def schedule_access(
            ids: list[str], *, trigger: str = "access", scope_id: str = ""
        ) -> int:
            self.assertEqual(trigger, "scheduled")
            scheduled_ids.extend(ids)
            return len(ids)

        runtime.schedule_access.side_effect = schedule_access
        service = MemoryService(
            TenantContext.default_local(),
            cast(Any, mock.MagicMock()),
            runtime,
        )
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            first = await service.maintenance_anchor_refresh()
            self.assertEqual(first, {"scheduled": 1, "anchors": 2, "due": 1})
            self.assertEqual(scheduled_ids, [self.alpha])
            cleared = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
            self.assertTrue(cleared["ok"])
            view = anchor_summary_store.summary_view(self.alpha, db_path=self.db)
            assert view is not None
            self.assertEqual(view["sections"], [])
            self.assertFalse(view["stale"])
            scheduled_ids.clear()
            second = await service.maintenance_anchor_refresh()
            self.assertEqual(second, {"scheduled": 0, "anchors": 2, "due": 0})
            self.assertEqual(scheduled_ids, [])

    async def test_scheduled_refresh_only_schedules_due_anchors(self) -> None:
        self._fact("Alpha", "lives_in", "CityA")
        self._fact("Beta", "lives_in", "CityB")
        self._patch_llm(lambda prompt: _summary_reply(prompt))
        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        calls: list[tuple[list[str], str]] = []

        def schedule_access(
            ids: list[str], *, trigger: str = "access", scope_id: str = ""
        ) -> int:
            self.assertEqual(trigger, "scheduled")
            calls.append((list(ids), scope_id))
            return len(ids)

        runtime.schedule_access.side_effect = schedule_access
        service = MemoryService(
            TenantContext.default_local(),
            cast(Any, mock.MagicMock()),
            runtime,
        )
        with mock.patch.object(store, "graph_db_path", return_value=Path(self.db)):
            first = await service.maintenance_anchor_refresh()
            self.assertEqual(first, {"scheduled": 2, "anchors": 2, "due": 2})
            self.assertEqual(
                sorted(anchor for ids, _ in calls for anchor in ids),
                sorted([self.alpha, self.beta]),
            )
            calls.clear()
            generated = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
            self.assertTrue(generated["ok"])
            second = await service.maintenance_anchor_refresh()
            self.assertEqual(second, {"scheduled": 1, "anchors": 2, "due": 1})
            self.assertEqual(
                [anchor for ids, _ in calls for anchor in ids], [self.beta]
            )


class RefreshWorkerTests(SummaryFixture):
    async def asyncSetUp(self) -> None:
        self._fact("Alpha", "lives_in", "CityA")
        self._fact("Beta", "lives_in", "CityB")

    async def _started_runtime(
        self,
    ) -> anchor_summary_refresh.AnchorSummaryRefreshRuntime:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        await runtime.start()
        self.addAsyncCleanup(runtime.stop)
        return runtime

    async def _wait_for(
        self, predicate: Callable[[], bool], timeout: float = 3.0
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.01)
        self.fail("condition not reached before timeout")

    async def test_worker_deduplicates_runs_jobs_and_survives_errors(self) -> None:
        runtime = await self._started_runtime()
        calls: list[str] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (force, trigger, db_path)
            calls.append(anchor_id)
            if anchor_id == self.alpha:
                raise RuntimeError("synthetic failure")
            return {"ok": True, "mode": "full"}

        with mock.patch.object(
            anchor_summary_refresh, "generate_summary", side_effect=fake
        ):
            first = runtime.schedule(
                [self.alpha, self.beta], trigger="write", db_path=self.db
            )
            second = runtime.schedule(
                [self.alpha, self.beta], trigger="access", db_path=self.db
            )
            self.assertEqual(first, 2)
            self.assertEqual(second, 0)
            await self._wait_for(
                lambda: (
                    set(calls) == {self.alpha, self.beta}
                    and not runtime.status()["inflight"]
                )
            )
            stats = runtime.status()
            self.assertGreaterEqual(stats["queue"]["completed"], 1)
            self.assertGreaterEqual(stats["queue"]["failed"], 1)
            self.assertGreaterEqual(stats["queue"]["deduped"], 2)

        with mock.patch.object(
            anchor_summary_refresh, "generate_summary", return_value={"ok": True}
        ):
            again = runtime.schedule([self.alpha], trigger="write", db_path=self.db)
            self.assertEqual(again, 1)
            await self._wait_for(
                lambda: (
                    runtime.status()["queue"]["completed"] >= 2
                    and not runtime.status()["inflight"]
                )
            )

    async def test_notify_changed_enqueues(self) -> None:
        runtime = await self._started_runtime()
        calls: list[str] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (force, trigger, db_path)
            calls.append(anchor_id)
            return {"ok": True}

        with mock.patch.object(
            anchor_summary_refresh, "generate_summary", side_effect=fake
        ):
            runtime.notify_changed([self.alpha], db_path=self.db)
            await self._wait_for(lambda: self.alpha in calls)

    async def test_queue_full_drops_without_blocking(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime(max_queue=1)
        started = asyncio.Event()

        async def hang(generation: int) -> None:
            _ = generation
            started.set()
            await asyncio.Event().wait()

        with mock.patch.object(runtime, "_consume_queue", new=hang):
            await runtime.start()
            self.addAsyncCleanup(runtime.stop)
            await asyncio.wait_for(started.wait(), timeout=1.0)
            runtime.schedule([self.alpha], trigger="access", db_path=self.db)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            runtime.schedule([self.beta], trigger="access", db_path=self.db)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            snapshot = runtime.status()
            self.assertGreaterEqual(snapshot["queue"]["dropped"], 1)
            self.assertEqual(snapshot["queue"]["size"], 1)

    async def test_no_loop_trigger_is_noop(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        self.assertEqual(
            runtime.schedule([self.alpha], trigger="write", db_path=self.db), 0
        )
        runtime.notify_changed([self.alpha], db_path=self.db)
        self.assertEqual(runtime.status()["queue"]["size"], 0)


class SummaryToolTests(SummaryFixture):
    def setUp(self) -> None:
        super().setUp()
        self._patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self._fact("Alpha", "lives_in", "CityA")

    def _call(
        self,
        handler: Callable[[dict[str, Any]], Awaitable[list[TextContent]]],
        arguments: dict[str, Any],
    ) -> Any:
        with bind_tenant_context(TenantContext.default_local()):
            blocks: list[TextContent] = asyncio.run(_resolve(handler(arguments)))
        return json.loads(blocks[0].text)

    def _runtime_mock(self) -> mock.MagicMock:
        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        runtime.is_inflight.return_value = False
        runtime.schedule.return_value = 0
        runtime.schedule_access.return_value = 0
        return runtime

    def test_anchor_get_summary_fields_and_async_refresh(self) -> None:
        runtime = self._runtime_mock()
        with mock.patch.object(
            anchor_summary_refresh, "current_refresh_runtime", return_value=runtime
        ):
            payload = self._call(
                server_anchor_tools._handle_anchor_get, {"anchor": "Alpha"}
            )
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["anchor"]["summary"])
        self.assertEqual(payload["anchor"]["related_profiles"], [])
        self.assertFalse(payload["anchor"]["related_profiles_truncated"])
        self.assertFalse(payload["summary_refresh_requested"])
        self.assertEqual(
            runtime.schedule_access.call_args.kwargs.get("trigger"), "access"
        )
        runtime2 = self._runtime_mock()
        runtime2.schedule.return_value = 1
        with mock.patch.object(
            anchor_summary_refresh, "current_refresh_runtime", return_value=runtime2
        ):
            payload = self._call(
                server_anchor_tools._handle_anchor_get,
                {"anchor": "Alpha", "refresh": True},
            )
        self.assertTrue(payload["summary_refresh_requested"])
        self.assertEqual(
            runtime2.schedule.call_args.kwargs.get("trigger"), "refresh_param"
        )
        self.assertIs(runtime2.schedule.call_args.kwargs.get("force"), True)
        runtime2.schedule_access.assert_not_called()

    def test_anchor_get_and_list_expose_cached_summary(self) -> None:
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "model_identity", return_value="test-model"),
            mock.patch.object(
                llm_client,
                "chat",
                side_effect=lambda prompt, **_: _summary_reply(prompt),
            ),
        ):
            result = anchor_summary_generate.generate_summary(
                self.alpha, db_path=self.db
            )
        self.assertTrue(result["ok"])
        runtime = self._runtime_mock()
        with (
            mock.patch.object(llm_client, "model_identity", return_value="test-model"),
            mock.patch.object(
                anchor_summary_refresh, "current_refresh_runtime", return_value=runtime
            ),
        ):
            payload = self._call(
                server_anchor_tools._handle_anchor_get, {"anchor": "Alpha"}
            )
            listed = self._call(
                server_anchor_tools._handle_anchor_list, {"include_implicit": True}
            )
        summary = payload["anchor"]["summary"]
        assert summary is not None
        self.assertFalse(summary["stale"])
        self.assertEqual(summary["status"], "ok")
        self.assertTrue(summary["sections"])
        row = next(
            item for item in listed["anchors"] if item["entity_id"] == self.alpha
        )
        self.assertTrue(row["summary_preview"])
        self.assertFalse(row["summary_stale"])
        self.assertEqual(row["summary_status"], "ok")
        self.assertFalse(row["summary_generating"])


class BatchReadTests(SummaryFixture):
    def _insert_summary(
        self,
        anchor_id: str,
        *,
        content: str,
        facts_hash: str,
        status: str = "ok",
        updated_at: str = "2026-01-01T00:00:00+00:00",
    ) -> None:
        lang = prompt_loader.current_lang()
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO anchor_summaries "
                "(anchor_id, lang, content, facts_snapshot, facts_hash, model, "
                "prompt_sha256, fact_count, status, last_error, attempts, "
                "next_retry_at, updated_at) VALUES "
                "(?, ?, ?, '[]', ?, 'test-model', ?, 1, ?, '', 0, NULL, ?)",
                (
                    anchor_id,
                    lang,
                    content,
                    facts_hash,
                    anchor_summary_store._prompt_sha256(),
                    status,
                    updated_at,
                ),
            )
            connection.commit()

    def test_summary_facts_batch_matches_single(self) -> None:
        self._fact("Alpha", "lives_in", "CityA", supports=3)
        self._fact("Alpha", "works_at", "OrgA")
        self._fact("Beta", "lives_in", "CityB")
        tokens = [self.alpha, self.beta, "missing", "Alpha", "", " alpha "]
        single = {
            key: anchor_facts.summary_facts(key, db_path=self.db) for key in tokens
        }
        batch = anchor_facts.summary_facts_batch(tokens, db_path=self.db)
        self.assertEqual(batch, single)
        self.assertEqual(set(batch), set(tokens))
        self.assertEqual(batch[""], [])
        self.assertEqual(batch[" alpha "], batch[self.alpha])
        self.assertEqual(anchor_facts.summary_facts_batch([]), {})

    def test_summary_views_batch_matches_single(self) -> None:
        self._fact("Alpha", "lives_in", "CityA")
        self._fact("Beta", "lives_in", "CityB")
        lang = prompt_loader.current_lang()
        alpha_facts = anchor_facts.summary_facts(self.alpha, db_path=self.db)
        alpha_hash = anchor_summary_store.facts_hash(
            anchor_summary_store.facts_snapshot(alpha_facts)
        )
        self._insert_summary(
            self.alpha,
            content=json.dumps(
                {
                    "sections": [
                        {"title": "s", "points": [{"text": "p", "edge_ids": [1]}]}
                    ]
                }
            ),
            facts_hash=alpha_hash,
        )
        self._insert_summary(
            self.beta,
            content="{broken",
            facts_hash="wrong",
            status="error",
        )
        ids = [self.alpha, self.beta, "missing"]
        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        runtime.is_inflight.return_value = False
        with (
            mock.patch.object(llm_client, "model_identity", return_value="test-model"),
            mock.patch.object(
                anchor_summary_refresh, "current_refresh_runtime", return_value=runtime
            ),
        ):
            single = {
                anchor_id: anchor_summary_store.summary_view(
                    anchor_id, lang=lang, db_path=self.db
                )
                for anchor_id in ids
            }
            batch = anchor_summary_store.summary_views(ids, lang=lang, db_path=self.db)
        self.assertEqual(batch, single)
        beta_view = single[self.beta]
        assert beta_view is not None
        self.assertEqual(beta_view["sections"], [])
        self.assertTrue(beta_view["stale"])
        self.assertEqual(anchor_summary_store.summary_views([]), {})
        with (
            mock.patch.object(llm_client, "model_identity", return_value="test-model"),
            mock.patch.object(
                anchor_summary_refresh, "current_refresh_runtime", return_value=runtime
            ),
        ):
            injected = anchor_summary_store.summary_views(
                ids,
                lang=lang,
                facts_by_anchor={
                    self.alpha: alpha_facts,
                    self.beta: anchor_facts.summary_facts(self.beta, db_path=self.db),
                },
                db_path=self.db,
            )
        self.assertEqual(injected, single)

    def test_stored_and_generated_section_parsing_match(self) -> None:
        raw = json.dumps(
            {
                "sections": [
                    {
                        "title": " spaced ",
                        "points": [
                            {
                                "text": " point ",
                                "edge_ids": [True, "2", 3, "bad", 2, 99],
                            }
                        ],
                    }
                ]
            }
        )
        generated = anchor_summary_store.parse_summary_sections(raw, {2, 3})
        stored = anchor_summary_store._parse_stored_sections(raw, allowed_ids={2, 3})
        self.assertEqual(generated, stored)
        assert stored is not None
        self.assertEqual(stored[0]["title"], "spaced")
        self.assertEqual(stored[0]["points"][0]["edge_ids"], [2, 3])
        unbounded = anchor_summary_store._parse_stored_sections(raw)
        assert unbounded is not None
        self.assertEqual(unbounded[0]["points"][0]["edge_ids"], [2, 3, 99])
        self.assertIsNone(anchor_summary_store._parse_stored_sections("{bad"))
        self.assertIsNone(
            anchor_summary_store.parse_summary_sections(
                '{"sections": [{"title": "s", "points": [{"text": "t", "edge_ids": [1]',
                {1},
            )
        )


class SummaryCliTests(SummaryFixture):
    def test_dry_run_apply_idempotent_cursor_and_status(self) -> None:
        self._fact("Alpha", "lives_in", "CityA")
        self._fact("Beta", "lives_in", "CityB")
        llm_patch = mock.patch.object(llm_client, "is_configured", return_value=True)
        model_patch = mock.patch.object(
            llm_client, "model_identity", return_value="test-model"
        )
        chat_patch = mock.patch.object(
            llm_client,
            "chat",
            side_effect=lambda prompt, **_: _summary_reply(prompt),
        )
        llm_patch.start()
        model_patch.start()
        chat_patch.start()
        self.addCleanup(llm_patch.stop)
        self.addCleanup(model_patch.stop)
        self.addCleanup(chat_patch.stop)
        dry = backfill_summaries.run(self.db, limit=1)
        self.assertFalse(dry["apply"])
        self.assertEqual(dry["processed"], 1)
        self.assertGreaterEqual(dry["remaining"], 1)
        self.assertEqual(
            list(Path(self._tmp.name).glob("graph.pre-anchor-summary-*.sqlite")), []
        )
        self.assertIsNone(
            anchor_summary_store._load_row(
                self.alpha, prompt_loader.current_lang(), self.db
            )
        )
        cursor = str(dry["next_cursor"])
        second_page = backfill_summaries.run(self.db, cursor=cursor, limit=1)
        self.assertEqual(second_page["processed"], 1)
        self.assertEqual(second_page["remaining"], 0)
        applied = backfill_summaries.run(self.db, apply=True, limit=10)
        self.assertEqual(applied["processed"], 2)
        self.assertEqual(applied["succeeded"], 2)
        self.assertTrue(applied["backup"])
        self.assertTrue(
            list(Path(self._tmp.name).glob("graph.pre-anchor-summary-*.sqlite"))
        )
        again = backfill_summaries.run(self.db)
        self.assertEqual(again["processed"], 0)
        status = backfill_summaries.run(self.db, status=True)
        self.assertIn("status", status)
        self.assertEqual(status["status"]["ok"], 2)


if __name__ == "__main__":
    unittest.main()
