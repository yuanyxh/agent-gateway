"""Extraction and contradiction input must use original content, not context."""

import asyncio
import os
import tempfile
import unittest
from collections.abc import Awaitable, Coroutine
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from mcp.types import TextContent  # noqa: E402

from agent_gateway.services.mcp import server_memory
from agent_gateway.services.memory import hot as memory_hot  # noqa: E402
from agent_gateway.core.settings import MemoryTuning  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402

_TUNING = MemoryTuning.from_config(TenantContext.default_local())
CONTRADICTION_SIMILARITY_MAX = _TUNING.contradiction_similarity_max
CONTRADICTION_SIMILARITY_MIN = _TUNING.contradiction_similarity_min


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
        self, results: list[dict[str, Any]]
    ) -> tuple[_FakeHot, mock.AsyncMock, mock.AsyncMock]:
        hot = _FakeHot(results)
        extract = mock.AsyncMock()
        check = mock.AsyncMock(return_value=None)
        with (
            mock.patch.object(memory_hot, "get_hot_memory", return_value=hot),
            mock.patch.object(memory_hot, "_extract_semantics", extract),
            mock.patch.object(memory_hot, "_check_contradiction", check),
        ):
            asyncio.run(
                memory_hot._contradiction_check_hot(
                    f"{self.content}\nContext: {self.context}",
                    "m1",
                    self.content,
                )
            )
        return hot, extract, check

    def test_empty_band_extracts_from_content_only(self) -> None:
        hot, extract, check = self._run([])
        extract.assert_awaited_once_with(self.content, "m1", None)
        check.assert_not_awaited()
        self.assertEqual(hot.search_calls, [f"{self.content}\nContext: {self.context}"])
        self.assertNotIn("Context:", extract.call_args[0][0])

    def test_band_checks_contradiction_with_content_only(self) -> None:
        score = (CONTRADICTION_SIMILARITY_MIN + CONTRADICTION_SIMILARITY_MAX) / 2
        results = [
            {
                "id": "m0",
                "content": "旧记忆",
                "score": score,
                "metadata": {"status": "active"},
            }
        ]
        _, extract, check = self._run(results)
        check.assert_awaited_once()
        self.assertEqual(check.call_args[0][0], self.content)
        self.assertNotIn("Context:", check.call_args[0][0])
        extract.assert_not_awaited()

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
