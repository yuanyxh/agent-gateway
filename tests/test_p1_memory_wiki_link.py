"""P1 memory-to-wiki link: structured source IDs, explicit status and mechanical state."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.memory_domain import (
    AccessPolicy,
    ClaimStatus,
    Diagnostics,
)
from agent_gateway.core.memory_lifecycle import STATUS_ACTIVE
from agent_gateway.core.principal import Principal, ScopeFilter
from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.document import (
    DOCUMENT_STORE_LOCK,
    LocalDocumentStore,
)
from agent_gateway.services.storage.provenance import (
    MAX_MEMORY_EVIDENCE,
    MEMORY_SOURCE_PREFIX,
    memory_source_refs,
    merge_memory_source_refs,
)
from agent_gateway.services.storage.wiki import MAX_PAGE_CHARS
from agent_gateway.services.storage.wiki_tools import (
    CLAIMS_FILE,
    compile_claims,
    wiki_get,
    wiki_lint,
    wiki_search,
)
from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize import summarize as summarize_main
from agent_gateway.services.summarize import summary_llm as sum_llm
from agent_gateway.services.summarize import writer as summarize_writer

TRACE_ID = "rt_20270101_010000_a1b2c3"
SCOPE = tenant_public_scope_id("local")


class MemoryWikiLinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def _write_article(
        self,
        title: str,
        content: str,
        memory_ids: tuple[str, ...] = ("m-1", "m-2"),
        source_status: str = STATUS_ACTIVE,
    ) -> Path:
        with (
            patch.object(summarize_writer, "write_to_cold_layer", return_value=True),
            patch.object(summarize_writer, "record_cold_sync_pending"),
        ):
            updated = summarize_writer._write_articles_v2(
                [
                    {
                        "action": "new",
                        "dir": "sources",
                        "title": title,
                        "content": content,
                    }
                ],
                "2027-01-01",
                [],
                source_memory_ids=list(memory_ids),
                source_status=source_status,
            )
        return Path(next(iter(updated)))

    def test_write_carries_source_memory_ids_and_explicit_status(self) -> None:
        target = self._write_article("Linked Topic", "正文含编造与不两类词句")
        page = wiki_get(target.relative_to(self.root / "wiki").as_posix())
        claim = page.claims[0]
        self.assertEqual(claim.status, ClaimStatus.ACTIVE)
        self.assertEqual(claim.confidence, 1.0)
        self.assertEqual(claim.source, "")
        self.assertEqual(
            tuple(item.source_ref for item in claim.evidence),
            (f"{MEMORY_SOURCE_PREFIX}m-1", f"{MEMORY_SOURCE_PREFIX}m-2"),
        )
        self.assertTrue(
            all(item.status == ClaimStatus.ACTIVE.value for item in claim.evidence)
        )
        compiled = compile_claims(self.root / "wiki", trace_id=TRACE_ID)
        self.assertEqual(compiled.claims, 1)
        rows = [
            json.loads(line)
            for line in (self.root / ".wiki-cache" / CLAIMS_FILE)
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertEqual(rows[0]["source"], "")
        self.assertEqual(
            rows[0]["evidence"],
            [f"{MEMORY_SOURCE_PREFIX}m-1", f"{MEMORY_SOURCE_PREFIX}m-2"],
        )
        hits = wiki_search("编造", scope=ScopeRef("local", SCOPE), trace_id=TRACE_ID)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].items[0].provenance, "")
        self.assertEqual(
            hits[0].items[0].evidence,
            (f"{MEMORY_SOURCE_PREFIX}m-1", f"{MEMORY_SOURCE_PREFIX}m-2"),
        )
        self.assertEqual(
            wiki_lint(ScopeRef("local", SCOPE), trace_id=TRACE_ID).gaps, ()
        )

    def test_unknown_source_or_upstream_inactive_is_stale(self) -> None:
        unknown = self._write_article("Unknown Source", "来源不明正文", memory_ids=())
        stale = self._write_article(
            "Inactive Source", "上游失效正文", source_status="superseded"
        )
        unknown_claim = wiki_get(
            unknown.relative_to(self.root / "wiki").as_posix()
        ).claims[0]
        self.assertEqual(unknown_claim.status, ClaimStatus.STALE)
        self.assertEqual(unknown_claim.confidence, 0.0)
        self.assertEqual(unknown_claim.source, "")
        self.assertEqual(unknown_claim.evidence, ())
        stale_claim = wiki_get(stale.relative_to(self.root / "wiki").as_posix()).claims[
            0
        ]
        self.assertEqual(stale_claim.status, ClaimStatus.STALE)
        self.assertEqual(stale_claim.confidence, 0.0)
        self.assertEqual(stale_claim.source, "")
        self.assertEqual(
            tuple(item.source_ref for item in stale_claim.evidence),
            (f"{MEMORY_SOURCE_PREFIX}m-1", f"{MEMORY_SOURCE_PREFIX}m-2"),
        )
        self.assertTrue(
            all(item.status == ClaimStatus.STALE.value for item in stale_claim.evidence)
        )
        self.assertEqual(
            wiki_search("正文", scope=ScopeRef("local", SCOPE), trace_id=TRACE_ID), []
        )
        gaps = wiki_lint(ScopeRef("local", SCOPE), trace_id=TRACE_ID).gaps
        self.assertEqual(
            sorted(gap["reason"] for gap in gaps),
            ["missing_evidence", "missing_source", "stale", "stale"],
        )

    def test_stale_written_page_is_excluded_from_search(self) -> None:
        target = self._write_article("Retire By ID", "状态变更正文")
        rel = target.relative_to(self.root / "wiki").as_posix()
        store = LocalDocumentStore()
        page = wiki_get(rel)
        scope = page.scope
        diag = Diagnostics(
            trace_id=TRACE_ID, request_id="req-link", reason_code="", negotiation=()
        )
        policy = AccessPolicy(
            principal=Principal(
                tenant_id=scope.tenant_id,
                user_id="",
                readable_scope_ids=(scope.scope_id,),
            ),
            scope_filter=ScopeFilter(
                tenant_id=scope.tenant_id, readable_scope_ids=(scope.scope_id,)
            ),
            mode="personal",
            diagnostics=diag,
        )
        stale_claim = replace(
            page.claims[0],
            status=ClaimStatus.STALE,
            confidence=0.0,
            source="",
            evidence=(),
        )
        updated = replace(
            page,
            claims=(stale_claim,),
            status="stale",
            version=page.version + 1,
            content_hash="",
        )
        put = store.put(
            updated, access=policy, diagnostics=diag, expected_version=page.version
        )
        self.assertTrue(put.ok)
        self.assertEqual(
            wiki_search("状态变更", scope=ScopeRef("local", SCOPE), trace_id=TRACE_ID),
            [],
        )
        self.assertEqual(page.version, 1)
        self.assertEqual(
            wiki_get(rel).version,
            2,
        )

    def test_store_put_uses_one_global_lock(self) -> None:
        target = self._write_article("Lock Check", "锁检查正文")
        self.assertFalse((self.root / "wiki" / f"{target.name}.lock").exists())
        self.assertEqual(list((self.root / "wiki").rglob("*.md.lock")), [])
        self.assertTrue((self.root / "wiki" / DOCUMENT_STORE_LOCK).is_file())

    def test_append_preserves_history_ids_and_bumps_version(self) -> None:
        first = self._write_article("History Topic", "第一轮正文", memory_ids=("m-1",))
        rel = first.relative_to(self.root / "wiki").as_posix()
        with (
            patch.object(summarize_writer, "write_to_cold_layer", return_value=True),
            patch.object(summarize_writer, "record_cold_sync_pending"),
        ):
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "merge",
                        "target": rel,
                        "title": "History Topic",
                        "content": "第二轮正文",
                    }
                ],
                "2027-01-02",
                [],
                source_memory_ids=["m-2"],
                source_status=STATUS_ACTIVE,
            )
        page = wiki_get(rel)
        self.assertEqual(page.version, 2)
        self.assertEqual(
            tuple(item.source_ref for item in page.claims[0].evidence),
            (f"{MEMORY_SOURCE_PREFIX}m-2", f"{MEMORY_SOURCE_PREFIX}m-1"),
        )
        self.assertIn("source_scope:batch", page.diagnostics.negotiation)

    def test_inactive_append_keeps_history_ids(self) -> None:
        first = self._write_article(
            "History Inactive", "第一轮正文", memory_ids=("m-1",)
        )
        rel = first.relative_to(self.root / "wiki").as_posix()
        with (
            patch.object(summarize_writer, "write_to_cold_layer", return_value=True),
            patch.object(summarize_writer, "record_cold_sync_pending"),
        ):
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "merge",
                        "target": rel,
                        "title": "History Inactive",
                        "content": "第二轮正文",
                    }
                ],
                "2027-01-02",
                [],
                source_memory_ids=["m-2"],
                source_status="superseded",
            )
        claim = wiki_get(rel).claims[0]
        self.assertEqual(claim.status, ClaimStatus.STALE)
        self.assertEqual(
            tuple(item.source_ref for item in claim.evidence),
            (f"{MEMORY_SOURCE_PREFIX}m-2", f"{MEMORY_SOURCE_PREFIX}m-1"),
        )
        self.assertTrue(
            all(item.status == ClaimStatus.STALE.value for item in claim.evidence)
        )

    def test_explicit_status_required_and_large_batch_fits_budget(self) -> None:
        page, _, _ = summarize_writer._wiki_page_for(
            "sources/implicit.md",
            "Implicit",
            "正文",
            source_memory_ids=("m-1",),
        )
        self.assertEqual(page.claims[0].status, ClaimStatus.STALE)
        target = self._write_article(
            "Large Batch",
            "正文" * 250,
            memory_ids=tuple(f"m-{i}" for i in range(200)),
        )
        claim = wiki_get(target.relative_to(self.root / "wiki").as_posix()).claims[0]
        self.assertEqual(claim.status, ClaimStatus.ACTIVE)
        self.assertEqual(len(claim.evidence), MAX_MEMORY_EVIDENCE)
        self.assertEqual(len(claim.evidence[0].excerpt), 400)
        self.assertEqual(claim.evidence[0].excerpt, claim.claim[:400])
        self.assertEqual(claim.evidence[1].excerpt, "")
        self.assertEqual(
            wiki_get(
                target.relative_to(self.root / "wiki").as_posix()
            ).diagnostics.negotiation,
            ("source_scope:batch", "source_refs_truncated"),
        )

    def test_repeated_large_appends_stay_under_page_budget(self) -> None:
        first = self._write_article(
            "Bounded History",
            "第一轮正文",
            memory_ids=tuple(f"a-{i}" for i in range(200)),
        )
        rel = first.relative_to(self.root / "wiki").as_posix()
        with (
            patch.object(summarize_writer, "write_to_cold_layer", return_value=True),
            patch.object(summarize_writer, "record_cold_sync_pending"),
        ):
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "merge",
                        "target": rel,
                        "title": "Bounded History",
                        "content": "第二轮正文",
                    }
                ],
                "2027-01-02",
                [],
                source_memory_ids=[f"b-{i}" for i in range(200)],
                source_status=STATUS_ACTIVE,
            )
        page = wiki_get(rel)
        self.assertEqual(page.version, 2)
        self.assertEqual(len(page.claims[0].evidence), MAX_MEMORY_EVIDENCE)
        refs = tuple(item.source_ref for item in page.claims[0].evidence)
        self.assertIn(f"{MEMORY_SOURCE_PREFIX}b-0", refs)
        self.assertIn(f"{MEMORY_SOURCE_PREFIX}a-0", refs)
        self.assertLess(
            len((self.root / "wiki" / rel).read_text(encoding="utf-8")), MAX_PAGE_CHARS
        )
        self.assertIn("source_refs_truncated", page.diagnostics.negotiation)

    def test_cold_sync_confidence_matches_explicit_status(self) -> None:
        with (
            patch.object(
                summarize_writer, "write_to_cold_layer", return_value=True
            ) as cold,
            patch.object(summarize_writer, "record_cold_sync_pending"),
        ):
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "new",
                        "dir": "sources",
                        "title": "Cold Active",
                        "content": "正文",
                    }
                ],
                "2027-01-01",
                [],
                source_memory_ids=["m-1"],
                source_status=STATUS_ACTIVE,
            )
            summarize_writer._write_articles_v2(
                [
                    {
                        "action": "new",
                        "dir": "sources",
                        "title": "Cold Stale",
                        "content": "正文",
                    }
                ],
                "2027-01-01",
                [],
                source_memory_ids=["m-2"],
                source_status="superseded",
            )
        self.assertEqual(
            [call.kwargs["confidence"] for call in cold.call_args_list],
            [1.0, 0.0],
        )

    def test_production_main_passes_active_status(self) -> None:
        captured: dict[str, object] = {}

        def _capture(
            writes: list[dict[str, object]], *args: object, **kwargs: object
        ) -> dict[str, str]:
            captured.update(kwargs)
            return {}

        with (
            patch.object(summarize_main, "_acquire_single_instance", return_value=True),
            patch.object(sum_llm, "is_llm_configured", return_value=True),
            patch.object(summarize_main, "_throttle_ai_run", return_value=True),
            patch.object(
                sum_constants,
                "extracts_dir",
                return_value=self.root / "wiki",
            ),
            patch.object(summarize_main, "retry_pending_cold_syncs", return_value={}),
            patch.object(summarize_main, "warn_dead_letters", return_value=None),
            patch.object(
                summarize_main,
                "fetch_memories",
                return_value=[{"id": "m-prod-1", "content": "事实", "metadata": {}}],
            ),
            patch.object(summarize_main, "_filter_processed", side_effect=lambda x: x),
            patch.object(summarize_main, "_filter_by_tags", side_effect=lambda x: x),
            patch.object(
                summarize_main, "_filter_memory_quality", side_effect=lambda x: x
            ),
            patch.object(summarize_main, "scan_notes_structure", return_value={}),
            patch.object(
                summarize_main, "_run_aggregate_v2", return_value=([{"topic": "t"}], 1)
            ),
            patch.object(
                summarize_main,
                "_run_refine",
                return_value=(
                    [
                        {
                            "action": "new",
                            "dir": "sources",
                            "title": "Production",
                            "content": "正文",
                        }
                    ],
                    {},
                ),
            ),
            patch.object(summarize_main, "_write_articles_v2", side_effect=_capture),
            patch.object(
                summarize_main, "pending_cold_sync_blocks", return_value=False
            ),
            patch.object(summarize_main, "_mark_processed", return_value=None),
            patch.object(summarize_main, "_run_phase3", return_value={"updated": ""}),
            patch.object(summarize_main, "git_commit", return_value=None),
            patch.object(summarize_main, "_mark_run_success", return_value=None),
        ):
            summarize_main._run_main()
        self.assertEqual(captured.get("source_status"), STATUS_ACTIVE)
        self.assertEqual(captured.get("source_memory_ids"), ["m-prod-1"])

    def test_memory_refs_normalized_and_merge_bounded(self) -> None:
        self.assertEqual(
            memory_source_refs(["memory:m-1", "m-1", "", "m-2"]),
            (f"{MEMORY_SOURCE_PREFIX}m-1", f"{MEMORY_SOURCE_PREFIX}m-2"),
        )
        merged, truncated = merge_memory_source_refs(
            [f"m-{i}" for i in range(200)],
            [f"h-{i}" for i in range(200)],
        )
        self.assertEqual(len(merged), MAX_MEMORY_EVIDENCE)
        self.assertTrue(truncated)

    def test_invalid_source_status_is_ignored(self) -> None:
        page, _, _ = summarize_writer._wiki_page_for(
            "sources/invalid.md",
            "Invalid",
            "正文",
            source_memory_ids=("m-1",),
            source_status="Active",
        )
        self.assertEqual(page.claims[0].status, ClaimStatus.STALE)


if __name__ == "__main__":
    unittest.main()
