"""Behavioural tests for the token-proxy forwarding pipeline.

These run fully offline: a fake aiohttp upstream stands in for the provider, and
`proxy_config.PROVIDERS` is pointed at its port. They pin the invariants that
were repeatedly broken in production (injection position, note stripping,
protocol conversion, retry) so the upcoming `handle_proxy` split has a
regression gate.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="utility-proxy-test-")
os.environ["GATEWAY_HOME"] = _TMP
(Path(_TMP) / "agent-gateway.yaml").write_text(
    "server:\n  proxy:\n    cacheAlert:\n      enabled: false\n", encoding="utf-8"
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.proxy.proxy_config import ProxyConfig  # noqa: E402
from agent_gateway.services.proxy import (  # noqa: E402
    protocols,
    proxy_config,
    proxy_models,
    proxy_rule_injection,
    proxy_request_profiles,
    proxy_response_note,
    proxy_rewrite,
    proxy_state,
    usage_constants,
    usage_db,
    token_proxy,
)


class _FakeUpstream:
    """Records every request and replays queued responses."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._responses: list[tuple[int, bytes, str]] = []
        self._chunked: list[list[bytes]] = []

    def enqueue_json(self, payload: dict[str, Any], status: int = 200) -> None:
        self._responses.append(
            (status, json.dumps(payload).encode(), "application/json")
        )

    def enqueue_sse(self, text: str, status: int = 200) -> None:
        self._responses.append((status, text.encode(), "text/event-stream"))

    def enqueue_chunked_sse(self, chunks: list[bytes]) -> None:
        self._chunked.append(chunks)

    def enqueue_empty(self, status: int) -> None:
        self._responses.append((status, b"", "application/json"))

    async def handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        self.requests.append(
            {
                "path": request.path,
                "headers": dict(request.headers),
                "body": json.loads(raw) if raw else None,
            }
        )
        if self._chunked:
            chunks = self._chunked.pop(0)
            response = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"}
            )
            await response.prepare(request)
            for chunk in chunks:
                await response.write(chunk)
            await response.write_eof()
            return response
        if not self._responses:
            return web.Response(status=500, text="no queued response")
        status, body, content_type = self._responses.pop(0)
        return web.Response(status=status, body=body, content_type=content_type)


class ProxyTestBase(unittest.IsolatedAsyncioTestCase):
    provider_format = "openai"

    async def asyncSetUp(self) -> None:
        from agent_gateway.core import config as gateway_config

        alert_patch = mock.patch.object(
            gateway_config, "proxy_cache_alert_enabled", return_value=False
        )
        alert_patch.start()
        self.addCleanup(alert_patch.stop)
        self.upstream = _FakeUpstream()
        upstream_app = web.Application()
        upstream_app.router.add_route("*", "/{path:.*}", self.upstream.handle)
        self.upstream_server = TestServer(upstream_app)
        await self.upstream_server.start_server()

        providers = [
            {
                "name": "fake",
                "url": f"http://127.0.0.1:{self.upstream_server.port}",
                "api_format": self.provider_format,
                "api_key": "",
                "models": ["test-model"],
            }
        ]
        self._proxy_config = replace(
            ProxyConfig.from_config(),
            providers_json=json.dumps(providers),
            providers=tuple(providers),
            classifier_adapters_json=json.dumps(
                [
                    {
                        "id": "claude-code",
                        "name": "Claude Code",
                        "builtin": True,
                        "enabled": True,
                        "api_format": "anthropic",
                        "clients": [
                            {
                                "name": "claude-code:billing-header",
                                "user_agent_contains": [],
                                "header_present": ["x-anthropic-billing-header"],
                            },
                            {
                                "name": "claude-code:user-agent",
                                "user_agent_contains": ["claude"],
                                "header_present": [],
                            },
                        ],
                        "request": {
                            "bypass_rewrites": True,
                            "disable_thinking": True,
                            "min_max_tokens": 256,
                            "max_messages": 2,
                            "allow_stream": False,
                            "allow_tools": False,
                        },
                        "extract": {
                            "message_role": "user",
                            "text_block_type": "text",
                            "transcript_start_tag": "<transcript>",
                            "transcript_end_tag": "</transcript>",
                            "skip_keys": ["user"],
                        },
                        "response": {
                            "severity_tag": "severity",
                            "category_tag": "category",
                            "thinking_tag": "thinking",
                            "threshold": 50,
                            "max_severity": 100,
                            "category_pattern": "[A-Za-z0-9 &_-]{1,64}",
                            "pass_stop_reasons": ["end_turn", "stop_sequence"],
                            "refusal_stop_reason": "refusal",
                            "default_block_category": "Blocked",
                        },
                        "rewrite_instruction": "",
                    }
                ]
            ),
            tool_output_dedup_enabled=False,
            response_note_enabled=False,
        )
        self._config_patches = []
        for module in (proxy_config, proxy_state, proxy_models, token_proxy):
            patcher = mock.patch.object(
                module,
                "get_proxy_config",
                side_effect=lambda *_a, **_k: self._proxy_config,
            )
            patcher.start()
            self._config_patches.append(patcher)
        setattr(proxy_state, "_logged_first_body", True)

        self.proxy = TestClient(TestServer(token_proxy.create_app()))
        await self.proxy.start_server()
        usage_db.init_db()
        usage_db.init_tool_output_db()

    async def asyncTearDown(self) -> None:
        await self.proxy.close()
        await self.upstream_server.close()
        for patcher in reversed(self._config_patches):
            patcher.stop()

    async def _wait_for_usage(self, expected: int, timeout: float = 2.0) -> int:
        deadline = asyncio.get_running_loop().time() + timeout
        count = 0
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(usage_constants.db_path()) as conn:
                count = int(
                    conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0]
                )
            if count >= expected:
                return count
            await asyncio.sleep(0.05)
        return count


class PassthroughTests(ProxyTestBase):
    provider_format = "openai"

    async def test_json_passthrough_and_usage_recorded(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-1",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["id"], "chatcmpl-1")
        self.assertEqual(self.upstream.requests[0]["path"], "/v1/chat/completions")
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)


class RoutingRecordTests(ProxyTestBase):
    provider_format = "openai"

    async def test_provider_and_reason_are_recorded(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-route",
                "model": "test-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT route_tier, route_reason, route_detail FROM api_usage "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, ("fake", "model_match", "requested=test-model"))

    async def test_unknown_model_records_fallback_detail(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-fallback",
                "model": "test-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "unlisted-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.upstream.requests[0]["body"]["model"], "test-model")
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT route_tier, route_reason, route_detail FROM api_usage "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, ("fake", "default_provider", "requested=unlisted-model"))


class StrictRoutingTests(ProxyTestBase):
    provider_format = "openai"

    async def test_internal_strict_route_rejects_unmatched_model(self) -> None:
        resp = await self.proxy.post(
            "/raw/v1/chat/completions",
            headers={"X-Gateway-Internal-Route": "strict"},
            json={
                "model": "unlisted-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 400)
        data = await resp.json()
        self.assertEqual(data["error"]["code"], "model_not_routed")
        self.assertEqual(self.upstream.requests, [])

    async def test_strict_route_accepts_alias_match(self) -> None:
        upstream_url = f"http://127.0.0.1:{self.upstream_server.port}"
        providers: list[dict[str, Any]] = [
            {
                "name": "fake",
                "url": upstream_url,
                "api_format": "openai",
                "api_key": "",
                "models": ["real-model"],
                "aliases": {"my-alias": "real-model"},
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers=tuple(providers),
            providers_json=json.dumps(providers),
        )
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-alias",
                "model": "real-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/raw/v1/chat/completions",
            headers={"X-Gateway-Internal-Route": "strict"},
            json={
                "model": "my-alias",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.upstream.requests[0]["body"]["model"], "real-model")

    async def test_internal_headers_are_not_forwarded_upstream(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-headers",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/raw/v1/chat/completions",
            headers={
                "X-Gateway-Internal-Route": "strict",
                "X-Gateway-Internal-Token": "secret",
            },
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        forwarded = {k.lower() for k in self.upstream.requests[0]["headers"].keys()}
        self.assertNotIn("x-gateway-internal-route", forwarded)
        self.assertNotIn("x-gateway-internal-token", forwarded)

    async def test_config_strict_route_rejects_unmatched_model_without_header(
        self,
    ) -> None:
        self._proxy_config = replace(self._proxy_config, strict_routing=True)
        resp = await self.proxy.post(
            "/raw/v1/chat/completions",
            json={
                "model": "unlisted-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 400)
        data = await resp.json()
        self.assertEqual(data["error"]["code"], "model_not_routed")
        self.assertIn("unlisted-model", data["error"]["message"])
        self.assertEqual(self.upstream.requests, [])

    async def test_config_strict_route_accepts_model_and_alias_match(self) -> None:
        upstream_url = f"http://127.0.0.1:{self.upstream_server.port}"
        providers: list[dict[str, Any]] = [
            {
                "name": "fake",
                "url": upstream_url,
                "api_format": "openai",
                "api_key": "",
                "models": ["real-model"],
                "aliases": {"strict-alias": "real-model"},
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers=tuple(providers),
            providers_json=json.dumps(providers),
            strict_routing=True,
        )
        for requested, expected in (
            ("strict-alias", "real-model"),
            ("real-model", "real-model"),
        ):
            self.upstream.enqueue_json(
                {
                    "id": f"chatcmpl-{requested}",
                    "model": expected,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hi"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            )
            resp = await self.proxy.post(
                "/raw/v1/chat/completions",
                json={
                    "model": requested,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            self.assertEqual(resp.status, 200, requested)
            self.assertEqual(self.upstream.requests[-1]["body"]["model"], expected)

    async def test_config_strict_route_rejects_default_provider_fallback(self) -> None:
        self._proxy_config = replace(self._proxy_config, strict_routing=True)
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-unused",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/raw/v1/chat/completions",
            headers={"X-Gateway-Internal-Route": ""},
            json={
                "model": "unlisted-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "model_not_routed")
        self.assertEqual(self.upstream.requests, [])


class AliasRoutingTests(ProxyTestBase):
    provider_format = "openai"

    async def test_alias_routes_real_model_and_records_both(self) -> None:
        upstream_url = f"http://127.0.0.1:{self.upstream_server.port}"
        providers: list[dict[str, Any]] = [
            {
                "name": "personal",
                "url": upstream_url,
                "api_format": "openai",
                "api_key": "personal-key",
                "models": ["shared-model"],
            },
            {
                "name": "corp",
                "url": upstream_url,
                "api_format": "openai",
                "api_key": "corp-key",
                "models": ["shared-model", "corp-model"],
                "aliases": {"corp/shared": "shared-model"},
            },
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers=tuple(providers),
            providers_json=json.dumps(providers),
        )
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-alias",
                "model": "shared-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "corp/shared",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        sent = self.upstream.requests[0]
        self.assertEqual(sent["body"]["model"], "shared-model")
        headers = {key.lower(): value for key, value in sent["headers"].items()}
        self.assertEqual(headers.get("authorization"), "Bearer corp-key")
        deadline = asyncio.get_running_loop().time() + 2
        row = None
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(usage_constants.db_path()) as conn:
                row = conn.execute(
                    "SELECT model, requested_model, route_tier, route_reason, route_detail "
                    "FROM api_usage WHERE route_detail LIKE 'requested=corp/shared%' "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if row:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(
            row,
            (
                "shared-model",
                "corp/shared",
                "corp",
                "alias_match",
                "requested=corp/shared upstream=shared-model",
            ),
        )


class UpstreamErrorLogTests(ProxyTestBase):
    provider_format = "anthropic"

    async def test_upstream_http_error_records_body_message(self) -> None:
        self.upstream.enqueue_json(
            {"error": {"message": "context too long"}}, status=400
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 400)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT error_type, error_message, upstream FROM gateway_log "
                "WHERE path='/v1/messages' AND status_code=400 "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row[0], "UpstreamHTTP400")
        self.assertIn("context too long", row[1])
        self.assertIn("127.0.0.1", row[2])

    async def test_connect_error_records_type_message_and_upstream(self) -> None:
        dead = [
            {
                "name": "dead",
                "url": "http://127.0.0.1:1",
                "api_format": "anthropic",
                "api_key": "",
                "models": ["test-model"],
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers=tuple(dead),
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 502)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT error_type, error_message, upstream FROM gateway_log "
                "WHERE path='/v1/messages' AND status_code=502 "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(row[0])
        self.assertTrue(row[1])
        self.assertIn("127.0.0.1:1", row[2])


class ConversionTests(ProxyTestBase):
    provider_format = "openai"

    async def test_anthropic_entry_is_converted_for_openai_upstream(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-2",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 1,
                    "total_tokens": 5,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "system": "SYS",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.upstream.requests[0]["path"], "/v1/chat/completions")
        upstream_body = self.upstream.requests[0]["body"]
        self.assertEqual(upstream_body["model"], "test-model")
        self.assertNotIn("system", upstream_body)
        self.assertTrue(upstream_body["messages"])
        self.assertNotIn("choices", await resp.json())


class NoteTests(ProxyTestBase):
    provider_format = "anthropic"

    SSE = (
        'event: message_start\ndata: {"type":"message_start","message":{"model":"upstream-model","usage":{"input_tokens":5}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )

    async def test_stream_note_is_appended(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self.SSE)
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        text = await resp.text()
        self.assertIn("upstream-model", text)
        self.assertIn(proxy_response_note.SEG_JOIN, text)

    @staticmethod
    def _sse(*deltas: str) -> str:
        head = (
            'event: message_start\ndata: {"type":"message_start","message":{"model":"upstream-model","usage":{"input_tokens":5}}}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        )
        body = "".join(
            "event: content_block_delta\ndata: "
            + json.dumps(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": delta},
                }
            )
            + "\n\n"
            for delta in deltas
        )
        tail = (
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
            'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
        return head + body + tail

    _NORMAL_MESSAGES = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "again"},
    ]

    async def _call(
        self,
        messages: list[dict[str, Any]] | None = None,
        stream: bool = False,
        headers: dict[str, str] | None = None,
    ) -> str:
        resp = await self.proxy.post(
            "/v1/messages",
            headers=headers,
            json={
                "model": "test-model",
                "max_tokens": 16,
                "stream": stream,
                "messages": messages or [{"role": "user", "content": "hi"}],
            },
        )
        return await resp.text()

    async def test_stream_note_is_skipped_for_json_reply(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._sse('{"ok": true, "reason": "done"}'))

        text = await self._call(stream=True)

        self.assertIn('{\\"ok\\": true', text)
        self.assertNotIn(proxy_response_note.SEG_JOIN, text)

    async def test_stream_note_is_skipped_for_json_split_across_deltas(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._sse('{"ok":', ' true, "reason": "done"}'))

        text = await self._call(stream=True)

        self.assertNotIn(proxy_response_note.SEG_JOIN, text)

    async def test_non_stream_note_is_skipped_for_json_reply(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_json(
            {
                "model": "test-model",
                "content": [{"type": "text", "text": '{"ok": true, "reason": "done"}'}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            }
        )

        text = await self._call(self._NORMAL_MESSAGES)

        self.assertNotIn(proxy_response_note.SEG_JOIN, text)

    async def test_non_stream_note_is_appended_for_prose(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_json(
            {
                "model": "test-model",
                "content": [{"type": "text", "text": "hello {world"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            }
        )

        text = await self._call(self._NORMAL_MESSAGES)

        self.assertIn(proxy_response_note.SEG_JOIN, text)

    async def test_non_stream_classifier_verdict_gets_no_note(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        unlabelled = {
            "model": "upstream-model",
            "content": [{"type": "text", "text": "allow"}],
            "usage": {"input_tokens": 2, "output_tokens": 1},
        }
        self.upstream.enqueue_json(unlabelled)
        self.upstream.enqueue_json(unlabelled)

        text = await self._call(
            [
                {"role": "user", "content": "<transcript>verify</transcript>"},
                {"role": "assistant", "content": "safe"},
            ],
            headers={"x-anthropic-billing-header": "test"},
        )

        self.assertEqual(
            json.loads(text)["content"][0]["text"],
            "<severity>100</severity><category>Blocked</category>",
        )
        self.assertNotIn(proxy_response_note.SEG_JOIN, text)
        self.assertEqual(len(self.upstream.requests), 2)

    async def test_assistant_note_echo_is_stripped_before_upstream(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        note = (
            "upstream-model"
            + proxy_response_note.SEG_JOIN
            + next(iter(proxy_response_note.NOTE_EMPTY_EXACT))
        )
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": f"earlier answer\n\n{note}"},
                    {"role": "user", "content": "next"},
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        assistant = self.upstream.requests[0]["body"]["messages"][1]
        self.assertNotIn(proxy_response_note.SEG_JOIN, assistant["content"])


class ConvertedNoteTests(ProxyTestBase):
    provider_format = "responses"

    _STREAM = (
        'event: response.created\ndata: {"type":"response.created","response":'
        '{"id":"resp_1","model":"test-model","output":[]}}\n\n'
        'event: response.output_item.added\ndata: {"type":'
        '"response.output_item.added","output_index":0,"item":'
        '{"id":"msg_1","type":"message","role":"assistant","content":[]}}\n\n'
        'event: response.output_text.delta\ndata: {"type":'
        '"response.output_text.delta","item_id":"msg_1","output_index":0,'
        '"delta":"hello"}\n\n'
        'event: response.completed\ndata: {"type":"response.completed",'
        '"response":{"id":"resp_1","model":"test-model","status":"completed",'
        '"output":[{"type":"message","content":[{"type":"output_text",'
        '"text":"hello"}]}],"usage":{"input_tokens":100,'
        '"output_tokens":10,"input_tokens_details":{"cached_tokens":60}}}}\n\n'
    )

    def _enable_alias(self) -> None:
        providers: list[dict[str, Any]] = [
            {
                "name": "fake",
                "url": f"http://127.0.0.1:{self.upstream_server.port}",
                "api_format": "responses",
                "api_key": "",
                "models": ["test-model"],
                "aliases": {"alias-model": "test-model"},
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            response_note_enabled=True,
            providers=tuple(providers),
            providers_json=json.dumps(providers),
        )

    async def test_stream_conversion_appends_note_with_context(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._STREAM)
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        events = [
            json.loads(line[6:])
            for line in text.splitlines()
            if line.startswith("data: ")
        ]
        note_events = [
            event
            for event in events
            if event.get("type") == "content_block_delta"
            and proxy_response_note.SEG_JOIN in event["delta"].get("text", "")
        ]
        self.assertEqual(len(note_events), 1)
        note_text = note_events[0]["delta"]["text"]
        self.assertTrue(
            note_text.startswith("\n\ntest-model" + proxy_response_note.SEG_JOIN)
        )
        self.assertIn("上下文 100", note_text)
        note_pos = events.index(note_events[0])
        stop_positions = [
            i
            for i, event in enumerate(events)
            if event.get("type") == "content_block_stop"
        ]
        self.assertEqual(len(stop_positions), 1)
        self.assertLess(note_pos, stop_positions[0])

    async def test_stream_conversion_missing_model_uses_alias(self) -> None:
        self._enable_alias()
        self.upstream.enqueue_sse(
            'event: response.output_text.delta\ndata: {"type":'
            '"response.output_text.delta","item_id":"msg_1","output_index":0,'
            '"delta":"hello"}\n\n'
            'event: response.completed\ndata: {"type":"response.completed",'
            '"response":{"id":"resp_1","status":"completed",'
            '"output":[{"type":"message","content":[{"type":"output_text",'
            '"text":"hello"}]}],"usage":{"input_tokens":100,'
            '"output_tokens":10,"input_tokens_details":{"cached_tokens":60}}}}\n\n'
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "alias-model",
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.upstream.requests[0]["body"]["model"], "test-model")
        self.assertIn("\\n\\nalias-model" + proxy_response_note.SEG_JOIN, text)
        self.assertIn("上下文 100", text)

    async def test_non_stream_conversion_missing_model_uses_alias(self) -> None:
        self._enable_alias()
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "hi"}],
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 60},
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "alias-model",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        data = await resp.json()
        text = data["content"][0]["text"]
        self.assertTrue(
            text.startswith("hi\n\nalias-model" + proxy_response_note.SEG_JOIN)
        )
        self.assertIn("上下文 100", text)

    async def test_non_stream_conversion_appends_note(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "hi"}],
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 60},
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        data = await resp.json()
        text = data["content"][0]["text"]
        self.assertIn(proxy_response_note.SEG_JOIN, text)
        self.assertIn("test-model", text)
        self.assertIn("上下文 100", text)


class OpenAIPassthroughNoteTests(ProxyTestBase):
    provider_format = "openai"

    _STREAM = (
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,'
        '"model":"test-model","choices":[{"index":0,'
        '"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,'
        '"model":"test-model","choices":[{"index":0,"delta":{"content":"hello"},'
        '"finish_reason":null}]}\n\n'
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,'
        '"model":"test-model","choices":[{"index":0,"delta":{},'
        '"finish_reason":"stop"}]}\n\n'
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,'
        '"model":"test-model","choices":[],"usage":{"prompt_tokens":100,'
        '"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":20}}}\n\n'
        "data: [DONE]\n\n"
    )

    async def test_openai_stream_note_is_appended(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._STREAM)
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("hello", text)
        self.assertIn(
            "\\n\\ntest-model" + proxy_response_note.SEG_JOIN + "上下文 100", text
        )
        self.assertLess(
            text.index(proxy_response_note.SEG_JOIN),
            text.index('"finish_reason":"stop"'),
        )

    async def test_openai_non_stream_note_is_appended(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 2},
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        data = await resp.json()
        self.assertTrue(
            data["choices"][0]["message"]["content"].startswith(
                "hi\n\ntest-model" + proxy_response_note.SEG_JOIN
            )
        )
        self.assertIn("上下文 120", data["choices"][0]["message"]["content"])


class ResponsesPassthroughNoteTests(ProxyTestBase):
    provider_format = "responses"

    _STREAM = (
        'event: response.created\ndata: {"type":"response.created","response":'
        '{"id":"resp_1","model":"test-model","output":[]}}\n\n'
        'event: response.output_text.delta\ndata: {"type":'
        '"response.output_text.delta","item_id":"msg_1","output_index":0,'
        '"delta":"hello"}\n\n'
        'event: response.output_text.done\ndata: {"type":'
        '"response.output_text.done","item_id":"msg_1","output_index":0,'
        '"text":"hello"}\n\n'
        'event: response.completed\ndata: {"type":"response.completed",'
        '"response":{"id":"resp_1","model":"test-model","status":"completed",'
        '"output":[{"id":"msg_1","type":"message","role":"assistant",'
        '"content":[{"type":"output_text","text":"hello"}]}],'
        '"usage":{"input_tokens":100,"output_tokens":10,'
        '"input_tokens_details":{"cached_tokens":60}}}}\n\n'
    )

    async def test_responses_stream_note_is_appended(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._STREAM)
        resp = await self.proxy.post(
            "/v1/responses",
            json={"model": "test-model", "stream": True, "input": "hello"},
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn(
            "\\n\\ntest-model" + proxy_response_note.SEG_JOIN + "上下文 100", text
        )
        self.assertIn("event: response.output_text.delta", text)

    async def test_responses_non_stream_note_and_echo_strip(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "hi"}],
                    }
                ],
                "usage": {"input_tokens": 80, "output_tokens": 2},
            }
        )
        resp = await self.proxy.post(
            "/v1/responses",
            json={"model": "test-model", "input": "hello"},
        )
        data = await resp.json()
        note_text = data["output"][0]["content"][0]["text"]
        self.assertTrue(
            note_text.startswith("hi\n\ntest-model" + proxy_response_note.SEG_JOIN)
        )
        self.upstream.enqueue_json(
            {
                "id": "resp_2",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "id": "msg_2",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
                "usage": {"input_tokens": 90, "output_tokens": 1},
            }
        )
        await self.proxy.post(
            "/v1/responses",
            json={
                "model": "test-model",
                "input": [
                    {"role": "user", "content": "hello"},
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": note_text}],
                    },
                    {"role": "user", "content": "again"},
                ],
            },
        )
        sent = self.upstream.requests[1]["body"]
        assistant = sent["input"][1]
        self.assertNotIn(proxy_response_note.SEG_JOIN, assistant["content"][0]["text"])


class ConvertedProtocolNoteTests(ProxyTestBase):
    provider_format = "anthropic"

    _UPSTREAM = (
        'event: message_start\ndata: {"type":"message_start","message":{"model":"up-model","usage":{"input_tokens":100}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )

    async def test_openai_client_conversion_appends_note(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._UPSTREAM)
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn(
            "\\n\\ntest-model" + proxy_response_note.SEG_JOIN + "上下文 100", text
        )
        self.assertEqual(text.count('"finish_reason": "stop"'), 1)

    async def test_responses_client_conversion_appends_note(self) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_sse(self._UPSTREAM)
        resp = await self.proxy.post(
            "/v1/responses",
            json={"model": "test-model", "stream": True, "input": "hi"},
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn(
            "\\n\\ntest-model" + proxy_response_note.SEG_JOIN + "上下文 100", text
        )
        self.assertIn("event: response.output_text.done", text)

    async def test_converted_stream_processes_line_without_trailing_newline(
        self,
    ) -> None:
        self.upstream.enqueue_sse(
            'event: message_start\ndata: {"type":"message_start","message":{"model":"up-model","usage":{"input_tokens":5}}}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"tail"}}'
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("tail", text)
        self.assertNotIn('"error"', text)

    async def test_converted_stream_preserves_utf8_split_across_chunks(self) -> None:
        body = (
            'event: message_start\ndata: {"type":"message_start","message":{"model":"up-model","usage":{"input_tokens":5}}}\n\n'
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好"}}\n\n'
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
            'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        ).encode()
        cut = body.index("你好".encode()) + 2
        self.upstream.enqueue_chunked_sse([body[:cut], body[cut:]])
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("你好", text)
        self.assertNotIn("\ufffd", text)


class GuardedNoteTests(ProxyTestBase):
    provider_format = "anthropic"

    async def _post_with_policy(self, policy: Any) -> str:
        profile = proxy_request_profiles.RequestProfile(
            matches=lambda body, headers: True,
            policy=policy,
        )
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [{"type": "text", "text": "hi"}],
                "usage": {"input_tokens": 10, "output_tokens": 1},
            }
        )
        with mock.patch.object(proxy_request_profiles, "PROFILES", (profile,)):
            resp = await self.proxy.post(
                "/v1/messages",
                json={
                    "model": "test-model",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            data = await resp.json()
        return str(data["content"][0]["text"])

    async def test_guard_branch_appends_note(self) -> None:
        text = await self._post_with_policy(
            proxy_request_profiles.RequestPolicy(
                name="guard",
                bypass_rewrites=False,
                response_guard=lambda payload: payload,
            )
        )
        self.assertIn(proxy_response_note.SEG_JOIN, text)
        self.assertIn("上下文 10", text)

    async def test_classifier_policy_skips_note(self) -> None:
        text = await self._post_with_policy(
            proxy_request_profiles.RequestPolicy(
                name="classifier",
                bypass_rewrites=False,
                classifier_adapter=cast(Any, SimpleNamespace(api_format="openai")),
            )
        )
        self.assertNotIn(proxy_response_note.SEG_JOIN, text)


class RetryTests(ProxyTestBase):
    provider_format = "openai"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._orig_retry = (
            llm_client.DEFAULT_RETRY_503_MAX,
            llm_client.DEFAULT_RETRY_503_DELAY,
        )

    async def asyncTearDown(self) -> None:
        llm_client.DEFAULT_RETRY_503_MAX, llm_client.DEFAULT_RETRY_503_DELAY = (
            self._orig_retry
        )
        await super().asyncTearDown()

    async def test_503_is_retried(self) -> None:
        llm_client.DEFAULT_RETRY_503_MAX = 1
        llm_client.DEFAULT_RETRY_503_DELAY = 0
        self.upstream.enqueue_empty(503)
        self.upstream.enqueue_json(
            {
                "id": "ok-after-retry",
                "model": "test-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["id"], "ok-after-retry")
        self.assertEqual(len(self.upstream.requests), 2)


class ClassifierInjectionTests(ProxyTestBase):
    provider_format = "anthropic"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        upstream_url = f"http://127.0.0.1:{self.upstream_server.port}"
        providers = [
            {
                "name": "mimo",
                "url": upstream_url,
                "api_format": "anthropic",
                "api_key": "",
                "models": ["test-model"],
            },
            {
                "name": "deepseek",
                "url": upstream_url,
                "api_format": "anthropic",
                "api_key": "",
                "models": ["test-flash"],
            },
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers=tuple(providers),
            providers_json=json.dumps(providers),
            classifier_model="test-flash",
        )
        fd, self.prompt_path = tempfile.mkstemp(suffix=".md")
        os.close(fd)
        with open(self.prompt_path, "w", encoding="utf-8") as fh:
            fh.write("RULE-BODY")
        self._orig_prompt = (
            proxy_rule_injection.SYSTEM_PROMPTS_FILE,
            proxy_rule_injection._sys_prompt_content,
            proxy_rule_injection._sys_prompt_mtime,
        )
        proxy_rule_injection.SYSTEM_PROMPTS_FILE = self.prompt_path
        proxy_rule_injection._sys_prompt_content = None
        proxy_rule_injection._sys_prompt_mtime = 0

    async def asyncTearDown(self) -> None:
        (
            proxy_rule_injection.SYSTEM_PROMPTS_FILE,
            proxy_rule_injection._sys_prompt_content,
            proxy_rule_injection._sys_prompt_mtime,
        ) = self._orig_prompt
        os.unlink(self.prompt_path)
        await super().asyncTearDown()

    @staticmethod
    def _enqueue_response() -> dict[str, Any]:
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "test-model",
            "content": [{"type": "text", "text": "<severity>5</severity>"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    async def test_classifier_request_skips_all_rewrites_and_overrides_model(
        self,
    ) -> None:
        self._proxy_config = replace(self._proxy_config, response_note_enabled=True)
        self._proxy_config = replace(self._proxy_config, tool_output_dedup_enabled=True)
        self.upstream.enqueue_json(self._enqueue_response())
        duplicate = "same-output"
        long_output = "L" * 12000
        note = (
            "upstream-model"
            + proxy_response_note.SEG_JOIN
            + next(iter(proxy_response_note.NOTE_EMPTY_EXACT))
        )
        resp = await self.proxy.post(
            "/v1/messages",
            headers={"x-anthropic-billing-header": "test"},
            json={
                "model": "test-sonnet-5",
                "max_tokens": 64,
                "stream": False,
                "thinking": {"type": "enabled"},
                "reasoning_effort": "high",
                "output_config": {"x": 1},
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu1",
                                "name": "Bash",
                                "input": {"command": "ls"},
                            },
                            {"type": "text", "text": f"answer\n\n{note}"},
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu1",
                                "content": long_output,
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu2",
                                "content": duplicate,
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu3",
                                "content": duplicate,
                            },
                            {
                                "type": "text",
                                "text": "Respond with <severity>N</severity> ONLY.",
                            },
                        ],
                    },
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        sent = self.upstream.requests[0]["body"]
        self.assertEqual(sent["model"], "test-flash")
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        self.assertEqual(sent["max_tokens"], 256)
        self.assertNotIn("reasoning_effort", sent)
        self.assertNotIn("output_config", sent)
        dumped = json.dumps(sent, ensure_ascii=False)
        self.assertNotIn("RULE-BODY", dumped)
        self.assertNotIn("--rule_start", dumped)
        blocks = sent["messages"][1]["content"]
        self.assertEqual(blocks[0]["content"], long_output)
        self.assertEqual(blocks[1]["content"], duplicate)
        self.assertEqual(blocks[2]["content"], duplicate)
        self.assertIn(
            proxy_response_note.SEG_JOIN, sent["messages"][0]["content"][1]["text"]
        )
        text = await resp.text()
        self.assertNotIn(proxy_response_note.SEG_JOIN, text)

        deadline = asyncio.get_running_loop().time() + 2
        row = None
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(usage_constants.db_path()) as conn:
                row = conn.execute(
                    "SELECT route_tier, route_reason, route_detail FROM api_usage "
                    "WHERE route_detail LIKE 'requested=test-sonnet-5%' "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if row:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(
            row,
            (
                "deepseek",
                "model_match",
                "requested=test-sonnet-5 override=test-flash",
            ),
        )

    async def test_classifier_verdict_is_repaired_before_return(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-flash",
                "content": [
                    {
                        "type": "text",
                        "text": "<thinking>safe enough</thinking>safe <severity>12</severity>.",
                    }
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            headers={"x-anthropic-billing-header": "test"},
            json={
                "model": "test-sonnet-5",
                "max_tokens": 64,
                "stream": False,
                "messages": [
                    {"role": "user", "content": "<transcript>verify</transcript>"},
                    {"role": "assistant", "content": "safe"},
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["content"][0]["text"], "<severity>12</severity>")
        self.assertEqual(body["stop_reason"], "end_turn")

    async def _post_classifier(self) -> Any:
        return await self.proxy.post(
            "/v1/messages",
            headers={"x-anthropic-billing-header": "test"},
            json={
                "model": "test-sonnet-5",
                "max_tokens": 64,
                "stream": False,
                "messages": [
                    {"role": "user", "content": "<transcript>verify</transcript>"},
                    {"role": "assistant", "content": "safe"},
                ],
            },
        )

    async def test_empty_classifier_verdict_retries_upstream_once(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-flash",
                "content": [{"type": "text", "text": ""}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )
        self.upstream.enqueue_json(self._enqueue_response())
        resp = await self._post_classifier()
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["content"][0]["text"], "<severity>5</severity>")
        self.assertEqual(len(self.upstream.requests), 2)

    async def test_unlabelled_verdict_retries_at_most_once(self) -> None:
        unlabelled = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "test-flash",
            "content": [{"type": "text", "text": "allow"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        self.upstream.enqueue_json(unlabelled)
        self.upstream.enqueue_json(unlabelled)
        resp = await self._post_classifier()
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(
            body["content"][0]["text"],
            "<severity>100</severity><category>Blocked</category>",
        )
        self.assertEqual(len(self.upstream.requests), 2)

    async def test_response_retry_keeps_full_transient_budget(self) -> None:
        with (
            mock.patch.object(llm_client, "DEFAULT_RETRY_503_MAX", 1),
            mock.patch.object(llm_client, "DEFAULT_RETRY_503_DELAY", 0),
        ):
            self.upstream.enqueue_empty(503)
            self.upstream.enqueue_json(
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "test-flash",
                    "content": [{"type": "text", "text": ""}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
            )
            self.upstream.enqueue_json(self._enqueue_response())
            resp = await self._post_classifier()
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["content"][0]["text"], "<severity>5</severity>")
        self.assertEqual(len(self.upstream.requests), 3)

    async def test_error_response_is_not_retried(self) -> None:
        self.upstream.enqueue_json({"error": {"message": "bad request"}}, status=400)
        resp = await self._post_classifier()
        self.assertEqual(resp.status, 400)
        self.assertEqual(len(self.upstream.requests), 1)

    async def test_non_stream_output_preview_is_recorded(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-flash",
                "content": [{"type": "text", "text": "preview-sentinel-text"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 64,
                "stream": False,
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"},
                    {"role": "user", "content": "again"},
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        deadline = asyncio.get_running_loop().time() + 2
        preview = None
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(usage_constants.db_path()) as conn:
                row = conn.execute(
                    "SELECT output_preview FROM api_usage "
                    "WHERE output_preview = ? ORDER BY id DESC LIMIT 1",
                    ("preview-sentinel-text",),
                ).fetchone()
            if row:
                preview = row[0]
                break
            await asyncio.sleep(0.05)
        self.assertEqual(preview, "preview-sentinel-text")

    async def test_unlisted_client_keeps_rewrites(self) -> None:
        self._proxy_config = replace(self._proxy_config, tool_output_dedup_enabled=True)
        self.upstream.enqueue_json(self._enqueue_response())
        duplicate = "same-output"
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 64,
                "stream": False,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu1",
                                "name": "Bash",
                                "input": {"command": "ls"},
                            },
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu2",
                                "content": duplicate,
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu3",
                                "content": duplicate,
                            },
                            {"type": "text", "text": "hello"},
                        ],
                    },
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        sent = self.upstream.requests[0]["body"]
        self.assertEqual(sent["model"], "test-model")
        self.assertNotIn("thinking", sent)
        self.assertIn("RULE-BODY", json.dumps(sent, ensure_ascii=False))
        blocks = sent["messages"][1]["content"]
        self.assertEqual(blocks[0]["content"], duplicate)
        self.assertNotEqual(blocks[1]["content"], duplicate)

    async def test_normal_request_still_gets_rule_injection(self) -> None:
        self.upstream.enqueue_json(self._enqueue_response())
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 64,
                "stream": False,
                "messages": [
                    {"role": "user", "content": "u1"},
                    {"role": "assistant", "content": "a1"},
                    {"role": "user", "content": "u2"},
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        messages = self.upstream.requests[0]["body"]["messages"]
        self.assertIn("RULE-BODY", messages[0]["content"])
        self.assertEqual(messages[1]["content"], "a1")
        self.assertIn("RULE-BODY", messages[2]["content"])

    async def test_custom_profile_is_extensible(self) -> None:
        def _matches(body: dict[str, Any], headers: Any) -> bool:
            return bool(headers.get("x-custom-profile"))

        custom = proxy_request_profiles.RequestProfile(
            matches=_matches,
            policy=proxy_request_profiles.RequestPolicy(
                name="custom-bypass", bypass_rewrites=True
            ),
        )
        with mock.patch.object(proxy_request_profiles, "PROFILES", (custom,)):
            self.upstream.enqueue_json(self._enqueue_response())
            resp = await self.proxy.post(
                "/v1/messages",
                headers={"x-custom-profile": "1"},
                json={
                    "model": "test-model",
                    "max_tokens": 64,
                    "stream": False,
                    "messages": [
                        {"role": "user", "content": "hello"},
                        {"role": "assistant", "content": "safe"},
                    ],
                },
            )
        self.assertEqual(resp.status, 200)
        sent = self.upstream.requests[0]["body"]
        self.assertEqual(sent["model"], "test-model")
        self.assertNotIn("RULE-BODY", json.dumps(sent, ensure_ascii=False))


class OutputPreviewExtractionTests(unittest.TestCase):
    def test_anthropic_non_stream_json(self) -> None:
        raw = json.dumps(
            {"content": [{"type": "text", "text": "hello <severity>5</severity>"}]}
        ).encode()
        self.assertEqual(
            protocols.extract_output_from_sse(raw, "anthropic"),
            "hello <severity>5</severity>",
        )

    def test_openai_non_stream_json(self) -> None:
        raw = json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()
        self.assertEqual(protocols.extract_output_from_sse(raw, "openai"), "hello")

    def test_sse_stream_still_extracts(self) -> None:
        raw = b'data: {"delta": {"text": "hi"}}\n\n'
        self.assertEqual(protocols.extract_output_from_sse(raw, "anthropic"), "hi")


class RequestProfileUnitTests(unittest.TestCase):
    def test_classifier_policy_requires_shape_and_allowlist(self) -> None:
        body = {
            "model": "test-sonnet-5",
            "stream": False,
            "messages": [{"role": "user", "content": "x"}],
        }
        allowlisted = {"x-anthropic-billing-header": "1"}
        adapters_json = json.dumps(
            [
                {
                    "id": "demo",
                    "name": "Demo",
                    "api_format": "anthropic",
                    "clients": [
                        {
                            "name": "demo-client",
                            "user_agent_contains": [],
                            "header_present": ["x-anthropic-billing-header"],
                        }
                    ],
                    "request": {"max_messages": 2},
                    "response": {},
                }
            ]
        )
        with mock.patch.object(
            proxy_config,
            "get_proxy_config",
            return_value=SimpleNamespace(
                classifier_model="configured-model",
                classifier_adapters_json=adapters_json,
            ),
        ):
            policy = proxy_request_profiles.resolve_request_policy(body, allowlisted)
        assert policy is not None
        self.assertEqual(policy.name, "demo")
        self.assertIsNotNone(policy.classifier_adapter)
        self.assertTrue(policy.bypass_rewrites)
        self.assertEqual(policy.model, "configured-model")
        self.assertTrue(policy.disable_thinking)
        with mock.patch.object(
            proxy_config,
            "get_proxy_config",
            return_value=SimpleNamespace(
                classifier_model="", classifier_adapters_json=adapters_json
            ),
        ):
            empty_policy = proxy_request_profiles.resolve_request_policy(
                body, allowlisted
            )
        assert empty_policy is not None
        self.assertIsNone(empty_policy.model)
        self.assertIsNone(proxy_request_profiles.resolve_request_policy(body, {}))
        stream_body = {**body, "stream": True}
        self.assertIsNone(
            proxy_request_profiles.resolve_request_policy(stream_body, allowlisted)
        )
        tools_body = {**body, "tools": [{"name": "Bash"}]}
        self.assertIsNone(
            proxy_request_profiles.resolve_request_policy(tools_body, allowlisted)
        )
        with mock.patch.object(
            proxy_config,
            "get_proxy_config",
            return_value=SimpleNamespace(
                classifier_model="", classifier_adapters_json=""
            ),
        ):
            self.assertIsNone(
                proxy_request_profiles.resolve_request_policy(body, allowlisted)
            )
        with mock.patch.object(
            proxy_config,
            "get_proxy_config",
            return_value=SimpleNamespace(
                classifier_model="configured-model",
                classifier_adapters_json=adapters_json,
            ),
        ):
            self.assertIsNone(
                proxy_request_profiles.resolve_request_policy(
                    body, allowlisted, api_format="openai"
                )
            )
            matched = proxy_request_profiles.resolve_request_policy(
                body, allowlisted, api_format="anthropic"
            )
        self.assertIsNotNone(matched)

    def test_apply_policy_disables_thinking_per_format(self) -> None:
        policy = proxy_request_profiles.RequestPolicy(
            name="probe",
            bypass_rewrites=True,
            model="test-flash",
            disable_thinking=True,
        )
        anthropic = {
            "model": "old",
            "reasoning_effort": "high",
            "output_config": {"x": 1},
        }
        self.assertTrue(
            proxy_request_profiles.apply_request_policy(policy, anthropic, "anthropic")
        )
        self.assertEqual(anthropic["model"], "test-flash")
        self.assertEqual(anthropic["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", anthropic)
        self.assertNotIn("output_config", anthropic)

        openai = {"model": "test-flash", "reasoning_effort": "high"}
        proxy_request_profiles.apply_request_policy(policy, openai, "openai")
        self.assertEqual(openai["model"], "test-flash")
        self.assertNotIn("thinking", openai)
        self.assertNotIn("reasoning_effort", openai)


class InjectionTests(unittest.TestCase):
    """Every real user input carries the same full rule block."""

    def setUp(self) -> None:
        fd, self.prompt_path = tempfile.mkstemp(suffix=".md")
        os.close(fd)
        with open(self.prompt_path, "w", encoding="utf-8") as fh:
            fh.write("RULE-BODY")
        self._orig = (
            proxy_rule_injection.SYSTEM_PROMPTS_FILE,
            proxy_rule_injection._sys_prompt_content,
            proxy_rule_injection._sys_prompt_mtime,
        )
        proxy_rule_injection.SYSTEM_PROMPTS_FILE = self.prompt_path
        proxy_rule_injection._sys_prompt_content = None
        proxy_rule_injection._sys_prompt_mtime = 0

    def tearDown(self) -> None:
        (
            proxy_rule_injection.SYSTEM_PROMPTS_FILE,
            proxy_rule_injection._sys_prompt_content,
            proxy_rule_injection._sys_prompt_mtime,
        ) = self._orig
        os.unlink(self.prompt_path)

    @staticmethod
    def _conversation() -> dict[str, Any]:
        return {
            "messages": [
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "u2"},
            ]
        }

    def test_every_message_gets_the_full_block(self) -> None:
        body = self._conversation()
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 2)
        for index in (0, 2):
            text = body["messages"][index]["content"]
            self.assertTrue(text.startswith(proxy_rule_injection.RULE_START_MARK))
            self.assertIn("RULE-BODY", text)

    def test_injection_is_byte_stable_across_requests(self) -> None:
        def injected() -> bytes:
            data, _ = proxy_rule_injection._inject_system_prompt(self._conversation())
            assert data is not None
            return data

        self.assertEqual(injected(), injected())

    def test_compacted_history_injects_every_user_message(self) -> None:
        body = {
            "messages": [
                {"role": "user", "content": "[summary of earlier turns]"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "next"},
            ]
        }
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 2)
        for index in (0, 2):
            self.assertIn("RULE-BODY", body["messages"][index]["content"])

    def test_existing_block_is_not_injected_twice(self) -> None:
        body = {
            "messages": [
                {"role": "user", "content": "--rule_start\n\nOLD\n--rule_end\n\nhi"},
                {"role": "user", "content": "u2"},
            ]
        }
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 1)
        self.assertEqual(body["messages"][0]["content"].count("--rule_start"), 1)
        self.assertIn("RULE-BODY", body["messages"][1]["content"])

    def test_marker_mentioned_in_body_still_gets_rules(self) -> None:
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": "please review this marker: --rule_start and --rule_end",
                }
            ]
        }
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 1)
        self.assertTrue(body["messages"][0]["content"].startswith("--rule_start"))

    def test_legacy_block_in_body_still_gets_rules(self) -> None:
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": "---rule_start\nOLD\n---rule_end\n\n帮我看看",
                }
            ]
        }
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 1)

    def test_existing_block_in_array_is_detected(self) -> None:
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "--rule_start\n\nOLD\n--rule_end\n\nhi",
                        }
                    ],
                },
                {"role": "user", "content": "u2"},
            ]
        }
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 1)

    def test_rule_goes_after_the_last_tool_result(self) -> None:
        body: dict[str, Any] = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": "r"},
                        {"type": "text", "text": "user follow-up"},
                    ],
                }
            ]
        }
        _, count = proxy_rule_injection._inject_system_prompt(body)
        self.assertEqual(count, 1)
        blocks = body["messages"][0]["content"]
        self.assertEqual(
            [block["type"] for block in blocks], ["tool_result", "text", "text"]
        )
        self.assertIn("RULE-BODY", blocks[1]["text"])
        self.assertEqual(blocks[2]["text"], "user follow-up")

    def test_strip_handles_legacy_full_and_short_blocks(self) -> None:
        text = (
            "---rule_start\nOLD\n---rule_end\n"
            "--rule_start\n\nNEW\n--rule_end\n"
            "--short_rule_start\nSHORT\n--short_rule_end\n"
            "USER"
        )
        self.assertEqual(proxy_rule_injection.strip_injected_rules(text), "USER")


class ScopedSystemPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = (
            proxy_rule_injection.SYSTEM_PROMPTS_FILE,
            proxy_rule_injection._sys_prompt_content,
            proxy_rule_injection._sys_prompt_mtime,
            proxy_rule_injection._sys_prompt_path,
            set(proxy_rule_injection._sys_prompt_missing_paths),
        )
        proxy_rule_injection.SYSTEM_PROMPTS_FILE = None
        proxy_rule_injection._sys_prompt_content = None
        proxy_rule_injection._sys_prompt_mtime = 0
        proxy_rule_injection._sys_prompt_path = ""
        proxy_rule_injection._sys_prompt_missing_paths.clear()

    def tearDown(self) -> None:
        (
            proxy_rule_injection.SYSTEM_PROMPTS_FILE,
            proxy_rule_injection._sys_prompt_content,
            proxy_rule_injection._sys_prompt_mtime,
            proxy_rule_injection._sys_prompt_path,
            saved_missing,
        ) = self._saved
        proxy_rule_injection._sys_prompt_missing_paths.clear()
        proxy_rule_injection._sys_prompt_missing_paths.update(saved_missing)

    def test_local_context_uses_base_notes_prompt(self) -> None:
        from agent_gateway.core import config_loader
        from agent_gateway.core.tenant import TenantContext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "agent-gateway.yaml").write_text(
                f'notes:\n  dir: "{root}/notes"\n', encoding="utf-8"
            )
            base_dir = root / "notes" / "MCP"
            base_dir.mkdir(parents=True)
            (base_dir / "System_Prompts.md").write_text("LOCAL-RULE", encoding="utf-8")
            scoped_dir = root / "notes" / "scopes" / "personal:alice" / "MCP"
            scoped_dir.mkdir(parents=True)
            (scoped_dir / "System_Prompts.md").write_text(
                "SCOPED-RULE", encoding="utf-8"
            )
            ctx = TenantContext("local", "alice", str(root))
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NOTES_DIR", None)
                config_loader.reset_cache()
                body = {"messages": [{"role": "user", "content": "hello"}]}
                data, count = proxy_rule_injection._inject_system_prompt(body, ctx)
        self.assertIsNotNone(data)
        self.assertEqual(count, 1)
        text = body["messages"][0]["content"]
        self.assertTrue(text.startswith(proxy_rule_injection.RULE_START_MARK))
        self.assertIn("LOCAL-RULE", text)
        self.assertNotIn("SCOPED-RULE", text)

    def test_notes_scope_resolves_for_jwt_bound_scope(self) -> None:
        from agent_gateway.core import config_loader
        from agent_gateway.core.principal import (
            Principal,
            ScopeFilter,
            ScopeRef,
        )
        from agent_gateway.core.scope import bind_identity
        from agent_gateway.core.tenant import TenantContext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "agent-gateway.yaml").write_text(
                f'notes:\n  dir: "{root}/notes"\n', encoding="utf-8"
            )
            scope = "personal:acme:alice"
            prompt_dir = root / "notes" / "scopes" / scope / "MCP"
            prompt_dir.mkdir(parents=True)
            (prompt_dir / "System_Prompts.md").write_text(
                "JWT-SCOPED-RULE", encoding="utf-8"
            )
            ctx = TenantContext("acme", "alice", str(root))
            principal = Principal(
                tenant_id="acme",
                user_id="alice",
                readable_scope_ids=(scope,),
                active_scope_id=scope,
                mode="jwt",
            )
            ref = ScopeRef("acme", scope, "alice")
            filt = ScopeFilter("acme", (scope,), scope)
            config_loader.reset_cache()
            body = {"messages": [{"role": "user", "content": "hello"}]}
            with bind_identity(principal, ref, filt):
                _, count = proxy_rule_injection._inject_system_prompt(body, ctx)
        self.assertEqual(count, 1)
        self.assertIn("JWT-SCOPED-RULE", body["messages"][0]["content"])

    def test_missing_local_prompt_logs_once(self) -> None:
        from agent_gateway.core import config_loader
        from agent_gateway.core.tenant import TenantContext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "agent-gateway.yaml").write_text(
                f'notes:\n  dir: "{root}/notes"\n', encoding="utf-8"
            )
            ctx = TenantContext("local", "alice", str(root))
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NOTES_DIR", None)
                config_loader.reset_cache()
                with mock.patch.object(
                    proxy_rule_injection.logger, "warning"
                ) as warning:
                    first = proxy_rule_injection._inject_system_prompt(
                        {"messages": [{"role": "user", "content": "a"}]}, ctx
                    )
                    second = proxy_rule_injection._inject_system_prompt(
                        {"messages": [{"role": "user", "content": "b"}]}, ctx
                    )
        self.assertEqual(first, (None, 0))
        self.assertEqual(second, (None, 0))
        self.assertEqual(warning.call_count, 1)
        self.assertIn("system_prompt_read_failed", warning.call_args[0][0])


class EntryPathTests(unittest.TestCase):
    def test_entry_paths_are_normalized(self) -> None:
        for entry in ("/open", "/raw", ""):
            self.assertEqual(
                proxy_config._upstream_path(f"{entry}/v1/messages"), "v1/messages"
            )


class RawEntryTests(ProxyTestBase):
    """`/raw/*` is the transparent entry: same routing, no rule injection."""

    provider_format = "anthropic"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as fh:
            fh.write("RAW-TEST-RULE")
            self.prompt_path = fh.name
        self._original_prompt_path = proxy_rule_injection.SYSTEM_PROMPTS_FILE
        proxy_rule_injection.SYSTEM_PROMPTS_FILE = self.prompt_path
        proxy_rule_injection._sys_prompt_content = None
        proxy_rule_injection._sys_prompt_mtime = 0

    async def asyncTearDown(self) -> None:
        proxy_rule_injection.SYSTEM_PROMPTS_FILE = self._original_prompt_path
        proxy_rule_injection._sys_prompt_content = None
        proxy_rule_injection._sys_prompt_mtime = 0
        os.unlink(self.prompt_path)
        await super().asyncTearDown()

    async def test_raw_entry_skips_rule_injection(self) -> None:
        reply = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "test-model",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 2, "output_tokens": 1},
        }
        self.upstream.enqueue_json(reply)
        self.upstream.enqueue_json(reply)
        body = {
            "model": "test-model",
            "max_tokens": 16,
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
                {"role": "user", "content": "next"},
            ],
        }
        await self.proxy.post("/v1/messages", json=body)
        await self.proxy.post("/raw/v1/messages", json=body)

        normal, raw = self.upstream.requests
        self.assertEqual(normal["path"], "/v1/messages")
        self.assertEqual(raw["path"], "/v1/messages")
        self.assertIn("RAW-TEST-RULE", json.dumps(normal["body"]))
        self.assertNotIn("RAW-TEST-RULE", json.dumps(raw["body"]))
        self.assertEqual(raw["body"]["messages"][0]["content"], "hello")


class ReverseConversionTests(ProxyTestBase):
    """OpenAI client → anthropic provider: path, header and response must all convert."""

    provider_format = "anthropic"

    ANTHROPIC_SSE = (
        'event: message_start\ndata: {"type":"message_start","message":{"model":"upstream-model","usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )

    async def test_openai_entry_is_converted_for_anthropic_upstream(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [
                    {"role": "system", "content": "SYS"},
                    {"role": "user", "content": "hello"},
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        upstream = self.upstream.requests[0]
        self.assertEqual(upstream["path"], "/v1/messages")
        system = upstream["body"]["system"]
        system_text = (
            system
            if isinstance(system, str)
            else "".join(block.get("text", "") for block in system)
        )
        self.assertEqual(system_text.strip(), "SYS")
        self.assertNotIn("choices", upstream["body"])
        header_names = {k.lower() for k in upstream["headers"]}
        self.assertIn("anthropic-version", header_names)

        data = await resp.json()
        self.assertEqual(data["object"], "chat.completion")
        self.assertEqual(data["choices"][0]["message"]["content"], "hi")
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")
        self.assertEqual(data["usage"]["prompt_tokens"], 4)
        self.assertEqual(data["usage"]["completion_tokens"], 1)

    async def test_openai_stream_is_converted_from_anthropic_sse(self) -> None:
        self.upstream.enqueue_sse(self.ANTHROPIC_SSE)
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        text = await resp.text()
        self.assertIn('"object": "chat.completion.chunk"', text)
        self.assertIn('"content": "hello"', text)
        self.assertIn('"finish_reason": "stop"', text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))


class TraceHeaderTests(ProxyTestBase):
    """The response header must match the api_usage row of the same request."""

    provider_format = "anthropic"

    async def _latest_trace_row(self) -> str | None:
        deadline = asyncio.get_running_loop().time() + 2.0
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(usage_constants.db_path()) as conn:
                row = conn.execute(
                    "SELECT trace_id FROM api_usage ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            if row and row[0]:
                return str(row[0])
            await asyncio.sleep(0.05)
        return None

    async def test_json_response_header_matches_usage_row(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "msg_trace",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "trace"}],
            },
        )
        trace_id = resp.headers.get("X-Trace-Id", "")
        self.assertTrue(trace_id.startswith("rt_"))
        self.assertEqual(await self._latest_trace_row(), trace_id)

    async def test_stream_response_carries_trace_id(self) -> None:
        self.upstream.enqueue_sse(NoteTests.SSE)
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        await resp.text()
        self.assertTrue(resp.headers.get("X-Trace-Id", "").startswith("rt_"))


class BalanceAlertTests(unittest.TestCase):
    """402 is a billing outage; it must be visible once, not once per retry."""

    def setUp(self) -> None:
        proxy_rewrite._balance_alerts.clear()
        self.state = cast(
            proxy_state._ProxyState,
            SimpleNamespace(
                provider={"name": "deepseek"},
                upstream="https://api.deepseek.com/anthropic/v1/messages",
            ),
        )

    def tearDown(self) -> None:
        proxy_rewrite._balance_alerts.clear()

    def test_repeated_402_logs_once(self) -> None:
        body = b'{"error":"Insufficient Balance"}'
        with mock.patch.object(proxy_config.logger, "error") as log:
            proxy_rewrite._note_balance_exhausted(self.state, 402, body)
            proxy_rewrite._note_balance_exhausted(self.state, 402, body)
        log.assert_called_once()
        self.assertIn("upstream_balance_exhausted", log.call_args.args[0])

    def test_non_402_is_ignored(self) -> None:
        with mock.patch.object(proxy_config.logger, "error") as log:
            proxy_rewrite._note_balance_exhausted(self.state, 502, b"boom")
        log.assert_not_called()

    def test_alert_resumes_after_window(self) -> None:
        body = b'{"error":"Insufficient Balance"}'
        with mock.patch.object(proxy_rewrite, "time") as clock:
            clock.monotonic.side_effect = [100.0, 100.0, 161.0]
            with mock.patch.object(proxy_config.logger, "error") as log:
                proxy_rewrite._note_balance_exhausted(self.state, 402, body)
                proxy_rewrite._note_balance_exhausted(self.state, 402, body)
                proxy_rewrite._note_balance_exhausted(self.state, 402, body)
        self.assertEqual(log.call_count, 2)


class ConversionCompatibilityTests(ProxyTestBase):
    provider_format = "openai"

    async def test_tool_reference_is_degraded_for_openai_upstream(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-compat",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "ToolSearch",
                                "input": {},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_1",
                                "content": [
                                    {
                                        "type": "tool_reference",
                                        "tool_name": "mcp__mino-brain__recall",
                                    }
                                ],
                            }
                        ],
                    },
                ],
            },
        )
        self.assertEqual(resp.status, 200)
        upstream = self.upstream.requests[0]
        self.assertEqual(upstream["path"], "/v1/chat/completions")
        body = upstream["body"]
        self.assertEqual(body["max_completion_tokens"], 16)
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("tool_reference", json.dumps(body))
        tool_messages = [m for m in body["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertIn(
            "[tool loaded: mcp__mino-brain__recall]", tool_messages[0]["content"]
        )

    async def _assert_error_passthrough(self, *, stream: bool) -> None:
        self.upstream.enqueue_json(
            {"error": {"message": "rate limited", "type": "rate_limit"}},
            status=429,
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "stream": stream,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 429)
        data = await resp.json()
        self.assertEqual(data["error"]["message"], "rate limited")
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT error_message FROM gateway_log "
                "WHERE path='/v1/messages' AND status_code=429 "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("rate limited", row[0])

    async def test_converted_stream_error_body_passes_through(self) -> None:
        await self._assert_error_passthrough(stream=True)

    async def test_converted_nonstream_error_body_passes_through(self) -> None:
        await self._assert_error_passthrough(stream=False)

    async def test_tools_conflict_retries_when_effort_omitted(self) -> None:
        self.upstream.enqueue_json(
            {
                "error": {
                    "code": "provider_invalid_request",
                    "message": (
                        "Function tools with reasoning_effort are not supported."
                    ),
                }
            },
            status=400,
        )
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-1",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 32,
                "tools": [
                    {
                        "name": "noop",
                        "description": "no-op",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        first = self.upstream.requests[0]["body"]
        second = self.upstream.requests[1]["body"]
        self.assertNotIn("reasoning_effort", first)
        self.assertEqual(second["reasoning_effort"], "none")

    async def test_tools_reasoning_conflict_retries_with_effort_none(self) -> None:
        self.upstream.enqueue_json(
            {
                "error": {
                    "code": "provider_invalid_request",
                    "message": (
                        "Function tools with reasoning_effort are not supported "
                        "in /v1/chat/completions. Use /v1/responses or set "
                        "reasoning_effort to 'none'."
                    ),
                }
            },
            status=400,
        )
        self.upstream.enqueue_sse(
            'data: {"id":"c1","model":"test-model","choices":[{"index":0,'
            '"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
            'data: {"id":"c1","model":"test-model","choices":[{"index":0,'
            '"delta":{},"finish_reason":"stop"}]}\n\n'
            'data: {"id":"c1","model":"test-model","choices":[],'
            '"usage":{"prompt_tokens":5,"completion_tokens":1}}\n\n'
            "data: [DONE]\n\n"
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 64,
                "stream": True,
                "thinking": {"type": "enabled", "budget_tokens": 2048},
                "tools": [
                    {
                        "name": "get_weather",
                        "description": "weather",
                        "input_schema": {"type": "object"},
                    }
                ],
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("ok", text)
        self.assertEqual(len(self.upstream.requests), 2)
        first = self.upstream.requests[0]["body"]
        second = self.upstream.requests[1]["body"]
        self.assertEqual(first["reasoning_effort"], "medium")
        self.assertEqual(second["reasoning_effort"], "none")


class ResponsesProviderTests(ProxyTestBase):
    provider_format = "responses"

    async def test_anthropic_request_uses_responses_endpoint(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "hi"}],
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 60},
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 32,
                "thinking": {"type": "enabled", "budget_tokens": 2048},
                "tools": [
                    {
                        "name": "noop",
                        "description": "no-op",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["content"][0]["text"], "hi")
        self.assertEqual(data["usage"]["input_tokens"], 40)
        self.assertEqual(data["usage"]["cache_read_input_tokens"], 60)
        upstream = self.upstream.requests[0]
        self.assertEqual(upstream["path"], "/v1/responses")
        body = upstream["body"]
        self.assertEqual(body["max_output_tokens"], 32)
        self.assertEqual(body["reasoning"], {"effort": "medium", "summary": "auto"})
        self.assertIs(body["store"], False)
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["tools"][0]["name"], "noop")
        self.assertEqual(body["input"][0]["role"], "user")

    async def test_anthropic_stream_from_responses(self) -> None:
        self.upstream.enqueue_sse(
            'event: response.created\ndata: {"type":"response.created","response":'
            '{"id":"resp_1","model":"test-model","output":[]}}\n\n'
            'event: response.output_item.added\ndata: {"type":'
            '"response.output_item.added","output_index":0,"item":'
            '{"id":"msg_1","type":"message","role":"assistant","content":[]}}\n\n'
            'event: response.output_text.delta\ndata: {"type":'
            '"response.output_text.delta","item_id":"msg_1","output_index":0,'
            '"delta":"hello"}\n\n'
            'event: response.completed\ndata: {"type":"response.completed",'
            '"response":{"id":"resp_1","model":"test-model","status":"completed",'
            '"output":[{"type":"message","content":[{"type":"output_text",'
            '"text":"hello"}]}],"usage":{"input_tokens":100,'
            '"output_tokens":10,"input_tokens_details":{"cached_tokens":60}}}}\n\n'
        )
        with sqlite3.connect(usage_constants.db_path()) as conn:
            before = conn.execute(
                "SELECT COUNT(*) FROM gateway_log WHERE path='/v1/messages'"
            ).fetchone()[0]
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("event: message_start", text)
        self.assertIn('"text": "hello"', text)
        self.assertIn('"stop_reason": "end_turn"', text)
        self.assertIn("event: message_stop", text)
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT input_tokens, output_tokens, cache_read_tokens, "
                "stop_reason FROM api_usage ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, (100, 10, 60, "end_turn"))
        with sqlite3.connect(usage_constants.db_path()) as conn:
            after = conn.execute(
                "SELECT COUNT(*) FROM gateway_log WHERE path='/v1/messages'"
            ).fetchone()[0]
        self.assertEqual(after, before)

    async def test_empty_upstream_stream_returns_error_event(self) -> None:
        self.upstream.enqueue_sse("")
        with mock.patch.object(proxy_config.logger, "warning") as log:
            resp = await self.proxy.post(
                "/v1/messages",
                json={
                    "model": "test-model",
                    "max_tokens": 32,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
            text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("event: error", text)
        self.assertIn("upstream returned an empty response stream", text)
        self.assertNotIn("event: message_stop", text)
        self.assertTrue(
            any("UpstreamEmptyStream" in call.args[0] for call in log.call_args_list)
        )
        row = await self._wait_gateway_error("UpstreamEmptyStream")
        self.assertEqual(
            row,
            ("UpstreamEmptyStream", "upstream stream ended without content or usage"),
        )

    async def test_failed_upstream_stream_returns_error_event(self) -> None:
        self.upstream.enqueue_sse(
            'event: response.failed\ndata: {"type":"response.failed","response":'
            '{"id":"resp_1","model":"test-model","status":"failed","output":[],'
            '"error":{"type":"server_error","message":"upstream boom"}}}\n\n'
        )
        with mock.patch.object(proxy_config.logger, "warning") as log:
            resp = await self.proxy.post(
                "/v1/messages",
                json={
                    "model": "test-model",
                    "max_tokens": 32,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
            text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("event: error", text)
        self.assertIn('"message": "upstream boom"', text)
        self.assertNotIn("event: message_stop", text)
        self.assertNotIn("event: message_start", text)
        self.assertTrue(
            any("UpstreamStreamError" in call.args[0] for call in log.call_args_list)
        )
        row = await self._wait_gateway_error("UpstreamStreamError")
        self.assertEqual(row, ("UpstreamStreamError", "upstream boom"))

    async def _wait_gateway_error(self, expected: str) -> tuple[Any, ...] | None:
        row: tuple[Any, ...] | None = None
        for _ in range(40):
            with sqlite3.connect(usage_constants.db_path()) as conn:
                fetched: Any = conn.execute(
                    "SELECT error_type, error_message FROM gateway_log "
                    "WHERE path='/v1/messages' AND error_type IS NOT NULL "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
            row = fetched if isinstance(fetched, tuple) else None
            if row and row[0] == expected:
                return row
            await asyncio.sleep(0.05)
        return row

    async def test_responses_client_via_openai_provider(self) -> None:
        providers = [
            {
                "name": "fake",
                "url": f"http://127.0.0.1:{self.upstream_server.port}",
                "api_format": "openai",
                "api_key": "",
                "models": ["test-model"],
            }
        ]
        self._proxy_config = replace(
            self._proxy_config,
            providers_json=json.dumps(providers),
            providers=tuple(providers),
        )
        self.upstream.enqueue_sse(
            'data: {"id":"c1","model":"test-model","choices":[{"index":0,'
            '"delta":{"content":"yo"},"finish_reason":null}]}\n\n'
            'data: {"id":"c1","model":"test-model","choices":[{"index":0,'
            '"delta":{},"finish_reason":"stop"}]}\n\n'
            'data: {"id":"c1","model":"test-model","choices":[],'
            '"usage":{"prompt_tokens":5,"completion_tokens":1}}\n\n'
            "data: [DONE]\n\n"
        )
        resp = await self.proxy.post(
            "/v1/responses",
            json={
                "model": "test-model",
                "input": "hi",
                "stream": True,
            },
        )
        text = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("event: response.created", text)
        self.assertIn('"delta": "yo"', text)
        self.assertIn("event: response.completed", text)
        self.assertEqual(self.upstream.requests[0]["path"], "/v1/chat/completions")

    async def test_tools_reasoning_conflict_retries_with_effort_none(self) -> None:
        self.upstream.enqueue_json(
            {
                "error": {
                    "code": "provider_invalid_request",
                    "message": (
                        "Function tools with reasoning are not supported "
                        "for this route."
                    ),
                }
            },
            status=400,
        )
        self.upstream.enqueue_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "test-model",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
                "usage": {"input_tokens": 5, "output_tokens": 1},
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 32,
                "thinking": {"type": "enabled", "budget_tokens": 2048},
                "tools": [
                    {
                        "name": "noop",
                        "description": "no-op",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        first = self.upstream.requests[0]["body"]
        second = self.upstream.requests[1]["body"]
        self.assertEqual(first["reasoning"]["effort"], "medium")
        self.assertEqual(second["reasoning"], {"effort": "none"})


class ConversionUsageAccountingTests(ProxyTestBase):
    provider_format = "openai"

    OPENAI_SSE = (
        'data: {"id":"c1","model":"test-model","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
        'data: {"id":"c1","model":"test-model","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        'data: {"id":"c1","model":"test-model","choices":[],"usage":{"prompt_tokens":100,"completion_tokens":10,"total_tokens":110,"prompt_tokens_details":{"cached_tokens":60}}}\n\n'
        "data: [DONE]\n\n"
    )

    async def test_converted_nonstream_keeps_raw_cache_usage(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-cache",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 10,
                    "total_tokens": 110,
                    "prompt_tokens_details": {"cached_tokens": 60},
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        data = await resp.json()
        self.assertEqual(data["usage"]["input_tokens"], 40)
        self.assertEqual(data["usage"]["cache_read_input_tokens"], 60)
        self.assertEqual(data["usage"]["output_tokens"], 10)
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens, stop_reason FROM api_usage ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, (100, 10, 60, 0, "end_turn"))

    async def test_converted_stream_keeps_raw_cache_usage(self) -> None:
        self.upstream.enqueue_sse(self.OPENAI_SSE)
        resp = await self.proxy.post(
            "/v1/messages",
            json={
                "model": "test-model",
                "max_tokens": 16,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        text = await resp.text()
        self.assertIn("cache_read_input_tokens", text)
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens, stop_reason FROM api_usage ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, (100, 10, 60, 0, "end_turn"))


class ReverseConversionUsageAccountingTests(ProxyTestBase):
    provider_format = "anthropic"

    ANTHROPIC_SSE = (
        'event: message_start\ndata: {"type":"message_start","message":{"model":"test-model","usage":{"input_tokens":40,"cache_read_input_tokens":60,"cache_creation_input_tokens":5,"output_tokens":0}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":10}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )

    async def test_converted_nonstream_keeps_raw_cache_usage(self) -> None:
        self.upstream.enqueue_json(
            {
                "id": "msg_cache",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 40,
                    "output_tokens": 10,
                    "cache_read_input_tokens": 60,
                    "cache_creation_input_tokens": 5,
                },
            }
        )
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        data = await resp.json()
        self.assertEqual(data["usage"]["prompt_tokens"], 105)
        self.assertEqual(data["usage"]["completion_tokens"], 10)
        self.assertEqual(data["usage"]["prompt_tokens_details"]["cached_tokens"], 60)
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens, stop_reason FROM api_usage ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, (40, 10, 60, 5, "end_turn"))

    async def test_converted_stream_keeps_raw_cache_usage(self) -> None:
        self.upstream.enqueue_sse(self.ANTHROPIC_SSE)
        resp = await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        text = await resp.text()
        self.assertIn('"cached_tokens": 60', text)
        self.assertIn('"prompt_tokens": 105', text)
        self.assertGreaterEqual(await self._wait_for_usage(1), 1)
        with sqlite3.connect(usage_constants.db_path()) as conn:
            row = conn.execute(
                "SELECT input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens, stop_reason FROM api_usage ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row, (40, 10, 60, 5, "end_turn"))


class ProtocolConversionFieldTests(unittest.TestCase):
    def test_openai_thinking_maps_to_anthropic_and_defaults_max_tokens(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "enabled"},
                "reasoning_effort": "low",
            },
            "openai",
            "anthropic",
        )
        self.assertEqual(converted["max_tokens"], 4096)
        self.assertEqual(
            converted["thinking"], {"type": "enabled", "budget_tokens": 1024}
        )
        self.assertNotIn("reasoning_effort", converted)

    def test_openai_disabled_thinking_maps_to_anthropic(self) -> None:
        converted = protocols.convert_request(
            {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128,
                "thinking": {"type": "disabled"},
                "reasoning_effort": "none",
            },
            "openai",
            "anthropic",
        )
        self.assertEqual(converted["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", converted)
        self.assertEqual(converted["max_tokens"], 128)

    def test_anthropic_thinking_maps_to_openai(self) -> None:
        enabled = protocols.convert_request(
            {
                "model": "m",
                "max_tokens": 2048,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "enabled", "budget_tokens": 1024},
            },
            "anthropic",
            "openai",
        )
        self.assertNotIn("thinking", enabled)
        self.assertEqual(enabled["reasoning_effort"], "low")
        self.assertEqual(enabled["max_completion_tokens"], 2048)
        disabled = protocols.convert_request(
            {
                "model": "m",
                "max_tokens": 2048,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "disabled"},
            },
            "anthropic",
            "openai",
        )
        self.assertNotIn("thinking", disabled)
        self.assertEqual(disabled["reasoning_effort"], "none")

    def test_sse_usage_merges_anthropic_start_and_delta(self) -> None:
        merged = protocols.extract_usage_from_sse(
            ReverseConversionUsageAccountingTests.ANTHROPIC_SSE.encode(),
            api_format="anthropic",
        )
        assert merged is not None
        self.assertEqual(merged["usage"]["input_tokens"], 40)
        self.assertEqual(merged["usage"]["cache_read_input_tokens"], 60)
        self.assertEqual(merged["usage"]["cache_creation_input_tokens"], 5)
        self.assertEqual(merged["usage"]["output_tokens"], 10)

    def test_openai_finish_reason_gives_end_turn_stop_reason(self) -> None:
        from agent_gateway.services.proxy.usage_extract import extract_response_context

        ctx = extract_response_context(
            {"choices": [{"finish_reason": "stop"}], "usage": {}}
        )
        self.assertEqual(ctx["stop_reason"], "end_turn")


class UsageResolverRecursionTests(unittest.IsolatedAsyncioTestCase):
    async def test_ask_model_does_not_reenter_itself(self) -> None:
        from agent_gateway.core import prompt_loader
        from agent_gateway.llm import client as llm_client
        from agent_gateway.services.proxy import usage_resolver

        usage_resolver._ASK_IN_PROGRESS = False
        self.addCleanup(setattr, usage_resolver, "_ASK_IN_PROGRESS", False)
        resolver = usage_resolver.UsageFieldResolver()
        calls = 0

        async def fake_achat(*_args: Any, **_kwargs: Any) -> str:
            nonlocal calls
            calls += 1
            nested = await resolver._ask_model({"model": "m", "usage": {}})
            self.assertIsNone(nested)
            return "{}"

        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(llm_client, "achat", side_effect=fake_achat),
            mock.patch.object(prompt_loader, "prompt", return_value="classify"),
        ):
            self.assertEqual(await resolver._ask_model({"usage": {}}), {})
        self.assertEqual(calls, 1)
        self.assertFalse(usage_resolver._ASK_IN_PROGRESS)


class Upstream500RetryTests(ProxyTestBase):
    provider_format = "openai"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        proxy_rewrite._upstream_500_state.clear()

    async def asyncTearDown(self) -> None:
        proxy_rewrite._upstream_500_state.clear()
        await super().asyncTearDown()

    async def _post(self) -> Any:
        return await self.proxy.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )

    async def test_500_retries_then_succeeds(self) -> None:
        self.upstream.enqueue_empty(500)
        self.upstream.enqueue_empty(500)
        self.upstream.enqueue_json(
            {
                "id": "chatcmpl-ok",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                },
            }
        )
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            resp = await self.proxy.get("/v1/chat/completions")
        await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.upstream.requests), 3)

    async def test_500_non_idempotent_not_retried(self) -> None:
        self.upstream.enqueue_empty(500)
        resp = await self._post()
        await resp.text()
        self.assertEqual(resp.status, 500)
        self.assertEqual(len(self.upstream.requests), 1)

    async def test_500_circuit_opens_and_short_circuits(self) -> None:
        with (
            mock.patch.object(proxy_rewrite, "_UPSTREAM_500_RETRY_MAX", 0),
            mock.patch("asyncio.sleep", new=mock.AsyncMock()),
        ):
            for _ in range(5):
                self.upstream.enqueue_empty(500)
                resp = await self._post()
                await resp.text()
                self.assertEqual(resp.status, 500)
            self.assertEqual(len(self.upstream.requests), 5)
            resp = await self._post()
            await resp.text()
        self.assertEqual(resp.status, 502)
        self.assertEqual(len(self.upstream.requests), 5)


if __name__ == "__main__":
    unittest.main()
