import sys
import unittest
from pathlib import Path
from unittest import mock

from starlette.applications import Starlette
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.edge import app as edge_app  # noqa: E402
from agent_gateway.services.rest import routes as server_rest  # noqa: E402
from agent_gateway.services.quality import service as quality_service  # noqa: E402


class QualityRestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(Starlette(routes=server_rest.REST_ROUTES))

    def test_score_endpoint_returns_result_and_trace_header(self) -> None:
        payload = {
            "ok": True,
            "score": 80.0,
            "trace_id": "rt_test",
            "id": "x",
            "error_code": "",
        }
        with mock.patch.object(
            quality_service, "score_text", return_value=payload
        ) as score:
            response = self.client.post(
                "/api/quality/score",
                json={
                    "text": "body",
                    "title": "t",
                    "source": "s",
                    "profile": "default",
                    "reason_language": "zh",
                    "max_chars": 900,
                    "timeout": 12,
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["score"], 80.0)
        self.assertEqual(response.headers["X-Trace-Id"], "rt_test")
        kwargs = score.call_args.kwargs
        self.assertEqual(kwargs["text"], "body")
        self.assertEqual(kwargs["max_chars"], 900)
        self.assertEqual(kwargs["timeout"], 12.0)

    def test_score_endpoint_rejects_invalid_body(self) -> None:
        response = self.client.post(
            "/api/quality/score",
            content=b"[]",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.json()["error_code"], "invalid_request")

    def test_score_batch_preserves_ids_and_handles_options(self) -> None:
        payload = {
            "ok": True,
            "trace_id": "rt_b",
            "results": [{"id": "a", "ok": True, "score": 70.0}],
            "stats": {"total": 1, "ok": 1, "failed": 0},
            "error_code": "",
        }
        with mock.patch.object(
            quality_service, "score_batch", return_value=payload
        ) as batch:
            response = self.client.post(
                "/api/quality/score_batch",
                json={
                    "items": [{"id": "a", "text": "body"}],
                    "profile": "default",
                    "timeout": 30,
                    "concurrency": 3,
                },
            )
        self.assertEqual(response.json()["results"][0]["id"], "a")
        args, kwargs = batch.call_args
        self.assertEqual(args[0][0]["id"], "a")
        self.assertEqual(kwargs["concurrency"], 3)
        self.assertEqual(kwargs["timeout"], 30.0)

    def test_score_batch_rejects_missing_items(self) -> None:
        response = self.client.post("/api/quality/score_batch", json={"items": "x"})
        self.assertEqual(response.json()["error_code"], "invalid_request")

    def test_stats_endpoint_clamps_days(self) -> None:
        with mock.patch.object(
            quality_service, "stats", return_value={"total": 0}
        ) as stats:
            response = self.client.get("/api/quality/stats?days=999")
        self.assertTrue(response.json()["ok"])
        self.assertEqual(stats.call_args.args[0], 90)

    def test_internal_errors_return_200_json(self) -> None:
        with mock.patch.object(
            quality_service, "score_text", side_effect=RuntimeError("boom")
        ):
            response = self.client.post("/api/quality/score", json={"text": "body"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["error_code"], "internal_error")

    def test_health_includes_quality_and_survives_failure(self) -> None:
        import time

        with mock.patch(
            "agent_gateway.services.quality.service.health_snapshot",
            side_effect=RuntimeError("bad"),
        ):
            app = edge_app.build_asgi(Starlette())
            client = TestClient(
                app, base_url="http://127.0.0.1:9001", client=("127.0.0.1", 50000)
            )
            response = client.get("/health")
            deadline = time.monotonic() + 0.5
            payload = response.json()
            while time.monotonic() < deadline:
                payload = client.get("/health").json()
                if "quality" in payload:
                    break
                time.sleep(0.01)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "degraded")
        self.assertFalse(response.json()["ready"])
        self.assertEqual(payload["status"], "degraded")
        self.assertIn("quality", payload)


if __name__ == "__main__":
    unittest.main()
