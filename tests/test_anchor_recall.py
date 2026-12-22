"""Tests for anchor injection in the recall handler."""

import json
import os
import tempfile
import time
import unittest
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, TypeVar
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.core import config, prompt_loader  # noqa: E402
from agent_gateway.core import embedder as server_embed  # noqa: E402
from agent_gateway.core.settings import DEFAULT_USER_ID  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.mcp import server_memory  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchors,
    entities,
    store,
)

_T = TypeVar("_T")


async def _resolve(awaitable: Awaitable[_T]) -> _T:
    return await awaitable


def _seed(db: str, user_id: str) -> None:
    anchors.ensure_default_anchors(user_id, db_path=db)
    with store.connect(db) as connection:
        for node_id, fact in (
            ("m1", "我住在青禾"),
            ("m2", "从青禾去看云岭雾凇"),
        ):
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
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
    parsed = {
        "m1": {
            "entities": [
                {"name": "self", "role": "self", "aliases": ["我"]},
                {"name": "青禾"},
            ],
            "facts": [
                {
                    "subject": "self",
                    "predicate": "lives_in",
                    "object": "青禾",
                    "category": "profile",
                    "slot": "residence",
                    "polarity": "positive",
                    "confidence": 0.9,
                    "anchor_worthy": True,
                    "anchor_reason": "stable residence",
                    "functional": True,
                }
            ],
        },
        "m2": {
            "entities": [{"name": "青禾"}, {"name": "云岭"}],
            "facts": [
                {
                    "subject": "青禾",
                    "predicate": "route_to",
                    "object": "云岭",
                    "category": "preference",
                    "confidence": 0.8,
                    "anchor_worthy": False,
                    "anchor_reason": "route mention",
                }
            ],
        },
    }
    entities.store_batch(parsed, db_path=db)
    validated = json.dumps(
        {
            "facts": [
                {
                    "id": "0",
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "stable residence of the subject",
                }
            ]
        }
    )
    with (
        mock.patch.object(llm_client, "is_configured", return_value=True),
        mock.patch.object(llm_client, "chat", return_value=validated),
    ):
        entities.store_facts(parsed, db_path=db)
    anchors.promote_entity(
        entities.entity_id("青禾"), explicit=True, kind="place", db_path=db
    )
    anchors.promote_entity(
        entities.entity_id("云岭"), explicit=True, kind="place", db_path=db
    )


class _FakePipeline:
    def __init__(self, results: list[dict[str, Any]] | None = None) -> None:
        self._results = results or []

    def run_query(
        self, request: object, limit: int, filters: object, name: str
    ) -> dict[str, Any]:
        return {
            "results": list(self._results),
            "related": [],
            "candidates": [],
            "status": "empty" if not self._results else "ok",
            "filtered": 0,
            "errors": [],
            "trace_id": "trace-test",
        }


class AnchorRecallTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.user_id = DEFAULT_USER_ID
        embed_patch = mock.patch.object(server_embed, "embed_texts", return_value=[])
        embed_patch.start()
        self.addCleanup(embed_patch.stop)
        _seed(self.db, self.user_id)
        self._patch = mock.patch.object(
            store, "graph_db_path", return_value=Path(self.db)
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call(
        self, arguments: dict[str, Any], *, pipeline: _FakePipeline | None = None
    ) -> Any:
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_memory,
                "_build_recall_pipeline",
                return_value=pipeline or _FakePipeline(),
            ),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(config, "memory_anchors_fuzzy_match", return_value=False),
            mock.patch.object(
                server_memory, "memory_neuron_eval_freeze", return_value=True
            ),
        ):
            blocks = asyncio.run(_resolve(server_memory._handle_recall(arguments)))
        return json.loads(blocks[0].text)

    def test_recall_injects_self_and_place_anchors(self) -> None:
        payload = self._call(
            {
                "keywords": ["青禾", "云岭", "雾凇"],
                "query": "我准备从青禾去看云岭雾凇",
                "max_chars": 24000,
            }
        )
        self.assertIn("anchors", payload)
        names = {item["name"] for item in payload["anchors"]}
        self.assertIn("self", names)
        self.assertIn("青禾", names)
        self.assertLessEqual(
            len(json.dumps(payload["anchors"], ensure_ascii=False)), 24000 // 4
        )
        self.assertFalse(payload["anchors_truncated"])
        self_anchor = next(
            item for item in payload["anchors"] if item["name"] == "self"
        )
        self.assertEqual(self_anchor["matched_alias"], "我")
        self.assertEqual(self_anchor["facts"][0]["object"], "青禾")

    def test_recall_anchor_budget_trims_by_chars(self) -> None:
        payload = self._call(
            {
                "keywords": ["青禾", "云岭"],
                "query": "我准备从青禾去看云岭",
                "max_chars": 2000,
            }
        )
        self.assertLessEqual(
            len(json.dumps(payload["anchors"], ensure_ascii=False)), 2000 // 4
        )
        self.assertTrue(payload["anchors_truncated"] or payload["anchors"])

    def test_anchor_injection_failure_does_not_break_recall(self) -> None:
        with mock.patch.object(
            anchors,
            "recall_anchors",
            side_effect=RuntimeError("boom"),
        ):
            with self.assertLogs("server", level="WARNING") as logs:
                payload = self._call({"keywords": ["青禾"], "max_chars": 24000})
        self.assertEqual(payload["anchors"], [])
        self.assertFalse(payload["anchors_truncated"])
        self.assertEqual(payload["status"], "empty")
        self.assertTrue(any("recall anchors failed" in line for line in logs.output))

    def test_anchor_budget_reserves_room_for_results(self) -> None:
        long_result = {
            "id": "m1",
            "layer": "hot",
            "content": "x" * 5000,
            "score": 0.9,
        }
        payload = self._call(
            {
                "keywords": ["青禾", "云岭"],
                "query": "我准备从青禾去看云岭",
                "max_chars": 2400,
            },
            pipeline=_FakePipeline([long_result]),
        )
        self.assertTrue(payload["anchors"])
        self.assertTrue(payload["results"])
        self.assertLess(len(json.dumps(payload["anchors"], ensure_ascii=False)), 2400)
        self.assertLess(len(json.dumps(payload["results"], ensure_ascii=False)), 2400)

    def test_anchor_budget_all_dropped_marks_anchors_truncated(self) -> None:
        payload = self._call({"keywords": ["我"], "max_chars": 256})
        self.assertEqual(payload["anchors"], [])
        self.assertTrue(payload["anchors_truncated"])

    def test_recall_self_alias_only_matches_first_person(self) -> None:
        relaxed = anchors.resolve_anchors(
            "self 配置校验", user_id=self.user_id, fuzzy=False, db_path=self.db
        )
        self.assertIn("self", [item["name"] for item in relaxed])
        strict = anchors.resolve_anchors(
            "self 配置校验",
            user_id=self.user_id,
            fuzzy=False,
            recall=True,
            db_path=self.db,
        )
        self.assertNotIn("self", [item["name"] for item in strict])
        matched = anchors.resolve_anchors(
            "我准备从青禾去看云岭",
            user_id=self.user_id,
            fuzzy=False,
            recall=True,
            db_path=self.db,
        )
        by_name = {item["name"]: item for item in matched}
        self.assertIn("self", by_name)
        self.assertEqual(by_name["self"]["matched_alias"], "我")

    def test_anchor_get_still_resolves_canonical_self_name(self) -> None:
        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(store, "graph_db_path", return_value=Path(self.db)),
        ):
            blocks = asyncio.run(
                _resolve(server_memory._handle_anchor_get({"anchor": "self"}))
            )
        payload = json.loads(blocks[0].text)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["anchor"]["name"], "self")
        self.assertTrue(payload["anchor"]["facts"])


class RelevanceSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        anchors._RELEVANCE_CACHE.clear()
        anchors._RELEVANCE_COOLDOWN_UNTIL = 0.0
        self.facts = [
            {
                "edge_id": index,
                "predicate": f"p{index}",
                "object": f"o{index}",
                "category": "profile",
                "slot": "residence" if index == 1 else "",
                "polarity": "positive",
                "confidence": 0.8,
                "evidence_count": 1,
                "valid_from": "2026-12-16T10:00:00",
            }
            for index in range(1, 31)
        ]

    def test_core_direct_and_candidates_capped(self) -> None:
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                return_value=json.dumps({"relevant": ["3", "2"]}),
            ) as chat,
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "我去西藏", limit=8
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [2, 3])
        prompt = chat.call_args.args[0]
        self.assertIn("o20", prompt)
        self.assertNotIn("o21 |", prompt)
        self.assertEqual(chat.call_args.kwargs["timeout"], anchors.RELEVANCE_TIMEOUT)

    def test_timeout_degrades_to_profile_order(self) -> None:
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "chat", side_effect=TimeoutError("slow")),
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "我去西藏", limit=4
            )
        self.assertTrue(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3, 4])

    def test_failure_cooldown_skips_followup_calls(self) -> None:
        clock = {"now": 100.0}
        with (
            mock.patch.object(time, "monotonic", side_effect=lambda: clock["now"]),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client, "chat", side_effect=TimeoutError("slow")
            ) as chat,
        ):
            _selected, degraded = anchors.select_relevant_facts(
                self.facts, "查询A", limit=2
            )
            self.assertTrue(degraded)
            clock["now"] += 1.0
            _selected2, degraded2 = anchors.select_relevant_facts(
                self.facts, "查询B", limit=2
            )
        self.assertTrue(degraded2)
        self.assertEqual(chat.call_count, 1)
        clock["now"] += 31.0
        with (
            mock.patch.object(time, "monotonic", side_effect=lambda: clock["now"]),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                return_value=json.dumps({"relevant": ["1"]}),
            ) as chat_after,
        ):
            selected_after, degraded_after = anchors.select_relevant_facts(
                self.facts, "查询C", limit=2
            )
        self.assertFalse(degraded_after)
        self.assertEqual(chat_after.call_count, 1)
        self.assertEqual([item["edge_id"] for item in selected_after], [1])

    def test_same_query_hits_lru_cache(self) -> None:
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                return_value=json.dumps({"relevant": ["2"]}),
            ) as chat,
        ):
            first, _ = anchors.select_relevant_facts(self.facts, "查询", limit=5)
            second, _ = anchors.select_relevant_facts(self.facts, "查询", limit=5)
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(first, second)

    def test_disabled_relevance_skips_model(self) -> None:
        with (
            mock.patch.object(
                config, "memory_anchors_recall_relevance", return_value=False
            ),
            mock.patch.object(
                llm_client, "chat", side_effect=AssertionError("no call")
            ),
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "查询", limit=3
            )
        self.assertFalse(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3])

    def test_prompt_load_failure_degrades_instead_of_dropping(self) -> None:
        from agent_gateway.core.prompt_template import PromptLoadError

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                prompt_loader, "prompt", side_effect=PromptLoadError("bad")
            ),
        ):
            selected, degraded = anchors.select_relevant_facts(
                self.facts, "我去西藏", limit=4
            )
        self.assertTrue(degraded)
        self.assertEqual([item["edge_id"] for item in selected], [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
