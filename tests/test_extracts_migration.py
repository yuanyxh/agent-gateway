"""Extracts migration, backup, resumable batches and consumer path rewiring."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.cli.summarize_contract import summarize_contract
from agent_gateway.core.memory_domain import ClaimStatus
from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.migrate_extracts import (
    migrate_extracts,
    wiki_dir,
)
from agent_gateway.services.storage.wiki_tools import wiki_get, wiki_search
from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize.writer import _inside_extracts

TRACE_ID = "rt_20261231_183000_a1b2c3"
SCOPE = tenant_public_scope_id("local")


class ExtractsMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.extracts = self.root / "Extracts"
        self.extracts.mkdir()
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self._git("init", "-q")
        self._git("config", "user.email", "synthetic@example.invalid")
        self._git("config", "user.name", "Synthetic")

    def _git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args],
            text=True,
            stderr=subprocess.STDOUT,
        ).strip()

    def _commit(self, *rel_paths: str) -> None:
        self._git("add", "-A" if not rel_paths else "--", *rel_paths)
        self._git("commit", "-q", "-m", "synthetic extracts")

    def _sample(self, index: int, *, marker: str = "") -> str:
        return f"# Topic {index:02d}\n\nFacts for topic {index:02d} {marker}\n"

    def _populate(self, count: int) -> None:
        for index in range(count):
            marker = ""
            if index % 7 == 0:
                marker = "编造"
            elif index % 11 == 0:
                marker = "部分编造"
            (self.extracts / f"extract-{index:02d}.md").write_text(
                self._sample(index, marker=marker),
                encoding="utf-8",
            )
        self._commit()

    def test_backup_and_resumable_batches(self) -> None:
        self._populate(25)
        first = migrate_extracts(self.extracts, batch_size=20, trace_id=TRACE_ID)
        self.assertEqual(first.trace_id, TRACE_ID)
        self.assertEqual(first.next_cursor, "20")
        self.assertTrue(first.truncated)
        self.assertEqual(first.total, 25)
        backup = Path(first.backup_dir)
        self.assertTrue(backup.is_dir())
        self.assertEqual(backup.parent, self.root.resolve())
        self.assertTrue(backup.name.startswith(".bak-extracts-migration-"))
        self.assertEqual(len(list(backup.glob("*.md"))), 25)
        report = self.root / ".wiki-cache" / "migration-report.json"
        self.assertTrue(report.is_file())
        payload = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(payload["stale_items"], [])

        second = migrate_extracts(
            self.extracts, cursor=first.next_cursor, batch_size=20, trace_id=TRACE_ID
        )
        self.assertEqual(second.next_cursor, "")
        self.assertFalse(second.truncated)
        self.assertEqual(second.processed, 25)
        self.assertEqual(Path(second.backup_dir), backup)
        backups = sorted(self.root.glob(".bak-extracts-migration-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(len(list(backups[0].glob("*.md"))), 25)
        pages = list(wiki_dir().rglob("*.md"))
        self.assertEqual(len(pages), 25)
        cache = self.root / ".wiki-cache" / "claims.jsonl"
        self.assertEqual(len(cache.read_text(encoding="utf-8").splitlines()), 25)

    def test_git_provenance_ignores_text_markers(self) -> None:
        (self.extracts / "with-marker.md").write_text(
            self._sample(1, marker="编造"), encoding="utf-8"
        )
        self._commit("Extracts/with-marker.md")
        (self.extracts / "untracked.md").write_text(self._sample(2), encoding="utf-8")
        result = migrate_extracts(self.extracts, trace_id=TRACE_ID)
        self.assertEqual(result.next_cursor, "")
        self.assertEqual(result.stale, 1)
        self.assertEqual(result.migrated, 2)
        self.assertIn("untracked.md", result.stale_items)
        rel_paths = [
            p.relative_to(wiki_dir()).as_posix() for p in wiki_dir().rglob("*.md")
        ]
        self.assertEqual(len(rel_paths), 2)
        pages = [wiki_get(rel) for rel in rel_paths]
        stale_pages = [
            page for page in pages if page.claims[0].status == ClaimStatus.STALE
        ]
        self.assertEqual(len(stale_pages), 1)
        hits = wiki_search("Facts", scope=ScopeRef("local", SCOPE), trace_id=TRACE_ID)
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].items[0].provenance.startswith("git:"))
        self.assertEqual(hits[0].items[0].status, "active")

    def test_cross_tenant_source_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            foreign = Path(other) / "Extracts"
            foreign.mkdir()
            (foreign / "secret.md").write_text("# secret\n", encoding="utf-8")
            with self.assertRaises(Exception) as raised:
                migrate_extracts(foreign, trace_id=TRACE_ID)
            self.assertEqual(
                getattr(raised.exception, "reason_code", ""), "scope_invalid"
            )
            self.assertEqual(getattr(raised.exception, "trace_id", ""), TRACE_ID)
            self.assertEqual(list(wiki_dir().rglob("*.md")), [])

    def test_consumers_use_wiki_dir_without_fixed_extracts_path(self) -> None:
        self.assertEqual(sum_constants.extracts_dir(), wiki_dir())
        contract = summarize_contract()
        self.assertEqual(contract["paths"]["wiki_dir"], "<notes_dir>/wiki")
        self.assertEqual(
            contract["pipeline"]["article_write"]["root"], "<notes_dir>/wiki"
        )
        prompts = (
            Path(__file__).resolve().parents[1] / "src" / "agent_gateway" / "prompts"
        )
        for lang in ("zh-Hans", "en"):
            text = (prompts / lang / "decide_merge.md").read_text(encoding="utf-8")
            self.assertIn("wiki", text)
            self.assertNotIn("Extracts", text)
        with self.assertRaises(ValueError):
            _inside_extracts(self.root / "outside.md")


if __name__ == "__main__":
    unittest.main()
