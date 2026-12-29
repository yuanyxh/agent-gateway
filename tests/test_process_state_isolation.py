"""Stage 2 process-level state, cache and stats isolation tests."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import numpy as np

from agent_gateway.core import config, embedder, prompt_loader, synonyms
from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import anchor_embeddings, graph_index, store
from agent_gateway.services.quality import config as quality_config
from agent_gateway.services.quality import service as quality_service
from agent_gateway.services.quality.store import QualityStore
from agent_gateway.services.retrieval import rerank, trace


def _identity(tenant: str, user: str) -> tuple[Principal, ScopeRef, ScopeFilter]:
    principal = Principal.local(tenant, user)
    ref = ScopeRef.personal(tenant, user)
    filt = ScopeFilter(tenant, (ref.scope_id,), ref.scope_id)
    return principal, ref, filt


class ProcessStateIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root_a = str(self.base / "acme")
        self.root_b = str(self.base / "globex")
        Path(self.root_a).mkdir()
        Path(self.root_b).mkdir()
        self.ctx_a = TenantContext("acme", "alice", self.root_a)
        self.ctx_b = TenantContext("globex", "bob", self.root_b)
        self.pa, self.a, self.fa = _identity("acme", "alice")
        self.pb, self.b, self.fb = _identity("acme", "bob")
        self.pa2, self.a2, self.fa2 = _identity("globex", "alice")
        self._trace_clear()

    def tearDown(self) -> None:
        self._trace_clear()

    def _trace_clear(self) -> None:
        with trace._lock:
            trace._rings.clear()
            trace._write_errors.clear()

    def test_trace_dir_and_scope_visibility(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GATEWAY_LOG_ROLE", None)
            with bind_tenant_context(self.ctx_a):
                with bind_identity(self.pa, self.a, self.fa):
                    trace.record(
                        {
                            "tool": "recall",
                            "status": "ok",
                            "latency_ms": {"total": 2.0},
                        }
                    )
                with bind_identity(self.pb, self.b, self.fb):
                    trace.record(
                        {
                            "tool": "recall",
                            "status": "no_match",
                            "latency_ms": {"total": 4.0},
                        }
                    )
        files = list((Path(self.root_a) / "trace" / "retrieval").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        lines = [
            json.loads(line)
            for line in files[0].read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            {(row["tenant_id"], row["scope_id"]) for row in lines},
            {("acme", self.a.scope_id), ("acme", self.b.scope_id)},
        )
        with bind_tenant_context(self.ctx_a):
            with bind_identity(self.pa, self.a, self.fa):
                recent_a = trace.recent()
                stats_a = trace.stats()
            with bind_identity(self.pb, self.b, self.fb):
                recent_b = trace.recent()
                stats_b = trace.stats()
        self.assertEqual([row["scope_id"] for row in recent_a], [self.a.scope_id])
        self.assertEqual(stats_a["samples"], 1)
        self.assertEqual(stats_a["by_status"], {"ok": 1})
        self.assertEqual([row["scope_id"] for row in recent_b], [self.b.scope_id])
        self.assertEqual(stats_b["by_status"], {"no_match": 1})
        with bind_tenant_context(self.ctx_b):
            with bind_identity(self.pa2, self.a2, self.fa2):
                self.assertEqual(trace.recent(), [])
                self.assertEqual(trace.stats()["samples"], 0)

    def test_synonyms_cache_is_per_tenant(self) -> None:
        saved = dict(synonyms._cache)
        synonyms._cache.clear()

        def restore() -> None:
            synonyms._cache.clear()
            synonyms._cache.update(saved)

        self.addCleanup(restore)

        def fake_text(ctx: TenantContext | None) -> str:
            if ctx is not None and ctx.tenant_id == "acme":
                return json.dumps({"deploy": "ship release"})
            return json.dumps({"deploy": "publish"})

        with mock.patch.object(config, "mcp_synonyms_text", side_effect=fake_text):
            self.assertEqual(
                synonyms.load_synonyms(self.ctx_a), {"deploy": "ship release"}
            )
            self.assertEqual(synonyms.load_synonyms(self.ctx_b), {"deploy": "publish"})
            self.assertEqual(
                synonyms.load_synonyms(self.ctx_a), {"deploy": "ship release"}
            )
        self.assertEqual(len(synonyms._cache), 2)

    def test_embed_query_cache_is_scoped_and_bounded(self) -> None:
        calls: list[str] = []

        class FakeEmbedder:
            def embed(self, encoded: list[str]) -> list[np.ndarray]:
                calls.append(encoded[0])
                return [np.ones(2, dtype=np.float32)]

        layout = cast(
            Any,
            SimpleNamespace(
                embedder_model="fake-model",
                fastembed_cache_dir=str(self.base / "cache"),
                embedder_dims=2,
                embedder_spec=SimpleNamespace(encode_query=lambda text: text),
                embedder_idle_unload_seconds=0,
            ),
        )
        embedder._query_caches.clear()
        self.addCleanup(embedder._query_caches.clear)
        with mock.patch.object(
            embedder,
            "embedder_session",
            side_effect=lambda _layout: contextlib.nullcontext(FakeEmbedder()),
        ):
            with bind_tenant_context(self.ctx_a):
                with bind_identity(self.pa, self.a, self.fa):
                    embedder.embed_query("same query", layout)
                    embedder.embed_query("same query", layout)
                with bind_identity(self.pb, self.b, self.fb):
                    embedder.embed_query("same query", layout)
            self.assertEqual(calls, ["same query", "same query"])
            with bind_tenant_context(self.ctx_a):
                with bind_identity(self.pa, self.a, self.fa):
                    for index in range(130):
                        embedder.embed_query(f"text-{index}", layout)
                    bucket = (
                        embedder._layout_key(layout),
                        "acme",
                        self.a.scope_id,
                    )
                    cache = embedder._query_caches[bucket]
                    self.assertEqual(len(cache), 128)
                    self.assertNotIn("text-0", cache)
                    self.assertIn("text-129", cache)
        self.assertEqual(len(calls), 132)

    def test_reranker_model_is_shared_without_request_state(self) -> None:
        fake = cast(Any, object())
        old = rerank._instance
        rerank._instance = fake
        try:
            with bind_tenant_context(self.ctx_a):
                self.assertIs(rerank.get_reranker(), fake)
            with bind_tenant_context(self.ctx_b):
                self.assertIs(rerank.get_reranker(), fake)
        finally:
            rerank._instance = old

        class FakeReranker(rerank.CrossEncoderReranker):
            def __init__(self) -> None:
                pass

            def score_pairs(self, query_text: str, texts: list[str]) -> list[float]:
                return [float(len(text)) for text in texts]

        model = FakeReranker()
        from agent_gateway.services.retrieval.types import Query, RetrievedItem

        first = [
            RetrievedItem(
                id="a",
                kind="memory",
                score=0.0,
                score_kind="rerank",
                content="alpha",
            )
        ]
        second = [
            RetrievedItem(
                id="b",
                kind="memory",
                score=0.0,
                score_kind="rerank",
                content="beta!!",
            )
        ]
        self.assertEqual([item.id for item in model(Query(text="q"), first)], ["a"])
        self.assertEqual([item.id for item in model(Query(text="q"), second)], ["b"])

    def test_quality_stats_filters_by_identity_and_db_path(self) -> None:
        db = str(self.base / "quality.sqlite")
        quality_store = QualityStore(db)
        self.addCleanup(quality_store.close)
        result = {
            "trace_id": "t1",
            "ok": True,
            "engine": "llm",
            "score": 80.0,
            "elapsed_ms": 10,
        }
        with bind_tenant_context(self.ctx_a):
            with bind_identity(self.pa, self.a, self.fa):
                quality_store.record_event(result, profile="default")
            with bind_identity(self.pb, self.b, self.fb):
                quality_store.record_event(result, profile="default")
            stats_a = quality_store.stats(days=7, scope_filter=self.fa)
            stats_b = quality_store.stats(days=7, scope_filter=self.fb)
        self.assertEqual(stats_a["total"], 1)
        self.assertEqual(stats_b["total"], 1)
        self.assertEqual(
            quality_config.load_quality_config(self.ctx_a).db_path,
            str(Path(self.root_a) / "cache" / "quality.sqlite"),
        )
        with bind_tenant_context(self.ctx_a):
            with bind_identity(self.pa, self.a, self.fa):
                key_a = quality_service._cache_key(
                    quality_config.default_profile(),
                    "body",
                    title="t",
                    source="s",
                    reason_language="en",
                    truncated=False,
                    cfg=quality_config.load_quality_config(self.ctx_a),
                )
            with bind_identity(self.pb, self.b, self.fb):
                key_b = quality_service._cache_key(
                    quality_config.default_profile(),
                    "body",
                    title="t",
                    source="s",
                    reason_language="en",
                    truncated=False,
                    cfg=quality_config.load_quality_config(self.ctx_a),
                )
        self.assertNotEqual(key_a, key_b)

    def test_prompt_cache_is_scoped_and_bounded(self) -> None:
        prompt_loader.clear_cache()
        self.addCleanup(prompt_loader.clear_cache)
        with bind_tenant_context(self.ctx_a):
            with bind_identity(self.pa, self.a, self.fa):
                tpl_a = prompt_loader.template("aggregate", context=self.ctx_a)
            with bind_identity(self.pb, self.b, self.fb):
                tpl_b = prompt_loader.template("aggregate", context=self.ctx_a)
        with bind_tenant_context(self.ctx_b):
            with bind_identity(self.pa2, self.a2, self.fa2):
                tpl_c = prompt_loader.template("aggregate", context=self.ctx_b)
        self.assertIsNot(tpl_a, tpl_b)
        self.assertIsNot(tpl_a, tpl_c)
        self.assertEqual(len(prompt_loader._cache), 3)

        prompt_dir = self.base / "prompts"
        prompt_dir.mkdir()
        for index in range(130):
            feature = f"feature_{index}"
            (prompt_dir / f"{feature}.md").write_text(
                f"---\nname: {feature}\nplaceholders: []\njson_keys: []\n---\nbody\n",
                encoding="utf-8",
            )

        def candidates(feature: str, context: Any = None) -> list[tuple[Path, None]]:
            return [(prompt_dir / f"{feature}.md", None)]

        with (
            mock.patch.object(
                prompt_loader, "_candidate_paths", side_effect=candidates
            ),
            bind_tenant_context(self.ctx_a),
            bind_identity(self.pa, self.a, self.fa),
        ):
            prompt_loader.clear_cache(tenant_id="acme")
            for index in range(130):
                prompt_loader.template(f"feature_{index}", context=self.ctx_a)
            bucket = [
                key
                for key in prompt_loader._cache
                if (key[0], key[1], key[4]) == ("acme", self.root_a, self.a.scope_id)
            ]
        self.assertEqual(len(bucket), 128)
        self.assertNotIn(
            (
                "acme",
                self.root_a,
                "feature_0",
                prompt_loader.current_lang(),
                self.a.scope_id,
            ),
            prompt_loader._cache,
        )

    def test_notes_dir_scope_isolated(self) -> None:
        from agent_gateway.core.settings import NotesSettings

        legacy = Path(self.root_a) / "notes"
        legacy.mkdir()
        (legacy / "legacy.md").write_text("legacy note", encoding="utf-8")
        with bind_tenant_context(self.ctx_a):
            with bind_identity(self.pa, self.a, self.fa):
                alice_dir = Path(config.notes_dir(self.ctx_a))
                alice_settings = Path(NotesSettings.from_config(self.ctx_a).notes_dir)
            with bind_identity(self.pb, self.b, self.fb):
                bob_dir = Path(config.notes_dir(self.ctx_a))
        self.assertEqual(alice_dir, legacy / "scopes" / self.a.scope_id)
        self.assertEqual(alice_settings, alice_dir)
        self.assertEqual(bob_dir, legacy / "scopes" / self.b.scope_id)
        self.assertTrue(legacy.joinpath("legacy.md").is_file())

    def test_notes_dir_local_env_uses_base_notes(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"GATEWAY_HOME": self.root_a, "GATEWAY_USER_ID": "alice"},
            clear=False,
        ):
            for key in ("NOTES_DIR", "GATEWAY_TENANT_ID", "GATEWAY_TENANT_ROOT"):
                os.environ.pop(key, None)
            self.assertEqual(config.notes_dir(), str(Path(self.root_a) / "notes"))

    def test_notes_dir_local_ignores_bound_scope(self) -> None:
        local_ctx = TenantContext("local", "alice", self.root_a)
        principal, ref, filt = _identity("local", "alice")
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            bind_tenant_context(local_ctx),
            bind_identity(principal, ref, filt),
        ):
            os.environ.pop("NOTES_DIR", None)
            self.assertEqual(
                config.notes_dir(local_ctx), str(Path(self.root_a) / "notes")
            )

    def test_summarize_main_binds_env_tenant_context(self) -> None:
        from agent_gateway.core.tenant import current_tenant_context
        from agent_gateway.services.summarize import summarize as summarize_main

        captured: dict[str, Any] = {}

        def _fake_run_main() -> None:
            captured["context"] = current_tenant_context()
            captured["notes_dir"] = config.notes_dir()

        with mock.patch.dict(
            os.environ,
            {"GATEWAY_HOME": self.root_a, "GATEWAY_USER_ID": "alice"},
            clear=False,
        ):
            for key in ("NOTES_DIR", "GATEWAY_TENANT_ID", "GATEWAY_TENANT_ROOT"):
                os.environ.pop(key, None)
            with mock.patch.object(
                summarize_main, "_run_main", side_effect=_fake_run_main
            ):
                summarize_main.main()
        context = captured["context"]
        self.assertIsNotNone(context)
        self.assertEqual(context.user_id, "alice")
        self.assertEqual(captured["notes_dir"], str(Path(self.root_a) / "notes"))

    def test_anchor_embedding_backfill_is_scope_filtered(self) -> None:
        db = str(self.base / "graph.sqlite")
        with store.connect(db) as connection:
            for entity_id, scope_id, name in (
                ("ea", self.a.scope_id, "Alpha"),
                ("eb", self.b.scope_id, "Beta"),
            ):
                connection.execute(
                    "INSERT INTO entities (entity_id, name, aliases, created_at, "
                    "updated_at, scope_id) VALUES (?, ?, '[]', '2026-01-01', "
                    "'2026-01-01', ?)",
                    (entity_id, name, scope_id),
                )
                connection.execute(
                    "INSERT INTO anchors (entity_id, scope_id, kind, status, "
                    "created_at, updated_at) VALUES (?, ?, '', 'active', "
                    "'2026-01-01', '2026-01-01')",
                    (entity_id, scope_id),
                )
        layout = SimpleNamespace(embedder_model="m", embedder_dims=2)
        with (
            mock.patch.object(anchor_embeddings, "_layout", return_value=layout),
            mock.patch.object(
                embedder, "embed_texts", return_value=[np.ones(2, dtype=np.float32)]
            ),
            bind_tenant_context(self.ctx_a),
            bind_identity(self.pa, self.a, self.fa),
        ):
            out = anchor_embeddings.backfill_anchor_embeddings(
                db_path=db, context=self.ctx_a
            )
        self.assertEqual(out["updated"], 1)
        with store.connect(db) as connection:
            rows = dict(
                connection.execute(
                    "SELECT scope_id, embedding IS NOT NULL FROM anchors"
                ).fetchall()
            )
        self.assertTrue(rows[self.a.scope_id])
        self.assertEqual(rows[self.b.scope_id], 0)

    def test_graph_index_cache_key_includes_scope(self) -> None:
        graph_index.reset()
        self.addCleanup(graph_index.reset)
        db = str(self.base / "graph.sqlite")
        with (
            mock.patch.object(
                graph_index.GraphIndex, "load", side_effect=lambda *a, **k: object()
            ),
            bind_tenant_context(self.ctx_a),
        ):
            with bind_identity(self.pa, self.a, self.fa):
                first = graph_index.current(db)
            with bind_identity(self.pb, self.b, self.fb):
                second = graph_index.current(db)
        self.assertIsNot(first, second)
        self.assertEqual(len(graph_index._cache), 2)


if __name__ == "__main__":
    unittest.main()
