"""Read/write scope permission model, JWT claim defaults and access helpers."""

from __future__ import annotations

import tempfile
import unittest
from typing import Any

from agent_gateway.core import auth
from agent_gateway.core.access import is_admin, require_admin, require_scope_write
from agent_gateway.core.auth import AuthConfig, AuthError
from agent_gateway.core.conventions import ERROR_SCOPE_FORBIDDEN, error_http_status
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    personal_scope_id,
    tenant_scope_id,
)
from agent_gateway.core.scope import metadata_writable, scope_filter_for
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.protocol import principal_from_dict


class ScopeWritePermissionsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext("tenant-a", "user-a", tmp.name)
        self.shared = tenant_scope_id("tenant-a")
        self.personal = personal_scope_id("tenant-a", "user-a")
        self.config = AuthConfig(mode="jwt")

    def _principal(
        self,
        scopes: tuple[str, ...] | None = None,
        writable: tuple[str, ...] | None = None,
        roles: tuple[str, ...] = (),
    ) -> Principal:
        scopes = scopes or (self.shared, self.personal)
        kwargs: dict[str, Any] = {"roles": roles}
        if writable is not None:
            kwargs["writable_scope_ids"] = writable
        return Principal(
            tenant_id="tenant-a",
            user_id="user-a",
            readable_scope_ids=scopes,
            mode="jwt",
            **kwargs,
        )

    def test_principal_default_and_explicit_empty_writable(self) -> None:
        defaulted = self._principal()
        self.assertEqual(defaulted.writable_scope_ids, (self.personal,))
        read_only = self._principal(writable=())
        self.assertEqual(read_only.writable_scope_ids, ())
        self.assertFalse(read_only.can_write(self.personal))
        local = Principal.local("tenant-a", "user-a")
        self.assertEqual(local.writable_scope_ids, local.readable_scope_ids)

    def test_readonly_principal_scope_filters_stay_readonly(self) -> None:
        public = "tenant_public:tenant-a"
        scopes = (self.shared, self.personal, public)
        read_only = self._principal(scopes=scopes, writable=())
        for mode in ("personal", "authorized", "global"):
            filt = scope_filter_for(read_only, mode)
            self.assertEqual(filt.writable_scope_ids, (), mode)
            self.assertFalse(filt.can_write(filt.active_scope_id), mode)
        writable = self._principal(scopes=scopes)
        self.assertFalse(
            scope_filter_for(writable, "authorized").can_write(self.shared)
        )
        self.assertTrue(scope_filter_for(writable, "personal").can_write(self.personal))

    def test_scope_filter_default_and_explicit_empty_writable(self) -> None:
        legacy_default = ScopeFilter("tenant-a", (self.shared,))
        self.assertEqual(legacy_default.writable_scope_ids, (self.shared,))
        explicit_empty = ScopeFilter("tenant-a", (self.shared,), writable_scope_ids=())
        self.assertEqual(explicit_empty.writable_scope_ids, ())
        self.assertFalse(explicit_empty.can_write(self.shared))

    def test_ipc_principal_missing_vs_explicit_writable(self) -> None:
        payload = {
            "tenant_id": "tenant-a",
            "user_id": "user-a",
            "readable_scope_ids": [self.shared, self.personal],
            "mode": "jwt",
        }
        defaulted = principal_from_dict(payload)
        self.assertEqual(defaulted.writable_scope_ids, (self.personal,))
        explicit = principal_from_dict({**payload, "writable_scope_ids": []})
        self.assertEqual(explicit.writable_scope_ids, ())
        local_payload = {
            "tenant_id": "tenant-a",
            "user_id": "user-a",
            "readable_scope_ids": [self.shared, self.personal],
            "mode": "local",
        }
        local = principal_from_dict(local_payload)
        self.assertEqual(local.writable_scope_ids, (self.shared, self.personal))

    def test_is_admin_none_fails_closed(self) -> None:
        self.assertFalse(is_admin(None))
        with self.assertRaises(ScopeError):
            require_admin(
                Principal(
                    tenant_id="tenant-a",
                    user_id="u",
                    readable_scope_ids=(self.shared,),
                    mode="jwt",
                )
            )

    def test_jwt_default_writable_is_personal_only(self) -> None:
        claims = {
            "tenant_id": "tenant-a",
            "sub": "user-a",
            "scope_ids": [self.shared, self.personal],
        }
        principal = auth._principal_from_claims(claims, self.config, self.ctx)
        self.assertEqual(principal.readable_scope_ids, (self.shared, self.personal))
        self.assertEqual(principal.writable_scope_ids, (self.personal,))
        self.assertFalse(principal.can_write(self.shared))
        self.assertTrue(principal.can_write(self.personal))
        with self.assertRaises(AuthError):
            auth._principal_from_claims(
                {
                    "tenant_id": "tenant-a",
                    "sub": "user-a",
                    "scope_ids": [self.shared],
                },
                self.config,
                self.ctx,
            )

    def test_jwt_explicit_empty_writable_claim_is_readonly(self) -> None:
        principal = auth._principal_from_claims(
            {
                "tenant_id": "tenant-a",
                "sub": "user-a",
                "scope_ids": [self.shared, self.personal],
                "writable_scope_ids": [],
            },
            self.config,
            self.ctx,
        )
        self.assertEqual(principal.readable_scope_ids, (self.shared, self.personal))
        self.assertEqual(principal.writable_scope_ids, ())

    def test_jwt_null_writable_claim_is_readonly(self) -> None:
        principal = auth._principal_from_claims(
            {
                "tenant_id": "tenant-a",
                "sub": "user-a",
                "scope_ids": [self.shared, self.personal],
                "writable_scope_ids": None,
            },
            self.config,
            self.ctx,
        )
        self.assertEqual(principal.writable_scope_ids, ())

    def test_explicit_writable_claim_validated(self) -> None:
        base = {
            "tenant_id": "tenant-a",
            "sub": "user-a",
            "scope_ids": [self.shared, self.personal],
        }
        ok = auth._principal_from_claims(
            {**base, "writable_scope_ids": [self.shared]}, self.config, self.ctx
        )
        self.assertEqual(ok.writable_scope_ids, (self.shared,))
        with self.assertRaises(AuthError):
            auth._principal_from_claims(
                {**base, "writable_scope_ids": ["tenant:tenant-b"]},
                self.config,
                self.ctx,
            )
        with self.assertRaises(AuthError):
            auth._principal_from_claims(
                {
                    **base,
                    "writable_scope_ids": [personal_scope_id("tenant-a", "user-b")],
                },
                self.config,
                self.ctx,
            )

    def test_principal_and_filter_validate_writable_subset(self) -> None:
        with self.assertRaises(ScopeError):
            self._principal(writable=("tenant:tenant-b",))
        with self.assertRaises(ScopeError):
            self._principal(writable=(personal_scope_id("tenant-a", "user-b"),))
        with self.assertRaises(ScopeError):
            ScopeFilter(
                "tenant-a",
                (self.shared,),
                self.shared,
                writable_scope_ids=(self.personal,),
            )
        with self.assertRaises(ScopeError):
            ScopeFilter("tenant-a", (self.shared,), self.personal)

    def test_scope_filter_modes_respect_write_grants(self) -> None:
        principal = self._principal(writable=(self.personal,))
        authorized = scope_filter_for(principal, "authorized")
        self.assertTrue(authorized.can_read(self.shared))
        self.assertFalse(authorized.can_write(self.shared))
        self.assertTrue(authorized.can_write(self.personal))
        personal = scope_filter_for(principal, "personal")
        self.assertEqual(personal.readable_scope_ids, (self.personal,))
        self.assertEqual(personal.writable_scope_ids, (self.personal,))
        writer = self._principal(writable=(self.shared, self.personal))
        self.assertTrue(scope_filter_for(writer, "authorized").can_write(self.shared))
        self.assertEqual(
            scope_filter_for(writer, "personal").writable_scope_ids, (self.personal,)
        )

    def test_metadata_writable_checks_owner_scope(self) -> None:
        filt = ScopeFilter(
            "tenant-a",
            (self.shared, self.personal),
            self.personal,
            writable_scope_ids=(self.personal,),
        )
        self.assertFalse(metadata_writable({"owner_scope_id": self.shared}, filt))
        self.assertTrue(metadata_writable({"owner_scope_id": self.personal}, filt))
        self.assertTrue(metadata_writable({}, filt))
        read_only_shared = ScopeFilter(
            "tenant-a",
            (self.shared, self.personal),
            self.shared,
            writable_scope_ids=(self.personal,),
        )
        self.assertFalse(metadata_writable({}, read_only_shared))
        self.assertTrue(
            metadata_writable({"owner_scope_id": self.personal}, read_only_shared)
        )

    def test_local_matches_read_write_and_access_helpers(self) -> None:
        local = Principal.local("tenant-a", "user-a")
        self.assertEqual(local.writable_scope_ids, local.readable_scope_ids)
        self.assertTrue(is_admin(local))
        self.assertTrue(is_admin(self._principal(roles=("admin",))))
        plain = self._principal()
        self.assertFalse(is_admin(plain))
        with self.assertRaises(ScopeError) as denied:
            require_admin(plain)
        self.assertEqual(denied.exception.code, "unauthorized")
        require_admin(local)
        filt = ScopeFilter(
            "tenant-a",
            (self.shared, self.personal),
            self.personal,
            writable_scope_ids=(self.personal,),
        )
        require_scope_write(filt, self.personal)
        with self.assertRaises(ScopeError) as forbidden:
            require_scope_write(filt, self.shared)
        self.assertEqual(forbidden.exception.code, ERROR_SCOPE_FORBIDDEN)
        self.assertEqual(error_http_status(ERROR_SCOPE_FORBIDDEN), 403)


if __name__ == "__main__":
    unittest.main()
