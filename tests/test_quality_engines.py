import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.prompt_template import parse_template  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.quality import config as quality_config  # noqa: E402
from agent_gateway.services.quality import engines  # noqa: E402
from agent_gateway.services.quality.types import (  # noqa: E402
    ERROR_INVALID_RESPONSE,
    ERROR_LLM_UNAVAILABLE,
    QualityInput,
)


def _cfg(**overrides):
    return quality_config.QualityConfig(
        profiles={"default": quality_config.default_profile()},
        **overrides,
    )


class RuleEngineTest(unittest.TestCase):
    def test_short_text_short_circuits_without_llm(self):
        engine = engines.RuleEngine()
        result = engine.evaluate(
            QualityInput(item_id="1", text="short"),
            quality_config.default_profile(),
            _cfg(),
            timeout=1.0,
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.short_circuit)
        self.assertEqual(result.score, 0.0)
        self.assertEqual(result.signals, ["too_short"])

    def test_min_chars_zero_disables_short_circuit(self):
        engine = engines.RuleEngine()
        cfg = _cfg(rules=quality_config.RuleConfig(min_chars=0))
        result = engine.evaluate(
            QualityInput(item_id="1", text="short"),
            quality_config.default_profile(),
            cfg,
            timeout=1.0,
        )
        self.assertFalse(result.short_circuit)
        self.assertIsNone(result.score)

    def test_link_heavy_and_low_line_variety_signals(self):
        engine = engines.RuleEngine()
        cfg = _cfg(rules=quality_config.RuleConfig(min_chars=10))
        text = "same line\nsame line\nsame line\nsame line\nsame line\n" + (
            "https://example.com/a " * 30
        )
        result = engine.evaluate(
            QualityInput(item_id="1", text=text),
            quality_config.default_profile(),
            cfg,
            timeout=1.0,
        )
        self.assertIn("link_heavy", result.signals)
        self.assertIn("low_line_variety", result.signals)


class PromptContractTest(unittest.TestCase):
    def test_both_prompts_parse_and_declare_contract(self):
        root = Path(__file__).resolve().parents[1] / "src/agent_gateway/prompts"
        for lang in ("zh-Hans", "en"):
            path = root / lang / "quality_score.md"
            text = path.read_text(encoding="utf-8")
            tpl = parse_template(text, "quality_score", path)
            self.assertEqual(
                set(tpl.placeholders),
                {
                    "title",
                    "source",
                    "dimensions_text",
                    "signals_text",
                    "reason_language",
                    "filter_types",
                    "content",
                },
            )
            self.assertEqual(
                tpl.json_keys,
                ("kind", "category", "types", "dimensions", "reasons", "deduction"),
            )


class LLMEngineTest(unittest.TestCase):
    def _valid_payload(self, score=80):
        return json.dumps(
            {
                "kind": "article",
                "category": "text",
                "types": [],
                "dimensions": {
                    "depth": score,
                    "originality": score,
                    "evidence": score,
                    "density": score,
                    "actionability": score,
                },
                "reasons": ["concrete analysis"],
                "deduction": "lacks benchmarks",
            },
            ensure_ascii=False,
        )

    def test_valid_json_scores_weighted_dimensions(self):
        engine = engines.LLMEngine()
        profile = quality_config.default_profile()
        cfg = _cfg()
        payload = json.dumps(
            {
                "kind": "article",
                "category": "media",
                "types": ["dataset_release", "unknown_type", "dataset_release"],
                "dimensions": {
                    "depth": 100,
                    "originality": 80,
                    "evidence": 60,
                    "density": 40,
                    "actionability": 20,
                },
                "reasons": ["good"],
                "deduction": "",
            }
        )
        with mock.patch.object(
            engines.llm_client, "chat", return_value=payload
        ) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text="body", reason_language="zh"),
                profile,
                cfg,
                timeout=5.0,
            )
        self.assertTrue(result.ok)
        expected = round(100 * 0.25 + 80 * 0.2 + 60 * 0.2 + 40 * 0.2 + 20 * 0.15, 1)
        self.assertEqual(result.score, expected)
        self.assertEqual(result.reasons, ["good"])
        self.assertEqual(result.deduction, "")
        self.assertEqual(result.category, "media")
        self.assertEqual(result.types, ["dataset_release", "unknown_type"])
        kwargs = chat.call_args.kwargs
        self.assertTrue(kwargs["disable_thinking"])
        self.assertEqual(kwargs["label"], "quality_score")

    def test_unknown_category_falls_back_to_other(self):
        engine = engines.LLMEngine()
        payload = self._valid_payload()
        parsed = json.loads(payload)
        parsed["category"] = "podcast"
        with mock.patch.object(
            engines.llm_client, "chat", return_value=json.dumps(parsed)
        ):
            result = engine.evaluate(
                QualityInput(item_id="1", text="body"),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        self.assertTrue(result.ok)
        self.assertEqual(result.category, "other")

    def test_missing_or_invalid_deduction_invalidates_response(self):
        engine = engines.LLMEngine()
        for mutate in (
            lambda d: d.pop("deduction"),
            lambda d: d.__setitem__("deduction", None),
        ):
            parsed = json.loads(self._valid_payload())
            mutate(parsed)
            with mock.patch.object(
                engines.llm_client, "chat", return_value=json.dumps(parsed)
            ) as chat:
                result = engine.evaluate(
                    QualityInput(item_id="1", text="body"),
                    quality_config.default_profile(),
                    _cfg(),
                    timeout=5.0,
                )
            self.assertFalse(result.ok)
            self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
            self.assertEqual(chat.call_count, 2)

    def test_high_score_with_shallow_retries_then_accepts_clean_response(self):
        engine = engines.LLMEngine()
        bad = json.loads(self._valid_payload(score=90))
        bad["types"] = ["shallow"]
        good = json.loads(self._valid_payload(score=90))
        with mock.patch.object(
            engines.llm_client,
            "chat",
            side_effect=[json.dumps(bad), json.dumps(good)],
        ) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text="body"),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        self.assertTrue(result.ok)
        self.assertEqual(result.score, 90)
        self.assertEqual(result.types, [])
        self.assertEqual(chat.call_count, 2)

    def test_low_score_with_shallow_stays_valid(self):
        engine = engines.LLMEngine()
        payload = json.loads(self._valid_payload(score=30))
        payload["types"] = ["shallow"]
        with mock.patch.object(
            engines.llm_client, "chat", return_value=json.dumps(payload)
        ) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text="body"),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        self.assertTrue(result.ok)
        self.assertEqual(result.types, ["shallow"])
        self.assertEqual(chat.call_count, 1)

    def test_missing_category_invalidates_response(self):
        engine = engines.LLMEngine()
        parsed = json.loads(self._valid_payload())
        parsed.pop("category")
        with mock.patch.object(
            engines.llm_client, "chat", return_value=json.dumps(parsed)
        ) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text="body"),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, 2)

    def test_missing_or_invalid_types_invalidates_response(self):
        engine = engines.LLMEngine()
        for mutate in (
            lambda d: d.pop("types"),
            lambda d: d.__setitem__("types", "release_announcement"),
        ):
            parsed = json.loads(self._valid_payload())
            mutate(parsed)
            with mock.patch.object(
                engines.llm_client, "chat", return_value=json.dumps(parsed)
            ) as chat:
                result = engine.evaluate(
                    QualityInput(item_id="1", text="body"),
                    quality_config.default_profile(),
                    _cfg(),
                    timeout=5.0,
                )
            self.assertFalse(result.ok)
            self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
            self.assertEqual(chat.call_count, 2)

    def test_invalid_json_retries_then_fails(self):
        engine = engines.LLMEngine()
        cfg = _cfg()
        with mock.patch.object(
            engines.llm_client, "chat", return_value="not json"
        ) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text="body"),
                quality_config.default_profile(),
                cfg,
                timeout=5.0,
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, cfg.llm.max_attempts)

    def test_unconfigured_llm_does_not_retry(self):
        engine = engines.LLMEngine()
        err = llm_client.LLMClientError("not configured", kind="unconfigured")
        with mock.patch.object(engines.llm_client, "chat", side_effect=err) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text="body"),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_LLM_UNAVAILABLE)
        self.assertEqual(chat.call_count, 1)


class RegistryTest(unittest.TestCase):
    def test_custom_engine_registration_and_unknown_skip(self):
        class FakeEngine:
            name = "fake"

            def evaluate(self, inp, profile, cfg, *, timeout):
                return engines.EngineResult(engine="fake", ok=True, score=50.0)

        engines.register_engine("fake", FakeEngine)
        try:
            with mock.patch.object(engines.logger, "warning") as warning:
                resolved = engines.resolve_engines(["fake", "missing"])
            self.assertEqual([e.name for e in resolved], ["fake"])
            self.assertEqual(warning.call_count, 1)
        finally:
            engines.ENGINE_REGISTRY.pop("fake", None)


if __name__ == "__main__":
    unittest.main()
