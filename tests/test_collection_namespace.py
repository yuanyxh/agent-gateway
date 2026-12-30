"""Shared Qdrant collection namespace derivation includes tenant and root."""

from __future__ import annotations


import unittest

from agent_gateway.core.settings import tenant_collection_namespace
from agent_gateway.core.tenant import TenantContext

SLASH_TMP = "/" + "tmp"


class CollectionNamespaceTest(unittest.TestCase):
    def test_namespace_differs_by_tenant_and_root(self) -> None:
        a1 = tenant_collection_namespace(
            TenantContext("tenant-a", "u", f"{SLASH_TMP}/root-1")
        )
        a2 = tenant_collection_namespace(
            TenantContext("tenant-a", "u", f"{SLASH_TMP}/root-2")
        )
        b1 = tenant_collection_namespace(
            TenantContext("tenant-b", "u", f"{SLASH_TMP}/root-1")
        )
        self.assertNotEqual(a1, a2)
        self.assertNotEqual(a1, b1)
        self.assertNotEqual(a2, b1)
        self.assertTrue(a1.startswith("t_tenant_a_"))
        self.assertLessEqual(len(a1), len("t_tenant_a_") + 8)
        self.assertEqual(
            a1,
            tenant_collection_namespace(
                TenantContext("tenant-a", "u", f"{SLASH_TMP}/root-1")
            ),
        )


if __name__ == "__main__":
    unittest.main()
