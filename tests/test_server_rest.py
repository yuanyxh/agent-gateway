import unittest
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.testclient import TestClient

from agent_gateway.llm import client as llm_client
from agent_gateway.services.rest import routes as server_rest
from agent_gateway.services.summarize import text as summarize_service


class ServerRestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(Starlette(routes=server_rest.REST_ROUTES))

    def test_summarize_rejects_empty_text(self) -> None:
        response = self.client.post("/api/summarize", json={"text": "  "})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": False, "error": "text is required"})

    def test_summarize_clamps_max_tokens(self) -> None:
        with patch.object(
            summarize_service,
            "summarize_text",
            return_value={"ok": True, "summary": "s"},
        ) as summarize:
            response = self.client.post(
                "/api/summarize", json={"text": "body", "max_tokens": 99999}
            )
        self.assertEqual(response.json()["summary"], "s")
        self.assertEqual(summarize.call_args.args, ("body", "", 4000))

    def test_read_rejects_empty_url(self) -> None:
        response = self.client.post("/api/read", json={"url": ""})
        self.assertEqual(response.json()["error_code"], "invalid_url")

    def test_chat_reports_unavailable_llm(self) -> None:
        with patch.object(
            llm_client,
            "chat_result",
            return_value=llm_client.LLMCallResult(text=None),
        ):
            response = self.client.post("/api/llm/chat", json={"prompt": "hi"})
        self.assertEqual(response.json(), {"ok": False, "error": "llm_unavailable"})

    def test_chat_forwards_disable_thinking_and_extra_body(self) -> None:
        with patch.object(
            llm_client,
            "chat_result",
            return_value=llm_client.LLMCallResult(text="ok"),
        ) as chat:
            response = self.client.post(
                "/api/llm/chat",
                json={
                    "prompt": "hi",
                    "disable_thinking": True,
                    "extra_body": {"thinking": {"type": "disabled"}},
                    "timeout": 30,
                },
            )
        self.assertEqual(response.json(), {"ok": True, "text": "ok"})
        kwargs = chat.call_args.kwargs
        self.assertTrue(kwargs["disable_thinking"])
        self.assertEqual(kwargs["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertEqual(kwargs["timeout"], 30.0)

    def test_chat_background_flag_selects_background_retry(self) -> None:
        with patch.object(
            llm_client,
            "chat_result",
            return_value=llm_client.LLMCallResult(text="ok"),
        ) as chat:
            self.client.post("/api/llm/chat", json={"prompt": "hi", "background": True})
        self.assertEqual(chat.call_args.kwargs["retry"], llm_client.BACKGROUND_RETRY)
        with patch.object(
            llm_client,
            "chat_result",
            return_value=llm_client.LLMCallResult(text="ok"),
        ) as chat:
            self.client.post("/api/llm/chat", json={"prompt": "hi"})
        self.assertIsNone(chat.call_args.kwargs["retry"])

    def test_chat_error_response_includes_failure_kind(self) -> None:
        result = llm_client.LLMCallResult(
            text=None, kind=llm_client.FailureKind.HTTP_RATE_LIMIT
        )
        with patch.object(llm_client, "chat_result", return_value=result):
            response = self.client.post("/api/llm/chat", json={"prompt": "hi"})
        self.assertEqual(
            response.json(),
            {"ok": False, "error": "llm_unavailable", "kind": "http_rate_limit"},
        )

    def test_chat_preserves_truncated_and_empty_content_semantics(self) -> None:
        class _Resp:
            def __init__(self, status: int, body: dict[str, object], text: str = ""):
                self.status_code = status
                self._body = body
                self.text = text

            def json(self) -> dict[str, object]:
                return self._body

        class _FakeClient:
            def __init__(self, response: _Resp) -> None:
                self._response = response

            def post(self, *args: object, **kwargs: object) -> _Resp:
                return self._response

        target = llm_client.LLMTarget(
            endpoint="https://api.example.com/v1/chat/completions",
            model="m",
            api_key="k",
        )
        cases = [
            (
                _Resp(
                    200,
                    {
                        "choices": [
                            {
                                "message": {"content": "partial"},
                                "finish_reason": "length",
                            }
                        ]
                    },
                ),
                {"ok": True, "text": "partial"},
            ),
            (
                _Resp(
                    200,
                    {
                        "choices": [
                            {"message": {"content": ""}, "finish_reason": "stop"}
                        ]
                    },
                ),
                {"ok": True, "text": ""},
            ),
            (
                _Resp(429, {}, "rate limited"),
                {"ok": False, "error": "llm_unavailable", "kind": "http_rate_limit"},
            ),
        ]
        for response_obj, expected in cases:
            with self.subTest(expected=expected):
                with (
                    patch.object(llm_client, "_SYNC_CLIENT", _FakeClient(response_obj)),
                    patch.object(llm_client, "default_target", return_value=target),
                    patch.object(llm_client.logger, "log"),
                ):
                    response = self.client.post("/api/llm/chat", json={"prompt": "hi"})
                self.assertEqual(response.json(), expected)


if __name__ == "__main__":
    unittest.main()
