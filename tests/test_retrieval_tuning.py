import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import config, synonyms
from agent_gateway.services.retrieval import tuning
from agent_gateway.services.retrieval.text import analyzer


class RetrievalTuningTest(unittest.TestCase):
    def test_defaults_apply_without_config(self) -> None:
        with mock.patch.object(config, "raw", return_value={}):
            self.assertEqual(tuning.int_value("pipeline.perArmLimit", 99), 10)
            self.assertEqual(tuning.float_value("network.minSynapseWeight", 0.0), 0.62)
            self.assertTrue(tuning.bool_value("lexical.enabled", False))
            self.assertEqual(
                tuning.map_value("associative.tierPenalty", {})["active"], 1.0
            )

    def test_config_overrides_and_invalid_values_fall_back(self) -> None:
        configured = {
            "pipeline": {"perArmLimit": 4},
            "lexical": {"enabled": False, "maxScore": "0.5"},
            "search": {"snippetMinChars": "bad"},
        }
        with mock.patch.object(config, "raw", return_value=configured):
            self.assertEqual(tuning.int_value("pipeline.perArmLimit", 99), 4)
            self.assertFalse(tuning.bool_value("lexical.enabled", True))
            self.assertEqual(tuning.float_value("lexical.maxScore", 0.0), 0.5)
            self.assertEqual(tuning.int_value("search.snippetMinChars", 20), 20)

    def test_non_finite_numbers_fall_back_to_default(self) -> None:
        for raw in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(raw=raw):
                configured = {
                    "search": {"snippetMinChars": raw, "minScore": raw},
                    "associative": {"tierPenalty": {"active": raw, "warm": 0.5}},
                }
                with mock.patch.object(config, "raw", return_value=configured):
                    self.assertEqual(tuning.int_value("search.snippetMinChars", 20), 20)
                    self.assertEqual(tuning.float_value("search.minScore", 0.25), 0.25)
                    self.assertEqual(
                        tuning.map_value("associative.tierPenalty", {"active": 1.0}),
                        {"warm": 0.5},
                    )

    def test_synonyms_are_user_defined_and_expand_terms(self) -> None:
        synonyms._merged = None
        with mock.patch.dict("os.environ", {"MCP_SYNONYMS": ""}, clear=False):
            self.assertEqual(synonyms.load_synonyms(), {})
        synonyms._merged = None
        with mock.patch.dict(
            "os.environ", {"MCP_SYNONYMS": '{"k8s": "kubernetes cluster"}'}, clear=False
        ):
            self.assertEqual(analyzer.split_terms("k8s deploy"), ["k8s", "deploy"])
            terms = analyzer.split_expanded_terms("k8s deploy")
            self.assertIn("k8s", terms)
            self.assertIn("kubernetes", terms)
            self.assertIn("cluster", terms)
        synonyms._merged = None


class PromptGeneralizationTest(unittest.TestCase):
    def test_prompts_do_not_hardcode_closed_enums_or_models(self) -> None:
        import re

        root = Path(__file__).resolve().parents[1] / "src" / "agent_gateway" / "prompts"
        enum_re = re.compile(r'"(?:category|slot|polarity|type)"\s*:\s*"[^"\n]*\|')
        for path in root.rglob("*.md"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, enum_re, str(path))


if __name__ == "__main__":
    unittest.main()
