"""Stage 4 multi-tenant and multi-user authorization matrix tests."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_gateway.core import config_loader
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
    tenant_scope_id,
)
from agent_gateway.core.project_registry import (
    ProjectPathDenied,
    register_project,
    resolve_project_path,
)
from agent_gateway.core.scope import bind_identity, scope_filter_for
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.llm import client
from agent_gateway.services.memory import hot, store
from agent_gateway.services.proxy import proxy_state


class MultitenantScopeMatrixTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db = str(self.base / "memory_graph.sqlite")
        self.tenants = {
            "acme": ("alice", "bob"),
            "globex": ("carol", "dave"),
        }
        self.ctxs = {
            tenant: TenantContext(tenant, users[0], str(self.base / tenant))
            for tenant, users in self.tenants.items()
        }
        for root in (Path(c.root) for c in self.ctxs.values()):
            root.mkdir()
        self.department = "department:acme:eng"
        self.globex_department = "department:globex:ops"
        self._seed()

    def _seed(self) -> None:
        scopes: list[tuple[str, str]] = []
        scope_rows: list[tuple[str, str, str, str, str]] = []
        for tenant, users in self.tenants.items():
            tenant_scope = tenant_scope_id(tenant)
            scope_rows.append((tenant_scope, tenant, "tenant", "", ""))
            scope_rows.append(
                (tenant_public_scope_id(tenant), tenant, "public", tenant_scope, "")
            )
            for user in users:
                personal = ScopeRef.personal(tenant, user).scope_id
                scopes.append((f"{tenant}-{user}", personal))
                scope_rows.append((personal, tenant, "personal", tenant_scope, user))
            scopes.append((f"{tenant}-public", tenant_public_scope_id(tenant)))
            scopes.append((f"{tenant}-tenant", tenant_scope))
            department = self.department if tenant == "acme" else self.globex_department
            scopes.append((f"{tenant}-dept", department))
            scope_rows.append((department, tenant, "department", tenant_scope, ""))
        with store.connect(self.db) as connection:
            for scope_id, tenant, scope_type, parent, owner in scope_rows:
                connection.execute(
                    "INSERT OR IGNORE INTO scopes (scope_id, tenant_id, scope_type, "
                    "parent_scope_id, owner_user_id, name, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, '2026-01-01', '2026-01-01')",
                    (scope_id, tenant, scope_type, parent, owner, scope_id),
                )
            for node_id, scope_id in scopes:
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, type, status, "
                    "content_hash, title, source_file, created_at, updated_at, "
                    "metadata, owner_scope_id, visibility_scope_id) "
                    "VALUES (?, 'hot','','active',?,?,'','2026-01-01','2026-01-01',"
                    "?,?,?)",
                    (
                        node_id,
                        node_id,
                        node_id,
                        f'{{"fact": "{node_id} secret"}}',
                        scope_id,
                        scope_id,
                    ),
                )

    def _principal(self, tenant: str, user: str, scopes: tuple[str, ...]) -> Principal:
        return Principal(
            tenant_id=tenant,
            user_id=user,
            readable_scope_ids=scopes,
            active_scope_id=scopes[0],
            mode="jwt",
        )

    def _visible(
        self, tenant: str, user: str, mode: str, extra: tuple[str, ...] = ()
    ) -> set[str]:
        personal = ScopeRef.personal(tenant, user).scope_id
        principal = self._principal(tenant, user, (personal, *extra))
        with sqlite3.connect(self.db) as connection:
            filt = scope_filter_for(principal, mode, connection)
        return {
            node["node_id"]
            for node in store.list_nodes(db_path=self.db, scope_filter=filt)
        }

    def test_two_tenants_two_users_read_isolation(self) -> None:
        acme_extra = (
            tenant_public_scope_id("acme"),
            self.department,
            tenant_scope_id("acme"),
        )
        self.assertEqual(self._visible("acme", "alice", "personal"), {"acme-alice"})
        self.assertEqual(
            self._visible("acme", "alice", "authorized", acme_extra),
            {"acme-alice", "acme-public", "acme-dept", "acme-tenant"},
        )
        bob_extra = (
            tenant_public_scope_id("acme"),
            self.department,
            tenant_scope_id("acme"),
        )
        self.assertEqual(
            self._visible("acme", "bob", "authorized", bob_extra),
            {"acme-bob", "acme-public", "acme-dept", "acme-tenant"},
        )
        self.assertNotIn(
            "globex-carol", self._visible("acme", "alice", "authorized", acme_extra)
        )
        self.assertEqual(
            self._visible(
                "globex", "carol", "global", (tenant_public_scope_id("globex"),)
            ),
            {"globex-public"},
        )

    def test_cross_tenant_scope_and_filter_rejected(self) -> None:
        acme = self._principal(
            "acme", "alice", (ScopeRef.personal("acme", "alice").scope_id,)
        )
        with self.assertRaises(ScopeError):
            scope_filter_for(acme, "global", None)
        with self.assertRaises(ScopeError):
            ScopeFilter(
                "acme",
                (tenant_public_scope_id("globex"),),
            )
        with self.assertRaises(ScopeError):
            ScopeRef("acme", tenant_public_scope_id("globex"))

    def test_bound_writes_and_supersede_do_not_cross_user(self) -> None:
        alice = ScopeRef.personal("acme", "alice")
        bob = ScopeRef.personal("acme", "bob")
        fa = ScopeFilter("acme", (alice.scope_id,), alice.scope_id)
        fb = ScopeFilter("acme", (bob.scope_id,), bob.scope_id)
        with bind_identity(
            self._principal("acme", "alice", (alice.scope_id,)), alice, fa
        ):
            meta = hot._build_metadata(
                {"content": "alice write"}, "2026-12-25T00:00:00"
            )
        self.assertEqual(meta["owner_scope_id"], alice.scope_id)
        with bind_identity(self._principal("acme", "bob", (bob.scope_id,)), bob, fb):
            meta_b = hot._build_metadata(
                {"content": "bob write"}, "2026-12-25T00:00:00"
            )
        self.assertEqual(meta_b["owner_scope_id"], bob.scope_id)
        with bind_identity(
            self._principal("acme", "alice", (alice.scope_id,)), alice, fa
        ):
            hot._supersede_older("acme-bob", "acme-alice", db_path=self.db)
        node = store.get_node("acme-bob", db_path=self.db, scope_filter=fa)
        self.assertIsNone(node)
        node = store.get_node("acme-bob", db_path=self.db, scope_filter=fb)
        self.assertIsNotNone(node)
        assert node is not None
        self.assertEqual(node["status"], "active")

    def test_same_name_entities_and_self_are_isolated(self) -> None:
        with store.connect(self.db) as connection:
            for scope_id, entity_id in (
                ("acme-alice", "ent-a"),
                ("acme-bob", "ent-b"),
                ("globex-carol", "ent-c"),
            ):
                connection.execute(
                    "INSERT INTO entities (entity_id, name, type, aliases, "
                    "metadata, created_at, updated_at, scope_id) "
                    "VALUES (?, '同名实体', 'person', '[]', '{}', '2026-01-01', "
                    "'2026-01-01', ?)",
                    (entity_id, scope_id),
                )
            rows = connection.execute(
                "SELECT scope_id, name FROM entities WHERE name='同名实体' ORDER BY scope_id"
            ).fetchall()
        self.assertEqual(
            [(row[0], row[1]) for row in rows],
            [
                ("acme-alice", "同名实体"),
                ("acme-bob", "同名实体"),
                ("globex-carol", "同名实体"),
            ],
        )

    def test_project_registry_and_proxy_profile_isolation(self) -> None:
        project = self.base / "project"
        (project / ".agent-gateway").mkdir(parents=True)
        (project / ".agent-gateway" / "config.json").write_text(
            '{"version":2,"ownership":{"tenant":"acme"},"llm":{"providerProfile":"corp"}}',
            encoding="utf-8",
        )
        acme, globex = self.ctxs["acme"], self.ctxs["globex"]
        register_project(acme, "shared-name", str(project))
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(globex, "shared-name")
        with self.assertRaises(ProjectPathDenied):
            resolve_project_path(globex, str(project))
        request = SimpleNamespace(headers={"X-Gateway-Project-Root": str(project)})
        self.assertEqual(proxy_state._request_profile(request, acme), "corp")  # type: ignore[arg-type]
        with self.assertRaises(ProjectPathDenied):
            proxy_state._request_profile(request, globex)  # type: ignore[arg-type]

    def test_llm_profiles_resolve_per_tenant_and_project(self) -> None:
        for tenant, profile_model in (
            ("acme", "acme-model"),
            ("globex", "globex-model"),
        ):
            Path(self.ctxs[tenant].root, "agent-gateway.yaml").write_text(
                "llm:\n"
                "  baseURL: https://legacy.example/v1\n"
                "  model: legacy\n"
                "  apiKey: legacy-key\n"
                "  profiles:\n"
                "    corp:\n"
                f"      baseURL: https://{tenant}.example/v1\n"
                f"      model: {profile_model}\n"
                "      apiKey: key\n",
                encoding="utf-8",
            )
        config_loader.reset_cache()
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            bind_tenant_context(self.ctxs["acme"]),
        ):
            acme_target = client.resolve_llm_target(self.ctxs["acme"], "corp")
        with bind_tenant_context(self.ctxs["globex"]):
            globex_target = client.resolve_llm_target(self.ctxs["globex"], "corp")
        self.assertEqual(acme_target.model, "acme-model")
        self.assertEqual(globex_target.model, "globex-model")
        self.assertNotEqual(acme_target.endpoint, globex_target.endpoint)


if __name__ == "__main__":
    unittest.main()
