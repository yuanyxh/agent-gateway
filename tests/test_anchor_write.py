"""Tests for anchor promotion hooks in the memory write path."""

import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio  # noqa: E402

from agent_gateway.services.memory import hot as server_memory  # noqa: E402
from agent_gateway.services.memory import entities  # noqa: E402


class AnchorWriteTest(unittest.TestCase):
    def _run(self, result, *, promote_error=None):
        promote = mock.MagicMock(side_effect=promote_error)
        with (
            mock.patch.object(
                server_memory.config, "memory_brain_semantic", return_value=True
            ),
            mock.patch.object(
                server_memory.config, "memory_anchors_enabled", return_value=True
            ),
            mock.patch.object(
                server_memory.config, "memory_anchors_auto_promote", return_value=True
            ),
            mock.patch.object(
                server_memory.memory_entities, "store_batch"
            ) as store_batch,
            mock.patch.object(
                server_memory.memory_entities, "store_facts"
            ) as store_facts,
            mock.patch.object(
                server_memory.memory_anchors, "ensure_default_anchors"
            ) as ensure,
            mock.patch.object(server_memory.memory_anchors, "auto_promote", promote),
        ):
            asyncio.run(server_memory._persist_semantics("m1", result))
        return store_batch, store_facts, ensure, promote

    def test_persist_semantics_promotes_canonical_entity_ids(self):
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
        ensure.assert_called_once_with(server_memory.DEFAULT_USER_ID)
        promote.assert_called_once()
        ids = promote.call_args[0][0]
        self.assertEqual(
            ids,
            sorted(
                {
                    server_memory.memory_anchors.SELF_ENTITY_ID,
                    entities.entity_id("青禾"),
                }
            ),
        )
        self.assertNotIn(entities.entity_id("我"), ids)

    def test_promotion_failure_does_not_break_write(self):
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

    def test_empty_semantics_skips_promotion(self):
        store_batch, store_facts, ensure, promote = self._run(
            {"entities": [], "facts": []}
        )
        self.assertEqual(store_batch.call_count, 0)
        self.assertEqual(ensure.call_count, 0)
        self.assertEqual(promote.call_count, 0)


if __name__ == "__main__":
    unittest.main()
