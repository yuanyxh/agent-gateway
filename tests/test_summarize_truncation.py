"""Regression tests for summarize pagination and truncation reporting."""

import unittest
from datetime import date
from unittest import mock

from agent_gateway.services.summarize import memory as summarize_memory
from agent_gateway.services.summarize import summarize as summarize_main
from agent_gateway.services.summarize import summary_rules


class _Response:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class FetchMemoriesTest(unittest.TestCase):
    def test_follows_pagination_metadata_until_complete(self):
        pages = [
            {
                "results": [{"id": "m1"}],
                "has_more": True,
                "next_offset": 1,
                "remaining": 1,
            },
            {"results": [{"id": "m2"}], "has_more": False, "remaining": 0},
        ]
        calls = []

        def fake_get(url, params=None):
            calls.append(dict(params))
            return _Response(pages[len(calls) - 1])

        with (
            mock.patch.object(summarize_memory, "_HTTP") as http,
            mock.patch.object(summarize_memory, "SUMMARY_MEMORY_LIMIT", 1),
        ):
            http.get.side_effect = fake_get
            fetched = summarize_memory.fetch_memories(date(2026, 1, 2))

        self.assertEqual([item["id"] for item in fetched["results"]], ["m1", "m2"])
        self.assertEqual(fetched["pages"], 2)
        self.assertFalse(fetched["truncated"])
        self.assertIsNone(fetched["next_cursor"])
        self.assertEqual(calls[1]["offset"], 1)

    def test_legacy_full_page_returns_cursor_and_truncated(self):
        page = [{"id": f"m{i}"} for i in range(2)]
        with (
            mock.patch.object(summarize_memory, "_HTTP") as http,
            mock.patch.object(summarize_memory, "SUMMARY_MEMORY_LIMIT", 2),
        ):
            http.get.return_value = _Response(page)
            fetched = summarize_memory.fetch_memories(date(2026, 1, 2))

        self.assertTrue(fetched["truncated"])
        self.assertEqual(fetched["next_cursor"], "2")
        self.assertEqual(len(fetched["results"]), 2)


class PartialWriteTest(unittest.TestCase):
    def test_partial_write_is_not_complete(self):
        writes = [{"written": True}, {"written": False}]
        stats = {"ok": 2, "groups_total": 2}
        self.assertFalse(summarize_main._all_groups_written(writes, stats))

    def test_failed_group_is_not_complete(self):
        writes = [{"written": True}]
        stats = {"ok": 1, "groups_total": 2}
        self.assertFalse(summarize_main._all_groups_written(writes, stats))

    def test_all_written_and_ok_is_complete(self):
        writes = [{"written": True}, {"written": True}]
        stats = {"ok": 2, "groups_total": 2}
        self.assertTrue(summarize_main._all_groups_written(writes, stats))


class SummaryRulesTruncationTest(unittest.TestCase):
    def test_fallback_reports_truncated_and_remaining(self):
        entries = [
            {"title": "规则一", "domain": "", "norm": "一"},
            {"title": "规则二", "domain": "", "norm": "二"},
            {"title": "规则三", "domain": "", "norm": "三"},
        ]
        meta = {}
        with (
            mock.patch.object(summary_rules, "RULES_MAX_PER_FILE", 2),
            mock.patch.object(summary_rules, "_llm_chat", return_value=None),
            mock.patch.object(summary_rules.prompt_loader, "prompt", return_value=""),
        ):
            kept = summary_rules._trim_rules_entries("global", entries, meta)

        self.assertEqual([entry["title"] for entry in kept], ["规则一", "规则二"])
        self.assertTrue(meta["truncated"])
        self.assertEqual(meta["remaining"], 1)
        self.assertEqual(meta["reason"], "llm_failed")
        self.assertEqual(meta["overflow_titles"], ["规则三"])

    def test_within_limit_is_not_truncated(self):
        entries = [{"title": "规则一", "domain": "", "norm": "一"}]
        meta = {}
        kept = summary_rules._trim_rules_entries("global", entries, meta)
        self.assertEqual(kept, entries)
        self.assertFalse(meta["truncated"])
        self.assertEqual(meta["remaining"], 0)


if __name__ == "__main__":
    unittest.main()
