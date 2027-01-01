"""Mechanical provenance resolution tests."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.memory_domain import ClaimStatus
from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.migrate_extracts import (
    migrate_extracts,
    reconcile_wiki_provenance,
)
from agent_gateway.services.storage.provenance import (
    memory_source_refs,
    resolve_git_provenance,
)
from agent_gateway.services.storage.wiki_tools import wiki_get, wiki_search

TRACE_ID = "rt_20261231_223000_a1b2c3"


class WikiProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args],
            text=True,
            stderr=subprocess.STDOUT,
        ).strip()

    def _init_repo(self) -> None:
        self._git("init", "-q")
        self._git("config", "user.email", "synthetic@example.invalid")
        self._git("config", "user.name", "Synthetic")
        self._git("config", "core.quotePath", "false")

    def test_git_provenance_with_cjk_and_space_path(self) -> None:
        self._init_repo()
        rel = "Extracts/主题 笔记/示例 记录.md"
        target = self.root / rel
        target.parent.mkdir(parents=True)
        target.write_text("# 示例\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")
        sha = self._git("rev-parse", "HEAD")
        source, commit, reason = resolve_git_provenance(self.root, rel)
        self.assertEqual(reason, "")
        self.assertEqual(commit, sha[:12])
        self.assertEqual(source, f"git:{sha[:12]}:{rel}")

    def test_non_git_directory_and_escaping_path(self) -> None:
        source, commit, reason = resolve_git_provenance(self.root, "a.md")
        self.assertEqual((source, commit), ("", ""))
        self.assertEqual(reason, "not_a_git_repo")
        self._init_repo()
        source, commit, reason = resolve_git_provenance(self.root, "../outside.md")
        self.assertEqual((source, commit), ("", ""))
        self.assertEqual(reason, "invalid_rel_path")
        source, commit, reason = resolve_git_provenance(self.root, "missing.md")
        self.assertEqual((source, commit), ("", ""))
        self.assertEqual(reason, "not_tracked")

    def test_memory_source_refs_are_structured_and_deduped(self) -> None:
        self.assertEqual(
            memory_source_refs(("m1", "m2", "m1", "", "  ")),
            ("memory:m1", "memory:m2"),
        )

    def test_migration_uses_git_only_and_ignores_text_markers(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        samples = {
            "explicit.md": "# Explicit\nFacts alpha\nsource: sources/alpha.md\n",
            "git-only.md": "# Git only\nFacts beta\n",
            "marker.md": "# Marker\nFacts gamma\n> 注意：本条曾编造，已修复\n",
            "untracked.md": "# Untracked\nFacts epsilon\n",
        }
        for name, text in samples.items():
            if name == "untracked.md":
                continue
            (extracts / name).write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic extracts")
        (extracts / "untracked.md").write_text(
            "# Untracked\nFacts epsilon\n", encoding="utf-8"
        )

        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            result = migrate_extracts(extracts, trace_id=TRACE_ID)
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
            self.assertEqual(result.stale, 1)
            self.assertEqual(result.provenance_counts, {"git": 3, "none": 1})
            self.assertEqual(report["stale_items"], ["untracked.md"])
            for name in ("explicit.md", "git-only.md", "marker.md"):
                claim = wiki_get(targets[name]).claims[0]
                self.assertEqual(claim.status, ClaimStatus.ACTIVE)
                self.assertEqual(claim.confidence, 0.6)
                self.assertTrue(claim.source.startswith("git:"))
            untracked = wiki_get(targets["untracked.md"]).claims[0]
            self.assertEqual(untracked.status, ClaimStatus.STALE)
            self.assertEqual(untracked.confidence, 0.0)
            self.assertEqual(untracked.evidence, ())
            scope = ScopeRef("local", tenant_public_scope_id("local"))
            for token in ("alpha", "beta", "gamma"):
                self.assertTrue(wiki_search(token, scope=scope, trace_id=TRACE_ID))
            self.assertEqual(wiki_search("epsilon", scope=scope, trace_id=TRACE_ID), [])

    def test_reconcile_dry_run_and_write_with_unique_backup(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        for name, text in {
            "a.md": "# A\nFacts alpha\n",
            "b.md": "# B\nFacts beta\n",
            "untracked.md": "# Untracked\nFacts epsilon\n",
        }.items():
            (extracts / name).write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic extracts")

        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            with patch(
                "agent_gateway.services.storage.migrate_extracts.resolve_git_provenance",
                return_value=("", "", "disabled"),
            ):
                migrate_extracts(extracts, trace_id=TRACE_ID)
            dry = reconcile_wiki_provenance(dry_run=True, trace_id=TRACE_ID)
            self.assertEqual((dry.upgraded, dry.unchanged, dry.still_stale), (3, 0, 0))
            self.assertEqual(dry.backup_dir, "")
            written = reconcile_wiki_provenance(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual(written.provenance_counts, {"git": 3, "none": 0})
            self.assertEqual(written.errors, 0)
            backup = Path(written.backup_dir)
            self.assertTrue(backup.is_dir())
            self.assertTrue(backup.name.startswith(".bak-wiki-provenance-"))
            cache = self.root / ".wiki-cache" / "claims.jsonl"
            pages = list((self.root / "wiki").rglob("*.md"))
            self.assertEqual(
                len(cache.read_text(encoding="utf-8").splitlines()), len(pages)
            )

    def test_git_pathspec_literal_does_not_match_glob(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "a1.md").write_text("# A1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")
        source, _sha, reason = resolve_git_provenance(self.root, "Extracts/a[1].md")
        self.assertEqual((source, reason), ("", "not_tracked"))

    def test_reconcile_backup_layout_cursor_guard_and_cas_failure(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "a.md").write_text("# A\nFacts alpha\n", encoding="utf-8")
        (extracts / "b.md").write_text("# B\nFacts beta\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")
        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            with patch(
                "agent_gateway.services.storage.migrate_extracts.resolve_git_provenance",
                return_value=("", "", "disabled"),
            ):
                migrate_extracts(extracts, trace_id=TRACE_ID)
            dry = reconcile_wiki_provenance(
                dry_run=True, batch_size=1, trace_id=TRACE_ID
            )
            self.assertEqual(dry.next_cursor, "1")
            with self.assertRaises(Exception) as raised:
                reconcile_wiki_provenance(dry_run=False, cursor="1", trace_id=TRACE_ID)
            self.assertEqual(
                getattr(raised.exception, "reason_code", ""), "invalid_request"
            )
            self.assertIn("cursor_report_mismatch", str(raised.exception))
            with self.assertRaises(Exception) as bad_cursor:
                reconcile_wiki_provenance(cursor="bad", trace_id=TRACE_ID)
            self.assertEqual(
                getattr(bad_cursor.exception, "reason_code", ""), "invalid_request"
            )
            self.assertIn("invalid_cursor", str(bad_cursor.exception))
            with patch(
                "agent_gateway.services.storage.migrate_extracts.LocalDocumentStore.put",
                return_value=type(
                    "R", (), {"ok": False, "reason_code": "version_conflict"}
                )(),
            ):
                failed = reconcile_wiki_provenance(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual((failed.upgraded, failed.errors), (0, 2))
            self.assertTrue(failed.error_items)
            self.assertEqual(sum((failed.provenance_counts or {}).values()), 0)
            backup = Path(failed.backup_dir)
            self.assertTrue((backup / "wiki").is_dir())
            self.assertTrue((backup / ".wiki-cache").is_dir())

    def test_non_ascii_cursor_and_dry_run_keeps_backup_pointer(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "a.md").write_text("# A\nFacts alpha\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")
        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            migrate_extracts(extracts, trace_id=TRACE_ID)
            for call in (
                lambda: migrate_extracts(extracts, cursor="²", trace_id=TRACE_ID),
                lambda: reconcile_wiki_provenance(cursor="²", trace_id=TRACE_ID),
            ):
                with self.assertRaises(Exception) as raised:
                    call()
                self.assertEqual(
                    getattr(raised.exception, "reason_code", ""), "invalid_request"
                )
            written = reconcile_wiki_provenance(dry_run=False, trace_id=TRACE_ID)
            dry = reconcile_wiki_provenance(dry_run=True, trace_id=TRACE_ID)
            self.assertEqual(dry.backup_dir, written.backup_dir)
            self.assertTrue(Path(dry.backup_dir).is_dir())
            second = reconcile_wiki_provenance(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual(second.backup_dir, written.backup_dir)
            self.assertEqual(len(list(self.root.glob(".bak-wiki-provenance-*"))), 1)


if __name__ == "__main__":
    unittest.main()
