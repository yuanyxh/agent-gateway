"""Tests for the shared JSON-RPC helper used by maintenance scripts."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


common = _load("_common_under_test", "scripts/_common.py")


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


class JsonRpcPayloadTest(unittest.TestCase):
    def test_plain_json_body(self) -> None:
        body = json.dumps(_payload({"content": []}))
        self.assertEqual(common.jsonrpc_payload(body), _payload({"content": []}))

    def test_sse_picks_last_response(self) -> None:
        first = {"jsonrpc": "2.0", "method": "progress"}
        second = _payload({"content": []})
        raw = (
            f"event: message\ndata: {json.dumps(first)}\n\n"
            f"event: message\ndata: {json.dumps(second)}\n\n"
        )
        self.assertEqual(common.jsonrpc_payload(raw), second)

    def test_missing_response_raises(self) -> None:
        with self.assertRaises(ValueError):
            common.jsonrpc_payload("event: message\ndata: {}\n\n")


class CallToolTest(unittest.TestCase):
    def test_reads_json_text_content(self) -> None:
        payload = _payload({"content": [{"text": '{"status": "ok"}'}]})
        with mock.patch.object(common, "_request", return_value=payload):
            result = common.call_tool("http://example", "recall", {"query": "q"})
        self.assertEqual(result, {"status": "ok"})

    def test_is_error_raises(self) -> None:
        payload = _payload({"content": [{"text": "boom"}], "isError": True})
        with mock.patch.object(common, "_request", return_value=payload):
            with self.assertRaises(RuntimeError):
                common.call_tool("http://example", "recall", {})

    def test_retries_then_returns(self) -> None:
        payload = _payload({"content": [{"text": '{"ok": true}'}]})
        with (
            mock.patch.object(
                common, "_request", side_effect=[OSError("down"), payload]
            ),
            mock.patch.object(common.time, "sleep") as sleep,
        ):
            result = common.call_tool(
                "http://example", "recall", {}, retries=1, retry_delay=0.5
            )
        self.assertEqual(result, {"ok": True})
        sleep.assert_called_once_with(0.5)


if __name__ == "__main__":
    unittest.main()
