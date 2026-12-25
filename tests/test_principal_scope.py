"""Tests for Principal, ScopeRef and ScopeFilter contracts."""

from __future__ import annotations

import unittest

from agent_gateway.core.conventions import ERROR_NAMESPACES, is_registered_error
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
    tenant_scope_id,
    validate_scope_id,
)


class PrincipalContractTests(unittest.TestCase):
    def test_local_principal_has_tenant_public_and_personal_scopes(self) -> None:
        principal = Principal.local("local", "alice")
        self.assertEqual(principal.tenant_id, "local")
        self.assertEqual(principal.active_scope_id, principal.personal_scope)
        self.assertEqual(
            principal.readable_scope_ids,
            (
                tenant_scope_id("local"),
                personal_scope_id("local", "alice"),
            ),
        )
        self.assertTrue(principal.has_scope(principal.personal_scope))
        self.assertFalse(principal.has_scope("personal:bob"))

    def test_named_tenant_principal_includes_public_scope(self) -> None:
        principal = Principal.local("acme", "alice")
        self.assertIn(tenant_public_scope_id("acme"), principal.readable_scope_ids)
        self.assertTrue(principal.has_scope(principal.public_scope))

    def test_jwt_principal_requires_user_id(self) -> None:
        with self.assertRaises(ScopeError):
            Principal(tenant_id="acme", user_id="", mode="jwt")

    def test_scope_ids_reject_path_and_nul(self) -> None:
        for bad in ("", "a/b", "a\\b", "..", "a\x00b", "x" * 200, ".hidden"):
            with self.subTest(scope=bad):
                with self.assertRaises(ScopeError):
                    validate_scope_id(bad)

    def test_personal_scope_is_deterministic_for_unsafe_users(self) -> None:
        first = personal_scope_id("acme", "alice@example.com")
        second = personal_scope_id("acme", "alice@example.com")
        self.assertEqual(first, second)
        self.assertNotEqual(first, personal_scope_id("acme", "alice+other@example.com"))
        self.assertNotIn("@", first)

    def test_scope_ref_rejects_mismatched_or_invalid_ids(self) -> None:
        ref = ScopeRef.personal("local", "alice")
        self.assertEqual(ref.scope_id, personal_scope_id("local", "alice"))
        with self.assertRaises(ScopeError):
            ScopeRef(tenant_id="bad tenant", scope_id="personal:a", user_id="a")
        with self.assertRaises(ScopeError):
            ScopeRef(tenant_id="local", scope_id="../escape", user_id="a")

    def test_scope_filter_requires_readable_scope_and_active_member(self) -> None:
        scopes = (personal_scope_id("local", "alice"),)
        first = ScopeFilter(tenant_id="local", readable_scope_ids=scopes)
        self.assertEqual(first.active_scope_id, scopes[0])
        self.assertTrue(first.contains(scopes[0]))
        self.assertFalse(first.contains("personal:other"))
        qdrant = first.to_qdrant_filter()
        self.assertEqual(
            qdrant,
            {
                "must": [
                    {
                        "key": "scope_id",
                        "match": {"any": [scopes[0]]},
                    }
                ]
            },
        )
        with self.assertRaises(ScopeError):
            ScopeFilter(
                tenant_id="local",
                readable_scope_ids=scopes,
                active_scope_id="personal:other",
            )
        with self.assertRaises(ScopeError):
            ScopeFilter(tenant_id="local", readable_scope_ids=())
        with self.assertRaises(ScopeError):
            ScopeFilter(tenant_id="local", readable_scope_ids=scopes, mode="unknown")  # type: ignore[arg-type]

    def test_new_error_codes_are_registered(self) -> None:
        for code in (
            "invalid_token",
            "scope_invalid",
            "cross_scope_denied",
            "promotion_denied",
            "project_path_denied",
            "project_config_invalid",
        ):
            self.assertTrue(is_registered_error(code), code)
        self.assertIn("invalid_token", ERROR_NAMESPACES["auth"])


if __name__ == "__main__":
    unittest.main()
