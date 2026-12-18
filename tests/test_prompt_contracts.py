"""Prompt templates must load with declared placeholders and JSON keys."""

import unittest
from pathlib import Path

from agent_gateway.core import prompt_loader
from agent_gateway.core.prompt_template import parse_template

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "agent_gateway" / "prompts"


def load_raw(feature: str, lang: str):
    path = PROMPTS / lang / f"{feature}.md"
    return parse_template(path.read_text(encoding="utf-8"), feature, path)


class PromptContractsTest(unittest.TestCase):
    def test_entity_merge_template_declares_keys(self):
        template = prompt_loader.template("entity_merge")
        self.assertIn("same_entity", template.json_keys)
        self.assertEqual(
            set(template.placeholders),
            {"name_a", "kind_a", "name_b", "kind_b"},
        )

    def test_fact_classify_template_declares_keys(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("fact_classify", lang)
            self.assertEqual(set(template.placeholders), {"facts_text"})
            self.assertIn("facts", template.json_keys)
            for token in ("profile", "task_meta", "technical", "residence", "negative"):
                self.assertIn(token, template.text)

    def test_anchor_relevance_template_declares_keys(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("anchor_relevance", lang)
            self.assertEqual(set(template.placeholders), {"query_text", "facts_text"})
            self.assertIn("relevant", template.json_keys)
            for token in ("edge_id", "category", "confidence", "valid_from"):
                self.assertIn(token, template.text)

    def test_entity_extract_requires_classification_fields(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("entity_extract", lang)
            self.assertEqual(set(template.placeholders), {"memories_text"})
            self.assertIn("memories", template.json_keys)
            for token in ("category", "slot", "polarity", "confidence", "task_meta"):
                self.assertIn(token, template.text)

    def test_contradiction_matches_fact_extraction_contract(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("contradiction", lang)
            self.assertEqual(set(template.placeholders), {"items_text", "content"})
            self.assertIn("relation", template.json_keys)
            for token in ("category", "slot", "polarity", "confidence", "task_meta"):
                self.assertIn(token, template.text)


if __name__ == "__main__":
    unittest.main()
