"""recall must opt in to the cross-encoder reranker explicitly."""

from __future__ import annotations


# ruff: noqa: E402 - temp QDRANT_PATH must be set before server_memory imports

import atexit
import os
import shutil
import tempfile
import unittest
from typing import Any
from unittest import mock

import numpy as np

_QDRANT = tempfile.mkdtemp(prefix="qdrant-rerank-")
atexit.register(shutil.rmtree, _QDRANT, True)
os.environ.setdefault("QDRANT_PATH", _QDRANT)

from agent_gateway.services.mcp import server_recall_tools  # noqa: E402
from agent_gateway.services.retrieval.rerank import CrossEncoderReranker
from agent_gateway.services.retrieval.types import Query, RetrievedItem

SLASH_TMP = "/" + "tmp"


#: Opt-in live model directory; set GATEWAY_RERANK_MODEL_DIR to run the encoder test.
_MODEL_DIR = os.environ.get("GATEWAY_RERANK_MODEL_DIR", "")


class RecallRerankerWiringTest(unittest.TestCase):
    def test_pipeline_passes_reranker_by_default(self) -> None:
        marker = object()
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(server_recall_tools, "get_reranker", return_value=marker),
        ):
            os.environ.pop("RECALL_RERANK", None)
            pipeline = server_recall_tools._build_recall_pipeline()
        self.assertIs(pipeline.reranker, marker)

    def test_pipeline_skips_reranker_when_disabled(self) -> None:
        with mock.patch.dict(os.environ, {"RECALL_RERANK": "0"}):
            pipeline = server_recall_tools._build_recall_pipeline()
        self.assertIsNone(pipeline.reranker)


@unittest.skipUnless(
    bool(_MODEL_DIR) and os.path.isdir(_MODEL_DIR),
    "reranker model dir not configured via GATEWAY_RERANK_MODEL_DIR",
)
class CrossEncoderOrderTest(unittest.TestCase):
    def test_orders_by_cross_encoder_score(self) -> None:
        reranker = CrossEncoderReranker(_MODEL_DIR)
        items = [
            RetrievedItem(
                id="venus",
                kind="memory",
                score=0.9,
                score_kind="fused",
                content="Venus is Earth's twin.",
            ),
            RetrievedItem(
                id="mars",
                kind="memory",
                score=0.1,
                score_kind="fused",
                content="Mars is known as the Red Planet.",
            ),
        ]
        ranked = reranker(Query(text="Which planet is the Red Planet?"), items)
        self.assertEqual(ranked[0].id, "mars")
        self.assertTrue(all(item.score_kind == "rerank" for item in ranked))


class _FakeEncoding:
    def __init__(self, ids: list[int]) -> None:
        self.ids = ids


class _FakeTokenizer:
    def __init__(self, lengths: list[int]) -> None:
        self._lengths = lengths

    def encode(self, _query: str, content: str) -> _FakeEncoding:
        index = int(content)
        return _FakeEncoding([index + 1] * self._lengths[index])


class _FakeSession:
    def __init__(self) -> None:
        self.shapes: list[tuple[int, ...]] = []

    def run(self, _names: list[str], feeds: dict[str, Any]) -> list[np.ndarray]:
        ids = feeds["input_ids"]
        self.shapes.append(ids.shape)
        scores = np.array(
            [[float(ids[row, 0])] for row in range(ids.shape[0])],
            dtype=np.float32,
        )
        return [scores]


class CrossEncoderBatchingTest(unittest.TestCase):
    def test_empty_items_returns_empty(self) -> None:
        reranker = CrossEncoderReranker.__new__(CrossEncoderReranker)
        self.assertEqual(reranker(Query(text="q"), []), [])

    def test_scores_stay_mapped_to_original_items(self) -> None:
        reranker = CrossEncoderReranker.__new__(CrossEncoderReranker)
        session = _FakeSession()
        setattr(reranker, "_np", np)
        setattr(reranker, "_tok", _FakeTokenizer([10, 2, 8, 1, 6]))
        setattr(reranker, "_session", session)
        items = [
            RetrievedItem(
                id=str(index),
                kind="memory",
                score=1.0,
                score_kind="fused",
                content=str(index),
            )
            for index in range(5)
        ]
        ranked = reranker(Query(text="q"), items)
        self.assertEqual(session.shapes, [(5, 10)])
        self.assertEqual([item.id for item in ranked], ["4", "3", "2", "1", "0"])
        self.assertEqual([item.score for item in ranked], [5.0, 4.0, 3.0, 2.0, 1.0])

    def test_threads_follow_cpu_count_with_upper_bound(self) -> None:
        with (
            mock.patch("onnxruntime.SessionOptions") as options_cls,
            mock.patch("onnxruntime.InferenceSession"),
            mock.patch("tokenizers.Tokenizer.from_file"),
            mock.patch.object(os, "cpu_count", return_value=12),
        ):
            options_cls.return_value = mock.Mock()
            CrossEncoderReranker(f"{SLASH_TMP}/unused")
        self.assertEqual(options_cls.return_value.intra_op_num_threads, 8)


if __name__ == "__main__":
    unittest.main()
