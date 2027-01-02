"""Automatic topic-level supersede: candidate expansion, batch judging, cold retire."""

import asyncio
import contextlib
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core.observability import validate_event  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core import runtime_state as server_state  # noqa: E402
from agent_gateway.core.settings import COLD_STALE_FIELD  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    entities as memory_entities,
    hot,
    link as memory_link,
    projection as memory_projection,
    store,
    write_sync,
)
from agent_gateway.services.retrieval.arms import recall as recall_arms  # noqa: E402
from agent_gateway.services.retrieval.types import Query, RetrievedItem  # noqa: E402


def _candidate(
    node_id: str,
    *,
    content: str = "",
    layer: str = "hot",
    point_id: str = "",
    score: float = 0.5,
    **meta: Any,
) -> dict[str, Any]:
    metadata = {"status": "active", **meta}
    if layer == "cold":
        metadata["point_id"] = point_id or f"p-{node_id}"
    return {
        "node_id": node_id,
        "layer": layer,
        "point_id": point_id or (f"p-{node_id}" if layer == "cold" else ""),
        "content": content or f"content of {node_id}",
        "metadata": metadata,
        "score": score,
    }


class _GraphCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.db = os.path.join(self.root, "memory_graph.sqlite")
        self.ctx = TenantContext("t", "u", self.root)
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(bind_tenant_context(self.ctx))

    def tearDown(self) -> None:
        self._stack.close()
        self._tmp.cleanup()

    def _node(
        self,
        node_id: str,
        *,
        layer: str = "hot",
        status: str = "active",
        **meta: Any,
    ) -> None:
        metadata = {"status": status, **meta}
        store.upsert_node(
            node_id,
            layer=layer,
            status=status,
            metadata=metadata,
            db_path=self.db,
        )

    def _mention(self, entity_id: str, memory_id: str) -> None:
        now = "2026-12-27T00:00:00"
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO entities "
                "(entity_id, name, type, aliases, metadata, created_at, updated_at, "
                "scope_id, owner_user_id) VALUES (?, ?, 'topic', '[]', '{}', ?, ?, '', '')",
                (entity_id, entity_id, now, now),
            )
            connection.execute(
                "INSERT OR IGNORE INTO entity_mentions "
                "(entity_id, memory_id, role, confidence, created_at) "
                "VALUES (?, ?, 'mention', 1.0, ?)",
                (entity_id, memory_id, now),
            )


class EntityCandidateTest(_GraphCase):
    def test_shared_entities_expand_across_hot_and_cold_active(self) -> None:
        for node_id, layer, status in (
            ("new", "hot", "active"),
            ("old-hot", "hot", "active"),
            ("cold:old", "cold", "active"),
            ("retired", "hot", "superseded"),
            ("unrelated", "hot", "active"),
        ):
            self._node(
                node_id,
                layer=layer,
                status=status,
                fact=f"content of {node_id}",
                point_id="p-old" if layer == "cold" else "",
            )
        self._mention("e1", "new")
        self._mention("e1", "old-hot")
        self._mention("e1", "cold:old")
        self._mention("e2", "new")
        self._mention("e2", "cold:old")
        self._mention("e1", "retired")
        self._mention("e3", "unrelated")

        candidates, remaining = hot._entity_candidates("new", self.ctx, limit=20)

        self.assertEqual(remaining, 0)
        self.assertEqual(
            [item["node_id"] for item in candidates], ["cold:old", "old-hot"]
        )
        self.assertEqual(candidates[0]["layer"], "cold")
        self.assertEqual(candidates[0]["point_id"], "p-old")
        self.assertEqual(candidates[0]["content"], "content of cold:old")

    def test_missing_entities_yield_no_candidates(self) -> None:
        self.assertEqual(hot._entity_candidates("new", self.ctx, limit=20), ([], 0))

    def test_self_entity_is_never_a_topic_candidate(self) -> None:
        for node_id in ("new", "self-only"):
            self._node(node_id, fact=f"content of {node_id}")
        self._mention("e1", "new")
        self._mention("self", "new")
        self._mention("self", "self-only")

        candidates, remaining = hot._entity_candidates("new", self.ctx, limit=20)

        self.assertEqual(remaining, 0)
        self.assertEqual(candidates, [])


class ConsistencyApplyTest(_GraphCase):
    def _run(
        self,
        candidates: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        *,
        tuning: Any | None = None,
    ) -> tuple[mock.AsyncMock, list[dict[str, Any]], mock.Mock]:
        check = mock.AsyncMock(return_value=relations)
        retire = mock.Mock(return_value=(["m1"], []))
        events: list[dict[str, Any]] = []

        def capture(message: str, *args: Any, **kwargs: Any) -> None:
            text = message % args if args else message
            if str(text).startswith("[memory] consistency "):
                events.append(json.loads(str(text).split(" ", 2)[2]))

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(config, "memory_brain_semantic", return_value=True),
            mock.patch.object(
                memory_entities,
                "extract_batch",
                new=mock.AsyncMock(return_value={"new": {"entities": [], "facts": []}}),
            ),
            mock.patch.object(hot, "_persist_semantics", new=mock.AsyncMock()),
            mock.patch.object(
                hot, "_entity_candidates", new=mock.MagicMock(return_value=([], 0))
            ),
            mock.patch.object(
                hot, "_vector_candidates", new=mock.MagicMock(return_value=candidates)
            ),
            mock.patch.object(hot, "_check_consistency", new=check),
            mock.patch.object(hot, "_mark_superseded", new=retire),
            mock.patch.object(hot, "_mark_cold_stale"),
            mock.patch.object(hot, "_mark_dispute_pair"),
            mock.patch.object(hot, "_supersede_older"),
            mock.patch.object(hot, "logger") as logger_mock,
        ):
            logger_mock.info.side_effect = capture
            asyncio.run(
                hot._consistency_check(
                    memory_id="new",
                    layer="hot",
                    search_text="query",
                    content_text="new content",
                    context=self.ctx,
                )
            )
        return check, events, retire

    def test_single_batch_timeout_continues_remaining_batches(self) -> None:
        candidates = [_candidate(f"m{i}", content="old fact") for i in range(40)]
        events: list[dict[str, Any]] = []
        calls = 0

        async def flaky_check(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.sleep(0.05)
            return []

        def capture(message: str, *args: Any, **kwargs: Any) -> None:
            text = message % args if args else message
            if str(text).startswith("[memory] consistency "):
                events.append(json.loads(str(text).split(" ", 2)[2]))

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(config, "memory_brain_semantic", return_value=False),
            mock.patch.object(
                hot, "_entity_candidates", new=mock.MagicMock(return_value=([], 0))
            ),
            mock.patch.object(
                hot, "_vector_candidates", new=mock.MagicMock(return_value=candidates)
            ),
            mock.patch.object(hot, "_check_consistency", new=flaky_check),
            mock.patch.object(hot, "_apply_consistency_relations", new=mock.Mock()),
            mock.patch.object(hot, "CONSISTENCY_TOTAL_BUDGET_S", 1.0),
            mock.patch.object(hot, "CONSISTENCY_BATCH_TIMEOUT_S", 0.01),
            mock.patch.object(hot, "logger") as logger_mock,
        ):
            logger_mock.info.side_effect = capture
            asyncio.run(
                hot._consistency_check(
                    memory_id="new",
                    layer="hot",
                    search_text="query",
                    content_text="new content",
                    context=self.ctx,
                )
            )
        self.assertGreaterEqual(events[0]["batches"], 2)
        self.assertFalse(events[0]["budget_exceeded"])
        self.assertEqual(events[0]["llm_errors"], 1)

    def test_total_budget_truncates_and_apply_runs_off_loop(self) -> None:
        candidates = [_candidate(f"m{i}", content="old fact") for i in range(60)]
        events: list[dict[str, Any]] = []
        apply_threads: list[int] = []
        loop_threads: list[int] = []

        async def slow_check(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            loop_threads.append(threading.get_ident())
            await asyncio.sleep(0.008)
            return []

        def capture(message: str, *args: Any, **kwargs: Any) -> None:
            text = message % args if args else message
            if str(text).startswith("[memory] consistency "):
                events.append(json.loads(str(text).split(" ", 2)[2]))

        def apply_spy(*_args: Any, **_kwargs: Any) -> None:
            apply_threads.append(threading.get_ident())

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(config, "memory_brain_semantic", return_value=False),
            mock.patch.object(
                hot, "_entity_candidates", new=mock.MagicMock(return_value=([], 0))
            ),
            mock.patch.object(
                hot, "_vector_candidates", new=mock.MagicMock(return_value=candidates)
            ),
            mock.patch.object(hot, "_check_consistency", new=slow_check),
            mock.patch.object(hot, "_apply_consistency_relations", new=apply_spy),
            mock.patch.object(hot, "CONSISTENCY_TOTAL_BUDGET_S", 0.015),
            mock.patch.object(hot, "CONSISTENCY_BATCH_TIMEOUT_S", 0.02),
            mock.patch.object(hot, "logger") as logger_mock,
        ):
            logger_mock.info.side_effect = capture
            asyncio.run(
                hot._consistency_check(
                    memory_id="new",
                    layer="hot",
                    search_text="query",
                    content_text="new content",
                    context=self.ctx,
                )
            )
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["truncated"])
        self.assertTrue(events[0]["budget_exceeded"])
        self.assertGreater(events[0]["remaining"], 0)
        self.assertTrue(apply_threads)
        self.assertNotEqual(apply_threads[0], loop_threads[0])

    def test_high_confidence_supersedes_retires_target_and_logs_event(self) -> None:
        candidates = [
            _candidate("m1", content="old fact"),
            _candidate("m2", content="protected fact", protected=True),
            _candidate("m3", content="low confidence fact"),
        ]
        relations = [
            {
                "id": "m1",
                "relation": "supersedes",
                "confidence": 0.95,
                "reason": "old fact is obsolete",
            },
            {
                "id": "m3",
                "relation": "supersedes",
                "confidence": 0.4,
                "reason": "maybe obsolete",
            },
        ]
        check, events, retire = self._run(candidates, relations)

        retire.assert_called_once()
        await_args = check.await_args
        assert await_args is not None
        batch = await_args.args[1]
        self.assertEqual([item["node_id"] for item in batch], ["m1", "m3"])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["memory_id"], "new")
        self.assertEqual(event["layer"], "hot")
        self.assertEqual(event["candidates"], 2)
        self.assertEqual(event["superseded_hot"], 1)
        self.assertEqual(event["skipped_protected"], 1)
        self.assertEqual(event["skipped_low_confidence"], 1)
        self.assertEqual(event["batches"], 1)
        self.assertFalse(event["truncated"])
        from agent_gateway.core.identity import current_identity

        self.assertEqual(
            validate_event(
                "server", "memory_consistency", {**event, **current_identity()}
            ),
            [],
        )

    def test_contradiction_marks_dispute_and_retires_older(self) -> None:
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(config, "memory_brain_semantic", return_value=True),
            mock.patch.object(
                memory_entities,
                "extract_batch",
                new=mock.AsyncMock(return_value={"new": {"entities": [], "facts": []}}),
            ),
            mock.patch.object(hot, "_persist_semantics", new=mock.AsyncMock()),
            mock.patch.object(
                hot, "_entity_candidates", new=mock.MagicMock(return_value=([], 0))
            ),
            mock.patch.object(
                hot,
                "_vector_candidates",
                new=mock.MagicMock(return_value=[_candidate("m1")]),
            ),
            mock.patch.object(
                hot,
                "_check_consistency",
                new=mock.AsyncMock(
                    return_value=[
                        {
                            "id": "m1",
                            "relation": "contradiction",
                            "confidence": 0.9,
                            "reason": "conflict",
                        }
                    ]
                ),
            ),
            mock.patch.object(hot, "_mark_dispute_pair") as dispute,
            mock.patch.object(hot, "_supersede_older") as supersede_older,
            mock.patch.object(hot, "logger"),
        ):
            asyncio.run(
                hot._consistency_check(
                    memory_id="new",
                    layer="hot",
                    search_text="query",
                    content_text="new content",
                    context=self.ctx,
                )
            )
        dispute.assert_called_once()
        self.assertEqual(dispute.call_args.args[1]["node_id"], "m1")
        supersede_older.assert_called_once_with("new", "m1", context=self.ctx)

    def test_candidate_cap_truncates_and_reports_remaining(self) -> None:
        tuning = SimpleNamespace(
            contradiction_top_k=5,
            contradiction_similarity_min=0.4,
            consistency_candidate_max=1,
            consistency_batch_size=1,
            consistency_min_confidence=0.8,
            memory_protect_importance=None,
            memory_brain_semantic=True,
        )
        candidates = [_candidate("m1"), _candidate("m2"), _candidate("m3")]
        with mock.patch.object(hot, "_tuning", return_value=tuning):
            check, events, _ = self._run(candidates, [])
        self.assertEqual(check.await_count, 1)
        await_args = check.await_args
        assert await_args is not None
        self.assertEqual(len(await_args.args[1]), 1)
        self.assertTrue(events[0]["truncated"])
        self.assertEqual(events[0]["remaining"], 2)

    def test_candidates_are_judged_in_batches(self) -> None:
        tuning = SimpleNamespace(
            contradiction_top_k=5,
            contradiction_similarity_min=0.4,
            consistency_candidate_max=200,
            consistency_batch_size=2,
            consistency_min_confidence=0.8,
            memory_protect_importance=None,
            memory_brain_semantic=True,
        )
        candidates = [_candidate(f"m{i}") for i in range(5)]
        with mock.patch.object(hot, "_tuning", return_value=tuning):
            check, events, _ = self._run(candidates, [])
        sizes = [len(call.args[1]) for call in check.await_args_list]
        self.assertEqual(sizes, [2, 2, 1])
        self.assertEqual(events[0]["batches"], 3)

    def test_missing_or_invalid_confidence_never_auto_retires(self) -> None:
        candidates = [_candidate("m1"), _candidate("m2"), _candidate("m3")]
        relations: list[dict[str, Any]] = [
            {"id": "m1", "relation": "supersedes", "reason": "no confidence"},
            {
                "id": "m2",
                "relation": "supersedes",
                "confidence": float("nan"),
                "reason": "nan",
            },
            {
                "id": "m3",
                "relation": "supersedes",
                "confidence": True,
                "reason": "bool",
            },
        ]
        with mock.patch.object(hot, "_tuning", return_value=_tuning_stub()):
            _, events, retire = ConsistencyApplyTest._run(self, candidates, relations)
        retire.assert_not_called()
        self.assertEqual(events[0]["superseded_hot"], 0)
        self.assertEqual(events[0]["skipped_low_confidence"], 3)


class ConsistencyThrottleTest(_GraphCase):
    def test_limits_match_plan_defaults(self) -> None:
        from agent_gateway.core.config_schema import CONFIG_KEYS
        from agent_gateway.core.settings import MemoryTuning

        self.assertEqual(hot._MAX_CONTRADICTION_TASKS, 2)
        self.assertGreaterEqual(hot.CONSISTENCY_BATCH_TIMEOUT_S, 60.0)
        self.assertEqual(hot.CONSISTENCY_TOTAL_BUDGET_S, 120.0)
        self.assertEqual(
            MemoryTuning.from_config(self.ctx).consistency_candidate_max, 50
        )
        self.assertEqual(CONFIG_KEYS["memory.consistency.candidateMax"]["default"], 50)
        self.assertEqual(
            CONFIG_KEYS["memory.consistency.batchTimeoutSeconds"]["default"], 60.0
        )

    def test_budget_checked_before_entity_extraction_and_candidates(self) -> None:
        events: list[dict[str, Any]] = []

        def capture(message: str, *args: Any, **kwargs: Any) -> None:
            text = message % args if args else message
            if str(text).startswith("[memory] consistency "):
                events.append(json.loads(str(text).split(" ", 2)[2]))

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(memory_entities, "extract_batch") as extract,
            mock.patch.object(hot, "_entity_candidates") as entity_candidates,
            mock.patch.object(hot, "_vector_candidates") as vector_candidates,
            mock.patch.object(hot, "_check_consistency") as check,
            mock.patch.object(hot, "CONSISTENCY_TOTAL_BUDGET_S", -1.0),
            mock.patch.object(hot, "logger") as logger_mock,
        ):
            logger_mock.info.side_effect = capture
            asyncio.run(
                hot._consistency_check(
                    memory_id="new",
                    layer="hot",
                    search_text="query",
                    content_text="new content",
                    context=self.ctx,
                )
            )
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["truncated"])
        self.assertTrue(events[0]["budget_exceeded"])
        self.assertEqual(events[0]["judged"], 0)
        extract.assert_not_called()
        entity_candidates.assert_not_called()
        vector_candidates.assert_not_called()
        check.assert_not_called()

    def test_budget_checked_before_apply_relations(self) -> None:
        candidates = [_candidate("m0", content="old fact")]
        events: list[dict[str, Any]] = []

        def capture(message: str, *args: Any, **kwargs: Any) -> None:
            text = message % args if args else message
            if str(text).startswith("[memory] consistency "):
                events.append(json.loads(str(text).split(" ", 2)[2]))

        async def slow_check(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            await asyncio.sleep(0.05)
            return [{"id": "m0", "relation": "supersedes", "confidence": 0.99}]

        async def no_wait_for(awaitable: Any, *, timeout: float) -> Any:
            return await awaitable

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(config, "memory_brain_semantic", return_value=False),
            mock.patch.object(
                hot, "_entity_candidates", new=mock.MagicMock(return_value=([], 0))
            ),
            mock.patch.object(
                hot, "_vector_candidates", new=mock.MagicMock(return_value=candidates)
            ),
            mock.patch.object(hot, "_check_consistency", new=slow_check),
            mock.patch.object(hot, "_wait_for", new=no_wait_for),
            mock.patch.object(hot, "_apply_consistency_relations") as apply,
            mock.patch.object(hot, "CONSISTENCY_TOTAL_BUDGET_S", 0.02),
            mock.patch.object(hot, "CONSISTENCY_BATCH_TIMEOUT_S", 0.5),
            mock.patch.object(hot, "logger") as logger_mock,
        ):
            logger_mock.info.side_effect = capture
            asyncio.run(
                hot._consistency_check(
                    memory_id="new",
                    layer="hot",
                    search_text="query",
                    content_text="new content",
                    context=self.ctx,
                )
            )
        apply.assert_not_called()
        self.assertTrue(events[0]["truncated"])
        self.assertTrue(events[0]["budget_exceeded"])
        self.assertEqual(events[0]["judged"], 0)

    def test_spawn_dedupes_inflight_by_memory_id(self) -> None:
        executed: list[str] = []

        async def first() -> None:
            await asyncio.sleep(0.01)
            executed.append("first")

        async def second() -> None:
            executed.append("second")

        async def run() -> None:
            hot._contradiction_queue = None
            hot._contradiction_workers.clear()
            hot._contradiction_pending.clear()
            hot._contradiction_running.clear()
            try:
                hot.spawn_contradiction_check(first(), memory_id="m1")
                hot.spawn_contradiction_check(second(), memory_id="m1")
                await asyncio.sleep(0.06)
                self.assertLessEqual(len(hot._contradiction_workers), 2)
            finally:
                for task in list(hot._contradiction_workers):
                    task.cancel()
                hot._contradiction_workers.clear()
                hot._contradiction_queue = None
                hot._contradiction_pending.clear()
            hot._contradiction_running.clear()

        asyncio.run(run())
        self.assertEqual(executed, ["first"])

    def test_spawn_dedupes_running_by_tenant_and_memory_id(self) -> None:
        executed: list[str] = []
        release = asyncio.Event()
        started = asyncio.Event()

        async def first() -> None:
            started.set()
            await release.wait()
            executed.append("first")

        async def second() -> None:
            executed.append("second")

        async def other_tenant() -> None:
            executed.append("other")

        async def run() -> None:
            hot._contradiction_queue = None
            hot._contradiction_workers.clear()
            hot._contradiction_pending.clear()
            hot._contradiction_running.clear()
            ctx_a = TenantContext("t1", "u1", tempfile.mkdtemp())
            ctx_b = TenantContext("t2", "u2", tempfile.mkdtemp())
            bind_a = bind_tenant_context(ctx_a)
            bind_a.__enter__()
            try:
                hot.spawn_contradiction_check(first(), memory_id="m1")
                await started.wait()
                hot.spawn_contradiction_check(second(), memory_id="m1")
                with bind_tenant_context(ctx_b):
                    hot.spawn_contradiction_check(other_tenant(), memory_id="m1")
                release.set()
                await asyncio.sleep(0.08)
            finally:
                bind_a.__exit__(None, None, None)
                for task in list(hot._contradiction_workers):
                    task.cancel()
                hot._contradiction_workers.clear()
                hot._contradiction_queue = None
                hot._contradiction_pending.clear()
            hot._contradiction_running.clear()

        asyncio.run(run())
        self.assertEqual(sorted(executed), ["first", "other"])

    def test_spawn_queue_full_keeps_existing_pending(self) -> None:
        executed: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking() -> None:
            started.set()
            await release.wait()
            executed.append("first")

        async def queued() -> None:
            executed.append("queued")

        async def dropped() -> None:
            executed.append("dropped")

        async def run() -> None:
            hot._contradiction_queue = None
            hot._contradiction_workers.clear()
            hot._contradiction_pending.clear()
            hot._contradiction_running.clear()
            with bind_tenant_context(TenantContext("t1", "u1", tempfile.mkdtemp())):
                with mock.patch.object(
                    config,
                    "cfg_int",
                    side_effect=lambda path, default, **_kw: (
                        1 if path == "memory.consistency.queueMaxSize" else default
                    ),
                ):
                    hot.spawn_contradiction_check(blocking(), memory_id="m1")
                    await started.wait()
                    hot.spawn_contradiction_check(queued(), memory_id="m2")
                    hot.spawn_contradiction_check(dropped(), memory_id="m3")
                    assert hot._contradiction_queue is not None
                    self.assertEqual(hot._contradiction_queue.qsize(), 1)
                    self.assertIn(("t1", "m2"), hot._contradiction_pending)
                    release.set()
                    await asyncio.sleep(0.08)
            for task in list(hot._contradiction_workers):
                task.cancel()
            hot._contradiction_workers.clear()
            hot._contradiction_queue = None
            hot._contradiction_pending.clear()
            hot._contradiction_running.clear()

        asyncio.run(run())
        self.assertEqual(sorted(executed), ["first", "queued"])

    def test_spawn_clamps_runtime_concurrency_and_queue_size(self) -> None:
        async def noop() -> None:
            return None

        async def run() -> None:
            hot._contradiction_queue = None
            hot._contradiction_workers.clear()
            hot._contradiction_pending.clear()
            hot._contradiction_running.clear()
            try:
                hot.spawn_contradiction_check(noop(), memory_id="clamp-check")
                assert hot._contradiction_queue is not None
                self.assertEqual(hot._contradiction_queue.maxsize, 1)
                self.assertEqual(len(hot._contradiction_workers), 1)
                await asyncio.sleep(0.01)
            finally:
                for task in list(hot._contradiction_workers):
                    task.cancel()
                hot._contradiction_workers.clear()
                hot._contradiction_queue = None
                hot._contradiction_pending.clear()
            hot._contradiction_running.clear()

        with mock.patch.object(config, "cfg_int", return_value=-5):
            asyncio.run(run())


class ConfidenceUnitTest(unittest.TestCase):
    def test_relation_confidence_clamps_and_rejects_non_finite(self) -> None:
        self.assertEqual(hot._relation_confidence(None), 0.0)
        self.assertEqual(hot._relation_confidence(True), 0.0)
        self.assertEqual(hot._relation_confidence("0.9"), 0.9)
        self.assertEqual(hot._relation_confidence(1.5), 1.0)
        self.assertEqual(hot._relation_confidence(-1), 0.0)
        self.assertEqual(hot._relation_confidence(float("inf")), 0.0)
        self.assertEqual(hot._relation_confidence(object()), 0.0)


class ColdSupersedeTest(_GraphCase):
    def test_explicit_supersedes_accepts_cold_point_id(self) -> None:
        self._node(
            "cold:old",
            layer="cold",
            fact="old cold",
            point_id="p-old",
        )
        qdrant = mock.Mock()
        with (
            mock.patch.object(server_state, "get_qdrant", return_value=qdrant),
            mock.patch.object(
                memory_projection, "project_status", return_value=object()
            ),
            mock.patch.object(memory_projection, "apply_record", return_value=True),
            mock.patch.object(memory_entities, "reconcile_superseded_memories"),
        ):
            done, failed, canonical = hot._supersede_target_ids(
                ["p-old"], "new-memory", "2026-12-27T00:00:00", context=self.ctx
            )
        self.assertEqual(done, ["p-old"])
        self.assertEqual(failed, [])
        self.assertEqual(canonical, ["cold:old"])
        qdrant.set_payload.assert_called_once()
        kwargs = qdrant.set_payload.call_args.kwargs
        self.assertEqual(kwargs["points"], ["p-old"])
        self.assertEqual(kwargs["payload"]["status"], "superseded")
        self.assertEqual(kwargs["payload"]["superseded_by"], "new-memory")
        node = store.get_node("cold:old", db_path=self.db)
        assert node is not None
        self.assertEqual(node["status"], "superseded")

    def test_cold_retire_rejected_when_scope_not_writable(self) -> None:
        self._node(
            "cold:other",
            layer="cold",
            fact="other scope",
            point_id="p-other",
            owner_scope_id="scope-other",
            visibility_scope_id="scope-other",
            scope_id="scope-other",
        )
        qdrant = mock.Mock()
        with mock.patch.object(server_state, "get_qdrant", return_value=qdrant):
            done, failed, canonical = hot._supersede_target_ids(
                ["p-other"], "new-memory", "2026-12-27T00:00:00", context=self.ctx
            )
        self.assertEqual(done, [])
        self.assertEqual(failed, ["p-other"])
        self.assertEqual(canonical, [])
        qdrant.set_payload.assert_not_called()

    def test_cold_retire_fails_when_outbox_unavailable(self) -> None:
        self._node("cold:old", layer="cold", fact="old cold", point_id="p-old")
        qdrant = mock.Mock()
        with (
            mock.patch.object(server_state, "get_qdrant", return_value=qdrant),
            mock.patch.object(
                write_sync, "begin", side_effect=RuntimeError("outbox down")
            ),
        ):
            done, failed, canonical = hot._supersede_target_ids(
                ["p-old"], "new-memory", "2026-12-27T00:00:00", context=self.ctx
            )
        self.assertEqual(done, [])
        self.assertEqual(failed, ["p-old"])
        self.assertEqual(canonical, [])
        qdrant.set_payload.assert_not_called()

    def test_cold_retire_fails_when_graph_projection_rejected(self) -> None:
        self._node("cold:old", layer="cold", fact="old cold", point_id="p-old")
        qdrant = mock.Mock()
        intent = mock.Mock(generation=1)
        with (
            mock.patch.object(server_state, "get_qdrant", return_value=qdrant),
            mock.patch.object(write_sync, "begin", return_value=intent),
            mock.patch.object(write_sync, "fail") as fail,
            mock.patch.object(write_sync, "ack") as ack,
            mock.patch.object(
                memory_projection, "project_status", return_value=object()
            ),
            mock.patch.object(memory_projection, "apply_record", return_value=False),
        ):
            done, failed, canonical = hot._supersede_target_ids(
                ["p-old"], "new-memory", "2026-12-27T00:00:00", context=self.ctx
            )
        self.assertEqual(done, [])
        self.assertEqual(failed, ["p-old"])
        self.assertEqual(canonical, [])
        fail.assert_called_once()
        ack.assert_not_called()

    def test_write_memory_records_canonical_cold_node_in_metadata_and_edge(
        self,
    ) -> None:
        self._node("cold:old", layer="cold", fact="old cold", point_id="p-old")
        hot_memory = mock.Mock()
        hot_memory.add.return_value = {"results": [{"id": "new"}]}
        hot_memory.get.return_value = None
        with (
            mock.patch.object(hot, "get_hot_memory", return_value=hot_memory),
            mock.patch.object(hot, "_active_similar", return_value=[]),
            mock.patch.object(
                hot,
                "_supersede_target_ids",
                return_value=(["p-old"], [], ["cold:old"]),
            ),
            mock.patch.object(memory_link, "record_hot_memory") as link,
        ):
            result = hot._write_memory(
                {"content": "new fact", "supersedes": ["p-old"]},
                "2026-12-27T00:00:00",
                db_path=self.db,
                context=self.ctx,
            )
        self.assertEqual(result["superseded"], ["p-old"])
        metadata = hot_memory.add.call_args.kwargs["metadata"]
        self.assertEqual(metadata["supersedes"], ["cold:old"])
        self.assertEqual(link.call_args.kwargs["supersedes"], ("cold:old",))


def _tuning_stub() -> SimpleNamespace:
    return SimpleNamespace(
        contradiction_top_k=5,
        contradiction_similarity_min=0.4,
        consistency_candidate_max=200,
        consistency_batch_size=20,
        consistency_min_confidence=0.8,
        memory_protect_importance=None,
        memory_brain_semantic=True,
    )


class ColdRecallFilterTest(unittest.TestCase):
    def _arm_result(self, payload: dict[str, Any], **kwargs: Any) -> Any:
        point = SimpleNamespace(id="cold-1", score=0.8, payload=payload)
        qdrant = mock.Mock()
        qdrant.query_points.return_value = SimpleNamespace(points=[point])
        query_vec = mock.Mock()
        query_vec.tolist.return_value = [1.0, 0.0]
        with (
            mock.patch.object(server_state, "get_qdrant", return_value=qdrant),
            mock.patch.object(server_embed, "embed_query", return_value=query_vec),
            mock.patch.object(recall_arms, "update_cold_heat"),
        ):
            return recall_arms.ColdMemoryArm(min_score=0.3, **kwargs).retrieve(
                Query(text="q"), limit=3
            )

    def test_superseded_cold_payload_hidden_by_default(self) -> None:
        result = self._arm_result(
            {"content": "cold", "status": "superseded", "superseded_by": "new"}
        )
        self.assertEqual(result.items, [])

    def test_superseded_cold_payload_visible_when_requested(self) -> None:
        result = self._arm_result(
            {"content": "cold", "status": "superseded", "superseded_by": "new"},
            include_superseded=True,
        )
        self.assertEqual([item.id for item in result.items], ["cold-1"])


class ExpansionFilterTest(unittest.TestCase):
    def _cold_accept(self, include_superseded: bool) -> Any:
        seed = RetrievedItem(
            id="seed",
            kind="memory",
            score=1.0,
            score_kind="dense",
            layer="cold",
            extra={"episode_id": "ep"},
        )
        layout = SimpleNamespace(
            cold_collection="cold", embedder_spec=SimpleNamespace(tag="t")
        )
        tuning = SimpleNamespace(default_heat_score=1.0)
        with (
            mock.patch.object(recall_arms, "_layout", return_value=layout),
            mock.patch.object(recall_arms, "_tuning", return_value=tuning),
            mock.patch.object(recall_arms, "_qdrant_client", return_value=mock.Mock()),
            mock.patch.object(recall_arms, "_expand_episode_layer") as layer,
        ):
            recall_arms._expand_cold(
                [seed], None, 0.3, include_superseded=include_superseded
            )
        accept: Any = layer.call_args.kwargs["accept"]
        return accept

    def test_cold_expansion_hides_superseded_unless_requested(self) -> None:
        hidden = self._cold_accept(False)
        shown = self._cold_accept(True)
        superseded = {"content": "old", "status": "superseded"}
        nested = {"content": "old", "metadata": {"status": "superseded"}}
        stale = {"content": "old", COLD_STALE_FIELD: True}
        self.assertFalse(hidden(superseded))
        self.assertFalse(hidden(nested))
        self.assertTrue(hidden({"content": "live", "status": "active"}))
        self.assertTrue(shown(superseded))
        self.assertTrue(shown(nested))
        self.assertFalse(shown(stale))

    def test_hot_expansion_hides_superseded_unless_requested(self) -> None:
        seed = RetrievedItem(
            id="seed",
            kind="memory",
            score=1.0,
            score_kind="dense",
            layer="hot",
        )
        tuning = SimpleNamespace(default_heat_score=1.0)

        def accept_for(include_superseded: bool) -> Any:
            with (
                mock.patch.object(recall_arms, "_tuning", return_value=tuning),
                mock.patch.object(
                    recall_arms,
                    "_hot_memory",
                    return_value=SimpleNamespace(
                        vector_store=SimpleNamespace(
                            client=mock.Mock(), collection_name="m"
                        )
                    ),
                ),
                mock.patch.object(recall_arms, "_expand_episode_layer") as layer,
            ):
                recall_arms._expand_hot(
                    [seed], None, 0.3, "unknown", include_superseded=include_superseded
                )
            accept: Any = layer.call_args.kwargs["accept"]
            return accept

        hidden = accept_for(False)
        shown = accept_for(True)
        payload = {
            "data": "old",
            "status": "superseded",
            "owner_agent_id": "unknown",
            "visibility": "all",
        }
        self.assertFalse(hidden(payload))
        self.assertTrue(shown(payload))


if __name__ == "__main__":
    unittest.main()
