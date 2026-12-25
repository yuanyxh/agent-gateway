"""Scope hierarchy, scope modes and ScopeFilter tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    personal_scope_id,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import (
    active_scope_id,
    bind_identity,
    current_scope_filter,
    readable_scopes,
    resolve_scope,
    scope_filter_for,
    scope_visible,
)
from agent_gateway.services.memory import store


class ScopeResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "graph.sqlite")
        self.principal = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(
                "personal:acme:alice",
                "tenant_public:acme",
                "department:eng",
                "tenant:acme",
            ),
            active_scope_id="personal:acme:alice",
            mode="jwt",
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO scopes (scope_id, tenant_id, scope_type, parent_scope_id, "
                "owner_user_id, name, created_at, updated_at) "
                "VALUES ('department:eng', 'acme', 'department', 'tenant:acme', '', 'eng', '', '')"
            )
            connection.execute(
                "INSERT INTO scopes (scope_id, tenant_id, scope_type, parent_scope_id, "
                "owner_user_id, name, created_at, updated_at) "
                "VALUES ('project:alpha', 'acme', 'project', 'department:eng', '', 'alpha', '', '')"
            )
            connection.commit()

    def test_hierarchy_and_personal_scope_creation(self) -> None:
        with store.connect(self.db) as connection:
            readable = readable_scopes(self.principal, connection)
            self.assertIn(personal_scope_id("acme", "alice"), readable)
            self.assertIn("department:eng", readable)
            self.assertIn("project:alpha", readable)
            self.assertNotIn("project:beta", readable)
            personal = resolve_scope(self.principal, None, connection)
            self.assertEqual(personal.scope_id, "personal:acme:alice")
            child = resolve_scope(self.principal, "project:alpha", connection)
            self.assertEqual(child.scope_id, "project:alpha")

    def test_unknown_or_foreign_scope_is_rejected(self) -> None:
        foreign = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=("personal:acme:alice",),
            active_scope_id="personal:acme:alice",
            mode="jwt",
        )
        with store.connect(self.db) as connection:
            with self.assertRaises(ScopeError):
                resolve_scope(foreign, "tenant:beta", connection)
            with self.assertRaises(ScopeError):
                resolve_scope(foreign, "project:beta", connection)

    def test_three_scope_modes(self) -> None:
        with store.connect(self.db) as connection:
            personal = scope_filter_for(self.principal, "personal", connection)
            self.assertEqual(personal.readable_scope_ids, ("personal:acme:alice",))
            authorized = scope_filter_for(self.principal, "authorized", connection)
            self.assertIn("project:alpha", authorized.readable_scope_ids)
            self.assertEqual(authorized.mode, "authorized")
            global_filter = scope_filter_for(self.principal, "global", connection)
            self.assertEqual(
                global_filter.readable_scope_ids, (tenant_public_scope_id("acme"),)
            )

    def test_global_requires_public_authorization(self) -> None:
        personal_only = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=("personal:acme:alice",),
            active_scope_id="personal:acme:alice",
            mode="jwt",
        )
        with store.connect(self.db) as connection:
            with self.assertRaises(ScopeError):
                scope_filter_for(personal_only, "global", connection)
        with self.assertRaises(ScopeError):
            scope_filter_for(self.principal, "unknown", None)

    def test_missing_active_scope_does_not_silently_fall_back(self) -> None:
        principal = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=("personal:acme:alice",),
            active_scope_id="personal:acme:alice",
            mode="jwt",
        )
        with store.connect(self.db) as connection:
            with self.assertRaises(ScopeError):
                resolve_scope(principal, "project:beta", connection)
            with self.assertRaises(ScopeError):
                resolve_scope(principal, "personal:acme:bob", connection)

    def test_bound_filter_and_active_scope(self) -> None:
        bound = ScopeFilter(
            tenant_id="acme",
            readable_scope_ids=("personal:acme:alice",),
            active_scope_id="personal:acme:alice",
            mode="personal",
        )
        with bind_identity(self.principal, None, bound):
            self.assertIs(current_scope_filter(), bound)
            self.assertEqual(active_scope_id(None, None), "personal:acme:alice")
        self.assertIsNone(current_scope_filter())
        self.assertTrue(scope_visible("personal:acme:alice", bound))
        self.assertFalse(scope_visible("personal:acme:bob", bound))
        self.assertTrue(scope_visible("", bound, legacy_user_id="a", owner_user_id="a"))


if __name__ == "__main__":
    unittest.main()
