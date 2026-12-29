"""tool_output_log output_text is unfiltered; output_text_raw stays empty."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from agent_gateway.services.proxy import usage_constants, usage_db, usage_extract
from agent_gateway.services.proxy import usage_record


class ToolOutputRawExtractionTest(unittest.TestCase):
    def test_anthropic_preserves_raw_text_and_leaves_raw_empty(self) -> None:
        raw = "<system-reminder>secret</system-reminder>visible text"
        body = {
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t1", "name": "Read"}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": raw,
                        }
                    ],
                },
            ]
        }
        items = usage_extract.extract_tool_outputs(body)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["tool_name"], "Read")
        self.assertEqual(items[0]["output_text"], raw)
        self.assertEqual(items[0]["output_text_raw"], "")
        self.assertEqual(items[0]["is_error"], 0)

    def test_anthropic_explicit_tool_error_is_failure(self) -> None:
        body = {
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t1", "name": "Read"}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": "failed",
                            "is_error": True,
                        }
                    ],
                },
            ]
        }
        items = usage_extract.extract_tool_outputs(body)
        self.assertEqual(items[0]["is_error"], 1)

    def test_openai_preserves_injected_rules_and_leaves_raw_empty(self) -> None:
        raw = "--rule_start\ninternal rules\n--rule_end\nremaining output"
        body = {
            "messages": [
                {"role": "tool", "tool_call_id": "c1", "content": raw},
            ]
        }
        items = usage_extract.extract_tool_outputs(body, api_format="openai")
        self.assertEqual(items[0]["output_text"], raw)
        self.assertEqual(items[0]["output_text_raw"], "")

    def test_record_writes_raw_only_when_different(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"GATEWAY_HOME": tmp}):
                usage_db.init_tool_output_db()
                usage_record.record_tool_outputs(
                    [
                        {
                            "tool_name": "A",
                            "tool_call_id": "same",
                            "output_text": "x",
                            "output_text_raw": "x",
                        },
                        {
                            "tool_name": "B",
                            "tool_call_id": "diff",
                            "output_text": "filtered",
                            "output_text_raw": "raw-before-filter",
                        },
                        {
                            "tool_name": "C",
                            "tool_call_id": "legacy",
                            "output_text": "old consumer",
                        },
                    ],
                    api_usage_id=1,
                )
                with sqlite3.connect(usage_constants.tool_output_db_path()) as conn:
                    rows = conn.execute(
                        "SELECT tool_call_id, output_text, output_text_raw "
                        "FROM tool_output_log ORDER BY id"
                    ).fetchall()
        self.assertEqual(
            rows,
            [
                ("same", "x", ""),
                ("diff", "filtered", "raw-before-filter"),
                ("legacy", "old consumer", ""),
            ],
        )


if __name__ == "__main__":
    unittest.main()
