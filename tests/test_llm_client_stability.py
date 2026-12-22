"""Stability policy for the unified LLM client: classification, retry, logs."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import prompt_loader
from agent_gateway.llm import client


def _target(api_format: str = client.API_OPENAI) -> client.LLMTarget:
    return client.LLMTarget(
        endpoint="https://api.example.com/v1/chat/completions",
        model="m",
        api_key="k",
        api_format=api_format,
    )


def _response(text: str = "ok", status: int = 200, payload: Any = None) -> Any:
    body = (
        payload
        if payload is not None
        else {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
    )

    def _json() -> Any:
        return body

    return SimpleNamespace(status_code=status, json=_json, text="")


class _FakeAsyncClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = outcomes
        self.calls = 0

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def post(self, *args: object, **kwargs: object) -> Any:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeSyncClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = outcomes
        self.calls = 0
        self.timeouts: list[httpx.Timeout] = []

    def post(self, *args: object, **kwargs: object) -> Any:
        self.calls += 1
        timeout = kwargs.get("timeout")
        if isinstance(timeout, httpx.Timeout):
            self.timeouts.append(timeout)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _logs(log_mock: mock.MagicMock) -> list[dict[str, Any]]:
    return [json.loads(call.args[1]) for call in log_mock.call_args_list]


class FailureClassificationTest(unittest.TestCase):
    def test_exception_taxonomy(self) -> None:
        cases: list[tuple[BaseException, str, bool]] = [
            (httpx.ReadTimeout("slow"), "timeout_read", True),
            (httpx.ConnectTimeout("slow"), "timeout_connect", True),
            (httpx.WriteTimeout("slow"), "timeout_write", True),
            (httpx.PoolTimeout("slow"), "timeout_pool", True),
            (httpx.RemoteProtocolError("incomplete"), "protocol", True),
            (httpx.ConnectError("refused"), "connection", True),
            (ValueError("boom"), "unknown", False),
        ]
        for exc, kind, retryable in cases:
            with self.subTest(kind=kind):
                self.assertEqual(client.failure_kind_for_exception(exc).value, kind)
                self.assertEqual(client.is_retryable_kind(kind), retryable)

    def test_http_status_taxonomy(self) -> None:
        cases = {
            400: "http_client",
            401: "http_auth",
            402: "http_quota",
            403: "http_auth",
            404: "http_client",
            429: "http_rate_limit",
            500: "http_server",
            502: "http_server",
            503: "http_server",
        }
        for status, kind in cases.items():
            with self.subTest(status=status):
                self.assertEqual(client.failure_kind_for_status(status).value, kind)

    def test_retry_policy_is_capped_at_two_attempts(self) -> None:
        self.assertEqual(client.RetryPolicy(max_attempts=9).max_attempts, 2)
        self.assertEqual(client.RetryPolicy(max_attempts=0).max_attempts, 1)
        self.assertEqual(client.BACKGROUND_RETRY.max_attempts, 2)
        self.assertEqual(client.RetryPolicy(base_delay=0.5).delay_after(1), 0.5)
        self.assertEqual(client.RetryPolicy(base_delay=0.5).delay_after(2), 1.0)


class SyncChatStabilityTest(unittest.TestCase):
    def test_default_is_single_attempt_with_normalized_failure_log(self) -> None:
        fake = _FakeSyncClient([httpx.ReadTimeout("slow")])
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(client.logger, "log") as log,
        ):
            result = client.chat("hi", target=_target(), label="unit")
        self.assertIsNone(result)
        self.assertEqual(fake.calls, 1)
        events = _logs(log)
        self.assertEqual([event["msg"] for event in events], ["llm_call_failed"])
        failed = events[0]
        self.assertEqual(failed["label"], "unit")
        self.assertEqual(failed["kind"], "timeout_read")
        self.assertEqual(failed["attempt"], 1)
        self.assertEqual(failed["attempts"], 1)
        self.assertTrue(failed["retryable"])
        self.assertTrue(failed["timestamp"].endswith("Z"))
        self.assertGreaterEqual(failed["duration_ms"], 0)

    def test_background_retry_recovers_after_timeout(self) -> None:
        fake = _FakeSyncClient([httpx.ReadTimeout("slow"), _response("ok")])
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(time, "sleep") as sleep,
            mock.patch.object(client.logger, "log") as log,
        ):
            result = client.chat(
                "hi",
                target=_target(),
                label="unit",
                retry=client.BACKGROUND_RETRY,
            )
        self.assertEqual(result, "ok")
        self.assertEqual(fake.calls, 2)
        sleep.assert_called_once_with(client.DEFAULT_RETRY_DELAY)
        events = _logs(log)
        self.assertEqual(
            [event["msg"] for event in events], ["llm_call_retry", "llm_call_ok"]
        )
        retry = events[0]
        self.assertEqual(retry["kind"], "timeout_read")
        self.assertEqual(retry["attempt"], 1)
        self.assertEqual(retry["attempts"], 2)
        self.assertEqual(retry["delay_ms"], 500)
        self.assertEqual(events[1]["attempt"], 2)
        self.assertEqual(events[1]["attempts"], 2)
        self.assertIn("duration_ms", events[1])

    def test_background_retry_stops_at_two_attempts(self) -> None:
        fake = _FakeSyncClient([httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow")])
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(time, "sleep"),
            mock.patch.object(client.logger, "log") as log,
        ):
            result = client.chat(
                "hi",
                target=_target(),
                retry=client.RetryPolicy(max_attempts=9),
            )
        self.assertIsNone(result)
        self.assertEqual(fake.calls, 2)
        events = _logs(log)
        self.assertEqual(
            [event["msg"] for event in events], ["llm_call_retry", "llm_call_failed"]
        )
        self.assertEqual(events[-1]["attempt"], 2)
        self.assertEqual(events[-1]["attempts"], 2)

    def test_non_retryable_statuses_stay_single_attempt(self) -> None:
        for status, kind in (
            (400, "http_client"),
            (401, "http_auth"),
            (402, "http_quota"),
            (403, "http_auth"),
        ):
            with self.subTest(status=status):
                fake = _FakeSyncClient([_response(status=status)])
                with (
                    mock.patch.object(client, "_SYNC_CLIENT", fake),
                    mock.patch.object(time, "sleep"),
                    mock.patch.object(client.logger, "log") as log,
                ):
                    result = client.chat(
                        "hi",
                        target=_target(),
                        retry=client.BACKGROUND_RETRY,
                    )
                self.assertIsNone(result)
                self.assertEqual(fake.calls, 1)
                failed = _logs(log)[-1]
                self.assertEqual(failed["kind"], kind)
                self.assertEqual(failed["status"], status)

    def test_retryable_statuses_retry_once(self) -> None:
        for status, kind in (
            (429, "http_rate_limit"),
            (500, "http_server"),
            (503, "http_server"),
        ):
            with self.subTest(status=status):
                fake = _FakeSyncClient(
                    [_response(status=status), _response(status=status)]
                )
                with (
                    mock.patch.object(client, "_SYNC_CLIENT", fake),
                    mock.patch.object(time, "sleep"),
                    mock.patch.object(client.logger, "log") as log,
                ):
                    result = client.chat(
                        "hi",
                        target=_target(),
                        retry=client.BACKGROUND_RETRY,
                    )
                self.assertIsNone(result)
                self.assertEqual(fake.calls, 2)
                self.assertEqual(_logs(log)[-1]["kind"], kind)

    def test_protocol_error_retries_and_logs_protocol_kind(self) -> None:
        fake = _FakeSyncClient(
            [httpx.RemoteProtocolError("incomplete"), httpx.ReadTimeout("slow")]
        )
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(time, "sleep"),
            mock.patch.object(client.logger, "log") as log,
        ):
            result = client.chat(
                "hi",
                target=_target(),
                retry=client.BACKGROUND_RETRY,
            )
        self.assertIsNone(result)
        self.assertEqual(fake.calls, 2)
        events = _logs(log)
        self.assertEqual(events[0]["kind"], "protocol")
        self.assertEqual(events[-1]["kind"], "timeout_read")

    def test_raise_on_error_keeps_typed_kind_and_logs(self) -> None:
        fake = _FakeSyncClient([_response(status=502), _response(status=502)])
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(time, "sleep"),
            mock.patch.object(client.logger, "log") as log,
        ):
            with self.assertRaises(client.LLMClientError) as ctx:
                client.chat(
                    "hi",
                    target=_target(),
                    retry=client.BACKGROUND_RETRY,
                    raise_on_error=True,
                )
        self.assertEqual(ctx.exception.kind, "http_server")
        self.assertEqual(ctx.exception.status, 502)
        self.assertTrue(ctx.exception.is_retryable)
        self.assertEqual(fake.calls, 2)
        self.assertEqual(_logs(log)[-1]["msg"], "llm_call_failed")

    def test_chat_result_preserves_legacy_content_and_reports_kind(self) -> None:
        cases: list[tuple[dict[str, Any], str | None, str | None]] = [
            (
                {
                    "choices": [
                        {"message": {"content": "partial"}, "finish_reason": "length"}
                    ]
                },
                "partial",
                None,
            ),
            (
                {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]},
                "",
                None,
            ),
            ({"choices": [{"message": {"content": "late"}}]}, None, "http_rate_limit"),
        ]
        for index, (payload, expected_text, expected_kind) in enumerate(cases):
            with self.subTest(index=index):
                status = 429 if expected_kind else 200
                outcomes = [_response(status=status, payload=payload)]
                if expected_kind:
                    outcomes.append(_response(status=status, payload=payload))
                fake = _FakeSyncClient(outcomes)
                with (
                    mock.patch.object(client, "_SYNC_CLIENT", fake),
                    mock.patch.object(time, "sleep"),
                    mock.patch.object(client.logger, "log"),
                ):
                    result = client.chat_result(
                        "hi",
                        target=_target(),
                        retry=client.BACKGROUND_RETRY,
                    )
                self.assertEqual(result.text, expected_text)
                self.assertEqual(
                    None if result.kind is None else result.kind.value,
                    expected_kind,
                )
                self.assertEqual(fake.calls, 1 if expected_kind is None else 2)

    def test_httpx_timeout_uses_config_default_and_short_connect(self) -> None:
        fake = _FakeSyncClient([_response("ok"), _response("ok")])
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(client, "llm_timeout", return_value=77.0),
            mock.patch.object(client.logger, "log"),
        ):
            client.chat("hi", target=_target())
            client.chat("hi", target=_target(), timeout=2.5)
        first = fake.timeouts[0]
        second = fake.timeouts[1]
        self.assertEqual(first.read, 77.0)
        self.assertEqual(first.connect, client.DEFAULT_CONNECT_TIMEOUT)
        self.assertEqual(second.read, 2.5)
        self.assertEqual(second.connect, client.DEFAULT_CONNECT_TIMEOUT)
        self.assertEqual(first.write, 77.0)
        self.assertEqual(first.pool, client.DEFAULT_CONNECT_TIMEOUT)


class AsyncChatStabilityTest(unittest.TestCase):
    def test_async_background_retry_recovers(self) -> None:
        fake = _FakeAsyncClient([httpx.ReadTimeout("slow"), _response("async-ok")])
        with (
            mock.patch.object(httpx, "AsyncClient", return_value=fake),
            mock.patch.object(asyncio, "sleep", new=mock.AsyncMock()) as sleep,
            mock.patch.object(client.logger, "log") as log,
        ):
            result = asyncio.run(
                client.achat(
                    "hi",
                    target=_target(),
                    label="unit_async",
                    retry=client.BACKGROUND_RETRY,
                )
            )
        self.assertEqual(result, "async-ok")
        self.assertEqual(fake.calls, 2)
        sleep.assert_awaited_once_with(client.DEFAULT_RETRY_DELAY)
        events = _logs(log)
        self.assertEqual(
            [event["msg"] for event in events], ["llm_call_retry", "llm_call_ok"]
        )
        self.assertEqual(events[0]["label"], "unit_async")

    def test_async_default_is_single_attempt(self) -> None:
        fake = _FakeAsyncClient([httpx.ReadTimeout("slow")])
        with (
            mock.patch.object(httpx, "AsyncClient", return_value=fake),
            mock.patch.object(client.logger, "log") as log,
        ):
            result = asyncio.run(client.achat("hi", target=_target()))
        self.assertIsNone(result)
        self.assertEqual(fake.calls, 1)
        self.assertEqual(_logs(log)[-1]["msg"], "llm_call_failed")


class SummarizeRetryTest(unittest.TestCase):
    def test_aggregate_transport_failure_stays_within_two_requests(self) -> None:
        from agent_gateway.services.summarize import aggregate

        fake = _FakeSyncClient([httpx.ReadTimeout("slow")] * 4)
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(client, "default_target", return_value=_target()),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(aggregate, "_parse_json_any", return_value=None),
            mock.patch.object(time, "sleep"),
            mock.patch.object(client.logger, "log"),
        ):
            groups, _raw = aggregate._aggregate_round("facts", "")
        self.assertIsNone(groups)
        self.assertLessEqual(fake.calls, 2)

    def test_refine_transport_failure_stays_within_two_requests(self) -> None:
        from agent_gateway.services.summarize import refine

        fake = _FakeSyncClient([httpx.ReadTimeout("slow")] * 4)
        with (
            mock.patch.object(client, "_SYNC_CLIENT", fake),
            mock.patch.object(client, "default_target", return_value=_target()),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(time, "sleep"),
            mock.patch.object(client.logger, "log"),
        ):
            result = refine._llm_json("p", max_tokens=100)
        self.assertIsNone(result)
        self.assertLessEqual(fake.calls, 2)


class CallerFailureLogTest(unittest.TestCase):
    def test_entity_merge_none_does_not_log_invalid_json(self) -> None:
        from agent_gateway.services.memory import entity_merge

        with (
            mock.patch.object(client, "is_configured", return_value=True),
            mock.patch.object(
                client,
                "achat",
                new=mock.AsyncMock(return_value=None),
            ),
            mock.patch.object(prompt_loader, "prompt", return_value="p"),
            mock.patch.object(entity_merge.logger, "warning") as warning,
        ):
            result = asyncio.run(entity_merge.judge_merge_candidate("a", "", "b", ""))
        self.assertIsNone(result)
        warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()
