"""Tests for cache rate warning in response notes."""

from __future__ import annotations

import unittest

from agent_gateway.services.proxy import proxy_response_note as note


class CacheRateNoteTests(unittest.TestCase):
    def test_build_note_with_cost_and_warning(self) -> None:
        text = note.build_note(
            "mhy4-flash",
            ["toolOutputDedup"],
            "zh-Hans",
            context_tokens=196000,
            warn_tokens=300000,
            cost=("36.82", "¥"),
            cost_model="mhy4-flash",
            cache_warning="(缓存率<=90%)",
        )
        self.assertEqual(
            text,
            "mhy4-flash - 已使用 36.82¥(缓存率<=90%) | 上下文 19.6 万 | 已执行: 工具输出去重",
        )
        assert text is not None
        self.assertTrue(note.is_note_line(text))
        self.assertEqual(note.strip_notes_from_text("answer\n\n" + text)[1], 1)

    def test_build_note_without_cost_still_shows_warning(self) -> None:
        text = note.build_note(
            "mhy4-flash",
            ["toolOutputDedup"],
            "zh-Hans",
            context_tokens=196000,
            warn_tokens=300000,
            cost=None,
            cache_warning="(缓存率<=90%)",
        )
        self.assertEqual(
            text,
            "mhy4-flash(缓存率<=90%) | 上下文 19.6 万 | 已执行: 工具输出去重",
        )
        assert text is not None
        self.assertTrue(note.is_note_line(text))
        body = {"messages": [{"role": "assistant", "content": "echo\n\n" + text}]}
        self.assertEqual(note.strip_notes_from_request(body), 1)
        self.assertEqual(body["messages"][0]["content"], "echo")

    def test_english_warning_and_strip(self) -> None:
        text = note.build_note(
            "mhy4-flash",
            [],
            "en",
            cache_warning="(cache<=90%)",
        )
        assert text is not None
        self.assertIn("(cache<=90%)", text)
        self.assertTrue(note.is_note_line(text))

    def test_note_builder_lookup_failure_is_soft(self) -> None:
        builder = note._NoteBuilder(
            ["toolOutputDedup"],
            "zh-Hans",
            cache_warning_lookup=lambda _: (_ for _ in ()).throw(RuntimeError("x")),
        )
        text = builder.build("mhy4-flash", {})
        self.assertIsNotNone(text)
        self.assertNotIn("缓存率", text or "")


if __name__ == "__main__":
    unittest.main()
