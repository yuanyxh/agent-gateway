import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.knowledge import knowledge_engine as engine


class GatherEvidenceTest(unittest.TestCase):
    def test_sources_keep_titles_and_drop_duplicates(self):
        wiki_hit = {
            "extract": "维基" * 350,
            "url": "https://zh.wikipedia.org/wiki/A",
            "title": "维基标题",
        }
        hits = [
            {"url": "https://example.com/a", "title": "示例标题", "snippet": "s"},
            {"url": "https://example.com/a", "title": "重复", "snippet": "s"},
        ]
        with (
            patch.object(engine, "wiki", return_value=wiki_hit),
            patch.object(engine, "web_search_query", return_value=hits),
            patch.object(engine, "_page_text", return_value="正文" * 300),
        ):
            ev = engine.gather_evidence("概念", "主题")
        self.assertIsNotNone(ev)
        self.assertEqual(
            ev["urls"],
            [
                {"url": "https://zh.wikipedia.org/wiki/A", "title": "维基标题"},
                {"url": "https://example.com/a", "title": "示例标题"},
            ],
        )


class ProposeTopicsTest(unittest.TestCase):
    def test_validates_dedupes_and_caps(self):
        payload = {
            "topics": [
                {"name": "Alpha", "kind": "principle", "scope": "s1"},
                {"name": " alpha "},
                {"name": ""},
                {"name": "Beta", "exclude": "x"},
                {"name": "Gamma"},
                {"name": "ALPHA"},
            ]
        }
        with (
            patch.object(engine, "prompt_loader") as loader,
            patch.object(engine, "_llm_json", return_value=payload) as call,
        ):
            loader.prompt.return_value = "prompt"
            topics, calls = engine.propose_topics("Existing", count=2)
        self.assertEqual([item["name"] for item in topics], ["Alpha", "Beta"])
        self.assertEqual(topics[0]["scope"], "s1")
        self.assertEqual(topics[1]["exclude"], "x")
        self.assertEqual(call.call_args.kwargs["feature"], "knowledge_topics")
        self.assertTrue(call.call_args.kwargs["disable_thinking"])
        self.assertEqual(call.call_args.kwargs["max_tokens"], engine.TOPICS_MAX_TOKENS)
        self.assertEqual(calls, 1)
        loader.prompt.assert_called_once_with(
            "knowledge_topics", taken="Existing", count=2
        )

    def test_bad_payload_returns_empty(self):
        for payload in (None, {}, {"topics": "nope"}, {"topics": []}):
            with (
                patch.object(engine, "prompt_loader"),
                patch.object(engine, "_llm_json", return_value=payload),
            ):
                self.assertEqual(engine.propose_topics("x"), ([], 1))

    def test_retry_spends_two_calls(self):
        payload = {"topics": [{"name": "Alpha"}]}

        def fake(prompt, **kwargs):
            kwargs["attempts"][0] += 2
            return payload

        with (
            patch.object(engine, "prompt_loader"),
            patch.object(engine, "_llm_json", side_effect=fake),
        ):
            topics, calls = engine.propose_topics("x")
        self.assertEqual(calls, 2)
        self.assertEqual([item["name"] for item in topics], ["Alpha"])


class OffTopicCardTest(unittest.TestCase):
    def test_empty_card_counts_as_content_failure(self):
        def fake_llm(prompt, **kwargs):
            return {
                "knowledge_expand": {"concept": "健康检查", "why_now": "实例死活"},
                "knowledge_gate": {"accept": True},
                "knowledge_card": {"card": ""},
            }.get(kwargs.get("feature"))

        with (
            patch.object(engine, "prompt_loader") as loader,
            patch.object(engine, "_llm_json", side_effect=fake_llm),
            patch.object(
                engine, "gather_evidence", return_value={"text": "t", "urls": []}
            ),
        ):
            loader.prompt.return_value = "prompt"
            r = engine.advance("Java 后端", "")
        self.assertEqual(r["code"], engine.CARD_FAIL)
        self.assertEqual(r["concept"], "健康检查")


if __name__ == "__main__":
    unittest.main()
