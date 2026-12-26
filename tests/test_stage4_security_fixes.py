"""Regression tests for stage 4 review findings."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from agent_gateway.core import config, config_loader
from agent_gateway.core.auth import AuthConfigError
from agent_gateway.core.principal import ScopeFilter, ScopeRef
from agent_gateway.core.project_registry import (
    ProjectPathDenied,
    register_project,
    resolve_project_path,
)
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import lifecycle, snapshot, store
from agent_gateway.services.proxy import proxy_config, token_proxy


class Stage4SecurityFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "tenant"
        self.root.mkdir()
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / ".agent-gateway").mkdir()
        (self.project / ".agent-gateway" / "config.json").write_text(
            '{"version": 2, "ownership": {"tenant": "acme"}}', encoding="utf-8"
        )
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.ctx = TenantContext("acme", "alice", str(self.root))
        config_loader.reset_cache()
        self.addCleanup(config_loader.reset_cache)

    def test_registered_root_replaced_by_symlink_denied(self) -> None:
        register_project(self.ctx, "p", str(self.project))
        moved = self.base / "moved"
        os.rename(self.project, moved)
        (self.base / "project").symlink_to(self.outside, target_is_directory=True)
        for selector in ("p", str(self.base / "project")):
            with self.assertRaises(ProjectPathDenied) as denied:
                resolve_project_path(self.ctx, selector)
            if selector == "p":
                self.assertEqual(denied.exception.reason, "path_escape")
            else:
                self.assertIn(
                    denied.exception.reason, ("path_escape", "path_not_registered")
                )

    def test_yaml_config_entry_shadowing_and_delete(self) -> None:
        new_root = self.base / "new"
        new_root.mkdir()
        (new_root / ".agent-gateway").mkdir()
        (new_root / ".agent-gateway" / "config.json").write_text(
            '{"version": 2, "ownership": {"tenant": "acme"}}', encoding="utf-8"
        )
        (self.root / "agent-gateway.yaml").write_text(
            f'projects:\n  - project_id: p\n    root: "{self.project}"\n',
            encoding="utf-8",
        )
        config_loader.reset_cache()
        register_project(self.ctx, "p", str(new_root))
        self.assertEqual(
            resolve_project_path(self.ctx, "p").root, os.path.realpath(new_root)
        )
        (self.root / "agent-gateway.yaml").write_text(
            "projects: []\n", encoding="utf-8"
        )
        config_loader.reset_cache()
        self.assertEqual(
            resolve_project_path(self.ctx, "p").root, os.path.realpath(new_root)
        )

    def test_yaml_provider_aliases_preserved(self) -> None:
        (self.root / "agent-gateway.yaml").write_text(
            "server:\n  proxy:\n    providers:\n"
            "      - name: corp\n        url: https://corp.example\n"
            "        models: [m-corp]\n"
            "        aliases:\n          corp/m-corp: m-corp\n"
            "      - name: default\n        url: https://default.example\n"
            "        models: [m-default]\n",
            encoding="utf-8",
        )
        config_loader.reset_cache()
        providers = proxy_config._load_providers(config.proxy_providers_text(self.ctx))
        self.assertEqual(providers[0].get("aliases"), {"corp/m-corp": "m-corp"})
        from types import SimpleNamespace
        from typing import Any, cast

        cfg = cast(Any, SimpleNamespace(providers=providers, upstream_url=""))
        selected, model, reason = proxy_config._match_provider("corp/m-corp", cfg)
        self.assertEqual(
            (selected["name"], model, reason), ("corp", "m-corp", "alias_match")
        )

    def test_invalid_proxy_auth_mode_fails_closed(self) -> None:
        (self.root / "agent-gateway.yaml").write_text(
            "server:\n  auth:\n    mode: jwt-typo\n", encoding="utf-8"
        )
        config_loader.reset_cache()
        with self.assertRaises(AuthConfigError):
            token_proxy._auth_mode(self.ctx)

    def test_snapshot_mixed_scope_payload_rejected(self) -> None:
        payload = {
            "scope_id": "personal:acme:bob",
            "owner_scope_id": "personal:acme:bob",
            "visibility_scope_id": "personal:acme:alice",
        }
        self.assertFalse(
            snapshot._payload_scope_visible(payload, {"personal:acme:alice"})
        )

    def test_purge_expired_respects_personal_scope(self) -> None:
        db = str(self.base / "graph.sqlite")
        alice = ScopeRef.personal("acme", "alice")
        bob = ScopeRef.personal("acme", "bob")
        past = (datetime.now() - timedelta(days=10)).isoformat()
        with store.connect(db) as connection:
            for node_id, scope in (("a1", alice), ("b1", bob)):
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, type, status, "
                    "content_hash, title, source_file, created_at, updated_at, "
                    "metadata, owner_scope_id, visibility_scope_id) "
                    "VALUES (?, 'hot','','active',?,?,'','2026-01-01','2026-01-01',"
                    "'{}',?,?)",
                    (node_id, node_id, node_id, scope.scope_id, scope.scope_id),
                )
            connection.execute(
                "INSERT INTO memory_activation (node_id, tier, strength, "
                "activation_count, last_activated_at, purge_after) "
                "VALUES ('a1','archive',1,1,?,?)",
                (past, past),
            )
            connection.execute(
                "INSERT INTO memory_activation (node_id, tier, strength, "
                "activation_count, last_activated_at, purge_after) "
                "VALUES ('b1','archive',1,1,?,?)",
                (past, past),
            )
        filt = ScopeFilter("acme", (alice.scope_id,), alice.scope_id)
        with mock.patch(
            "agent_gateway.services.memory.lifecycle.StorageLayout.from_config"
        ) as layout:
            layout.return_value.cold_collection = "cold"
            result = lifecycle.purge_expired(
                db_path=db, dry_run=True, scope_filter=filt, context=self.ctx
            )
        self.assertEqual(result["eligible"], 1)
        with store.connect(db) as connection:
            rows = connection.execute(
                "SELECT node_id FROM memory_activation ORDER BY node_id"
            ).fetchall()
        self.assertEqual([row[0] for row in rows], ["a1", "b1"])


if __name__ == "__main__":
    unittest.main()
