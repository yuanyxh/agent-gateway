"""Embedder load / idle-unload lifecycle."""

from __future__ import annotations


import unittest
from collections.abc import Iterable, Iterator
from typing import Any
from unittest import mock

import numpy as np

from agent_gateway.core import embedder as server_embed
from agent_gateway.core.models import model_spec
from agent_gateway.core.settings import StorageLayout

SLASH_TMP = "/" + "tmp"


class _FakeEmbedding:
    instances: list[_FakeEmbedding] = []

    def __init__(self, **_kwargs: Any) -> None:
        _FakeEmbedding.instances.append(self)

    def embed(self, documents: Iterable[str], **_kwargs: Any) -> Iterator[np.ndarray]:
        for _ in documents:
            yield np.zeros(4, dtype=np.float32)


def _layout(idle: int = 60) -> StorageLayout:
    return StorageLayout(
        qdrant_path=f"{SLASH_TMP}/embedder-test",
        mem0_qdrant_path=f"{SLASH_TMP}/embedder-test/mem0",
        model_tag="test",
        cold_collection="test",
        embedder_model="test-model",
        embedder_spec=model_spec("test-model", 4),
        embedder_dims=4,
        fastembed_cache_dir=f"{SLASH_TMP}/embedder-cache",
        embedder_idle_unload_seconds=idle,
    )


class EmbedderLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_states = dict(server_embed._states)
        server_embed._states.clear()
        _FakeEmbedding.instances.clear()
        self._patch = mock.patch.object(server_embed, "TextEmbedding", _FakeEmbedding)
        self._patch.start()
        self._thread_patch = mock.patch.object(
            server_embed, "_ensure_unload_thread", lambda _layout: None
        )
        self._thread_patch.start()

    def tearDown(self) -> None:
        self._thread_patch.stop()
        self._patch.stop()
        server_embed._states.clear()
        server_embed._states.update(self._saved_states)

    def test_loads_once_across_sessions(self) -> None:
        layout = _layout()
        with server_embed.embedder_session(layout) as first:
            self.assertIsNotNone(first)
        with server_embed.embedder_session(layout) as second:
            self.assertIs(first, second)
        self.assertEqual(len(_FakeEmbedding.instances), 1)

    def test_does_not_unload_while_a_session_is_active(self) -> None:
        layout = _layout()
        with server_embed.embedder_session(layout) as emb:
            self.assertIsNotNone(emb)
            self.assertFalse(server_embed.unload_if_idle(now=10**9))
            self.assertTrue(server_embed.embedder_loaded(layout))

    def test_unloads_after_idle_and_reloads_on_demand(self) -> None:
        layout = _layout()
        with server_embed.embedder_session(layout):
            pass
        state = next(iter(server_embed._states.values()))
        self.assertTrue(server_embed.unload_if_idle(now=state.last_used + 61))
        self.assertFalse(server_embed.embedder_loaded(layout))
        with server_embed.embedder_session(layout) as emb:
            self.assertIsNotNone(emb)
        self.assertEqual(len(_FakeEmbedding.instances), 2)

    def test_idle_zero_keeps_the_model(self) -> None:
        layout = _layout(0)
        with server_embed.embedder_session(layout):
            pass
        self.assertFalse(server_embed.unload_if_idle(now=10**9))
        self.assertTrue(server_embed.embedder_loaded(layout))

    def test_mem0_handle_borrows_the_shared_model(self) -> None:
        layout = _layout()
        handle = server_embed.PooledEmbedder(4, layout)
        self.assertEqual(len(list(handle.embed(["a"]))), 1)
        self.assertEqual(len(_FakeEmbedding.instances), 1)
        self.assertTrue(server_embed.embedder_loaded(layout))
