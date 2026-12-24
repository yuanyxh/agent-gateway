"""Tests for anchor promotion hooks in the memory write path."""

import os
import tempfile
import unittest
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.core import config  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402
from agent_gateway.services.memory import anchors  # noqa: E402
from agent_gateway.services.memory import anchor_facts
from agent_gateway.services.memory import hot as server_memory  # noqa: E402
from agent_gateway.services.memory import entities  # noqa: E402


class AnchorWriteTest(unittest.TestCase):
    def _run(
        self,
        result: dict[str, Any],
        *,
        promote_error: Exception | None = None,
    ) -> tuple[mock.MagicMock, mock.MagicMock, mock.MagicMock, mock.MagicMock]:
        promote = mock.MagicMock(side_effect=promote_error)
        with (
            mock.patch.object(config, "memory_brain_semantic", return_value=True),
            mock.patch.object(config, "memory_anchors_enabled", return_value=True),
            mock.patch.object(config, "memory_anchors_auto_promote", return_value=True),
            mock.patch.object(entities, "store_batch") as store_batch,
            mock.patch.object(entities, "store_facts") as store_facts,
            mock.patch.object(anchors, "ensure_default_anchors") as ensure,
            mock.patch.object(anchors, "auto_promote", promote),
        ):
            asyncio.run(server_memory._persist_semantics("m1", result))
        return store_batch, store_facts, ensure, promote

    def test_persist_semantics_promotes_canonical_entity_ids(self) -> None:
        result = {
            "entities": [
                {"name": "self", "role": "self", "aliases": ["我"]},
                {"name": "青禾"},
            ],
            "facts": [{"subject": "self", "predicate": "lives_in", "object": "青禾"}],
        }
        store_batch, store_facts, ensure, promote = self._run(result)
        self.assertEqual(store_batch.call_count, 1)
        self.assertEqual(store_facts.call_count, 1)
        ensure.assert_called_once_with(TenantContext.default_local().user_id)
        promote.assert_called_once()
        ids = promote.call_args[0][0]
        self.assertEqual(
            ids,
            sorted(
                {
                    anchor_facts.SELF_ENTITY_ID,
                    entities.entity_id("青禾"),
                }
            ),
        )
        self.assertNotIn(entities.entity_id("我"), ids)

    def test_promotion_failure_does_not_break_write(self) -> None:
        result = {
            "entities": [{"name": "青禾"}],
            "facts": [],
        }
        with self.assertLogs("server", level="WARNING") as logs:
            store_batch, store_facts, ensure, promote = self._run(
                result, promote_error=RuntimeError("boom")
            )
        self.assertEqual(store_batch.call_count, 1)
        self.assertEqual(ensure.call_count, 1)
        self.assertTrue(any("auto promote failed" in line for line in logs.output))

    def test_empty_semantics_skips_promotion(self) -> None:
        store_batch, store_facts, ensure, promote = self._run(
            {"entities": [], "facts": []}
        )
        self.assertEqual(store_batch.call_count, 0)
        self.assertEqual(ensure.call_count, 0)
        self.assertEqual(promote.call_count, 0)


if __name__ == "__main__":
    unittest.main()
