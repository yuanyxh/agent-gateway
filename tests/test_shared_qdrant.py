"""Shared Qdrant service configuration and tenant collection isolation."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from agent_gateway.core import config_loader
from agent_gateway.core.models import DEFAULT_MODEL_ID
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import snapshot
from agent_gateway.services.memory.hot import build_mem0_config
from agent_gateway.services.memory.runtime import MemoryRuntime
from agent_gateway.services.retrieval import rebuild


def _tenant(root: Path, tenant_id: str, yaml_body: str) -> TenantContext:
    (root / "agent-gateway.yaml").write_text(yaml_body, encoding="utf-8")
    return TenantContext(tenant_id, f"{tenant_id}-user", str(root))


class SharedQdrantLayoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)
        patcher = mock.patch(
            "agent_gateway.core.embedder.resolve_embedder_dims", return_value=768
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_named_tenants_get_distinct_shared_collections(self) -> None:
        left_root = self.root / "left"
        right_root = self.root / "right"
        left_root.mkdir()
        right_root.mkdir()
        body = (
            "memory:\n"
            "  qdrantUrl: http://127.0.0.1:6333\n"
            "  qdrantApiKey: key-{name}\n"
            "  embedder:\n"
            "    model: synthetic-embed-model\n"
        )
        left = _tenant(left_root, "acme", body.format(name="a"))
        right = _tenant(right_root, "beta", body.format(name="b"))
        first = StorageLayout.from_config(left)
        second = StorageLayout.from_config(right)
        self.assertTrue(first.qdrant_remote)
        self.assertEqual(first.qdrant_path, "")
        self.assertEqual(first.mem0_qdrant_path, "")
        self.assertEqual(first.qdrant_api_key, "key-a")
        self.assertNotEqual(first.cold_collection, second.cold_collection)
        self.assertNotEqual(first.hot_collection, second.hot_collection)
        self.assertIn("knowledge_base", first.cold_collection)
        self.assertIn("mem0", first.hot_collection)
        cfg = build_mem0_config(first, mock.Mock(model="m", base_url="u"))
        self.assertEqual(cfg["llm"]["config"]["openai_base_url"], "u")
        self.assertEqual(cfg["llm"]["config"]["api_key"], "local-model-proxy")
        store = cfg["vector_store"]["config"]
        self.assertEqual(store["url"], "http://127.0.0.1:6333")
        self.assertEqual(store["api_key"], "key-a")
        self.assertEqual(store["collection_name"], first.hot_collection)
        self.assertNotIn("path", store)

    def test_local_layout_keeps_legacy_names(self) -> None:
        root = self.root / "local"
        root.mkdir()
        ctx = _tenant(
            root,
            "local",
            f"memory:\n  embedder:\n    model: {DEFAULT_MODEL_ID}\n",
        )
        with mock.patch.dict(
            os.environ, {"QDRANT_PATH": "", "QDRANT_URL": ""}, clear=False
        ):
            layout = StorageLayout.from_config(ctx)
        self.assertFalse(layout.qdrant_remote)
        self.assertEqual(layout.qdrant_path, str(root / "data" / "qdrant"))
        self.assertEqual(layout.cold_collection, "knowledge_base")
        self.assertEqual(layout.hot_collection, "mem0")

    def test_env_qdrant_url_for_local_tenant(self) -> None:
        root = self.root / "envlocal"
        root.mkdir()
        ctx = _tenant(
            root,
            "local",
            "memory:\n  embedder:\n    model: synthetic-embed-model\n",
        )
        with mock.patch.dict(os.environ, {"QDRANT_URL": "http://qdrant.local:6333"}):
            layout = StorageLayout.from_config(ctx)
        self.assertTrue(layout.qdrant_remote)
        self.assertEqual(layout.qdrant_url, "http://qdrant.local:6333")

    def test_remote_cold_client_uses_url_and_api_key(self) -> None:
        root = self.root / "runtime"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n  qdrantApiKey: secret\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        client = mock.Mock()
        client.collection_exists.return_value = False
        with mock.patch(
            "agent_gateway.services.memory.runtime.QdrantClient",
            return_value=client,
        ) as factory:
            runtime = MemoryRuntime(layout, ctx)
            self.assertTrue(runtime.start_cold())
        factory.assert_called_once_with(
            url="http://127.0.0.1:6333",
            api_key="secret",
            force_disable_check_same_thread=True,
        )
        client.create_collection.assert_called_once()
        self.assertEqual(runtime.status()["qdrant_mode"], "remote")

    def test_remote_snapshot_exports_aliased_tenant_collections(self) -> None:
        root = self.root / "alias-snapshot"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        backing = f"{layout.cold_collection}__rebuild_abcd1234"
        client = mock.Mock()
        client.get_aliases.return_value = SimpleNamespace(
            aliases=[
                SimpleNamespace(
                    alias_name=layout.cold_collection,
                    collection_name=backing,
                )
            ]
        )
        client.get_collections.return_value = SimpleNamespace(
            collections=[SimpleNamespace(name=backing)]
        )
        selected = snapshot._selected_collection_names(
            client, (layout.cold_collection,)
        )
        self.assertEqual(selected, [layout.cold_collection])

    def test_remote_restore_removes_alias_and_backing_target(self) -> None:
        root = self.root / "alias-restore"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        backing = f"{layout.cold_collection}__rebuild_abcd1234"
        client = mock.Mock()
        client.get_aliases.return_value = SimpleNamespace(
            aliases=[
                SimpleNamespace(
                    alias_name=layout.cold_collection,
                    collection_name=backing,
                )
            ]
        )
        client.collection_exists.side_effect = lambda name: name == backing
        snapshot._remove_remote_target(client, layout.cold_collection)
        client.update_collection_aliases.assert_called_once()
        client.delete_collection.assert_called_once_with(backing)

    def test_remote_snapshot_rejects_foreign_collections(self) -> None:
        root = self.root / "scope"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        manifest: dict[str, Any] = {
            "collections": [{"store": "cold", "name": "knowledge_base_other"}]
        }
        with self.assertRaises(snapshot.SnapshotError):
            snapshot._validate_remote_scope(manifest, layout)
        manifest["collections"] = [
            {"store": "cold", "name": layout.cold_collection},
            {"store": "hot", "name": layout.hot_collection},
        ]
        snapshot._validate_remote_scope(manifest, layout)

    def test_remote_cold_source_name_ignores_other_tenants(self) -> None:
        root = self.root / "namescope"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        foreign = "knowledge_base_t_other_12345678"
        client = mock.Mock()
        client.get_aliases.return_value = SimpleNamespace(aliases=[])
        client.get_collections.return_value = SimpleNamespace(
            collections=[
                SimpleNamespace(name=layout.cold_collection),
                SimpleNamespace(name=foreign),
            ]
        )
        client.collection_exists.side_effect = lambda name: (
            name in {layout.cold_collection, foreign}
        )
        chosen = rebuild._cold_source_name(client, layout.cold_collection, ctx)
        self.assertEqual(chosen, layout.cold_collection)

    def test_remote_rebuild_targets_tenant_collections(self) -> None:
        root = self.root / "rebuild"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        encoder = mock.Mock()
        encoder.embedding_size = 768
        encoder.embed.side_effect = lambda texts: [[0.0] * 768 for _ in texts]
        cold_client = mock.Mock()
        cold_client.get_aliases.return_value = SimpleNamespace(aliases=[])
        cold_client.get_collections.return_value = SimpleNamespace(
            collections=[SimpleNamespace(name=layout.cold_collection)]
        )
        cold_client.collection_exists.return_value = True
        hot_store = SimpleNamespace(
            client=object(), collection_name=layout.hot_collection
        )
        with (
            mock.patch.object(rebuild, "_encoder", return_value=encoder),
            mock.patch.object(
                rebuild,
                "_rebuild_cold",
                return_value={"target": layout.cold_collection},
            ) as cold_rebuild,
            mock.patch.object(
                rebuild,
                "_rebuild_hot",
                return_value={"target": layout.hot_collection},
            ) as hot_rebuild,
        ):
            rebuild._run(
                "all",
                layout.embedder_model,
                cold_client,
                hot_store,
                "",
                layout.fastembed_cache_dir,
                context=ctx,
            )
        self.assertEqual(cold_rebuild.call_args.args[1], layout.cold_collection)
        self.assertEqual(cold_rebuild.call_args.args[2], layout.cold_collection)
        self.assertEqual(hot_rebuild.call_args.args[2], layout.hot_collection)
        self.assertEqual(
            hot_rebuild.call_args.kwargs["target_collection"],
            layout.hot_collection,
        )
        self.assertEqual(rebuild.status(ctx)["stage"], "done")

    def test_remote_alias_backing_is_eligible_source(self) -> None:
        root = self.root / "alias"
        root.mkdir()
        ctx = _tenant(
            root,
            "acme",
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n",
        )
        layout = StorageLayout.from_config(ctx)
        backing = f"{layout.cold_collection}__rebuild_abcd1234"
        client = mock.Mock()
        client.get_aliases.return_value = SimpleNamespace(
            aliases=[
                SimpleNamespace(
                    alias_name=layout.cold_collection,
                    collection_name=backing,
                )
            ]
        )
        client.get_collections.return_value = SimpleNamespace(
            collections=[SimpleNamespace(name=backing)]
        )
        client.collection_exists.side_effect = lambda name: (
            name
            in {
                layout.cold_collection,
                backing,
            }
        )
        chosen = rebuild._cold_source_name(client, layout.cold_collection, ctx)
        self.assertEqual(chosen, backing)

    def test_same_local_tenant_id_different_roots_get_distinct_collections(
        self,
    ) -> None:
        left_root = self.root / "local-left"
        right_root = self.root / "local-right"
        left_root.mkdir()
        right_root.mkdir()
        body = (
            "memory:\n  qdrantUrl: http://127.0.0.1:6333\n"
            "  embedder:\n    model: synthetic-embed-model\n"
        )
        left = _tenant(left_root, "local", body)
        right = _tenant(right_root, "local", body)
        first = StorageLayout.from_config(left)
        second = StorageLayout.from_config(right)
        self.assertNotEqual(first.cold_collection, second.cold_collection)
        self.assertNotEqual(first.hot_collection, second.hot_collection)


if __name__ == "__main__":
    unittest.main()
