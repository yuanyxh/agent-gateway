"""Query-budget and behavior-snapshot gates for anchor reads."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from typing import Any, cast
from unittest import mock

_QDRANT_TMP: object | None = None
if "QDRANT_PATH" not in os.environ:
    _QDRANT_TMP = tempfile.TemporaryDirectory(prefix="agent-gateway-test-")
    os.environ["QDRANT_PATH"] = str(_QDRANT_TMP.name)

from agent_gateway.core import prompt_loader  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchor_facts,
    anchor_summary_refresh,
    anchor_summary_store,
    anchors,
    entities,
    store,
)
from agent_gateway.services.memory.service import MemoryService  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402


@contextlib.contextmanager
def _traced_connect(statements: list[str]) -> Iterator[None]:
    original = store.connect

    @contextlib.contextmanager
    def wrapped(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
        with original(db_path) as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    with mock.patch.object(store, "connect", new=wrapped):
        yield


class AnchorQueryBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.anchors: list[str] = []
        self._build_dataset()
        self.addCleanup(self._tmp.cleanup)

    def _build_dataset(self) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) "
                "VALUES ('m1', 'hot', '', 'active', 'm1', 'm1', '', "
                "'2025-01-01T00:00:00', '2025-01-01T00:00:00', ?)",
                (json.dumps({"fact": "synthetic evidence"}),),
            )
            for index in range(200):
                name = f"Anchor {index:03d}"
                eid = entities.entity_id(name)
                connection.execute(
                    "INSERT OR IGNORE INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                    (eid, name),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO anchors "
                    "(entity_id, kind, owner_user_id, priority, status, protected, implicit, "
                    "role, use_count, created_at, updated_at, metadata) "
                    "VALUES (?, '', '', 5, 'active', 0, 0, '', 0, 't', 't', '{}')",
                    (eid,),
                )
                self.anchors.append(str(eid))
            cities: list[str] = []
            for index in range(20):
                name = f"City {index:02d}"
                eid = entities.entity_id(name)
                connection.execute(
                    "INSERT OR IGNORE INTO entities "
                    "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                    "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                    (eid, name),
                )
                cities.append(str(eid))
            sources = [
                anchor_id for index, anchor_id in enumerate(self.anchors) if index != 50
            ]
            for index in range(500):
                source = sources[index % len(sources)]
                if index == 0:
                    target = self.anchors[50]
                    predicate = "linked_to"
                else:
                    target = cities[index % len(cities)]
                    predicate = f"rel_{index:03d}"
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "weight, created_at, metadata, valid_from, supports, contradicts, "
                    "category, slot, polarity, confidence, anchor_worthy, "
                    "anchor_reason, functional) "
                    "VALUES (?, ?, 'fact', ?, 1.0, 't', ?, '2025-01-01T00:00:00', ?, "
                    "0, '', '', '', 0.9, 1, '', 0)",
                    (
                        source,
                        target,
                        predicate,
                        json.dumps({"evidence": ["m1"]}),
                        (index % 5) + 1,
                    ),
                )
            connection.commit()
        lang = prompt_loader.current_lang()
        prompt_sha = anchor_summary_store._prompt_sha256()
        with store.connect(self.db) as connection:
            for index in range(60):
                anchor_id = self.anchors[index]
                content = json.dumps(
                    {
                        "sections": [
                            {
                                "title": "s",
                                "points": [
                                    {
                                        "text": f"Summary for anchor {index:03d}",
                                        "edge_ids": [1],
                                    }
                                ],
                            }
                        ]
                    }
                )
                if index < 20:
                    facts = anchor_facts.summary_facts(anchor_id, db_path=self.db)
                    snapshot = anchor_summary_store.facts_snapshot(facts)
                    facts_hash = anchor_summary_store.facts_hash(snapshot)
                    status = "ok"
                    updated = "2026-01-05T00:00:00+00:00"
                elif index < 40:
                    facts_hash = ""
                    status = "error"
                    updated = f"2026-01-02T00:00:{index - 20:02d}+00:00"
                    content = ""
                else:
                    facts_hash = "stale-hash"
                    status = "ok"
                    updated = f"2026-01-03T00:{index - 40:02d}:00+00:00"
                connection.execute(
                    "INSERT INTO anchor_summaries (anchor_id, lang, content, "
                    "facts_snapshot, facts_hash, model, prompt_sha256, fact_count, "
                    "status, last_error, attempts, next_retry_at, updated_at) "
                    "VALUES (?, ?, ?, '[]', ?, 'test-model', ?, 1, ?, '', 0, NULL, ?)",
                    (
                        anchor_id,
                        lang,
                        content,
                        facts_hash,
                        prompt_sha,
                        status,
                        updated,
                    ),
                )
            connection.commit()

    def _reference_stats(self) -> dict[str, Any]:
        lang = prompt_loader.current_lang()
        model = llm_client.model_identity()
        prompt_sha = anchor_summary_store._prompt_sha256()
        with store.connect(self.db) as connection:
            rows = connection.execute(
                "SELECT anchor_id, lang, content, facts_hash, model, prompt_sha256, "
                "status, updated_at FROM anchor_summaries"
            ).fetchall()
            active_ids = [
                str(row[0])
                for row in connection.execute(
                    "SELECT entity_id FROM anchors WHERE status='active'"
                ).fetchall()
            ]
        by_key = {
            (str(row[0]), str(row[1])): {
                "content": row[2],
                "facts_hash": str(row[3] or ""),
                "model": str(row[4] or ""),
                "prompt_sha256": str(row[5] or ""),
                "status": str(row[6] or ""),
                "updated_at": str(row[7] or ""),
            }
            for row in rows
        }
        ok = error = stale = missing = 0
        oldest: str | None = None
        empty_hash = anchor_summary_store.facts_hash(
            anchor_summary_store.facts_snapshot([])
        )
        for anchor_id in sorted(set(active_ids)):
            facts = anchor_facts.summary_facts(anchor_id, db_path=self.db)
            row = by_key.get((anchor_id, lang))
            if not facts:
                if row is None:
                    continue
                if (
                    row["content"]
                    and row["status"] == "ok"
                    and row["facts_hash"] == empty_hash
                    and row["model"] == model
                    and row["prompt_sha256"] == prompt_sha
                ):
                    continue
                stale += 1
                if row["status"] == "error":
                    error += 1
                updated = row["updated_at"]
                if updated and (oldest is None or updated < oldest):
                    oldest = updated
                continue
            snapshot_hash = anchor_summary_store.facts_hash(
                anchor_summary_store.facts_snapshot(facts)
            )
            if row is None:
                missing += 1
                stale += 1
                continue
            if row["status"] == "error":
                error += 1
                stale += 1
            elif (
                row["content"]
                and row["facts_hash"] == snapshot_hash
                and row["model"] == model
                and row["prompt_sha256"] == prompt_sha
            ):
                ok += 1
                continue
            else:
                stale += 1
            updated = row["updated_at"]
            if updated and (oldest is None or updated < oldest):
                oldest = updated
        return {
            "rows": len(rows),
            "ok": ok,
            "error": error,
            "stale": stale,
            "missing": missing,
            "oldest_stale_updated_at": oldest,
        }

    def test_db_summary_stats_query_budget_and_snapshot(self) -> None:
        with mock.patch.object(llm_client, "model_identity", return_value="test-model"):
            expected = self._reference_stats()
            statements: list[str] = []
            started = time.perf_counter()
            with _traced_connect(statements):
                actual = anchor_summary_store.db_summary_stats(self.db)
            elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(actual, expected)
        self.assertLessEqual(len(statements), 4, statements)
        print(
            f"[anchor_query_budget] db_summary_stats "
            f"statements={len(statements)} ms={elapsed_ms:.1f}"
        )

    def test_summary_views_query_budget_and_snapshot(self) -> None:
        ids = [*self.anchors[:19], self.anchors[60]]
        with mock.patch.object(llm_client, "model_identity", return_value="test-model"):
            single = {
                anchor_id: anchor_summary_store.summary_view(anchor_id, db_path=self.db)
                for anchor_id in ids
            }
            statements: list[str] = []
            with _traced_connect(statements):
                batch = anchor_summary_store.summary_views(ids, db_path=self.db)
            self.assertEqual(batch, single)
            self.assertLessEqual(len(statements), 3, statements)
            facts_by_anchor = anchor_facts.summary_facts_batch(ids, db_path=self.db)
            injected_statements: list[str] = []
            with _traced_connect(injected_statements):
                injected = anchor_summary_store.summary_views(
                    ids, facts_by_anchor=facts_by_anchor, db_path=self.db
                )
            self.assertEqual(injected, single)
            self.assertLessEqual(len(injected_statements), 1, injected_statements)
        print(
            f"[anchor_query_budget] summary_views "
            f"statements={len(statements)} injected={len(injected_statements)}"
        )

    def test_batch_resolution_query_budget_for_alias_and_empty_tokens(self) -> None:
        tokens = [self.anchors[0], "Anchor 020", "missing", "", " alpha "]
        with mock.patch.object(llm_client, "model_identity", return_value="test-model"):
            statements: list[str] = []
            with _traced_connect(statements):
                facts = anchor_facts.summary_facts_batch(tokens, db_path=self.db)
            self.assertEqual(set(facts), set(tokens))
            self.assertTrue(facts[self.anchors[0]])
            self.assertEqual(
                facts["Anchor 020"],
                anchor_facts.summary_facts(self.anchors[20], db_path=self.db),
            )
            self.assertTrue(facts["Anchor 020"])
            self.assertEqual(facts["missing"], [])
            self.assertEqual(facts[""], [])
            self.assertLessEqual(len(statements), 2, statements)
            view_statements: list[str] = []
            with _traced_connect(view_statements):
                views = anchor_summary_store.summary_views(tokens, db_path=self.db)
            self.assertEqual(set(views), set(tokens))
            first_view = views[self.anchors[0]]
            assert first_view is not None
            self.assertEqual(first_view["status"], "ok")
            self.assertIsNone(views["Anchor 020"])
            self.assertIsNone(views[""])
            self.assertIsNone(views["missing"])
            self.assertLessEqual(len(view_statements), 3, view_statements)
        print(
            f"[anchor_query_budget] alias_tokens facts={len(statements)} "
            f"views={len(view_statements)}"
        )

    async def test_anchor_list_query_budget_and_snapshot(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        await runtime.start()
        scheduled: list[str] = []
        original_schedule_access = runtime.schedule_access

        def spy(
            anchor_ids: Any,
            *,
            lang: str = "",
            trigger: str = "access",
            db_path: str | None = None,
            scope_id: str | None = None,
        ) -> int:
            scheduled.extend(str(item) for item in anchor_ids)
            return original_schedule_access(
                anchor_ids,
                lang=lang,
                trigger=trigger,
                db_path=db_path,
                scope_id=scope_id,
            )

        runtime.schedule_access = spy  # type: ignore[method-assign]
        statements: list[str] = []
        try:
            with (
                mock.patch.object(llm_client, "is_configured", return_value=True),
                mock.patch.object(
                    llm_client, "model_identity", return_value="test-model"
                ),
                mock.patch.object(
                    anchor_summary_refresh,
                    "generate_summary",
                    return_value={"ok": True},
                ),
            ):
                started = time.perf_counter()
                with _traced_connect(statements):
                    with anchor_summary_refresh.bind_refresh_runtime(runtime):
                        items = anchors.list_anchors(
                            "",
                            limit=100,
                            include_implicit=True,
                            db_path=self.db,
                        )
                elapsed_ms = (time.perf_counter() - started) * 1000
        finally:
            await runtime.stop()
        self.assertEqual(len(items), 100)
        by_id = {str(item["entity_id"]): item for item in items}
        fresh = by_id[self.anchors[0]]
        self.assertEqual(fresh["summary_status"], "ok")
        self.assertFalse(fresh["summary_stale"])
        self.assertEqual(fresh["summary_preview"], "Summary for anchor 000")
        failed = by_id[self.anchors[20]]
        self.assertEqual(failed["summary_status"], "error")
        self.assertTrue(failed["summary_stale"])
        stale = by_id[self.anchors[40]]
        self.assertEqual(stale["summary_status"], "ok")
        self.assertTrue(stale["summary_stale"])
        object_only = by_id[self.anchors[50]]
        self.assertTrue(object_only["summary_stale"])
        self.assertEqual(object_only["fact_count"], 1)
        missing = by_id[self.anchors[60]]
        self.assertIsNone(missing["summary_status"])
        self.assertIsNone(missing["summary_stale"])
        self.assertIn(self.anchors[60], scheduled)
        self.assertNotIn(self.anchors[0], scheduled)
        self.assertNotIn(self.anchors[50], scheduled)
        self.assertLessEqual(len(statements), 6, statements)
        print(
            f"[anchor_query_budget] anchor_list "
            f"statements={len(statements)} scheduled={len(scheduled)} "
            f"ms={elapsed_ms:.1f}"
        )

    async def test_status_endpoint_offloads_db_stats(self) -> None:
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        db_stats = {
            "rows": 1,
            "ok": 1,
            "error": 0,
            "stale": 0,
            "missing": 0,
            "oldest_stale_updated_at": None,
        }

        def blocking() -> dict[str, Any]:
            started.set()
            release.wait(2.0)
            return db_stats

        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        runtime.status.return_value = {
            "queue": {
                "size": 0,
                "max": 64,
                "dropped": 0,
                "enqueued": 1,
                "completed": 1,
                "failed": 0,
                "deduped": 0,
                "skipped": 0,
            },
            "inflight": [],
        }
        with (
            mock.patch.object(
                anchor_summary_refresh,
                "current_refresh_runtime",
                return_value=runtime,
            ),
            mock.patch.object(anchor_summary_store, "db_summary_stats", new=blocking),
        ):
            service = MemoryService(
                TenantContext.default_local(),
                cast(Any, mock.MagicMock()),
                runtime,
            )
            task = asyncio.create_task(service.memory_anchor_summaries())
            deadline = time.monotonic() + 1.0
            while not started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            self.assertTrue(started.is_set())
            for _ in range(5):
                await asyncio.sleep(0.005)
                self.assertFalse(task.done())
            release.set()
            response = await asyncio.wait_for(task, timeout=1.0)
        payload = response.body
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["db"], db_stats)


if __name__ == "__main__":
    unittest.main()
