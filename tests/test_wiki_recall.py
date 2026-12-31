"""NotesArm wiki-backed retrieval, profile selection and scope confinement."""

from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.memory_domain import (
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    RetrievalRequest,
    WikiPage,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.settings import NotesSettings
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.retrieval.arms import recall as recall_arms
from agent_gateway.services.retrieval.arms.recall import NotesArm
from agent_gateway.services.retrieval.types import Query
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.wiki import render_wiki_page

TRACE_ID = "rt_20261231_181000_a1b2c3"
DIAG = Diagnostics(
    trace_id=TRACE_ID, request_id="req-t4", reason_code="", negotiation=()
)
SCOPE = tenant_public_scope_id("local")


def _wiki_page(
    page_id: str,
    *,
    title: str,
    claim_text: str,
    scope: ScopeRef,
    path: str = "",
) -> WikiPage:
    rel = path or f"sources/{page_id}.md"
    evidence = Evidence(
        id=f"ev-{page_id}",
        excerpt=claim_text,
        source_ref="sources/origin.md",
        status="active",
        diagnostics=DIAG,
    )
    claim = Claim(
        id=f"claim-{page_id}",
        claim=claim_text,
        confidence=0.9,
        source="sources/origin.md",
        updated="2026-12-31T00:00:00.000Z",
        status=ClaimStatus.ACTIVE,
        evidence=(evidence,),
        diagnostics=DIAG,
    )
    return WikiPage(
        id=page_id,
        path=rel,
        title=title,
        scope=scope,
        owner="owner-1",
        acl=("local",),
        version=1,
        content_hash="",
        claims=(claim,),
        status="active",
        diagnostics=DIAG,
    )


class WikiRecallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scope = ScopeRef(tenant_id="local", scope_id=SCOPE)
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        notes_patch = patch.object(
            recall_arms,
            "_notes",
            return_value=NotesSettings(
                notes_dir=str(self.root),
                exclude_dirs=frozenset(),
                extensions=(".md",),
            ),
        )
        notes_patch.start()
        self.addCleanup(notes_patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_notes_arm_source_has_no_os_walk(self) -> None:
        source = inspect.getsource(NotesArm)
        self.assertNotIn("os.walk", source)
        self.assertIn("wiki_search", source)
        self.assertIn("LocalDocumentStore", source)

    def test_baseline_plain_corpus_results_match(self) -> None:
        (self.root / "full.md").write_text("RSS 治理 日报 规则 改进", encoding="utf-8")
        (self.root / "partial.md").write_text("RSS 日报", encoding="utf-8")
        arm = NotesArm(min_coverage=0.6)
        result = arm.retrieve(Query(text="RSS 治理 日报 规则 改进"), limit=5)
        self.assertEqual([item.id for item in result.items], ["notes:full.md"])
        self.assertAlmostEqual(result.items[0].score, 0.6)
        self.assertEqual(result.items[0].extra["heat_score"], 1.0)

    def test_wiki_page_via_document_store_and_wiki_search(self) -> None:
        wiki_root = self.root / "wiki"
        wiki_layout.ensure_wiki_dirs(wiki_root)
        page = _wiki_page(
            "wiki-recall-1",
            title="Release checklist",
            claim_text="Release checklist verified before tagging",
            scope=self.scope,
        )
        (wiki_root / page.path).write_text(render_wiki_page(page), encoding="utf-8")
        arm = NotesArm(min_coverage=0.0)
        result = arm.retrieve(Query(text="Release checklist"), limit=5)
        self.assertEqual(result.items[0].id, "notes:wiki/sources/wiki-recall-1.md")
        self.assertIn("Release checklist", result.items[0].content)
        self.assertEqual(result.stats["wiki_hits"], 1)

    def test_empty_directory_returns_empty(self) -> None:
        arm = NotesArm(min_coverage=0.5)
        result = arm.retrieve(Query(text="anything"), limit=5)
        self.assertEqual(result.items, [])
        self.assertIsNone(result.error)

    def test_search_profile_and_unregistered_scope(self) -> None:
        wiki_root = self.root / "wiki"
        wiki_layout.ensure_wiki_dirs(wiki_root)
        page = _wiki_page(
            "profile-1",
            title="Profile note",
            claim_text="Profile note content",
            scope=self.scope,
        )
        (wiki_root / page.path).write_text(render_wiki_page(page), encoding="utf-8")
        arm = NotesArm(min_coverage=0.0)
        request = RetrievalRequest(
            scope=self.scope,
            access_mode="personal",
            text="Profile note",
            terms=("profile",),
            filters={},
            diagnostics=DIAG,
        )
        results = arm.search(request)
        self.assertEqual(results[0].items[0].id, "claim-profile-1")
        bad = RetrievalRequest(
            scope=ScopeRef("other-tenant", "other-scope"),
            access_mode="personal",
            text="Profile note",
            terms=("profile",),
            filters={},
            diagnostics=DIAG,
        )
        with self.assertRaises(Exception) as raised:
            arm.search(bad)
        self.assertEqual(getattr(raised.exception, "reason_code", ""), "scope_invalid")
        self.assertEqual(getattr(raised.exception, "trace_id", ""), TRACE_ID)

    def test_jwt_scope_confinement(self) -> None:
        root = Path(self.tmp.name) / "notes"
        ctx = TenantContext("acme", "alice", self.tmp.name)
        alice_scope = ScopeRef("acme", "scope-alice", "alice")
        bob_scope = ScopeRef("acme", "scope-bob", "bob")
        jwt = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(alice_scope.scope_id,),
            writable_scope_ids=(alice_scope.scope_id,),
            active_scope_id=alice_scope.scope_id,
            mode="jwt",
        )
        filt = ScopeFilter(
            tenant_id="acme",
            readable_scope_ids=(alice_scope.scope_id,),
            active_scope_id=alice_scope.scope_id,
        )
        alice_dir = root / "scopes" / alice_scope.scope_id
        bob_dir = root / "scopes" / bob_scope.scope_id
        (alice_dir / "wiki" / "sources").mkdir(parents=True)
        (bob_dir / "wiki" / "sources").mkdir(parents=True)
        (alice_dir / "a.md").write_text("alpha beta", encoding="utf-8")
        (bob_dir / "b.md").write_text("alpha beta", encoding="utf-8")
        alice_page = _wiki_page(
            "alice-wiki",
            title="Alpha wiki",
            claim_text="alpha beta from alice",
            scope=alice_scope,
        )
        bob_page = _wiki_page(
            "bob-wiki",
            title="Beta wiki",
            claim_text="alpha beta from bob",
            scope=bob_scope,
        )
        (alice_dir / "wiki" / alice_page.path).write_text(
            render_wiki_page(alice_page), encoding="utf-8"
        )
        (bob_dir / "wiki" / bob_page.path).write_text(
            render_wiki_page(bob_page), encoding="utf-8"
        )
        with (
            patch.object(wiki_layout, "notes_dir", return_value=str(alice_dir)),
            patch.object(
                recall_arms,
                "_notes",
                return_value=NotesSettings(
                    notes_dir=str(root),
                    exclude_dirs=frozenset(),
                    extensions=(".md",),
                ),
            ),
            bind_identity(jwt, alice_scope, filt),
        ):
            result = NotesArm(0.0, context=ctx).retrieve(Query(text="alpha"), 5)
        self.assertIsNone(result.error)
        ids = [item.id for item in result.items]
        self.assertIn("notes:a.md", ids)
        self.assertIn("notes:wiki/sources/alice-wiki.md", ids)
        self.assertNotIn("notes:b.md", ids)
        self.assertNotIn("notes:wiki/sources/bob-wiki.md", ids)


if __name__ == "__main__":
    unittest.main()
