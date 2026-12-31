"""Local DocumentStore and wiki Markdown persistence regressions."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    WikiPage,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.wiki import (
    ensure_wiki_dirs,
    parse_wiki_page,
    render_wiki_page,
    wiki_root,
)

TRACE_ID = "rt_20261231_172000_a1b2c3"
DIAG = Diagnostics(
    trace_id=TRACE_ID, request_id="req-1", reason_code="", negotiation=()
)
SCOPE = tenant_public_scope_id("local")
PRINCIPAL = Principal(tenant_id="local", user_id="u1", readable_scope_ids=(SCOPE,))
ACCESS = AccessPolicy(
    principal=PRINCIPAL,
    scope_filter=ScopeFilter(tenant_id="local", readable_scope_ids=(SCOPE,)),
    mode="personal",
    diagnostics=DIAG,
)


def _page(page_id: str = "page-1", *, title: str = "Example") -> WikiPage:
    evidence = Evidence(
        id="ev-1",
        excerpt="source excerpt",
        source_ref="sources/example.md",
        status="active",
        diagnostics=DIAG,
    )
    claim = Claim(
        id="claim-1",
        claim="Example claim",
        confidence=0.9,
        source="sources/example.md",
        updated="2026-12-31T00:00:00Z",
        status=ClaimStatus.ACTIVE,
        evidence=(evidence,),
        diagnostics=DIAG,
    )
    return WikiPage(
        id=page_id,
        path="sources/example.md",
        title=title,
        scope=ScopeRef(tenant_id="local", scope_id=SCOPE),
        owner="owner-1",
        acl=("local",),
        version=1,
        content_hash="",
        claims=(claim,),
        status="active",
        diagnostics=DIAG,
    )


class WikiDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_wiki_dirs(self.root / "wiki")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wiki_root_resolves_tenant_scope(self) -> None:
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir", return_value=str(self.root)
        ):
            self.assertEqual(wiki_root(None), (self.root / "wiki").resolve())
        self.assertTrue((self.root / "wiki" / "sources").is_dir())
        self.assertTrue((self.root / "wiki" / "memory").is_dir())

    def test_render_and_parse_roundtrip_preserves_claims(self) -> None:
        page = _page()
        text = render_wiki_page(page)
        self.assertIn("Example claim", text)
        self.assertIn("sources/example.md", text)
        restored = parse_wiki_page_text(text)
        self.assertEqual(restored.id, page.id)
        self.assertEqual(restored.title, page.title)
        self.assertEqual(len(restored.claims), 1)
        self.assertEqual(restored.claims[0].source, "sources/example.md")
        self.assertEqual(restored.claims[0].status, ClaimStatus.ACTIVE)
        self.assertEqual(
            restored.claims[0].evidence[0].source_ref, "sources/example.md"
        )

    def test_put_get_list_and_oversize_reject(self) -> None:
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir", return_value=str(self.root)
        ):
            store = LocalDocumentStore()
            result = store.put(_page(), access=ACCESS, diagnostics=DIAG)
            self.assertEqual(result.reason_code, "")
            self.assertTrue(result.ok)
            loaded = store.get("page-1", access=ACCESS, diagnostics=DIAG)
            self.assertEqual(loaded.title, "Example")
            hits = store.search("Example claim", access=ACCESS, diagnostics=DIAG)
            self.assertEqual(hits["total"], 1)
            oversize = store.put(
                _page("page-2", title="X" * 131073),
                access=ACCESS,
                diagnostics=DIAG,
            )
            self.assertEqual(oversize.reason_code, "budget_exceeded")
            self.assertEqual(oversize.trace_id, TRACE_ID)

    def test_cross_scope_path_is_rejected(self) -> None:
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir", return_value=str(self.root)
        ):
            store = LocalDocumentStore()
            result = store.put(
                replace(_page("page-escape"), path="../escape.md"),
                access=ACCESS,
                diagnostics=DIAG,
            )
            self.assertEqual(result.reason_code, "scope_invalid")
            self.assertEqual(result.trace_id, TRACE_ID)
            self.assertFalse((self.root.parent / "escape.md").exists())

    def test_corrupt_page_is_isolated_only_on_explicit_repair_or_write(self) -> None:
        with patch(
            "agent_gateway.services.storage.wiki.notes_dir", return_value=str(self.root)
        ):
            store = LocalDocumentStore()
            store.put(_page(), access=ACCESS, diagnostics=DIAG)
            page_file = self.root / "wiki" / "sources" / "example.md"
            page_file.write_text("not-valid-frontmatter", encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_wiki_page(page_file)
            self.assertEqual(
                page_file.read_text(encoding="utf-8"), "not-valid-frontmatter"
            )
            self.assertEqual(list((self.root / "wiki").rglob("*.corrupt-*")), [])
            store.put(_page("page-2"), access=ACCESS, diagnostics=DIAG)
            self.assertTrue(list((self.root / "wiki").rglob("*.corrupt-*")))


def parse_wiki_page_text(text: str) -> WikiPage:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "page.md"
        path.write_text(text, encoding="utf-8")
        return parse_wiki_page(path)


if __name__ == "__main__":
    unittest.main()
