"""Compiled claims cache and the four wiki tool handlers."""

from __future__ import annotations

import json
import tempfile
import unittest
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
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.wiki_tools import (
    compile_claims,
    wiki_apply,
    wiki_dir,
    wiki_get,
    wiki_lint,
    wiki_search,
)

TRACE_ID = "rt_20261231_180000_a1b2c3"
DIAG = Diagnostics(
    trace_id=TRACE_ID, request_id="req-t3", reason_code="", negotiation=()
)
SCOPE = tenant_public_scope_id("local")
PRINCIPAL_TENANT = "local"


def _page(
    page_id: str,
    *,
    title: str = "Example",
    claim_text: str = "Example claim",
    source: str = "sources/example.md",
    confidence: float = 0.9,
    updated: str = "2026-12-31T00:00:00.000Z",
    status: ClaimStatus = ClaimStatus.ACTIVE,
    evidence: bool = True,
    path: str = "",
    claim_id: str = "",
) -> WikiPage:
    rel = path or f"sources/{page_id}.md"
    ev = (
        (
            Evidence(
                id=f"ev-{page_id}",
                excerpt=claim_text,
                source_ref=source,
                status=status.value,
                diagnostics=DIAG,
            ),
        )
        if evidence
        else ()
    )
    claim = Claim(
        id=claim_id or f"claim-{page_id}",
        claim=claim_text,
        confidence=confidence,
        source=source,
        updated=updated,
        status=status,
        evidence=ev,
        diagnostics=DIAG,
    )
    return WikiPage(
        id=page_id,
        path=rel,
        title=title,
        scope=ScopeRef(tenant_id=PRINCIPAL_TENANT, scope_id=SCOPE),
        owner="owner-1",
        acl=("local",),
        version=1,
        content_hash="",
        claims=(claim,),
        status="active",
        diagnostics=DIAG,
    )


def _write(root: Path, page: WikiPage) -> Path:
    target = root / "wiki" / page.path
    target.parent.mkdir(parents=True, exist_ok=True)
    from agent_gateway.services.storage.wiki import render_wiki_page

    target.write_text(render_wiki_page(page), encoding="utf-8")
    return target


class WikiToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_compile_claims_cursor_and_tenant_cache(self) -> None:
        for index in range(35):
            _write(self.root, _page(f"page-{index:02d}"))
        wiki_root = wiki_dir()
        first = compile_claims(wiki_root, batch_size=32)
        self.assertEqual(first.next_cursor, "32")
        self.assertTrue(first.truncated)
        cache = self.root / ".wiki-cache" / "claims.jsonl"
        self.assertEqual(Path(first.cache_path), cache.resolve())
        self.assertEqual(len(cache.read_text(encoding="utf-8").splitlines()), 32)
        second = compile_claims(wiki_root, cursor=first.next_cursor, batch_size=32)
        self.assertEqual(second.next_cursor, "")
        self.assertFalse(second.truncated)
        self.assertEqual(second.pages, 35)
        self.assertEqual(second.claims, 35)
        self.assertEqual(len(cache.read_text(encoding="utf-8").splitlines()), 35)
        records = [
            json.loads(line) for line in cache.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len({row["page_id"] for row in records}), 35)
        with tempfile.TemporaryDirectory() as other:
            with patch.object(wiki_layout, "notes_dir", return_value=other):
                other_result = compile_claims(wiki_dir(), batch_size=32)
                self.assertEqual(other_result.claims, 0)
                self.assertNotEqual(Path(other_result.cache_path), cache)

    def test_wiki_search_hybrid_and_scope_check(self) -> None:
        _write(
            self.root,
            _page(
                "fresh",
                title="Release checklist",
                claim_text="Release checklist verified before tagging",
                confidence=0.95,
                updated="2026-12-30T00:00:00.000Z",
            ),
        )
        _write(
            self.root,
            _page(
                "old",
                title="Old release note",
                claim_text="Release checklist was skipped last year",
                confidence=0.2,
                updated="2020-01-01T00:00:00.000Z",
            ),
        )
        _write(
            self.root,
            _page(
                "stale",
                title="Stale claim",
                claim_text="Release checklist fabricated",
                source="",
                confidence=0.99,
                status=ClaimStatus.STALE,
                evidence=False,
            ),
        )
        results = wiki_search(
            "Release checklist", scope=ScopeRef("local", SCOPE), trace_id=TRACE_ID
        )
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].items[0].scope.scope_id, SCOPE)
        self.assertEqual(results[0].items[0].id, "claim-fresh")
        with self.assertRaises(Exception) as raised:
            wiki_search(
                "Release",
                scope=ScopeRef("other-tenant", "other-scope"),
                trace_id=TRACE_ID,
            )
        self.assertEqual(getattr(raised.exception, "reason_code", ""), "scope_invalid")
        self.assertEqual(getattr(raised.exception, "trace_id", ""), TRACE_ID)

    def test_wiki_get_by_id_and_path_escape(self) -> None:
        _write(self.root, _page("page-get", title="Get me"))
        by_id = wiki_get("page-get")
        self.assertEqual(by_id.title, "Get me")
        by_path = wiki_get("sources/page-get.md")
        self.assertEqual(by_path.id, "page-get")
        with self.assertRaises(Exception) as raised:
            wiki_get("../escape.md", trace_id=TRACE_ID)
        self.assertEqual(getattr(raised.exception, "reason_code", ""), "scope_invalid")
        self.assertEqual(getattr(raised.exception, "trace_id", ""), TRACE_ID)

    def test_wiki_apply_metadata_only_preserves_version_and_body(self) -> None:
        path = _write(self.root, _page("page-apply", title="Original title"))
        before = path.read_bytes()
        original = wiki_get("page-apply")
        patched = wiki_apply(
            {"id": "page-apply", "status": "archived", "synthesis": "Consolidated"}
        )
        self.assertEqual(patched.version, original.version)
        self.assertEqual(patched.content_hash, original.content_hash)
        self.assertEqual(patched.status, "archived")
        self.assertIn("synthesis:Consolidated", patched.diagnostics.negotiation)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(wiki_get("page-apply").status, "archived")
        with self.assertRaises(ValueError):
            wiki_apply({"id": "page-apply", "claims": []})

    def test_wiki_lint_reports_gaps_and_duplicate_id_conflicts(self) -> None:
        _write(
            self.root,
            _page(
                "no-source",
                title="No source",
                claim_text="A fact without provenance",
                source="",
                evidence=False,
            ),
        )
        _write(
            self.root,
            _page(
                "assert-a",
                title="Policy A",
                claim_text="发布策略：必须先跑测试",
                source="sources/policy.md",
                claim_id="shared-claim",
            ),
        )
        _write(
            self.root,
            _page(
                "assert-b",
                title="Policy B",
                claim_text="发布策略：不需要跑测试",
                source="sources/policy.md",
                claim_id="shared-claim",
            ),
        )
        report = wiki_lint(ScopeRef("local", SCOPE), trace_id=TRACE_ID)
        self.assertEqual(report.pages, 3)
        self.assertTrue(report.gaps)
        self.assertEqual(
            report.contradictions,
            ({"claim_id": "shared-claim", "reason": "duplicate_claim_id_conflict"},),
        )
        self.assertEqual(report.trace_id, TRACE_ID)

    def test_store_put_then_compile_then_get_roundtrip(self) -> None:
        access = AccessPolicy(
            principal=Principal(
                tenant_id="local", user_id="u1", readable_scope_ids=(SCOPE,)
            ),
            scope_filter=ScopeFilter(tenant_id="local", readable_scope_ids=(SCOPE,)),
            mode="personal",
            diagnostics=DIAG,
        )
        store = LocalDocumentStore()
        result = store.put(_page("roundtrip"), access=access, diagnostics=DIAG)
        self.assertTrue(result.ok)
        compile_claims(wiki_dir())
        self.assertEqual(wiki_get("roundtrip").title, "Example")


if __name__ == "__main__":
    unittest.main()
