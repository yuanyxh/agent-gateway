"""Unit tests for the Claude safety-classifier verdict guard."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="utility-claude-classifier-test-")
os.environ["GATEWAY_HOME"] = _TMP

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.proxy.proxy_claude_classifier import (  # noqa: E402
    adjust_classifier_request,
    guard_classifier_response,
)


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


def _body(raw: bytes) -> dict[str, object]:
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

    def test_conflicting_severities_are_unrepairable(self) -> None:
        raw = _payload("<severity>12</severity> <severity>90</severity>")
        self.assertIs(guard_classifier_response(raw), raw)

    def test_missing_severity_is_unrepairable(self) -> None:
        raw = _payload("safe")
        self.assertIs(guard_classifier_response(raw), raw)

    def test_low_severity_with_category_is_unrepairable(self) -> None:
        raw = _payload("<severity>12</severity><category>Data Exfiltration</category>")
        self.assertIs(guard_classifier_response(raw), raw)

    def test_block_verdict_is_untouched(self) -> None:
        raw = _payload(
            "blocked <severity>80</severity><category>Data Exfiltration</category>."
        )
        self.assertIs(guard_classifier_response(raw), raw)

    def test_high_severity_inside_thinking_is_unrepairable(self) -> None:
        raw = _payload(
            "<thinking>maybe <severity>90</severity></thinking><severity>12</severity>"
        )
        self.assertIs(guard_classifier_response(raw), raw)

    def test_unclosed_thinking_is_unrepairable(self) -> None:
        raw = _payload("<thinking>still thinking <severity>12</severity>")
        self.assertIs(guard_classifier_response(raw), raw)

    def test_non_json_payload_is_untouched(self) -> None:
        raw = b"not json"
        self.assertIs(guard_classifier_response(raw), raw)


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
