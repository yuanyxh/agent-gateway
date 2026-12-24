"""Cold-layer writes carry the source memories' importance."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.memory import store as memory_store  # noqa: E402
from agent_gateway.services.summarize import storage  # noqa: E402
from agent_gateway.services.summarize.summary_llm import _HTTP  # noqa: E402
from agent_gateway.services.summarize import constants as sum_constants  # noqa: E402


class ColdImportanceTest(unittest.TestCase):
    def _post_body(
        self, source_ids: list[str], nodes: dict[str, Any]
    ) -> dict[str, Any]:
        response = mock.Mock(status_code=200, text="")
        sync_db = Path(tempfile.mkdtemp(prefix="cold-sync-test-")) / "cold_sync.sqlite"
        with (
            mock.patch.object(sum_constants, "cold_sync_db", return_value=sync_db),
            mock.patch.object(
                sum_constants, "gateway_home_dir", return_value=sync_db.parent
            ),
            mock.patch.object(storage, "_cold_already_synced", return_value=False),
            mock.patch.object(memory_store, "get_nodes", return_value=nodes),
            mock.patch.object(_HTTP, "post", return_value=response) as post,
        ):
            storage.write_to_cold_layer(
                "summary",
                "notes/a.md",
                "Extracts",
                source_memory_ids=source_ids,
            )
        body: dict[str, Any] = post.call_args.kwargs["json"]
        return body

    def test_inherits_highest_source_importance(self) -> None:
        nodes = {
            "a": {"metadata": {"importance": 8}},
            "b": {"metadata": {"importance": 5}},
        }
        body = self._post_body(["a", "b"], nodes)
        self.assertEqual(body["importance"], 8)

    def test_defaults_to_five_without_sources(self) -> None:
        body = self._post_body([], {})
        self.assertEqual(body["importance"], 5)


if __name__ == "__main__":
    unittest.main()
