"""H2/paragraph claim splitting and reconciliation tests."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_gateway.core.memory_domain import ClaimStatus, WikiPage
from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.migrate_extracts import (
    migrate_extracts,
    reconcile_claim_granularity,
    reconcile_wiki_provenance,
)
from agent_gateway.services.storage.provenance import (
    CLAIM_PAGE_CHARS,
    EXCERPT_CHARS,
    MAX_CLAIM_UNITS,
    MAX_UNIT_CHARS,
    MIN_UNIT_CHARS,
    classify_fabrication,
    split_claim_units,
)
from agent_gateway.services.storage.wiki_tools import CLAIMS_FILE, wiki_get, wiki_search

TRACE_ID = "rt_20261231_234500_a1b2c3"


def _nonspace(text: str) -> str:
    return re.sub(r"\s+", "", text)


class ClaimSplitUnitTests(unittest.TestCase):
    def test_h2_priority_keeps_preamble_and_headings(self) -> None:
        text = (
            "# Title\n\nPreamble alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu.\n\n"
            "## Section One\n\nFirst body beta, long enough to stay intact with alpha gamma delta epsilon zeta eta theta.\n\n"
            "## Section Two\n\nSecond body gamma, long enough to stay intact with beta delta epsilon zeta eta theta.\n"
        )
        units = split_claim_units(text)
        self.assertEqual(len(units), 3)
        self.assertIn("Preamble alpha beta gamma", units[0][0])
        self.assertTrue(units[0][0].startswith("# Title"))
        self.assertIn("## Section One", units[1][0])
        self.assertIn("## Section Two", units[2][0])
        self.assertEqual(_nonspace(text), _nonspace("".join(u for u, _ in units)))

    def test_paragraph_fallback_without_h2(self) -> None:
        text = "\n\n".join(
            f"##{{not heading}} Paragraph {index} alpha beta gamma delta epsilon "
            f"zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau"
            for index in range(3)
        )
        units = split_claim_units(text)
        self.assertEqual(len(units), 3)
        self.assertEqual(_nonspace(text), _nonspace("".join(u for u, _ in units)))

    def test_atomic_blocks_protected(self) -> None:
        code = "```text\n## inside code\n\nplain line\n```"
        table = "| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"
        items = "- item one\n\n- item two\n- item three"
        text = "\n\n".join(
            [
                "# Title",
                f"## Section One\n\n{code}",
                f"## Section Two\n\n{table}",
                f"## Section Three\n\n{items}",
            ]
        )
        units = split_claim_units(text)
        for block in (code, table, items):
            self.assertEqual(sum(block in unit for unit, _ in units), 1, block)
        self.assertEqual(_nonspace(text), _nonspace("".join(u for u, _ in units)))

    def test_short_merge_and_long_sentence_split(self) -> None:
        short = "\n\n".join(f"Tiny {index}." for index in range(4))
        merged = split_claim_units(short)
        self.assertEqual(len(merged), 1)
        self.assertEqual(_nonspace(short), _nonspace(merged[0][0]))
        sentence = ("事实段落 alpha beta gamma。") * 30
        long_text = f"# Title\n\n{sentence}\n\n{sentence}"
        units = split_claim_units(long_text)
        self.assertGreaterEqual(len(units), 2)
        self.assertTrue(all(len(u) <= MAX_UNIT_CHARS for u, _ in units))
        self.assertEqual(_nonspace(long_text), _nonspace("".join(u for u, _ in units)))
        huge = "A" * (MAX_UNIT_CHARS + 50)
        units = split_claim_units(f"# Title\n\n{huge}")
        self.assertEqual(len(units), 2)
        self.assertTrue(all(truncated for _, truncated in units))

    def test_page_unit_and_char_budgets_zero_drop(self) -> None:
        many = "\n\n".join(
            f"## Heading {index}\n\n" + f"事实内容 alpha beta gamma {index}。" * 4
            for index in range(MAX_CLAIM_UNITS + 10)
        )
        units = split_claim_units(many)
        self.assertEqual(len(units), MAX_CLAIM_UNITS)
        self.assertTrue(units[-1][1])
        self.assertEqual(_nonspace(many), _nonspace("".join(u for u, _ in units)))
        within_budget = "\n\n".join(
            f"## Section {index}\n\n" + "X" * 1800 for index in range(55)
        )
        units = split_claim_units(within_budget)
        self.assertLessEqual(len(units), MAX_CLAIM_UNITS)
        self.assertLessEqual(sum(len(u) for u, _ in units), CLAIM_PAGE_CHARS)
        self.assertEqual(
            _nonspace(within_budget), _nonspace("".join(u for u, _ in units))
        )
        huge = "\n\n".join(
            f"## Section {index}\n\n" + "X" * 1800 for index in range(70)
        )
        units = split_claim_units(huge)
        self.assertLessEqual(len(units), MAX_CLAIM_UNITS)
        self.assertTrue(units[-1][1])
        self.assertEqual(_nonspace(huge), _nonspace("".join(u for u, _ in units)))

    def test_unit_level_fabrication_isolation(self) -> None:
        text = (
            "# Title\n\n"
            "## Section One\n\n"
            "已重写：此前含编造内容，现已修复 " + "alpha " * 20 + "\n\n"
            "## Section Two\n\n"
            "本条内容编造 " + "beta " * 20 + "\n"
        )
        units = split_claim_units(text)
        self.assertEqual(len(units), 2)
        first = classify_fabrication(units[0][0])[0]
        second = classify_fabrication(units[1][0])[0]
        self.assertEqual(first, "historical_marker")
        self.assertEqual(second, "current_fabrication")


class ClaimSplitReconcileTests(unittest.TestCase):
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

    def _seed(self) -> None:
        self._git("init", "-q")
        self._git("config", "user.email", "synthetic@example.invalid")
        self._git("config", "user.name", "Synthetic")
        extracts = self.root / "Extracts"
        extracts.mkdir()
        sections = "\n\n".join(
            f"## Section {index}\n\n"
            f"事实条目 alpha beta gamma delta epsilon {index} "
            f"zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau"
            for index in range(4)
        )
        (extracts / "multi.md").write_text(
            f"# Synthetic\n\nPreamble alpha beta gamma delta epsilon zeta eta theta "
            f"iota kappa lambda mu nu xi omicron pi rho sigma tau.\n\n{sections}\n",
            encoding="utf-8",
        )
        (extracts / "history.md").write_text(
            "# History\n\n"
            "## Section Alpha\n\n已重写：此前含编造内容，现已修复 "
            + "alpha " * 20
            + "\n\n## Section Beta\n\n本条内容编造 "
            + "beta " * 20
            + "\n",
            encoding="utf-8",
        )
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic")

    def test_reconcile_dry_run_write_backup_and_cursor(self) -> None:
        self._seed()
        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            migrate_extracts(self.root / "Extracts", trace_id=TRACE_ID)
            dry = reconcile_claim_granularity(dry_run=True, trace_id=TRACE_ID)
            self.assertEqual(dry.dropped, 0)
            self.assertEqual(dry.errors, 0)
            self.assertEqual(dry.processed, dry.total)
            self.assertEqual(dry.pages_changed, 0)
            self.assertFalse(list(self.root.glob(".bak-wiki-claim-split-*")))
            written = reconcile_claim_granularity(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual((written.dropped, written.errors), (0, 0))
            self.assertEqual(written.processed, written.total)
            self.assertGreater(written.claims_after, written.claims_before)
            backup = Path(written.backup_dir)
            self.assertTrue((backup / "wiki").is_dir())
            self.assertTrue((backup / ".wiki-cache").is_dir())
            report = json.loads(
                (self.root / ".wiki-cache" / "claim-split-report.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(report["dropped"], 0)
            cache_lines = (
                (self.root / ".wiki-cache" / CLAIMS_FILE)
                .read_text(encoding="utf-8")
                .splitlines()
            )
            self.assertEqual(len(cache_lines), written.claims_after)
            multi = next(
                page
                for page in wiki_layout_wiki_pages(self.root)
                if page.title == "Synthetic"
            )
            self.assertEqual(len(multi.claims), 5)
            self.assertTrue(all(item.evidence for item in multi.claims))
            self.assertTrue(
                all(
                    len(item.evidence[0].excerpt) <= EXCERPT_CHARS
                    for item in multi.claims
                )
            )
            history = next(
                page
                for page in wiki_layout_wiki_pages(self.root)
                if page.title == "History"
            )
            statuses = {item.status for item in history.claims}
            self.assertIn(ClaimStatus.ACTIVE, statuses)
            self.assertIn(ClaimStatus.STALE, statuses)
            with self.assertRaises(Exception):
                reconcile_claim_granularity(
                    dry_run=False, cursor="²", trace_id=TRACE_ID
                )
            again = reconcile_claim_granularity(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual(again.backup_dir, written.backup_dir)
            self.assertEqual(len(list(self.root.glob(".bak-wiki-claim-split-*"))), 1)

    def test_reconcile_preserves_provenance_after_backfill(self) -> None:
        self._seed()
        with patch.object(wiki_layout, "notes_dir", return_value=str(self.root)):
            migrate_extracts(self.root / "Extracts", trace_id=TRACE_ID)
            reconcile_wiki_provenance(dry_run=False, trace_id=TRACE_ID)
            before = [p for p in wiki_layout_wiki_pages(self.root)]
            active = [page for page in before if page.status == "active"]
            self.assertTrue(active)
            self.assertTrue(all(page.claims[0].source for page in active))
            result = reconcile_claim_granularity(dry_run=False, trace_id=TRACE_ID)
            self.assertEqual((result.dropped, result.errors), (0, 0))
            after = {page.id: page for page in wiki_layout_wiki_pages(self.root)}
            for page in before:
                updated = after[page.id]
                source = page.claims[0].source
                if source:
                    self.assertEqual(updated.claims[0].source, source)
                    self.assertEqual(
                        updated.claims[0].confidence, page.claims[0].confidence
                    )
                elif updated.claims[0].source:
                    self.assertTrue(updated.claims[0].source.startswith("git:"))
                    self.assertEqual(updated.claims[0].confidence, 0.6)
            self.assertGreaterEqual(MIN_UNIT_CHARS, 80)
            scope = ScopeRef("local", tenant_public_scope_id("local"))
            self.assertTrue(wiki_search("kappa", scope=scope, trace_id=TRACE_ID))


def wiki_layout_wiki_pages(root: Path) -> list[WikiPage]:
    return [
        wiki_get(path.relative_to(root / "wiki").as_posix())
        for path in sorted((root / "wiki").rglob("*.md"))
        if path.is_file()
    ]


if __name__ == "__main__":
    unittest.main()
