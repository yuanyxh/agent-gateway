"""Consistency extraction and judging must use original content, not context."""

import asyncio
import os
import tempfile
import unittest
from collections.abc import Awaitable, Coroutine
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from mcp.types import TextContent  # noqa: E402

from agent_gateway.llm import client as llm_client
from agent_gateway.services.mcp import server_memory
from agent_gateway.services.memory import entities as memory_entities
from agent_gateway.services.memory import hot as memory_hot  # noqa: E402


async def _resolve_contents(
    contents: Awaitable[list[TextContent]],
) -> list[TextContent]:
    return await contents


class _FakeHot:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self._results = results
        self.search_calls: list[str] = []

    def search(self, text: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.search_calls.append(text)
        return self._results


class FactExtractionInputTest(unittest.TestCase):
    content = "用户计划去西藏旅行，需要行程攻略。"
    context = "用户位于示例市，有摄影兴趣（星野 A2，偏好户外/旅行）。"

    def _run(
        self,
        vector_candidates: list[dict[str, Any]] | None = None,
        relations: list[dict[str, Any]] | None = None,
    ) -> tuple[mock.AsyncMock, mock.AsyncMock, mock.AsyncMock, mock.MagicMock]:
        extract = mock.AsyncMock(return_value={"m1": {"entities": [], "facts": []}})
        persist = mock.AsyncMock()
        check = mock.AsyncMock(return_value=relations or [])
        entity_candidates = mock.MagicMock(return_value=([], 0))
        vector = mock.MagicMock(return_value=vector_candidates or [])
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(memory_hot, "get_hot_memory", return_value=_FakeHot([])),
            mock.patch(
                "agent_gateway.core.runtime_state.get_qdrant", return_value=None
            ),
            mock.patch.object(memory_entities, "extract_batch", new=extract),
            mock.patch.object(memory_hot, "_persist_semantics", new=persist),
            mock.patch.object(memory_hot, "_entity_candidates", new=entity_candidates),
            mock.patch.object(memory_hot, "_vector_candidates", new=vector),
            mock.patch.object(memory_hot, "_check_consistency", new=check),
        ):
            asyncio.run(
                memory_hot._contradiction_check_hot(
                    f"{self.content}\nContext: {self.context}",
                    "m1",
                    self.content,
                )
            )
        return extract, persist, check, vector

    def test_extraction_uses_content_only(self) -> None:
        extract, persist, check, vector = self._run()
        extract.assert_awaited_once_with([{"id": "m1", "text": self.content}])
        persist.assert_awaited_once()
        check.assert_not_awaited()
        self.assertEqual(
            vector.call_args.args[0], f"{self.content}\nContext: {self.context}"
        )

    def test_judge_uses_content_only_and_skips_self(self) -> None:
        candidates = [
            {
                "node_id": "m0",
                "layer": "hot",
                "point_id": "",
                "content": "旧记忆",
                "metadata": {"status": "active"},
                "score": 0.6,
            },
            {
                "node_id": "m1",
                "layer": "hot",
                "point_id": "",
                "content": "self",
                "metadata": {"status": "active"},
                "score": 1.0,
            },
        ]
        _, _, check, _ = self._run(vector_candidates=candidates)
        check.assert_awaited_once()
        call = check.await_args
        assert call is not None
        self.assertEqual(call.args[0], self.content)
        self.assertNotIn("Context:", call.args[0])
        self.assertEqual([item["node_id"] for item in call.args[1]], ["m0"])

    def test_remember_handler_passes_original_content(self) -> None:
        item = {
            "content": self.content,
            "context": self.context,
            "importance": 5,
        }
        check = mock.AsyncMock()
        spawned: list[Coroutine[Any, Any, None]] = []

        def fake_spawn(coro: Coroutine[Any, Any, None]) -> None:
            spawned.append(coro)
            coro.close()

        with (
            mock.patch.object(
                server_memory,
                "ensure_hot_memory",
                new=mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                server_memory,
                "_write_memory",
                return_value={"success": True, "memory_id": "m1", "deduped": False},
            ),
            mock.patch.object(server_memory, "_contradiction_check_hot", new=check),
            mock.patch.object(
                server_memory, "spawn_contradiction_check", side_effect=fake_spawn
            ),
        ):
            asyncio.run(_resolve_contents(server_memory._handle_remember(item)))
            asyncio.run(
                _resolve_contents(
                    server_memory._handle_remember_batch(
                        {
                            "memories": [
                                item,
                                {"content": "另一条", "context": self.context},
                            ]
                        }
                    )
                )
            )
        self.assertEqual(len(spawned), 3)
        first_args = check.call_args_list[0].args
        self.assertEqual(first_args[0], f"{self.content}\nContext: {self.context}")
        self.assertEqual(first_args[1], "m1")
        self.assertEqual(first_args[2], self.content)
        batch_args = check.call_args_list[1].args
        self.assertEqual(batch_args[2], self.content)
        self.assertEqual(check.call_args_list[2].args[2], "另一条")


if __name__ == "__main__":
    unittest.main()
