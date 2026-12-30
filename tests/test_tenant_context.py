"""Tenant context, tenant-scoped config reload and storage isolation."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

from agent_gateway.core import config, config_loader, embedder, models
from agent_gateway.core.settings import (
    MemoryTuning,
    NotesSettings,
    StorageLayout,
)
from agent_gateway.core.tenant import (
    LOCAL_TENANT_ID,
    TENANT_INVALID,
    LocalTenantResolver,
    RequestContext,
    StaticTenantResolver,
    TenantContext,
    TenantError,
    ensure_within_root,
    validate_tenant_root,
)
from agent_gateway.services.memory import snapshot
from agent_gateway.services.proxy import (
    proxy_config,
    usage_constants,
    usage_db,
    usage_record,
)
from agent_gateway.services.quality import config as quality_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG_KEYS = (
    "GATEWAY_CONFIG",
    "GATEWAY_HOME",
    "GATEWAY_USER_ID",
    "QDRANT_PATH",
    "FASTEMBED_CACHE_PATH",
    "EMBEDDER_MODEL",
    "NOTES_DIR",
    "NOTE_EXTENSIONS",
    "NOTE_EXCLUDE_DIRS",
    "MODEL_PROXY_PROVIDERS",
    "MODEL_PROXY_CLASSIFIER_MODEL",
    "MODEL_PROXY_CONTEXT_WARN",
    "MODEL_PROXY_TOOL_OUTPUT_DEDUP",
    "MODEL_PROXY_CLIENT_TEXT",
    "QUALITY_PIPELINE",
    "QUALITY_DB_PATH",
)


def _yaml(root: str, *, tag: str = "a") -> str:
    return f"""
memory:
  qdrantPath: "{root}/qdrant-{tag}"
  embedder:
    cacheDir: "{root}/cache-{tag}"
    model: "{models.DEFAULT_MODEL_ID}"
  heat:
    max: {2.0 if tag == "a" else 4.0}
notes:
  dir: "{root}/notes-{tag}"
  excludeDirs: ["Archive-{tag}"]
  extensions: [".md", ".{tag}"]
server:
  proxy:
    classifierModel: "clf-{tag}"
    contextWarnTokens: {100 if tag == "a" else 200}
    toolOutputDedup: {str(tag != "a").lower()}
    responseAnnotationEnabled: {str(tag != "a").lower()}
    providers:
      - name: "p-{tag}"
        url: "http://provider-{tag}.invalid/v1"
        apiFormat: anthropic
        apiKey: ""
        models: ["m-{tag}"]
    clientText:
      continuationPrefixes: ["C-{tag}"]
      summaryPrefixes: ["S-{tag}"]
      injectedTags: ["T-{tag}"]
quality:
  pipeline: ["rules"]
  dbPath: "{root}/quality-{tag}.sqlite"
"""


class _FakeEmbedding:
    instances: list[_FakeEmbedding] = []

    def __init__(self, **kwargs: Any) -> None:
        self.model_name = kwargs.get("model_name", "")
        _FakeEmbedding.instances.append(self)

    def embed(self, documents: Iterable[str], **_kwargs: Any) -> Iterator[np.ndarray]:
        for text in documents:
            suffix = 1.0 if "b" in text else 0.0
            yield np.array([1.0, suffix, 0.0, 0.0], dtype=np.float32)


class TenantValidationTest(unittest.TestCase):
    def test_invalid_tenant_ids_and_roots_have_stable_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "file"
            file_path.write_text("x", encoding="utf-8")
            for tenant_id in ("", " ", ".", "..", "a/b", "a\\b", "a\x00b", 1):
                with self.subTest(tenant_id=tenant_id):
                    with self.assertRaises(TenantError) as caught:
                        TenantContext(tenant_id, "u", tmp)  # type: ignore[arg-type]
                    self.assertEqual(caught.exception.code, TENANT_INVALID)
                    self.assertEqual(caught.exception.error_code, TENANT_INVALID)
            for root in ("", "relative/dir", f"{tmp}/../escape", str(file_path), "/"):
                with self.subTest(root=root):
                    with self.assertRaises(TenantError) as caught:
                        TenantContext("t1", "u", root)
                    self.assertEqual(caught.exception.code, TENANT_INVALID)

    def test_default_local_reads_env_at_call_time(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict(
                os.environ,
                {"GATEWAY_HOME": home, "GATEWAY_USER_ID": "u-local"},
                clear=False,
            ):
                ctx = TenantContext.default_local()
            self.assertEqual(ctx.tenant_id, LOCAL_TENANT_ID)
            self.assertEqual(ctx.user_id, "u-local")
            self.assertEqual(ctx.root, os.path.abspath(home))

    def test_ensure_within_root_rejects_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp).resolve())
            self.assertEqual(
                ensure_within_root(root, "data/qdrant"),
                str(Path(root) / "data" / "qdrant"),
            )
            for bad in ("../other", "/etc/passwd", "data/../../other"):
                with self.subTest(bad=bad):
                    with self.assertRaises(TenantError):
                        ensure_within_root(root, bad)
            with self.assertRaises(TenantError):
                validate_tenant_root(root + "/missing/..")

    def test_windows_root_and_boundary_semantics(self) -> None:
        from agent_gateway.core import platform as plat

        with mock.patch.object(plat, "WINDOWS", True):
            self.assertEqual(
                validate_tenant_root(r"C:\Users\demo\notes"), "C:/Users/demo/notes"
            )
            self.assertEqual(
                ensure_within_root(r"C:\Users\demo\notes", r"sub\file.md"),
                "C:/Users/demo/notes/sub/file.md",
            )
            with self.assertRaises(TenantError):
                ensure_within_root(r"C:\Users\demo\notes", r"..\notes2\x")
            with self.assertRaises(TenantError):
                validate_tenant_root("C:" + chr(92))

    def test_resolvers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = TenantContext("local", "u", tmp)
            resolver = LocalTenantResolver(local)
            self.assertEqual(
                resolver.resolve(RequestContext(tenant_id="local")).root, local.root
            )
            self.assertEqual(resolver.resolve(RequestContext()).user_id, "u")
            with self.assertRaises(TenantError):
                resolver.resolve(RequestContext(tenant_id="other"))
            with self.assertRaises(TenantError):
                resolver.resolve(RequestContext(root=f"{tmp}-other"))

            a_root = Path(tmp) / "a"
            b_root = Path(tmp) / "b"
            a_root.mkdir()
            b_root.mkdir()
            a = TenantContext("a", "ua", str(a_root))
            b = TenantContext("b", "ub", str(b_root))
            table = StaticTenantResolver({"a": a, "b": b})
            self.assertEqual(table.resolve(RequestContext(tenant_id="a")).user_id, "ua")
            with self.assertRaises(TenantError):
                table.resolve(RequestContext(tenant_id="missing"))
            with self.assertRaises(TenantError):
                table.resolve(RequestContext(tenant_id="a", user_id="wrong"))
            with self.assertRaises(TenantError):
                StaticTenantResolver([a, a])
            with self.assertRaises(TenantError):
                StaticTenantResolver(
                    [
                        TenantContext("a", "u", str(a_root)),
                        TenantContext("b", "u", str(a_root / "nested")),
                    ]
                )

    def test_import_has_no_filesystem_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in CONFIG_KEYS
            }
            env.update(
                {
                    "PYTHONPATH": str(ROOT / "src"),
                    "GATEWAY_HOME": home,
                    "GATEWAY_CACHE": home + "/cache",
                }
            )
            code = (
                "from agent_gateway.core import config, settings, tenant\n"
                "assert settings.StorageLayout\n"
                "assert tenant.TenantContext.default_local().root\n"
            )
            child = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(ROOT),
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(list(Path(home).iterdir()), [])


class TenantConfigIsolationTest(unittest.TestCase):
    def _contexts(self, tmp: str) -> tuple[TenantContext, TenantContext]:
        a_root = Path(tmp) / "a"
        b_root = Path(tmp) / "b"
        a_root.mkdir()
        b_root.mkdir()
        (a_root / "agent-gateway.yaml").write_text(_yaml(str(a_root), tag="a"))
        (b_root / "agent-gateway.yaml").write_text(_yaml(str(b_root), tag="b"))
        return (
            TenantContext("tenant-a", "user-a", str(a_root)),
            TenantContext("tenant-b", "user-b", str(b_root)),
        )

    def test_two_tenants_resolve_every_surface_without_sharing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a, b = self._contexts(tmp)
            with mock.patch.dict(
                os.environ,
                {
                    "QDRANT_PATH": "/env/should-not-apply",
                    "EMBEDDER_MODEL": "/env/model",
                    "NOTES_DIR": "/env/notes",
                    "MODEL_PROXY_CLASSIFIER_MODEL": "env-clf",
                    "QUALITY_PIPELINE": "rules",
                },
                clear=False,
            ):
                self.assertEqual(config.qdrant_path(a), f"{a.root}/qdrant-a")
                self.assertEqual(config.qdrant_path(b), f"{b.root}/qdrant-b")
                self.assertEqual(config.notes_dir(a), f"{a.root}/notes-a")
                self.assertEqual(
                    NotesSettings.from_config(a).notes_dir,
                    f"{a.root}/notes-a",
                )
                self.assertEqual(NotesSettings.from_config(a).extensions, (".md", ".a"))
                self.assertEqual(
                    NotesSettings.from_config(b).exclude_dirs, frozenset({"Archive-b"})
                )
                self.assertEqual(MemoryTuning.from_config(a).heat_max, 2.0)
                self.assertEqual(MemoryTuning.from_config(b).heat_max, 4.0)
                layout_a = StorageLayout.from_config(a)
                layout_b = StorageLayout.from_config(b)
                self.assertNotEqual(layout_a.qdrant_path, layout_b.qdrant_path)
                self.assertNotEqual(
                    layout_a.fastembed_cache_dir, layout_b.fastembed_cache_dir
                )
                self.assertEqual(
                    proxy_config.get_proxy_config(a).providers[0]["name"], "p-a"
                )
                self.assertEqual(
                    proxy_config.get_proxy_config(b).classifier_model, "clf-b"
                )
                self.assertEqual(
                    proxy_config.get_proxy_config(a).context_warn_tokens, 100
                )
                self.assertEqual(
                    proxy_config.get_proxy_config(b).context_warn_tokens, 200
                )
                self.assertFalse(
                    proxy_config.get_proxy_config(a).tool_output_dedup_enabled
                )
                self.assertTrue(proxy_config.get_proxy_config(b).response_note_enabled)
                client_text = json.loads(proxy_config.get_proxy_config(b).client_text)
                self.assertEqual(client_text["continuation_prefixes"], ["C-b"])
                self.assertEqual(client_text["summary_prefixes"], ["S-b"])
                self.assertEqual(client_text["injected_tags"], ["T-b"])
                quality_a = quality_config.QualityConfig.from_config(a)
                quality_b = quality_config.QualityConfig.from_config(b)
                self.assertEqual(quality_a.db_path, f"{a.root}/quality-a.sqlite")
                self.assertEqual(quality_b.db_path, f"{b.root}/quality-b.sqlite")
                self.assertEqual(quality_a.pipeline, ("rules",))
                self.assertEqual(
                    snapshot.default_store_paths(a),
                    (layout_a.qdrant_path, layout_a.mem0_qdrant_path),
                )
                self.assertEqual(
                    snapshot._embedder_identity(b)["dims"], layout_b.embedder_dims
                )

    def test_local_env_overrides_yaml_but_named_tenant_ignores_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            other = Path(tmp) / "tenant"
            home.mkdir()
            other.mkdir()
            (home / "agent-gateway.yaml").write_text(_yaml(str(home), tag="a"))
            (other / "agent-gateway.yaml").write_text(_yaml(str(other), tag="b"))
            env_qdrant = str(Path(tmp) / "env-qdrant")
            env = {
                "GATEWAY_HOME": str(home),
                "GATEWAY_CONFIG": str(home / "agent-gateway.yaml"),
                "QDRANT_PATH": env_qdrant,
                "GATEWAY_USER_ID": "local-user",
                "MODEL_PROXY_CLASSIFIER_MODEL": "env-local-clf",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                for key in CONFIG_KEYS:
                    if key not in env:
                        os.environ.pop(key, None)
                config_loader.reset_cache()
                local = TenantContext.default_local()
                self.assertEqual(config.qdrant_path(local), env_qdrant)
                self.assertEqual(
                    proxy_config.get_proxy_config(local).classifier_model,
                    "env-local-clf",
                )
                named = TenantContext("tenant-b", "user-b", str(other))
                self.assertEqual(config.qdrant_path(named), f"{named.root}/qdrant-b")
                self.assertEqual(
                    proxy_config.get_proxy_config(named).classifier_model, "clf-b"
                )
                self.assertEqual(
                    proxy_config.get_proxy_config(named).context_warn_tokens, 200
                )

    def test_reload_is_visible_on_next_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tenant"
            root.mkdir()
            cfg = root / "agent-gateway.yaml"
            cfg.write_text(_yaml(str(root), tag="a"))
            ctx = TenantContext("tenant-a", "user-a", str(root))
            self.assertEqual(config.qdrant_path(ctx), f"{root}/qdrant-a")
            self.assertEqual(MemoryTuning.from_config(ctx).heat_max, 2.0)
            config_loader.reset_cache()
            cfg.write_text(_yaml(str(root), tag="b"))
            self.assertEqual(config.qdrant_path(ctx), f"{root}/qdrant-b")
            self.assertEqual(MemoryTuning.from_config(ctx).heat_max, 4.0)
            self.assertEqual(
                proxy_config.get_proxy_config(ctx).classifier_model, "clf-b"
            )

    def test_embedder_instances_and_query_cache_are_layout_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a, b = self._contexts(tmp)
            layout_a = StorageLayout.from_config(a)
            layout_b = StorageLayout.from_config(b)
            layout_b = StorageLayout(
                qdrant_path=layout_b.qdrant_path,
                mem0_qdrant_path=layout_b.mem0_qdrant_path,
                model_tag=layout_b.model_tag,
                cold_collection=layout_b.cold_collection,
                embedder_model="test-model-b",
                embedder_spec=models.model_spec("test-model-b", 4),
                embedder_dims=4,
                fastembed_cache_dir=layout_b.fastembed_cache_dir,
            )
            layout_a = StorageLayout(
                qdrant_path=layout_a.qdrant_path,
                mem0_qdrant_path=layout_a.mem0_qdrant_path,
                model_tag=layout_a.model_tag,
                cold_collection=layout_a.cold_collection,
                embedder_model="test-model-a",
                embedder_spec=models.model_spec("test-model-a", 4),
                embedder_dims=4,
                fastembed_cache_dir=layout_a.fastembed_cache_dir,
            )
            saved_states = dict(embedder._states)
            saved_caches = dict(embedder._query_caches)
            embedder._states.clear()
            embedder._query_caches.clear()
            _FakeEmbedding.instances.clear()
            try:
                with (
                    mock.patch.object(embedder, "TextEmbedding", _FakeEmbedding),
                    mock.patch.object(
                        embedder, "_ensure_unload_thread", lambda _layout: None
                    ),
                ):
                    va = embedder.embed_texts(["a"], layout_a)
                    vb = embedder.embed_texts(["b"], layout_b)
                    self.assertEqual(len(va), 1)
                    self.assertEqual(len(vb), 1)
                    self.assertEqual(len(_FakeEmbedding.instances), 2)
                    self.assertEqual(
                        {item.model_name for item in _FakeEmbedding.instances},
                        {"test-model-a", "test-model-b"},
                    )
                    self.assertIsNotNone(embedder.embed_query("q", layout_a))
                    self.assertIsNotNone(embedder.embed_query("q", layout_b))
                    self.assertEqual(len(embedder._query_caches), 2)
            finally:
                embedder._states.clear()
                embedder._states.update(saved_states)
                embedder._query_caches.clear()
                embedder._query_caches.update(saved_caches)

    def test_usage_databases_and_rows_are_tenant_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a, b = self._contexts(tmp)
            for ctx in (a, b):
                usage_db.init_db(ctx)
                usage_db.init_tool_output_db(ctx)
            self.assertEqual(
                usage_constants.db_path(a), str(Path(a.root) / "token_usage.sqlite")
            )
            self.assertNotEqual(usage_constants.db_path(a), usage_constants.db_path(b))
            self.assertNotEqual(
                usage_constants.tool_output_db_path(a),
                usage_constants.tool_output_db_path(b),
            )
            for ctx in (a, b):
                usage_db.record_gateway_log(
                    "POST",
                    "/v1/messages",
                    10,
                    500,
                    "Boom",
                    "failed",
                    2,
                    context=ctx,
                )
                asyncio.run(
                    usage_record.record_usage(
                        {
                            "model": "m",
                            "messages": [{"role": "user", "content": "hello"}],
                        },
                        {
                            "model": "m",
                            "usage": {"input_tokens": 1, "output_tokens": 2},
                        },
                        200,
                        5,
                        context=ctx,
                    )
                )
                usage_record.record_tool_outputs(
                    [{"tool_name": "t", "output_text": "out"}],
                    api_usage_id=1,
                    model="m",
                    context=ctx,
                )
            for ctx in (a, b):
                with sqlite3.connect(usage_constants.db_path(ctx)) as conn:
                    usage_row = conn.execute(
                        "SELECT tenant_id, user_id FROM api_usage"
                    ).fetchone()
                    log_row = conn.execute(
                        "SELECT tenant_id, user_id FROM gateway_log"
                    ).fetchone()
                self.assertEqual(usage_row, (ctx.tenant_id, ctx.user_id))
                self.assertEqual(log_row, (ctx.tenant_id, ctx.user_id))
                with sqlite3.connect(usage_constants.tool_output_db_path(ctx)) as conn:
                    tool_row = conn.execute(
                        "SELECT tenant_id, user_id FROM tool_output_log"
                    ).fetchone()
                self.assertEqual(tool_row, (ctx.tenant_id, ctx.user_id))


if __name__ == "__main__":
    unittest.main()
