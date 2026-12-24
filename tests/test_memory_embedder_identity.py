import asyncio
import os
import tempfile
import unittest

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.core.settings import StorageLayout  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402
from agent_gateway.services.memory import network, network_build, store  # noqa: E402

EMBEDDER_SPEC = StorageLayout.from_config(TenantContext.default_local()).embedder_spec


def _insert_centroid(db: str, dims: int) -> None:
    with store.connect(db) as connection:
        connection.execute(
            "INSERT INTO neurons (neuron_id, centroid, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            ("n-1", network.encode_centroid([0.0] * dims), "2026-01-01", "2026-01-01"),
        )


class EmbedderIdentityTest(unittest.TestCase):
    def test_empty_build_does_not_claim_tag(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            db = os.path.join(root, "memory_graph.sqlite")
            asyncio.run(network_build.build_synapse_candidates(db_path=db))
            self.assertEqual(network.get_meta(network.EMBEDDER_TAG_KEY, db), "")

    def test_build_refuses_mismatched_centroid_space(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            db = os.path.join(root, "memory_graph.sqlite")
            network.set_meta(network.EMBEDDER_TAG_KEY, "other-model", db)
            with self.assertRaises(RuntimeError) as caught:
                asyncio.run(network_build.build_synapse_candidates(db_path=db))
            self.assertIn("other-model", str(caught.exception))
            self.assertIn(EMBEDDER_SPEC.identity, str(caught.exception))

    def test_legacy_bare_tag_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            db = os.path.join(root, "memory_graph.sqlite")
            network.set_meta(network.EMBEDDER_TAG_KEY, EMBEDDER_SPEC.tag, db)
            _, ok = network.verify_embedder_tag(
                EMBEDDER_SPEC.identity, EMBEDDER_SPEC.dims, db
            )
            self.assertTrue(ok)

    def test_untagged_legacy_centroids_require_matching_dims(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            db = os.path.join(root, "memory_graph.sqlite")
            _insert_centroid(db, EMBEDDER_SPEC.dims + 1)
            _, ok = network.verify_embedder_tag(
                EMBEDDER_SPEC.identity, EMBEDDER_SPEC.dims, db
            )
            self.assertFalse(ok)
            with self.assertRaises(RuntimeError):
                asyncio.run(network_build.build_synapse_candidates(db_path=db))

    def test_untagged_legacy_centroids_with_matching_dims_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            db = os.path.join(root, "memory_graph.sqlite")
            _insert_centroid(db, EMBEDDER_SPEC.dims)
            stored, ok = network.verify_embedder_tag(
                EMBEDDER_SPEC.identity, EMBEDDER_SPEC.dims, db
            )
            self.assertTrue(ok)
            self.assertEqual(stored, EMBEDDER_SPEC.identity)


if __name__ == "__main__":
    unittest.main()
