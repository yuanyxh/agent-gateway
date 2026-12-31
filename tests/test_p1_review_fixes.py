"""Regressions for P1 independent review blocking and should-fix findings."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    WikiPage,
)
from agent_gateway.core.observability import validate_event
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.settings import NotesSettings
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import BoundaryError
from agent_gateway.services.retrieval.arms import recall as recall_arms
from agent_gateway.services.retrieval.arms.recall import NotesArm
from agent_gateway.services.retrieval.types import Query
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.migrate_extracts import migrate_extracts, wiki_dir
from agent_gateway.services.storage import wiki_tools
from agent_gateway.services.storage.wiki import parse_wiki_page, wiki_root
from agent_gateway.services.storage.wiki_tools import (
    CACHE_REL,
    compile_claims,
    wiki_get,
    wiki_search,
)
from agent_gateway.services.summarize import writer as summarize_writer

TRACE_ID = "rt_20261231_190000_a1b2c3"
DIAG = Diagnostics(
    trace_id=TRACE_ID, request_id="req-review", reason_code="", negotiation=()
)
SCOPE = tenant_public_scope_id("local")
ACCESS = AccessPolicy(
    principal=Principal(tenant_id="local", user_id="u1", readable_scope_ids=(SCOPE,)),
    scope_filter=ScopeFilter(tenant_id="local", readable_scope_ids=(SCOPE,)),
    mode="personal",
    diagnostics=DIAG,
)


def _page(
    page_id: str,
    *,
    title: str = "Example",
    claim_text: str = "Example claim",
    path: str = "",
    scope: ScopeRef | None = None,
) -> WikiPage:
    rel = path or f"sources/{page_id}.md"
    ref = "sources/origin.md"
    diag = DIAG
    ev = Evidence(
        id=f"ev-{page_id}",
        excerpt=claim_text,
        source_ref=ref,
        status="active",
        diagnostics=diag,
    )
    claim = Claim(
        id=f"claim-{page_id}",
        claim=claim_text,
        confidence=0.9,
        source=ref,
        updated="2026-12-31T00:00:00.000Z",
        status=ClaimStatus.ACTIVE,
        evidence=(ev,),
        diagnostics=diag,
    )
    return WikiPage(
        id=page_id,
        path=rel,
        title=title,
        scope=scope or ScopeRef(tenant_id="local", scope_id=SCOPE),
        owner="owner-1",
        acl=("local",),
        version=1,
        content_hash="",
        claims=(claim,),
        status="active",
        diagnostics=diag,
    )


class P1ReviewFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")

    def _digest(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_1_summarize_writes_frontmatter_and_readonly_parse_never_renames(
        self,
    ) -> None:
        with patch(
            "agent_gateway.services.summarize.writer.write_to_cold_layer",
            return_value=True,
        ):
            updated = summarize_writer._write_articles_v2(
                [
                    {
                        "action": "new",
                        "dir": "sources",
                        "title": "Review Topic",
                        "content": "Body that must survive roundtrip",
                    }
                ],
                "2026-12-31",
                [],
            )
        self.assertEqual(len(updated), 1)
        target = Path(next(iter(updated)))
        self.assertTrue(target.exists())
        raw = target.read_text(encoding="utf-8")
        self.assertTrue(raw.startswith("---\n"))
        fm = json.loads(raw.split("\n---\n", 1)[0][4:])
        for field in ("claim", "confidence", "source", "updated", "status"):
            self.assertIn(field, fm)
        body = wiki_layout.extract_wiki_body(raw)
        self.assertTrue(body.startswith("# Review Topic"))
        self.assertIn("Body that must survive roundtrip", body)
        page = parse_wiki_page(target)
        self.assertEqual(page.claims[0].claim, body)
        self.assertEqual(parse_wiki_page(target).id, page.id)

        with patch(
            "agent_gateway.services.summarize.writer.current_tenant_context",
            return_value=None,
        ):
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "append",
                        "dir": "sources",
                        "title": "Review Topic",
                        "content": "Second body",
                    }
                ],
                "2026-12-31",
                [],
            )
        appended = wiki_layout.extract_wiki_body(target.read_text(encoding="utf-8"))
        self.assertNotIn("content_hash", appended)
        self.assertNotIn('"claims"', appended)
        self.assertIn("Body that must survive roundtrip", appended)
        self.assertIn("Second body", appended)

        corrupt = self.root / "wiki" / "sources" / "broken.md"
        corrupt.write_text("# plain markdown\n", encoding="utf-8")
        before = corrupt.read_bytes()
        with self.assertRaises(BoundaryError):
            parse_wiki_page(corrupt)
        self.assertEqual(corrupt.read_bytes(), before)
        self.assertEqual(list((self.root / "wiki").rglob("*.corrupt-*")), [])

        store = LocalDocumentStore()
        with self.assertRaises(BoundaryError):
            store.get("missing", access=ACCESS, diagnostics=DIAG)
        self.assertEqual(corrupt.read_bytes(), before)
        wiki_layout.quarantine_corrupt_page(corrupt)
        corrupt.write_text("# plain markdown\n", encoding="utf-8")
        wiki_layout.quarantine_corrupt_page(corrupt)
        quarantined = list((self.root / "wiki").rglob("*.corrupt-*"))
        self.assertEqual(len(quarantined), 2)

    def test_2_wiki_root_symlink_outside_notes_is_rejected(self) -> None:
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        other_root = Path(other.name)
        (other_root / "wiki").mkdir()
        link = self.root / "wiki"
        shutil.rmtree(link)
        link.symlink_to(other_root / "wiki", target_is_directory=True)
        with self.assertRaises(BoundaryError):
            wiki_root()
        with self.assertRaises(BoundaryError):
            LocalDocumentStore()
        with self.assertRaises(BoundaryError):
            wiki_dir()

    def test_3_fabricated_entries_are_stale_zero_confidence_without_evidence(
        self,
    ) -> None:
        extracts = self.root / "Extracts"
        extracts.mkdir()
        for index, marker in enumerate(
            ("编造", "部分编造", "fabricated", "partial_fabricated", "")
        ):
            (extracts / f"item-{index}.md").write_text(
                f"# Topic {index}\nFacts {index} {marker}\nsource: sources/origin-{index}.md\n",
                encoding="utf-8",
            )
        result = migrate_extracts(extracts, trace_id=TRACE_ID)
        self.assertEqual(result.fabricated, 2)
        self.assertEqual(result.partial_fabricated, 2)
        report = json.loads(
            (self.root / ".wiki-cache" / "migration-report.json").read_text(
                encoding="utf-8"
            )
        )
        targets = {
            item["rel_path"]: item["target_path"]
            for item in report["items"]
            if "target_path" in item
        }
        for rel in result.fabricated_items:
            page = wiki_get(targets[rel])
            claim = page.claims[0]
            self.assertEqual(claim.status, ClaimStatus.STALE)
            self.assertEqual(claim.confidence, 0.0)
            self.assertEqual(claim.evidence, ())
            self.assertEqual(page.status, "stale")
        hits = wiki_search("Facts", scope=ScopeRef("local", SCOPE), trace_id=TRACE_ID)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].items[0].status, "active")
        docs = Path(__file__).resolve().parents[1] / "docs"
        for lang in ("zh", "en"):
            text = (docs / lang / "guides" / "operations.md").read_text(
                encoding="utf-8"
            )
            if lang == "zh":
                self.assertIn("不会作为有效知识被检索", text)
            else:
                self.assertIn("excluded from effective knowledge retrieval", text)

    def test_4_document_store_and_wiki_get_enforce_bound_scope_and_filter(self) -> None:
        ctx = TenantContext("acme", "alice", str(self.root))
        scope_a = ScopeRef("acme", "scope-a")
        scope_b = ScopeRef("acme", "scope-b")
        access_a = AccessPolicy(
            principal=Principal(
                tenant_id="acme",
                user_id="alice",
                readable_scope_ids=(scope_a.scope_id,),
            ),
            scope_filter=ScopeFilter(
                tenant_id="acme",
                readable_scope_ids=(scope_a.scope_id,),
                active_scope_id=scope_a.scope_id,
            ),
            mode="personal",
            diagnostics=DIAG,
        )
        access_b = AccessPolicy(
            principal=Principal(
                tenant_id="acme",
                user_id="bob",
                readable_scope_ids=(scope_b.scope_id,),
            ),
            scope_filter=ScopeFilter(
                tenant_id="acme",
                readable_scope_ids=(scope_b.scope_id,),
                active_scope_id=scope_b.scope_id,
            ),
            mode="personal",
            diagnostics=DIAG,
        )
        with bind_identity(access_a.principal, scope_a, access_a.scope_filter):
            store = LocalDocumentStore(ctx)
            self.assertTrue(
                store.put(
                    _page("scoped", scope=scope_a),
                    access=access_a,
                    diagnostics=DIAG,
                ).ok
            )
            with self.assertRaises(Exception) as raised:
                store.list(
                    scope_b,
                    access=access_b,
                    diagnostics=DIAG,
                )
            self.assertEqual(
                getattr(raised.exception, "reason_code", ""), "scope_invalid"
            )
            self.assertEqual(getattr(raised.exception, "trace_id", ""), TRACE_ID)
            with self.assertRaises(Exception) as raised_get:
                store.get("scoped", access=access_b, diagnostics=DIAG)
            self.assertEqual(
                getattr(raised_get.exception, "reason_code", ""), "scope_invalid"
            )
            reject = store.put(
                _page("foreign", scope=scope_b),
                access=access_b,
                diagnostics=DIAG,
            )
            self.assertEqual(reject.reason_code, "scope_invalid")
            self.assertEqual(reject.trace_id, TRACE_ID)
            with self.assertRaises(Exception) as raised_wiki:
                wiki_get("scoped", context=ctx, access=access_b, trace_id=TRACE_ID)
            self.assertEqual(
                getattr(raised_wiki.exception, "reason_code", ""), "scope_invalid"
            )

    def test_5_port_events_write_only_server_log_with_event_marker(self) -> None:
        logs = self.root / "logs"
        logs.mkdir()
        logger = logging.getLogger("server")
        handlers = list(logger.handlers)
        logger.handlers.clear()
        with (
            patch("agent_gateway.core.log_utils.gateway_cache", return_value=logs),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("GATEWAY_LOG_ROLE", None)
            try:
                budget = calibrated_budget(
                    "DocumentStore", trace_id=TRACE_ID, request_id="req-1"
                )
                for kind in (
                    "storage.port.call",
                    "storage.port.reject",
                    "storage.port.budget_exceeded",
                ):
                    emit_port_event(kind, budget, 5)
                lines = sorted(logs.glob("*.log"))
                self.assertEqual([path.name for path in lines], ["server.log"])
                rows = [
                    json.loads(line)
                    for line in lines[0].read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertIn("event", row)
                    self.assertEqual(validate_event("server", row["event"], row), [])
                    for key in IDENTITY_FIELDS:
                        self.assertIn(key, row)
                self.assertEqual(
                    {row["event"] for row in rows},
                    {
                        "storage.port.call",
                        "storage.port.reject",
                        "storage.port.budget_exceeded",
                    },
                )
            finally:
                for handler in list(logger.handlers):
                    handler.close()
                logger.handlers.clear()
                logger.handlers.extend(handlers)

    def test_6_each_migration_creates_unique_hash_verified_backup(self) -> None:
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "a.md").write_text("# A\nsource: sources/a.md\n", encoding="utf-8")
        first = migrate_extracts(extracts, trace_id=TRACE_ID)
        backup_a = Path(first.backup_dir)
        self.assertEqual(
            self._digest(extracts / "a.md"), self._digest(backup_a / "a.md")
        )
        (extracts / "b.md").write_text("# B\nsource: sources/b.md\n", encoding="utf-8")
        second = migrate_extracts(extracts, cursor=first.next_cursor, trace_id=TRACE_ID)
        backup_b = Path(second.backup_dir)
        self.assertNotEqual(backup_a, backup_b)
        self.assertEqual(len(list(backup_a.glob("*.md"))), 1)
        self.assertEqual(len(list(backup_b.glob("*.md"))), 2)
        self.assertEqual(
            self._digest(extracts / "b.md"), self._digest(backup_b / "b.md")
        )

    def test_7_compile_all_batches_and_index_rebuild(self) -> None:
        extracts = self.root / "Extracts"
        extracts.mkdir()
        for index in range(100):
            (extracts / f"item-{index:03d}.md").write_text(
                f"# Topic {index:03d}\nsource: sources/origin-{index:03d}.md\n",
                encoding="utf-8",
            )
        cursor = ""
        while True:
            result = migrate_extracts(extracts, cursor=cursor, trace_id=TRACE_ID)
            cursor = result.next_cursor
            if not cursor:
                break
        cache = self.root / CACHE_REL / "claims.jsonl"
        self.assertEqual(len(cache.read_text(encoding="utf-8").splitlines()), 100)
        first = wiki_tools.rebuild_index(wiki_dir(), trace_id=TRACE_ID)
        self.assertEqual(first.next_cursor, "64")
        self.assertEqual(first.pages, 100)
        self.assertEqual(first.indexed_pages, 64)
        self.assertEqual(first.points, 64)
        second = wiki_tools.rebuild_index(
            wiki_dir(), cursor=first.next_cursor, trace_id=TRACE_ID
        )
        self.assertEqual(second.next_cursor, "")
        self.assertEqual(second.indexed_pages, 100)
        self.assertEqual(second.points, 100)

        with patch(
            "agent_gateway.services.storage.wiki_tools.time.monotonic",
            side_effect=[0.0] + [100.0] * 50,
        ):
            timed = compile_claims(wiki_dir(), batch_size=1, trace_id=TRACE_ID)
            self.assertEqual(timed.reason_code, ERROR_BUDGET_EXCEEDED)
            self.assertEqual(timed.next_cursor, "0")

    def test_8_wiki_search_relevance_floor(self) -> None:
        store = LocalDocumentStore()
        self.assertTrue(
            store.put(
                _page(
                    "rel",
                    title="Release checklist",
                    claim_text="Release checklist verified before tagging",
                ),
                access=ACCESS,
                diagnostics=DIAG,
            ).ok
        )
        self.assertEqual(
            wiki_search("zzzz totally unrelated", scope=ScopeRef("local", SCOPE)), []
        )
        arm = NotesArm(min_coverage=0.6)
        patch_notes = patch.object(
            recall_arms,
            "_notes",
            return_value=NotesSettings(
                notes_dir=str(self.root),
                exclude_dirs=frozenset(),
                extensions=(".md",),
            ),
        )
        patch_notes.start()
        self.addCleanup(patch_notes.stop)
        result = arm.retrieve(Query(text="Release beta gamma"), 5)
        self.assertEqual([item.id for item in result.items], [])
        self.assertEqual(result.stats["wiki_hits"], 1)
        self.assertGreaterEqual(result.stats["coverage_rejected"], 1)
        zero = arm.retrieve(Query(text="zzzz unrelated"), 5)
        self.assertEqual([item.id for item in zero.items], [])
        self.assertEqual(zero.stats["wiki_hits"], 0)

    def test_9_document_store_search_cursor_and_list_budget(self) -> None:
        store = LocalDocumentStore()
        for index in range(40):
            self.assertTrue(
                store.put(
                    _page(
                        f"p-{index:02d}",
                        title=f"Topic {index:02d}",
                        claim_text=f"Topic {index:02d} claim",
                    ),
                    access=ACCESS,
                    diagnostics=DIAG,
                ).ok
            )
        first = store.search("Topic", access=ACCESS, diagnostics=DIAG, limit=32)
        assert isinstance(first["items"], list)
        self.assertEqual(len(first["items"]), 32)
        self.assertEqual(first["next_cursor"], "32")
        self.assertTrue(first["truncated"])
        rest = store.search(
            "Topic",
            access=ACCESS,
            diagnostics=DIAG,
            limit=32,
            cursor=str(first["next_cursor"]),
        )
        assert isinstance(rest["items"], list)
        self.assertEqual(len(rest["items"]), 8)
        self.assertEqual(rest["next_cursor"], "")
        budget = calibrated_budget(
            "DocumentStore", trace_id=TRACE_ID, request_id="req-review"
        )
        self.assertEqual(budget.max_batch_size, 128)
        with patch("agent_gateway.services.storage.document.emit_port_event") as emit:
            blocked = store.list(
                ScopeRef("local", SCOPE),
                access=ACCESS,
                diagnostics=DIAG,
                limit=129,
            )
        self.assertEqual(blocked["reason_code"], ERROR_BUDGET_EXCEEDED)
        self.assertEqual(blocked["trace_id"], TRACE_ID)
        self.assertEqual(
            {call.args[0] for call in emit.call_args_list},
            {
                "storage.port.call",
                "storage.port.reject",
                "storage.port.budget_exceeded",
            },
        )

    def test_10_short_title_long_body_exceeds_char_limit(self) -> None:
        store = LocalDocumentStore()
        result = store.put(
            _page("big", title="X", claim_text="A" * 131073),
            access=ACCESS,
            diagnostics=DIAG,
        )
        self.assertEqual(result.reason_code, ERROR_BUDGET_EXCEEDED)
        self.assertEqual(result.trace_id, TRACE_ID)

    def test_12_docs_synchronize_wiki_paths_and_rollback(self) -> None:
        docs = Path(__file__).resolve().parents[1] / "docs"
        for lang in ("zh", "en"):
            sched = (docs / lang / "guides" / "scheduler-and-summarize.md").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("Extracts/", sched)
            self.assertIn("wiki/", sched)
            ops = (docs / lang / "guides" / "operations.md").read_text(encoding="utf-8")
            self.assertNotIn("git revert", ops)
            self.assertNotIn("2c1d0a5", ops)
            self.assertIn("wiki/", ops)
            self.assertIn(".bak-extracts-migration-", ops)

    def test_13_cache_dir_is_agent_neutral(self) -> None:
        self.assertEqual(CACHE_REL, Path(".wiki-cache"))
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "a.md").write_text("# A\nsource: sources/a.md\n", encoding="utf-8")
        migrate_extracts(extracts, trace_id=TRACE_ID)
        self.assertTrue((self.root / ".wiki-cache" / "claims.jsonl").is_file())
        self.assertTrue((self.root / ".wiki-cache" / "migration-report.json").is_file())
        self.assertFalse((self.root / ".openclaw-wiki").exists())
        docs = Path(__file__).resolve().parents[1] / "docs"
        for lang in ("zh", "en"):
            text = (docs / lang / "guides" / "memory.md").read_text(encoding="utf-8")
            self.assertIn(".wiki-cache", text)
            self.assertNotIn(".openclaw-wiki", text)


if __name__ == "__main__":
    unittest.main()
