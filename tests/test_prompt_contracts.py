"""Prompt templates must load with declared placeholders and JSON keys."""

import unittest
from pathlib import Path

from agent_gateway.core import prompt_loader
from agent_gateway.core.prompt_template import PromptTemplate, parse_template

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "agent_gateway" / "prompts"


def load_raw(feature: str, lang: str) -> PromptTemplate:
    path = PROMPTS / lang / f"{feature}.md"
    return parse_template(path.read_text(encoding="utf-8"), feature, path)


class PromptContractsTest(unittest.TestCase):
    def test_entity_merge_template_declares_keys(self) -> None:
        template = prompt_loader.template("entity_merge")
        self.assertIn("same_entity", template.json_keys)
        self.assertEqual(
            set(template.placeholders),
            {"name_a", "kind_a", "name_b", "kind_b", "schema"},
        )

    def test_fact_classify_template_declares_keys(self) -> None:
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

    def test_entity_extract_requires_classification_fields(self) -> None:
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

    def test_contradiction_matches_fact_extraction_contract(self) -> None:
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

    def test_shared_schema_uses_open_fields_and_anchor_judgment(self) -> None:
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


class PromptGroupSpecValidationTest(unittest.TestCase):
    def test_rejects_invalid_or_duplicate_specs(self) -> None:
        from unittest import mock

        from agent_gateway.core import prompt_catalog
        from agent_gateway.core.prompt_template import PromptLoadError

        cases = (
            ({"id": "translation", "order": 10, "runtime": "bogus"},),
            (
                {"id": "translation", "order": 10, "runtime": "swift"},
                {"id": "translation", "order": 20, "runtime": "swift"},
            ),
            (
                {"id": "a", "order": 10, "runtime": "swift"},
                {"id": "b", "order": 10, "runtime": "gateway"},
            ),
        )
        for specs in cases:
            with mock.patch.object(prompt_catalog, "PROMPT_GROUP_SPECS", specs):
                with self.assertRaises(PromptLoadError):
                    prompt_catalog.collect_prompts()


class PromptCatalogContractTest(unittest.TestCase):
    def test_catalog_covers_every_prompt_file(self) -> None:
        from agent_gateway.core import prompt_catalog

        entries = prompt_catalog.collect_prompts()
        keys = {entry["key"] for entry in entries}
        files = {path.stem for path in (PROMPTS / "zh-Hans").glob("*.md")}
        self.assertEqual(keys, files)
        self.assertTrue(keys)
        groups = {entry["group"] for entry in entries}
        self.assertTrue(groups <= set(prompt_catalog.PROMPT_GROUPS))
        specs = prompt_catalog.PROMPT_GROUP_SPECS
        self.assertEqual(groups, {spec["id"] for spec in specs})
        self.assertEqual(
            [spec["id"] for spec in specs], list(prompt_catalog.PROMPT_GROUPS)
        )
        self.assertEqual({spec["runtime"] for spec in specs}, {"swift", "gateway"})
        self.assertEqual(
            [spec["order"] for spec in specs],
            sorted(spec["order"] for spec in specs),
        )
        payload = prompt_catalog.prompts_contract()
        self.assertEqual(payload["group_metadata"], [dict(spec) for spec in specs])
        self.assertEqual(
            next(e for e in entries if e["key"] == "rss_digest")["group"], "rss"
        )

    def test_catalog_rejects_unknown_group_and_missing_baseline(self) -> None:
        import shutil
        import tempfile

        from agent_gateway.core import prompt_catalog
        from agent_gateway.core.prompt_template import PromptLoadError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "prompts"
            shutil.copytree(PROMPTS, root)
            path = root / "zh-Hans" / "translate.md"
            path.write_text(
                path.read_text(encoding="utf-8").replace(
                    "group: translation", "group: bogus"
                ),
                encoding="utf-8",
            )
            with self.assertRaises(PromptLoadError):
                prompt_catalog.collect_prompts(root)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "prompts"
            (root / "zh-Hans").mkdir(parents=True)
            shutil.copy(PROMPTS / "zh-Hans" / "translate.md", root / "zh-Hans")
            (root / "en").mkdir()
            shutil.copy(
                PROMPTS / "en" / "translate_auto.md", root / "en" / "translate_auto.md"
            )
            with self.assertRaises(PromptLoadError):
                prompt_catalog.collect_prompts(root)

    def test_export_includes_prompts_contract(self) -> None:
        import tempfile

        from agent_gateway.cli import contracts

        with tempfile.TemporaryDirectory() as tmp:
            target = contracts.export(Path(tmp))
            payload = __import__("json").loads(
                (target / "prompts.json").read_text(encoding="utf-8")
            )
        from agent_gateway.core import prompt_catalog

        self.assertEqual(payload["prompts"], prompt_catalog.collect_prompts())

    def test_other_group_prompts_render(self) -> None:
        rendered = prompt_loader.prompt(
            "usage_resolver", response_sample='{"usage": {}}'
        )
        self.assertIn('{"usage": {}}', rendered)
        summary = prompt_loader.prompt(
            "summarize_text", instruction="summary-style", content="body-text"
        )
        self.assertIn("summary-style", summary)
        self.assertIn("body-text", summary)
        self.assertTrue(prompt_loader.prompt("summarize_default_instruction"))


if __name__ == "__main__":
    unittest.main()
