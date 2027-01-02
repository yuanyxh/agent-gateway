"""read_url failures keep a concrete error_code in the retrieval trace."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.services.edge import routes as server
from agent_gateway.services.fetch import http
from agent_gateway.services.read import read_service
from agent_gateway.services.retrieval import trace as retrieval_trace


class ReadFailureTraceTest(unittest.TestCase):
    def test_invalid_url_returns_error_code(self) -> None:
        result = read_service.read_url("")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "invalid_url")

    def test_failure_error_code_reaches_trace(self) -> None:
        result = read_service.read_url("not a url")
        self.assertEqual(result["error_code"], "invalid_url")
        with mock.patch.object(retrieval_trace, "record") as record:
            server._record_web_trace(
                "read_url", "not a url", result, 0.0, status="error"
            )
        self.assertEqual(record.call_args[0][0]["error"], "invalid_url")

    def test_success_trace_has_no_error_key(self) -> None:
        payload = {
            "ok": True,
            "id": "d" * 16,
            "url": "https://d.example",
            "title": "D",
        }
        with mock.patch.object(retrieval_trace, "record") as record:
            server._record_web_trace(
                "read_url", "https://d.example", payload, 0.0, status="ok"
            )
        self.assertNotIn("error", record.call_args[0][0])

    def test_all_tiers_failed_maps_its_code(self) -> None:
        payload = {"ok": False, "error_code": "all_tiers_failed", "attempts": []}
        with mock.patch.object(retrieval_trace, "record") as record:
            server._record_web_trace(
                "read_url", "https://x", payload, 0.0, status="error"
            )
        self.assertEqual(record.call_args[0][0]["error"], "all_tiers_failed")

    def test_paywall_exception_is_terminal_and_classified(self) -> None:
        from agent_gateway.services.fetch import http

        with mock.patch.object(
            read_service, "_fetch_local", side_effect=http.Paywall("subscription")
        ):
            result = read_service.read_url("https://lwn.example/article")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "paywall")
        self.assertEqual(result["failure_kind"], "paywall")
        self.assertEqual(
            read_service._exception_code(http.Paywall("p")), ("paywall", True)
        )

    def test_short_body_is_discarded_by_length_only(self) -> None:
        self.assertEqual(read_service._assess(""), "empty")
        self.assertEqual(read_service._assess("short body"), "short")
        self.assertEqual(
            read_service._assess("A normal technical article about systems. " * 10),
            "ok",
        )
        self.assertEqual(
            read_service._dominant_failure([{"status": "short"}]), "too_short"
        )
        self.assertEqual(
            read_service._dominant_failure([{"error_code": "paywall"}]), "paywall"
        )
        self.assertEqual(
            read_service._dominant_failure([{"error_code": "http_403"}]), "blocked"
        )
        self.assertEqual(
            read_service._exception_code(http.Blocked("challenge status 202")),
            ("blocked", True),
        )

    def test_all_tiers_short_returns_failure(self) -> None:
        with mock.patch.object(
            read_service,
            "_fetch_local",
            return_value=("https://x.example", "too short"),
        ):
            result = read_service.read_url("https://x.example")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "all_tiers_failed")
        self.assertEqual(result["failure_kind"], "too_short")
        attempts = cast(list[dict[str, Any]], result["attempts"])
        self.assertEqual(attempts[0]["status"], "short")


class RendererFailureTest(unittest.TestCase):
    def _run_failure(
        self, page: dict[str, object], stderr: str = ""
    ) -> tuple[str, str]:
        proc = SimpleNamespace(
            returncode=1,
            stdout=json.dumps(page) + "\n",
            stderr=stderr,
        )
        with (
            mock.patch.object(
                read_service,
                "_renderer_spec",
                return_value=read_service.RendererSpec(("renderer",)),
            ),
            mock.patch(
                "agent_gateway.services.read.read_service.subprocess.run",
                return_value=proc,
            ),
        ):
            with self.assertRaises(read_service.RenderError) as caught:
                read_service._fetch_rendered("https://example.com")
        return caught.exception.code, str(caught.exception)

    def test_timeout_status_maps_to_render_timeout_code(self) -> None:
        code, message = self._run_failure(
            {
                "ok": False,
                "status": "render_timeout",
                "error": "render timed out",
            }
        )
        self.assertEqual(code, "render_timeout")
        self.assertIn("render_timeout", message)
        self.assertIn("render timed out", message)

    def test_network_status_maps_to_network_error_code(self) -> None:
        code, message = self._run_failure(
            {
                "ok": False,
                "status": "network_error",
                "error": "host unreachable",
            }
        )
        self.assertEqual(code, "network_error")
        self.assertIn("host unreachable", message)

    def test_other_status_keeps_renderer_status_and_error(self) -> None:
        code, message = self._run_failure(
            {"ok": False, "status": "empty", "error": "no text extracted"}
        )
        self.assertEqual(code, "render_failed")
        self.assertIn("empty", message)
        self.assertIn("no text extracted", message)

    def test_non_json_failure_falls_back_to_stderr(self) -> None:
        proc = SimpleNamespace(returncode=2, stdout="", stderr="boom\n")
        with (
            mock.patch.object(
                read_service,
                "_renderer_spec",
                return_value=read_service.RendererSpec(("renderer",)),
            ),
            mock.patch(
                "agent_gateway.services.read.read_service.subprocess.run",
                return_value=proc,
            ),
        ):
            with self.assertRaises(read_service.RenderError) as caught:
                read_service._fetch_rendered("https://example.com")
        self.assertEqual(caught.exception.code, "render_failed")
        self.assertIn("renderer exit 2: boom", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
