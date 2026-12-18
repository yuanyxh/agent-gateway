import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.retrieval import tuning
from agent_gateway.services.retrieval.text import analyzer


class RetrievalTuningTest(unittest.TestCase):
    def test_defaults_apply_without_config(self):
        with mock.patch.object(tuning.config_loader, "value", return_value={}):
            self.assertEqual(tuning.int_value("pipeline.perArmLimit", 99), 10)
            self.assertEqual(tuning.float_value("network.minSynapseWeight", 0.0), 0.62)
            self.assertTrue(tuning.bool_value("lexical.enabled", False))
            self.assertEqual(
                tuning.map_value("associative.tierPenalty", {})["active"], 1.0
            )

    def test_config_overrides_and_invalid_values_fall_back(self):
        configured = {
            "pipeline": {"perArmLimit": 4},
            "lexical": {"enabled": False, "maxScore": "0.5"},
            "search": {"snippetMinChars": "bad"},
        }
        with mock.patch.object(tuning.config_loader, "value", return_value=configured):
            self.assertEqual(tuning.int_value("pipeline.perArmLimit", 99), 4)
            self.assertFalse(tuning.bool_value("lexical.enabled", True))
            self.assertEqual(tuning.float_value("lexical.maxScore", 0.0), 0.5)
            self.assertEqual(tuning.int_value("search.snippetMinChars", 20), 20)

    def test_synonyms_are_user_defined_and_expand_terms(self):
        analyzer.synonyms._merged = None
        with mock.patch.dict("os.environ", {"MCP_SYNONYMS": ""}, clear=False):
            self.assertEqual(analyzer.synonyms.load_synonyms(), {})
        analyzer.synonyms._merged = None
        with mock.patch.dict(
            "os.environ", {"MCP_SYNONYMS": '{"k8s": "kubernetes cluster"}'}, clear=False
        ):
            self.assertEqual(analyzer.split_terms("k8s deploy"), ["k8s", "deploy"])
            terms = analyzer.split_expanded_terms("k8s deploy")
            self.assertIn("k8s", terms)
            self.assertIn("kubernetes", terms)
            self.assertIn("cluster", terms)
        analyzer.synonyms._merged = None


class PromptGeneralizationTest(unittest.TestCase):
    def test_prompts_do_not_embed_case_specific_vocabulary(self):
        roots = [
            Path(__file__).resolve().parents[1] / "src" / "agent_gateway" / "prompts"
        ]
        forbidden = (
            "DemoModelA2",
            "DemoDishA",
            "DemoCameraCo",
            "DemoLensA",
            "camera",
            "lens",
            "UTSJSONObject",
            "IS NULL",
            "蓝牙打印机",
        )
        for root in roots:
            for path in root.rglob("*.md"):
                text = path.read_text(encoding="utf-8")
                for term in forbidden:
                    self.assertNotIn(term.lower(), text.lower(), f"{path}: {term}")


if __name__ == "__main__":
    unittest.main()
