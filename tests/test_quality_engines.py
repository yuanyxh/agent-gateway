import json
import sys
import unittest
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.prompt_template import parse_template  # noqa: E402
from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.quality import config as quality_config  # noqa: E402
from agent_gateway.services.quality import engines  # noqa: E402
from agent_gateway.services.quality.types import (  # noqa: E402
    ERROR_INVALID_RESPONSE,
    ERROR_LLM_UNAVAILABLE,
    EngineResult,
    QualityInput,
    QualityProfile,
)

ARTICLE_BODY = (
    "作者先记录了三种不同规模下的实验结果，并逐一比较了误差来源。\n\n"
    "进一步分析表明，缓存失效的主要原因是索引更新顺序与查询路径不一致。\n\n"
    "据此可以总结出一套可迁移的排查方法：先固定变量，再分段验证每一步假设。\n\n"
    "这些证据说明，只要在发布前核对数据结构与访问模式，就能减少大部分故障。"
)

EVIDENCE = [
    {"gate": "analysis", "quote": "作者先记录了三种不同规模下的实验结果"},
    {"gate": "mechanism", "quote": "缓存失效的主要原因是索引更新顺序与查询路径不一致"},
    {
        "gate": "evidence",
        "quote": "只要在发布前核对数据结构与访问模式，就能减少大部分故障",
    },
    {"gate": "value", "quote": "先固定变量，再分段验证每一步假设"},
]


def _cfg(**overrides: Any) -> quality_config.QualityConfig:
    return quality_config.QualityConfig(
        profiles={"default": quality_config.default_profile()},
        **overrides,
    )


def _long_article() -> str:
    paragraph = (
        "在梳理一次完整的迁移过程时，团队先把每个阶段的输入输出、失败条件和验证方式写成清单，"
        "再逐项比对历史记录中的差异。这样做的好处是能够把偶然现象与稳定规律分开，"
        "也能让后来的人顺着证据复核结论，而不是依赖口口相传的经验。"
    )
    return "\n\n".join([paragraph] * 4)


class RuleEngineTest(unittest.TestCase):
    def test_short_text_short_circuits_without_llm(self) -> None:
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

    def test_structural_gates_can_be_disabled(self) -> None:
        engine = engines.RuleEngine()
        cfg = _cfg(
            rules=quality_config.RuleConfig(
                min_chars=0, min_prose_chars=0, min_prose_ratio=0.0
            )
        )
        result = engine.evaluate(
            QualityInput(item_id="1", text="short"),
            quality_config.default_profile(),
            cfg,
            timeout=1.0,
        )
        self.assertFalse(result.short_circuit)
        self.assertIsNone(result.score)

    def test_link_heavy_and_low_line_variety_signals(self) -> None:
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

    def test_prose_article_passes_structure_gate(self) -> None:
        engine = engines.RuleEngine()
        result = engine.evaluate(
            QualityInput(item_id="1", text=_long_article()),
            quality_config.default_profile(),
            _cfg(),
            timeout=1.0,
        )
        self.assertTrue(result.ok)
        self.assertFalse(result.short_circuit)
        self.assertIsNone(result.score)

    def test_list_only_notes_short_circuit_as_little_prose(self) -> None:
        engine = engines.RuleEngine()
        text = "# 清单\n\n" + "\n".join(
            f"- 条目编号 {i}：记录一项准备工作" for i in range(40)
        )
        result = engine.evaluate(
            QualityInput(item_id="1", text=text),
            quality_config.default_profile(),
            _cfg(),
            timeout=1.0,
        )
        self.assertTrue(result.short_circuit)
        self.assertEqual(result.score, 0.0)
        self.assertIn("little_prose", result.signals)

    def test_reference_page_short_circuits_before_little_prose(self) -> None:
        engine = engines.RuleEngine()
        table = "\n".join(
            f"| 参数 {i} | 默认取值 {i} | 说明内容 {i} |" for i in range(40)
        )
        code = (
            "```sh\n"
            + "\n".join(f"run-command --option-{i}" for i in range(30))
            + "\n```"
        )
        text = (
            "# 示例项目\n\n"
            "一个用于演示文档结构的小型项目说明。\n\n"
            "## 参数表\n\n"
            f"{table}\n\n"
            "## 安装\n\n"
            f"{code}\n"
        )
        result = engine.evaluate(
            QualityInput(item_id="1", text=text),
            quality_config.default_profile(),
            _cfg(),
            timeout=1.0,
        )
        self.assertTrue(result.short_circuit)
        self.assertEqual(result.score, 0.0)
        self.assertIn("reference_like", result.signals)


class PromptContractTest(unittest.TestCase):
    def test_both_prompts_parse_and_declare_contract(self) -> None:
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
                set(tpl.json_keys),
                {
                    "kind",
                    "category",
                    "form",
                    "gates",
                    "evidence",
                    "type_checks",
                    "type_hits",
                    "dimensions",
                    "reasons",
                    "deduction",
                },
            )


class LLMEngineTest(unittest.TestCase):
    def _payload(
        self,
        score: int = 80,
        form: str = "article",
        gates: dict[str, bool] | None = None,
        evidence: list[dict[str, str]] | None = None,
        type_checks: dict[str, bool] | None = None,
        type_hits: list[dict[str, str]] | None = None,
        category: str = "text",
        dimension_overrides: dict[str, int] | None = None,
    ) -> str:
        if gates is None:
            gates = {name: True for name in engines.GATE_NAMES}
        dimensions = {
            "depth": score,
            "originality": score,
            "evidence": score,
            "density": score,
            "actionability": score,
        }
        if dimension_overrides:
            dimensions.update(dimension_overrides)
        return json.dumps(
            {
                "kind": "article",
                "category": category,
                "form": form,
                "gates": gates,
                "evidence": EVIDENCE if evidence is None else evidence,
                "type_checks": {} if type_checks is None else type_checks,
                "type_hits": [] if type_hits is None else type_hits,
                "dimensions": dimensions,
                "reasons": ["concrete analysis"],
                "deduction": "lacks benchmarks",
            },
            ensure_ascii=False,
        )

    def _evaluate(
        self,
        payload: str,
        *,
        text: str = ARTICLE_BODY,
        filter_types: Iterable[str] = (),
    ) -> tuple[EngineResult, mock.MagicMock]:
        engine = engines.LLMEngine()
        with mock.patch.object(llm_client, "chat", return_value=payload) as chat:
            result = engine.evaluate(
                QualityInput(
                    item_id="1",
                    text=text,
                    reason_language="zh",
                    filter_types=tuple(filter_types),
                ),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        return result, chat

    def _evaluate_with_logs(
        self,
        payload: str,
        *,
        text: str = ARTICLE_BODY,
        filter_types: Iterable[str] = (),
        attempts: int = 2,
    ) -> tuple[EngineResult, mock.MagicMock, str]:
        engine = engines.LLMEngine()
        cfg = _cfg(llm=quality_config.LlmConfig(max_attempts=attempts))
        with (
            mock.patch.object(llm_client, "chat", return_value=payload) as chat,
            mock.patch.object(engines.logger, "warning") as warning,
        ):
            result = engine.evaluate(
                QualityInput(
                    item_id="1",
                    text=text,
                    reason_language="zh",
                    filter_types=tuple(filter_types),
                ),
                quality_config.default_profile(),
                cfg,
                timeout=5.0,
            )
        messages: list[str] = []
        for call in warning.call_args_list:
            if call.args:
                messages.append(str(call.args[0]) % call.args[1:])
        return result, chat, "\n".join(messages)

    def test_grounded_article_scores_weighted_dimensions(self) -> None:
        result, chat = self._evaluate(
            self._payload(
                dimension_overrides={
                    "depth": 100,
                    "originality": 80,
                    "evidence": 60,
                    "density": 40,
                    "actionability": 20,
                },
                category="media",
            )
        )
        self.assertTrue(result.ok)
        expected = round(100 * 0.25 + 80 * 0.2 + 60 * 0.2 + 40 * 0.2 + 20 * 0.15, 1)
        self.assertEqual(result.score, expected)
        self.assertEqual(result.form, "article")
        self.assertEqual(result.deduction, "lacks benchmarks")
        self.assertEqual(result.signals, [])
        kwargs = chat.call_args.kwargs
        self.assertTrue(kwargs["disable_thinking"])
        self.assertEqual(kwargs["label"], "quality_score")

    def test_unknown_category_falls_back_to_other(self) -> None:
        result, _ = self._evaluate(self._payload(category="podcast"))
        self.assertTrue(result.ok)
        self.assertEqual(result.category, "other")

    def test_non_article_form_caps_score_and_adds_signal(self) -> None:
        result, _ = self._evaluate(self._payload(score=90, form="reference"))
        self.assertTrue(result.ok)
        self.assertEqual(result.score, 45.0)
        self.assertEqual(result.form, "reference")
        self.assertIn("non_article_form", result.signals)

    def test_ungrounded_quote_breaks_only_that_gate(self) -> None:
        evidence = [item for item in EVIDENCE if item["gate"] != "value"]
        result, _ = self._evaluate(self._payload(score=80, evidence=evidence))
        self.assertTrue(result.ok)
        self.assertEqual(result.score, 80.0)
        self.assertEqual(result.gates["value"], False)
        self.assertIn("gate_incomplete", result.signals)

    def test_paraphrased_or_short_quote_is_not_grounded(self) -> None:
        evidence = [
            {"gate": "analysis", "quote": "作者记录了实验结果的误差来源"},
            {"gate": "mechanism", "quote": ""},
        ]
        gates = {name: name == "analysis" for name in engines.GATE_NAMES}
        result, _ = self._evaluate(
            self._payload(score=80, gates=gates, evidence=evidence)
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.score, 55.0)
        self.assertTrue(all(not value for value in result.gates.values()))
        self.assertIn("gate_incomplete", result.signals)

    def test_type_checks_require_every_type_and_grounded_hit(self) -> None:
        payload = self._payload(
            type_checks={"发版公告": True, "广告": False},
            type_hits=[
                {
                    "type": "发版公告",
                    "quote": "作者先记录了三种不同规模下的实验结果",
                }
            ],
        )
        result, _ = self._evaluate(payload, filter_types=("发版公告", "广告"))
        self.assertTrue(result.ok)
        self.assertEqual(result.types, ["发版公告"])

    def test_type_checks_missing_entry_invalidates_response(self) -> None:
        payload = self._payload(type_checks={"发版公告": True})
        result, chat = self._evaluate(payload, filter_types=("发版公告", "广告"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, 2)

    def test_type_checks_unmatched_quote_invalidates_response(self) -> None:
        payload = self._payload(
            type_checks={"发版公告": False, "广告": True},
            type_hits=[{"type": "广告", "quote": "这句话并不存在于正文之中"}],
        )
        result, chat = self._evaluate(payload, filter_types=("发版公告", "广告"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, 2)

    def test_type_checks_missing_hit_for_true_flag_invalidates_response(self) -> None:
        payload = self._payload(type_checks={"发版公告": True, "广告": False})
        result, chat = self._evaluate(payload, filter_types=("发版公告", "广告"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, 2)

    def test_type_checks_empty_without_configured_types(self) -> None:
        payload = self._payload(
            type_checks={"发版公告": True},
            type_hits=[
                {
                    "type": "发版公告",
                    "quote": "作者先记录了三种不同规模下的实验结果",
                }
            ],
        )
        result, _ = self._evaluate(payload)
        self.assertTrue(result.ok)
        self.assertEqual(result.types, [])

    def test_missing_or_invalid_deduction_invalidates_response(self) -> None:
        mutations: list[Callable[[dict[str, Any]], object]] = [
            lambda d: d.pop("deduction"),
            lambda d: d.__setitem__("deduction", None),
        ]
        for mutate in mutations:
            parsed: dict[str, Any] = json.loads(self._payload())
            mutate(parsed)
            result, chat = self._evaluate(json.dumps(parsed))
            self.assertFalse(result.ok)
            self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
            self.assertEqual(chat.call_count, 2)

    def test_invalid_contract_fields_invalidate_response(self) -> None:
        cases: list[Callable[[dict[str, Any]], object]] = [
            lambda d: d.pop("form"),
            lambda d: d.__setitem__("form", 3),
            lambda d: d.__setitem__("gates", {"analysis": True}),
            lambda d: d.__setitem__("gates", "all"),
            lambda d: d.__setitem__("evidence", "quote"),
            lambda d: d.__setitem__("type_checks", "none"),
            lambda d: d.__setitem__("type_hits", "none"),
            lambda d: d.pop("category"),
        ]
        for mutate in cases:
            parsed: dict[str, Any] = json.loads(self._payload())
            mutate(parsed)
            result, chat = self._evaluate(json.dumps(parsed))
            self.assertFalse(result.ok)
            self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
            self.assertEqual(chat.call_count, 2)

    def test_invalid_json_retries_then_fails(self) -> None:
        engine = engines.LLMEngine()
        cfg = _cfg()
        with mock.patch.object(llm_client, "chat", return_value="not json") as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text=ARTICLE_BODY),
                quality_config.default_profile(),
                cfg,
                timeout=5.0,
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, cfg.llm.max_attempts)

    def test_invalid_json_response_logs_reason_attempt_and_no_secrets(self) -> None:
        secret_input = "SECRET_INPUT_BODY"
        secret_raw = "SECRET_RAW_RESPONSE"
        result, chat, logs = self._evaluate_with_logs(
            f"{secret_raw} not json",
            text=f"{ARTICLE_BODY}\n{secret_input}",
            attempts=3,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, 3)
        self.assertIn("reason=json_not_object", logs)
        self.assertIn("attempt=1/3", logs)
        self.assertIn("attempt=3/3", logs)
        self.assertNotIn(secret_input, logs)
        self.assertNotIn(secret_raw, logs)

    def test_missing_json_keys_log_includes_missing_keys_and_attempts(self) -> None:
        parsed = json.loads(self._payload())
        parsed.pop("deduction")
        secret_input = "SECRET_INPUT_BODY"
        secret_raw = "SECRET_RAW_RESPONSE"
        result, chat, logs = self._evaluate_with_logs(
            f"{secret_raw}\n{json.dumps(parsed)}",
            text=f"{ARTICLE_BODY}\n{secret_input}",
            attempts=2,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
        self.assertEqual(chat.call_count, 2)
        self.assertIn("reason=missing_json_keys", logs)
        self.assertIn("missing_keys=deduction", logs)
        self.assertIn("attempt=1/2", logs)
        self.assertIn("attempt=2/2", logs)
        self.assertNotIn(secret_input, logs)
        self.assertNotIn(secret_raw, logs)

    def test_invalid_field_parse_logs_field_names_without_secrets(self) -> None:
        cases: list[tuple[str, Callable[[dict[str, Any]], object]]] = [
            ("dimensions", lambda d: d.__setitem__("dimensions", {"depth": 120})),
            ("reasons", lambda d: d.__setitem__("reasons", "not-a-list")),
            ("deduction", lambda d: d.__setitem__("deduction", None)),
            ("category", lambda d: d.__setitem__("category", 3)),
            ("form", lambda d: d.__setitem__("form", 3)),
            ("gates", lambda d: d.__setitem__("gates", {"analysis": True})),
            ("evidence", lambda d: d.__setitem__("evidence", "quote")),
            ("type_checks", lambda d: d.__setitem__("type_checks", "none")),
        ]
        secret_input = "SECRET_INPUT_BODY"
        secret_raw = "SECRET_RAW_RESPONSE"
        for field, mutate in cases:
            with self.subTest(field=field):
                parsed: dict[str, Any] = json.loads(self._payload())
                mutate(parsed)
                result, chat, logs = self._evaluate_with_logs(
                    f"{secret_raw}\n{json.dumps(parsed)}",
                    text=f"{ARTICLE_BODY}\n{secret_input}",
                    attempts=2,
                )
                self.assertFalse(result.ok)
                self.assertEqual(result.error_code, ERROR_INVALID_RESPONSE)
                self.assertEqual(chat.call_count, 2)
                self.assertIn("reason=invalid_fields", logs)
                self.assertIn(f"fields={field}", logs)
                self.assertIn("attempt=1/2", logs)
                self.assertNotIn(secret_input, logs)
                self.assertNotIn(secret_raw, logs)

    def test_unverified_gate_logs_gate_name_without_secrets(self) -> None:
        evidence = [item for item in EVIDENCE if item["gate"] != "value"]
        secret_input = "SECRET_INPUT_BODY"
        secret_raw = "SECRET_RAW_RESPONSE"
        result, chat, logs = self._evaluate_with_logs(
            f"{secret_raw}\n{self._payload(evidence=evidence)}",
            text=f"{ARTICLE_BODY}\n{secret_input}",
            attempts=3,
        )
        self.assertTrue(result.ok)
        self.assertEqual(chat.call_count, 3)
        self.assertIn("reason=evidence_unverified", logs)
        self.assertIn("gates=value", logs)
        self.assertIn("attempt=1/3", logs)
        self.assertIn("attempt=2/3", logs)
        self.assertNotIn(secret_input, logs)
        self.assertNotIn(secret_raw, logs)

    def test_unconfigured_llm_does_not_retry(self) -> None:
        engine = engines.LLMEngine()
        err = llm_client.LLMClientError("not configured", kind="unconfigured")
        with mock.patch.object(llm_client, "chat", side_effect=err) as chat:
            result = engine.evaluate(
                QualityInput(item_id="1", text=ARTICLE_BODY),
                quality_config.default_profile(),
                _cfg(),
                timeout=5.0,
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, ERROR_LLM_UNAVAILABLE)
        self.assertEqual(chat.call_count, 1)


class RegistryTest(unittest.TestCase):
    def test_custom_engine_registration_and_unknown_skip(self) -> None:
        class FakeEngine:
            name = "fake"

            def evaluate(
                self,
                inp: QualityInput,
                profile: QualityProfile,
                cfg: quality_config.QualityConfig,
                *,
                timeout: float,
            ) -> EngineResult:
                return EngineResult(engine="fake", ok=True, score=50.0)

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
