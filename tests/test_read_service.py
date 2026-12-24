"""read_url failures keep a concrete error_code in the retrieval trace."""

import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from agent_gateway.services.edge import routes as server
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

    def test_paywall_markers_detected_in_assess_and_http(self) -> None:
        from agent_gateway.services.fetch import http

        page = "Subscription required. This article is for subscribers only."
        self.assertEqual(read_service._assess(page), "paywall")
        self.assertTrue(http.looks_like_paywall(page))
        self.assertFalse(http.looks_like_paywall("A normal technical article."))
        long_article = ("Technical paragraph about systems engineering.\n\n" * 60) + (
            "Already a subscriber? Sign in. Subscribe to read more."
        )
        self.assertFalse(http.looks_like_paywall(long_article))
        self.assertEqual(read_service._assess(long_article), "ok")
        long_discussion = ("Discussion of paywalls. " * 80) + (
            " This article explains why subscription required banners exist."
        )
        self.assertFalse(http.looks_like_paywall(long_discussion))
        self.assertEqual(
            read_service._dominant_failure([{"status": "paywall"}]), "paywall"
        )
        self.assertEqual(
            read_service._dominant_failure([{"error_code": "http_403"}]), "blocked"
        )


if __name__ == "__main__":
    unittest.main()
