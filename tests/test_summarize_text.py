import unittest
from typing import Any
from unittest.mock import patch

from agent_gateway.core import prompt_loader
from agent_gateway.llm import client as llm_client
from agent_gateway.services.summarize import text as summarize


class SummarizeTextTest(unittest.TestCase):
    def test_empty_text_is_rejected(self) -> None:
        self.assertEqual(
            summarize.summarize_text(" "), {"ok": False, "error": "text is required"}
        )

    def test_returns_trimmed_summary(self) -> None:
        with patch.object(llm_client, "chat", return_value="  要点  "):
            out = summarize.summarize_text("正文")
        self.assertTrue(out["ok"])
        self.assertEqual(out["summary"], "要点")
        self.assertEqual(out["chars"], 2)

    def test_unconfigured_llm(self) -> None:
        with patch.object(llm_client, "chat", return_value=None):
            out = summarize.summarize_text("正文")
        self.assertEqual(out, {"ok": False, "error": "llm_unavailable"})

    def test_long_input_is_truncated(self) -> None:
        seen: dict[str, Any] = {}

        def fake(prompt: str, **kwargs: Any) -> str:
            seen["prompt"] = prompt
            return "ok"

        with patch.object(llm_client, "chat", side_effect=fake):
            out = summarize.summarize_text("x" * (summarize.MAX_INPUT_CHARS + 10))
        self.assertTrue(out["input_truncated"])
        self.assertIn("x" * summarize.MAX_INPUT_CHARS, seen["prompt"])
        self.assertNotIn("x" * (summarize.MAX_INPUT_CHARS + 1), seen["prompt"])

    def test_instruction_is_embedded_in_prompt(self) -> None:
        captured: dict[str, Any] = {}

        def fake(prompt: str, **kwargs: Any) -> str:
            captured["prompt"] = prompt
            return "ok"

        with patch.object(llm_client, "chat", side_effect=fake):
            summarize.summarize_text("正文", instruction="用三句话")
        self.assertTrue(captured["prompt"].startswith("用三句话"))
        self.assertIn("正文", captured["prompt"])
        self.assertNotIn(
            prompt_loader.prompt("summarize_default_instruction"), captured["prompt"]
        )

    def test_default_instruction_used_when_empty(self) -> None:
        captured: dict[str, Any] = {}

        def fake(prompt: str, **kwargs: Any) -> str:
            captured["prompt"] = prompt
            return "ok"

        with patch.object(llm_client, "chat", side_effect=fake):
            summarize.summarize_text("正文")
        self.assertIn(
            prompt_loader.prompt("summarize_default_instruction"), captured["prompt"]
        )


if __name__ == "__main__":
    unittest.main()
