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
            {"name_a", "kind_a", "name_b", "kind_b", "schema"},
        )

    def test_fact_classify_template_declares_keys(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("fact_classify", lang)
            self.assertEqual(set(template.placeholders), {"facts_text", "schema"})
            self.assertIn("facts", template.json_keys)
            for token in (
                "category",
                "slot",
                "polarity",
                "confidence",
                "anchor_worthy",
                "anchor_reason",
                "functional",
            ):
                self.assertIn(token, template.text)

    def test_anchor_relevance_template_declares_keys(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("anchor_relevance", lang)
            self.assertEqual(set(template.placeholders), {"query_text", "facts_text"})
            self.assertIn("relevant", template.json_keys)
            for token in ("edge_id", "predicate", "confidence", "valid_from"):
                self.assertIn(token, template.text)

    def test_entity_extract_requires_classification_fields(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("entity_extract", lang)
            self.assertEqual(set(template.placeholders), {"memories_text", "schema"})
            self.assertIn("memories", template.json_keys)
            for token in (
                "category",
                "slot",
                "polarity",
                "confidence",
                "anchor_worthy",
                "anchor_reason",
                "functional",
                "role",
                "self",
            ):
                self.assertIn(token, template.text)

    def test_contradiction_matches_fact_extraction_contract(self):
        for lang in ("zh-Hans", "en"):
            template = load_raw("contradiction", lang)
            self.assertEqual(
                set(template.placeholders), {"items_text", "content", "schema"}
            )
            self.assertIn("relation", template.json_keys)
            for token in (
                "category",
                "slot",
                "polarity",
                "confidence",
                "anchor_worthy",
                "anchor_reason",
                "functional",
            ):
                self.assertIn(token, template.text)

    def test_shared_schema_uses_open_fields_and_anchor_judgment(self):
        from agent_gateway.services.memory import facts

        for lang in ("zh-Hans", "en"):
            schema = facts.schema_text(lang)
            for token in (
                "category",
                "slot",
                "polarity",
                "confidence",
                "anchor_worthy",
                "anchor_reason",
                "functional",
                "role",
                "self",
                "negative",
            ):
                self.assertIn(token, schema)
            for legacy in (
                "SINGLE_VALUE_SLOTS",
                "CORE_SLOTS",
                "controlled schema",
                "受控枚举",
            ):
                self.assertNotIn(legacy, schema)


if __name__ == "__main__":
    unittest.main()
