"""Provenance resolution and fabrication classification tests."""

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
    classify_fabrication,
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

    def test_classify_fabrication_distinguishes_history_and_current(self) -> None:
        cases = [
            (
                "# A\n已重写：此前含编造内容，现已修复\n",
                ("historical_marker", "resolved"),
            ),
            (
                "# B\n> 注意：本条曾部分编造，已修复\n",
                ("historical_marker", "resolved"),
            ),
            ("# C\nFacts 3 编造\n", ("current_fabrication", "bare")),
            ("# D\nFacts 4 fabricated\n", ("current_fabrication", "bare")),
            (
                "# E\n已重写，但本条不可信，含编造\n",
                ("current_fabrication", "explicit"),
            ),
            ("# F\nFacts 6\n", ("", "")),
        ]
        for text, expected in cases:
            with self.subTest(text=text[:20]):
                self.assertEqual(classify_fabrication(text), expected)

    def test_migration_resolves_git_provenance_and_isolates_history(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        samples = {
            "explicit.md": "# Explicit\nFacts alpha\nsource: sources/alpha.md\n",
            "git-only.md": "# Git only\nFacts beta\n",
            "history.md": "# History\nFacts gamma\n> 注意：本条曾编造，已修复\n",
            "current.md": "# Current\nFacts delta 编造\n",
        }
        for name, text in samples.items():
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
            self.assertEqual(result.stale, 2)
            self.assertIn("history.md", report["historical_marker_items"])
            counts = report["provenance_counts"]
            self.assertEqual(
                (counts["explicit"], counts["git"], counts["none"]), (1, 2, 2)
            )
            git_claim = wiki_get(targets["git-only.md"]).claims[0]
            self.assertEqual(git_claim.status, ClaimStatus.ACTIVE)
            self.assertEqual(git_claim.confidence, 0.6)
            self.assertTrue(git_claim.source.startswith("git:"))
            self.assertEqual(
                wiki_get(targets["current.md"]).claims[0].status, ClaimStatus.STALE
            )
            self.assertEqual(
                wiki_get(targets["untracked.md"]).claims[0].status, ClaimStatus.STALE
            )
            scope = ScopeRef("local", tenant_public_scope_id("local"))
            for token in ("alpha", "beta", "gamma"):
                hits = wiki_search(token, scope=scope, trace_id=TRACE_ID)
                self.assertTrue(hits, token)
            for token in ("delta", "epsilon"):
                self.assertEqual(
                    wiki_search(token, scope=scope, trace_id=TRACE_ID), [], token
                )

    def test_reconcile_dry_run_and_write_with_unique_backup(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        samples = {
            "explicit.md": "# Explicit\nFacts alpha\nsource: sources/alpha.md\n",
            "git-only.md": "# Git only\nFacts beta\n",
            "history.md": "# History\nFacts gamma\n> 注意：本条曾编造，已修复\n",
            "current.md": "# Current\nFacts delta 编造\n",
        }
        for name, text in samples.items():
            (extracts / name).write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic extracts")
        (extracts / "untracked.md").write_text(
            "# Untracked\nFacts epsilon\n", encoding="utf-8"
        )

        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            with patch(
                "agent_gateway.services.storage.migrate_extracts.resolve_git_provenance",
                return_value=("", "", "disabled"),
            ):
                migrate_extracts(extracts, trace_id=TRACE_ID)
            dry = reconcile_wiki_provenance(dry_run=True, trace_id=TRACE_ID)
            self.assertEqual((dry.upgraded, dry.unchanged, dry.still_stale), (2, 1, 2))
            self.assertEqual(dry.backup_dir, "")
            self.assertEqual(
                dry.provenance_counts, {"explicit": 1, "git": 2, "none": 2}
            )
            written = reconcile_wiki_provenance(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual(
                (
                    written.upgraded,
                    written.unchanged,
                    written.still_stale,
                    written.errors,
                ),
                (2, 1, 2, 0),
            )
            backup = Path(written.backup_dir)
            self.assertTrue(backup.is_dir())
            self.assertTrue(backup.name.startswith(".bak-wiki-provenance-"))
            cache = self.root / ".wiki-cache" / "claims.jsonl"
            pages = list((self.root / "wiki").rglob("*.md"))
            self.assertEqual(
                len(cache.read_text(encoding="utf-8").splitlines()), len(pages)
            )
            scope = ScopeRef("local", tenant_public_scope_id("local"))
            self.assertTrue(wiki_search("gamma", scope=scope, trace_id=TRACE_ID))

    def test_git_pathspec_literal_does_not_match_glob(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "a1.md").write_text("# A1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")
        source, _sha, reason = resolve_git_provenance(self.root, "Extracts/a[1].md")
        self.assertEqual((source, reason), ("", "not_tracked"))

    def test_meta_discussion_not_classified_as_current_fabrication(self) -> None:
        samples = (
            "# A\n本文不编造，均来自记忆库。\n",
            "# B\n模型编造的问题已闭环。\n",
            "# C\n> 本文已按记忆库事实重写（原自动总结稿被核查判定为大量编造）。\n",
            "# D\n## 核查剔除的编造内容\n",
        )
        for text in samples:
            with self.subTest(text=text.splitlines()[0]):
                self.assertNotEqual(
                    classify_fabrication(text)[0], "current_fabrication"
                )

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

    def test_pending_fix_and_historical_suspect(self) -> None:
        for text in ("Facts 9 编造，待修复", "本条含编造，待重写"):
            with self.subTest(text=text):
                self.assertEqual(classify_fabrication(text)[0], "current_fabrication")
        self.assertEqual(
            classify_fabrication("经核查，此前疑似编造，已重写修复"),
            ("historical_marker", "resolved"),
        )

    def test_report_fabricated_tracks_current_only(self) -> None:
        self._init_repo()
        extracts = self.root / "Extracts"
        extracts.mkdir()
        (extracts / "history.md").write_text(
            "# History\nFacts alpha\n> 注意：本条曾编造，已修复\n", encoding="utf-8"
        )
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")
        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            result = migrate_extracts(extracts, trace_id=TRACE_ID)
            self.assertEqual((result.fabricated, result.partial_fabricated), (0, 0))
            self.assertEqual(result.stale, 0)
            self.assertEqual(result.historical_marker_items, ("history.md",))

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

    def test_current_subject_invalid_vs_historical_reference(self) -> None:
        historical = (
            "已重写：此前含编造内容，现已修复，原文不可信",
            "原文不可信、应删除的内容已剔除，现稿不编造",
            "本文不编造，均来自记忆库；任何无根据内容禁止采信",
            "已修复编造内容，待核实其他条目",
        )
        for text in historical:
            with self.subTest(text=text[:24]):
                self.assertNotEqual(
                    classify_fabrication(text)[0], "current_fabrication"
                )
        self.assertEqual(
            classify_fabrication("已重写，但本条不可信，含编造")[0],
            "current_fabrication",
        )


if __name__ == "__main__":
    unittest.main()
