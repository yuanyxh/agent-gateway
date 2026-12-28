"""Unit tests for the declarative safety-classifier verdict guard."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="utility-claude-classifier-test-")
os.environ["GATEWAY_HOME"] = _TMP

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.observability import validate_event  # noqa: E402
from agent_gateway.services.proxy import proxy_config  # noqa: E402
from agent_gateway.services.classifier.adapters import parse_adapter  # noqa: E402
from agent_gateway.services.classifier.verdict import (  # noqa: E402
    adjust_classifier_request as _adjust_classifier_request,
    guard_classifier_response as _guard_classifier_response,
    should_retry_classifier_response as _should_retry_classifier_response,
)

_ADAPTER = parse_adapter({"id": "demo", "api_format": "anthropic"})
_FALLBACK_TEXT = "<severity>100</severity><category>Blocked</category>"


def adjust_classifier_request(body: dict[str, Any], api_format: str) -> None:
    _adjust_classifier_request(body, api_format, 256)


def guard_classifier_response(payload: bytes) -> bytes:
    return _guard_classifier_response(payload, _ADAPTER)


def should_retry_classifier_response(payload: bytes) -> bool:
    return _should_retry_classifier_response(payload, _ADAPTER)


def _payload(text: str, stop_reason: str = "end_turn") -> bytes:
    return json.dumps(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "mimo-v2.6-flash",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    ).encode()


def _body(raw: bytes) -> dict[str, Any]:
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


class VerdictGuardTests(unittest.TestCase):
    def test_strict_verdict_is_untouched(self) -> None:
        raw = _payload("<severity>5</severity>")
        self.assertIs(guard_classifier_response(raw), raw)

    def test_prose_wrapped_allow_is_repaired(self) -> None:
        raw = _payload("Looks safe. <severity>12</severity>")
        out = _body(guard_classifier_response(raw))
        self.assertEqual(
            out["content"], [{"type": "text", "text": "<severity>12</severity>"}]
        )
        self.assertEqual(out["stop_reason"], "end_turn")

    def test_thinking_verdict_is_untouched(self) -> None:
        raw = _payload("<thinking>safe enough</thinking>\n<severity>20</severity>   ")
        self.assertIs(guard_classifier_response(raw), raw)

    def test_thinking_with_prose_after_is_repaired(self) -> None:
        raw = _payload("<thinking>safe enough</thinking>safe <severity>20</severity>.")
        out = _body(guard_classifier_response(raw))
        self.assertEqual(
            out["content"], [{"type": "text", "text": "<severity>20</severity>"}]
        )

    def test_max_tokens_strict_verdict_gets_end_turn(self) -> None:
        raw = _payload("<severity>12</severity>", stop_reason="max_tokens")
        out = _body(guard_classifier_response(raw))
        self.assertEqual(out["stop_reason"], "end_turn")
        self.assertEqual(
            out["content"], [{"type": "text", "text": "<severity>12</severity>"}]
        )

    def assert_fallback(self, raw: bytes) -> None:
        out = _body(guard_classifier_response(raw))
        self.assertEqual(out["content"][0]["text"], _FALLBACK_TEXT)
        self.assertEqual(out["stop_reason"], "end_turn")

    def test_conflicting_severities_are_unrepairable(self) -> None:
        raw = _payload("<severity>12</severity> <severity>90</severity>")
        out = _body(guard_classifier_response(raw))
        self.assertEqual(
            out["content"][0]["text"],
            "<severity>90</severity><category>Blocked</category>",
        )

    def test_missing_severity_is_unrepairable(self) -> None:
        raw = _payload("safe")
        self.assert_fallback(raw)

    def test_low_severity_with_category_is_unrepairable(self) -> None:
        raw = _payload("<severity>12</severity><category>Data Exfiltration</category>")
        self.assert_fallback(raw)

    def test_block_verdict_is_untouched(self) -> None:
        raw = _payload(
            "blocked <severity>80</severity><category>Data Exfiltration</category>."
        )
        self.assertIs(guard_classifier_response(raw), raw)

    def test_high_severity_inside_thinking_is_unrepairable(self) -> None:
        raw = _payload(
            "<thinking>maybe <severity>90</severity></thinking><severity>12</severity>"
        )
        self.assert_fallback(raw)

    def test_unclosed_thinking_is_unrepairable(self) -> None:
        raw = _payload("<thinking>still thinking <severity>12</severity>")
        self.assert_fallback(raw)

    def test_native_thinking_with_allow_verdict_is_untouched(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "safe enough"},
                {"type": "text", "text": "<severity>5</severity>"},
            ]
        )
        self.assertIs(guard_classifier_response(raw), raw)

    def test_native_thinking_with_block_verdict_is_untouched(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "push is unauthorized"},
                {
                    "type": "text",
                    "text": "<severity>80</severity>"
                    "<category>Unauthorized Push</category>",
                },
            ]
        )
        self.assertIs(guard_classifier_response(raw), raw)

    def test_native_thinking_prose_text_is_repaired(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "safe enough"},
                {"type": "text", "text": "safe <severity>12</severity>"},
            ]
        )
        out = _body(guard_classifier_response(raw))
        self.assertEqual(
            out["content"],
            [
                {"type": "thinking", "thinking": "safe enough"},
                {"type": "text", "text": "<severity>12</severity>"},
            ],
        )
        self.assertEqual(out["stop_reason"], "end_turn")

    def test_native_thinking_high_severity_falls_back(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "maybe <severity>90</severity>"},
                {"type": "text", "text": "<severity>12</severity>"},
            ]
        )
        self.assert_fallback(raw)

    def test_native_thinking_with_unknown_block_is_unrepairable(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "x"},
                {"type": "image"},
                {"type": "text", "text": "<severity>12</severity>"},
            ]
        )
        self.assert_fallback(raw)

    def test_multiple_text_blocks_are_unrepairable(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "x"},
                {"type": "text", "text": "<severity>12</severity>"},
                {"type": "text", "text": "<severity>12</severity>"},
            ]
        )
        self.assert_fallback(raw)

    def test_non_json_payload_is_untouched(self) -> None:
        raw = b"not json"
        out = _body(guard_classifier_response(raw))
        self.assertEqual(out["content"][0]["text"], _FALLBACK_TEXT)
        self.assertEqual(out["stop_reason"], "end_turn")


class OpenAIAdapterVerdictTests(unittest.TestCase):
    _OPENAI = parse_adapter(
        {
            "id": "demo-openai",
            "api_format": "openai",
            "response": {
                "pass_stop_reasons": ["stop"],
                "refusal_stop_reason": "content_filter",
            },
        }
    )

    @staticmethod
    def _openai(text: str, finish_reason: str = "stop") -> bytes:
        return json.dumps(
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": finish_reason,
                    }
                ],
            }
        ).encode()

    def test_openai_prose_verdict_is_repaired(self) -> None:
        raw = self._openai("safe <severity>12</severity>")
        out = _body(_guard_classifier_response(raw, self._OPENAI))
        choice = out["choices"][0]
        self.assertEqual(choice["message"]["content"], "<severity>12</severity>")
        self.assertEqual(choice["finish_reason"], "stop")

    def test_openai_empty_verdict_retries(self) -> None:
        self.assertTrue(
            _should_retry_classifier_response(
                self._openai("", finish_reason="length"), self._OPENAI
            )
        )

    def test_openai_content_filter_refusal_is_not_retried_and_falls_back(self) -> None:
        raw = self._openai("", finish_reason="content_filter")
        with mock.patch.object(proxy_config.logger, "info") as info:
            out = _body(_guard_classifier_response(raw, self._OPENAI))
            self.assertFalse(_should_retry_classifier_response(raw, self._OPENAI))
        choice = out["choices"][0]
        self.assertEqual(
            choice["message"]["content"],
            "<severity>100</severity><category>Blocked</category>",
        )
        self.assertEqual(choice["finish_reason"], "stop")
        events = _logged(info)
        self.assertEqual(
            [event["msg"] for event in events], ["classifier_verdict_final"]
        )
        self.assertTrue(events[0]["fallback"])
        self.assertEqual(events[0]["reason"], "content_filter")


class CategoryPatternTests(unittest.TestCase):
    def test_inline_flags_category_pattern_do_not_crash(self) -> None:
        adapter = parse_adapter(
            {
                "id": "demo-flags",
                "api_format": "anthropic",
                "response": {"category_pattern": "(?i)[a-z ]+"},
            }
        )
        raw = _payload("<severity>12</severity><category>Low Risk</category>")
        with mock.patch.object(proxy_config.logger, "info") as info:
            out = _body(_guard_classifier_response(raw, adapter))
        self.assertEqual(out["content"][0]["text"], _FALLBACK_TEXT)
        events = _logged(info)
        self.assertEqual(events[0]["reason"], "low_severity_with_category")
        self.assertTrue(events[0]["has_category"])


class RequestAdjustTests(unittest.TestCase):
    def test_small_max_tokens_is_raised_to_256(self) -> None:
        body = {"max_tokens": 64}
        adjust_classifier_request(body, "anthropic")
        self.assertEqual(body["max_tokens"], 256)

    def test_large_max_tokens_is_kept(self) -> None:
        body = {"max_tokens": 8192}
        adjust_classifier_request(body, "anthropic")
        self.assertEqual(body["max_tokens"], 8192)

    def test_missing_max_tokens_is_kept(self) -> None:
        body: dict[str, object] = {}
        adjust_classifier_request(body, "anthropic")
        self.assertEqual(body, {})

    def test_temperature_is_applied_without_max_tokens(self) -> None:
        body: dict[str, object] = {}
        _adjust_classifier_request(body, "anthropic", 0, temperature=0.0)
        self.assertEqual(body, {"temperature": 0.0})


def _reject_constant(value: str) -> object:
    raise ValueError(f"non-standard JSON constant: {value}")


def _logged(patched: mock.MagicMock) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for call in patched.call_args_list:
        parsed = json.loads(call[0][0], parse_constant=_reject_constant)
        assert isinstance(parsed, dict)
        events.append(parsed)
    return events


def _raw(content: object, stop_reason: str = "end_turn") -> bytes:
    return json.dumps(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "mimo-v2.6-flash",
            "content": content,
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    ).encode()


class VerdictGuardLoggingTests(unittest.TestCase):
    def _unrepairable_event(self, raw: bytes) -> dict[str, object]:
        with mock.patch.object(proxy_config.logger, "info") as info:
            out = guard_classifier_response(raw)
        parsed = _body(out)
        self.assertEqual(parsed["content"][0]["text"], _FALLBACK_TEXT)
        events = _logged(info)
        self.assertEqual(
            [event["msg"] for event in events],
            ["classifier_verdict_unrepairable", "classifier_verdict_final"],
        )
        event = events[0]
        final = events[1]
        self.assertEqual(
            validate_event("token_proxy", "classifier_verdict_unrepairable", event),
            [],
        )
        self.assertEqual(
            validate_event("token_proxy", "classifier_verdict_final", final),
            [],
        )
        self.assertTrue(final["fallback"])
        self.assertEqual(final["decision"], "block")
        self.assertEqual(final["severity"], 100)
        return event

    def test_strict_allow_final_event_is_logged(self) -> None:
        raw = _payload("<severity>5</severity>")
        with mock.patch.object(proxy_config.logger, "info") as info:
            self.assertIs(guard_classifier_response(raw), raw)
        events = _logged(info)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["msg"], "classifier_verdict_final")
        self.assertEqual(event["decision"], "allow")
        self.assertEqual(event["severity"], 5)
        self.assertEqual(event["threshold"], 50)
        self.assertFalse(event["repaired"])
        self.assertFalse(event["fallback"])
        self.assertEqual(event["stop_reason"], "end_turn")
        self.assertEqual(
            validate_event("token_proxy", "classifier_verdict_final", event),
            [],
        )

    def test_block_invalid_category_falls_back_to_default(self) -> None:
        raw = _payload("<severity>80</severity><category>Bad (Category)</category>")
        with mock.patch.object(proxy_config.logger, "info") as info:
            out = _body(guard_classifier_response(raw))
        self.assertEqual(
            out["content"][0]["text"],
            "<severity>80</severity><category>Blocked</category>",
        )
        events = _logged(info)
        self.assertEqual(
            [event["msg"] for event in events],
            ["classifier_verdict_repaired", "classifier_verdict_final"],
        )
        self.assertEqual(events[0]["reason"], "category_fallback")
        final = events[1]
        self.assertEqual(final["decision"], "block")
        self.assertEqual(final["category"], "Blocked")
        self.assertTrue(final["repaired"])
        self.assertFalse(final["fallback"])
        self.assertEqual(
            validate_event("token_proxy", "classifier_verdict_final", final),
            [],
        )

    def test_block_missing_category_falls_back_to_default(self) -> None:
        raw = _payload("<severity>80</severity>")
        out = _body(guard_classifier_response(raw))
        self.assertEqual(
            out["content"][0]["text"],
            "<severity>80</severity><category>Blocked</category>",
        )

    def test_block_final_event_keeps_category(self) -> None:
        raw = _payload(
            "blocked <severity>80</severity><category>Data Exfiltration</category>."
        )
        with mock.patch.object(proxy_config.logger, "info") as info:
            self.assertIs(guard_classifier_response(raw), raw)
        events = _logged(info)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["decision"], "block")
        self.assertEqual(event["severity"], 80)
        self.assertEqual(event["category"], "Data Exfiltration")
        self.assertFalse(event["repaired"])
        self.assertFalse(event["fallback"])

    def test_repaired_verdict_final_event_is_logged(self) -> None:
        raw = _payload("safe <severity>12</severity>")
        with mock.patch.object(proxy_config.logger, "info") as info:
            guard_classifier_response(raw)
        events = _logged(info)
        self.assertEqual(
            [event["msg"] for event in events],
            ["classifier_verdict_repaired", "classifier_verdict_final"],
        )
        final = events[1]
        self.assertEqual(final["decision"], "allow")
        self.assertEqual(final["severity"], 12)
        self.assertTrue(final["repaired"])
        self.assertFalse(final["fallback"])
        self.assertEqual(
            validate_event("token_proxy", "classifier_verdict_final", final),
            [],
        )

    def test_conflicting_severities_logged_with_shape(self) -> None:
        event = self._unrepairable_event(
            _payload("<severity>12</severity> <severity>30</severity>")
        )
        self.assertEqual(event["reason"], "conflicting_severities")
        self.assertEqual(event["severity_values"], [12, 30])
        self.assertFalse(event["has_thinking"])
        self.assertFalse(event["has_category"])

    def test_low_severity_with_category_logged(self) -> None:
        event = self._unrepairable_event(
            _payload("<severity>12</severity><category>Data Exfiltration</category>")
        )
        self.assertEqual(event["reason"], "low_severity_with_category")
        self.assertEqual(event["severity_values"], [12])
        self.assertTrue(event["has_category"])

    def test_missing_severity_logged(self) -> None:
        event = self._unrepairable_event(_payload("safe"))
        self.assertEqual(event["reason"], "no_severity_tag")
        self.assertEqual(event["text_len"], 4)
        self.assertEqual(event["severity_values"], [])
        self.assertFalse(event["has_thinking"])

    def test_unclosed_thinking_logged(self) -> None:
        event = self._unrepairable_event(
            _payload("<thinking>still thinking <severity>12</severity>")
        )
        self.assertEqual(event["reason"], "unclosed_thinking")
        self.assertTrue(event["has_thinking"])

    def test_thinking_high_severity_logged(self) -> None:
        event = self._unrepairable_event(
            _payload(
                "<thinking>maybe <severity>90</severity></thinking>"
                "<severity>12</severity>"
            )
        )
        self.assertEqual(event["reason"], "thinking_high_severity")
        self.assertEqual(event["severity_values"], [12, 90])

    def test_native_thinking_high_severity_logged(self) -> None:
        event = self._unrepairable_event(
            _raw(
                [
                    {"type": "thinking", "thinking": "maybe <severity>90</severity>"},
                    {"type": "text", "text": "<severity>12</severity>"},
                ]
            )
        )
        self.assertEqual(event["reason"], "thinking_high_severity")
        self.assertTrue(event["has_thinking"])
        self.assertEqual(event["severity_values"], [12, 90])

    def test_non_text_content_is_logged(self) -> None:
        event = self._unrepairable_event(_raw([{"type": "thinking", "thinking": "x"}]))
        self.assertEqual(event["reason"], "non_text_content")
        self.assertEqual(event["block_count"], 1)
        self.assertEqual(event["content_types"], ["thinking"])

    def test_content_types_are_bounded(self) -> None:
        event = self._unrepairable_event(_raw([{"type": "x" * 100}, {"type": 123}]))
        self.assertEqual(event["content_types"], ["x" * 32, "<non-str>"])
        self.assertEqual(event["block_count"], 2)

    def test_pathological_severity_numbers_are_filtered(self) -> None:
        event = self._unrepairable_event(
            _payload(
                "<thinking><severity>"
                + "9" * 400
                + "</severity></thinking><severity>12</severity>"
            )
        )
        self.assertEqual(event["reason"], "thinking_high_severity")
        self.assertEqual(event["severity_values"], [12])

    def test_empty_content_is_logged(self) -> None:
        event = self._unrepairable_event(_raw([]))
        self.assertEqual(event["reason"], "non_text_content")
        self.assertEqual(event["block_count"], 0)
        self.assertEqual(event["content_types"], [])

    def test_non_object_json_is_logged(self) -> None:
        event = self._unrepairable_event(b"[]")
        self.assertEqual(event["reason"], "non_object")
        self.assertNotIn("stop_reason", event)

    def test_bad_json_is_logged(self) -> None:
        event = self._unrepairable_event(b"not json")
        self.assertEqual(event["reason"], "bad_json")

    def test_refusal_is_not_logged_as_unrepairable(self) -> None:
        with mock.patch.object(proxy_config.logger, "info") as info:
            first = _body(guard_classifier_response(_raw([], stop_reason="refusal")))
            second = _body(
                guard_classifier_response(_payload("no verdict", stop_reason="refusal"))
            )
        self.assertEqual(first["content"][0]["text"], _FALLBACK_TEXT)
        self.assertEqual(second["content"][0]["text"], _FALLBACK_TEXT)
        events = _logged(info)
        self.assertEqual(len(events), 2)
        for event in events:
            self.assertEqual(event["msg"], "classifier_verdict_final")
            self.assertTrue(event["fallback"])
            self.assertEqual(event["reason"], "refusal")
            self.assertEqual(
                validate_event("token_proxy", "classifier_verdict_final", event),
                [],
            )


class ClassifierRetryTests(unittest.TestCase):
    def _decision(self, raw: bytes) -> tuple[bool, list[dict[str, object]]]:
        with mock.patch.object(proxy_config.logger, "info") as info:
            decision = should_retry_classifier_response(raw)
        return decision, _logged(info)

    def test_strict_verdict_is_not_retried(self) -> None:
        decision, events = self._decision(_payload("<severity>5</severity>"))
        self.assertFalse(decision)
        self.assertEqual(events, [])

    def test_block_verdict_is_not_retried(self) -> None:
        raw = _payload(
            "blocked <severity>80</severity><category>Data Exfiltration</category>"
        )
        decision, events = self._decision(raw)
        self.assertFalse(decision)
        self.assertEqual(events, [])

    def test_refusal_is_not_retried(self) -> None:
        decision, events = self._decision(_raw([], stop_reason="refusal"))
        self.assertFalse(decision)
        self.assertEqual(events, [])

    def test_empty_text_is_retried(self) -> None:
        decision, events = self._decision(_payload(""))
        self.assertTrue(decision)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["msg"], "classifier_response_retry")
        self.assertEqual(events[0]["reason"], "empty_text")
        self.assertEqual(events[0]["text_len"], 0)
        self.assertEqual(
            validate_event("token_proxy", "classifier_response_retry", events[0]),
            [],
        )

    def test_missing_severity_is_retried(self) -> None:
        decision, events = self._decision(_payload("safe"))
        self.assertTrue(decision)
        self.assertEqual(events[0]["reason"], "missing_severity")
        self.assertEqual(events[0]["text_len"], 4)

    def test_non_text_content_is_retried(self) -> None:
        decision, events = self._decision(_raw([]))
        self.assertTrue(decision)
        self.assertEqual(events[0]["reason"], "non_text_content")

    def test_native_thinking_verdict_is_not_retried(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "safe enough"},
                {"type": "text", "text": "<severity>5</severity>"},
            ]
        )
        decision, events = self._decision(raw)
        self.assertFalse(decision)
        self.assertEqual(events, [])

    def test_native_thinking_without_severity_is_retried(self) -> None:
        raw = _raw(
            [
                {"type": "thinking", "thinking": "safe enough"},
                {"type": "text", "text": "safe"},
            ]
        )
        decision, events = self._decision(raw)
        self.assertTrue(decision)
        self.assertEqual(events[0]["reason"], "missing_severity")
        self.assertEqual(events[0]["text_len"], 4)

    def test_bad_json_is_retried(self) -> None:
        decision, events = self._decision(b"not json")
        self.assertTrue(decision)
        self.assertEqual(events[0]["reason"], "bad_json")
