"""Host-facing REST capabilities served next to the MCP endpoint.

These routes are the gateway's generic surface (read a page, summarize text, run one
LLM turn); business orchestration stays in the host. They are module-level so they can be
built and tested without booting the memory layer.
"""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_gateway.core import prompt_loader
from agent_gateway.core.conventions import (
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_LLM_UNAVAILABLE,
    error_envelope,
    success_envelope,
)
from agent_gateway.llm import client as llm_client
from agent_gateway.services.mcp.server_tool_schema import (
    DEFAULT_READ_MAX_CHARS,
    DEFAULT_SUMMARIZE_MAX_TOKENS,
)
from agent_gateway.services.mcp.server_utils import int_arg
from agent_gateway.services.quality import service as quality_service
from agent_gateway.services.read.read_service import normalize_max_chars, read_url
from agent_gateway.services.summarize import text as summarize_service


def read_args(arguments: dict[str, Any]) -> tuple[str, int, bool, bool]:
    """Shared by the `read_url` MCP tool and `/api/read`; one place owns defaults."""
    return (
        str(arguments.get("url", "")).strip(),
        normalize_max_chars(int_arg(arguments, "max_chars", DEFAULT_READ_MAX_CHARS)),
        arguments.get("use_proxy", False) is True,
        arguments.get("render", False) is True,
    )


def summarize_args(arguments: dict[str, Any]) -> tuple[str, str, int]:
    """Normalize `/api/summarize` arguments."""
    return (
        str(arguments.get("text", "")),
        str(arguments.get("instruction", "")),
        max(
            64,
            min(int_arg(arguments, "max_tokens", DEFAULT_SUMMARIZE_MAX_TOKENS), 4000),
        ),
    )


async def api_summarize(request: Request) -> JSONResponse:
    text, instruction, max_tokens = summarize_args(await request.json())
    result = await asyncio.to_thread(
        summarize_service.summarize_text, text, instruction, max_tokens
    )
    return JSONResponse(result)


async def api_read(request: Request) -> JSONResponse:
    result = await asyncio.to_thread(read_url, *read_args(await request.json()))
    return JSONResponse(result)


async def api_llm_chat(request: Request) -> JSONResponse:
    body = await request.json()
    number = (int, float)
    temperature = body.get("temperature")
    timeout = body.get("timeout")
    extra_body = body.get("extra_body")
    retry = llm_client.BACKGROUND_RETRY if body.get("background") is True else None
    result = await asyncio.to_thread(
        llm_client.chat_result,
        str(body.get("prompt", "")),
        system=str(body.get("system", "")) or None,
        temperature=float(temperature) if isinstance(temperature, number) else None,
        max_tokens=int_arg(body, "max_tokens", 1024),
        timeout=float(timeout) if isinstance(timeout, number) else None,
        disable_thinking=body.get("disable_thinking") is True,
        extra_body=extra_body if isinstance(extra_body, dict) else None,
        label=str(body.get("label", "host_chat")),
        retry=retry,
    )
    if result.text is None:
        if result.kind is not None:
            return JSONResponse(
                {
                    "ok": False,
                    "error": ERROR_LLM_UNAVAILABLE,
                    "kind": result.kind.value,
                }
            )
        return JSONResponse({"ok": False, "error": ERROR_LLM_UNAVAILABLE})
    return JSONResponse(success_envelope(text=result.text))


def _optional_int(body: dict[str, Any], key: str) -> int | None:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _optional_float(body: dict[str, Any], key: str) -> float | None:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


async def _json_body(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def quality_score_args(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "text": str(body.get("text", "") or ""),
        "title": str(body.get("title", "") or ""),
        "source": str(body.get("source", "") or ""),
        "profile": str(body.get("profile", "default") or "default"),
        "reason_language": str(body.get("reason_language", "") or ""),
        "max_chars": _optional_int(body, "max_chars"),
        "timeout": _optional_float(body, "timeout"),
        "filter_types": _filter_types(body),
    }


def _filter_types(body: dict[str, Any]) -> list[str]:
    raw = body.get("filter_types")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if isinstance(item, str) and item.strip()]


async def api_quality_score(request: Request) -> JSONResponse:
    body = await _json_body(request)
    if body is None:
        return JSONResponse(error_envelope(ERROR_INVALID_REQUEST))
    try:
        result = await asyncio.to_thread(
            quality_service.score_text, **quality_score_args(body)
        )
    except Exception as e:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse(error_envelope(ERROR_INTERNAL, error=str(e)))
    response = JSONResponse(result)
    trace_id = result.get("trace_id")
    if trace_id:
        response.headers["X-Trace-Id"] = str(trace_id)
    return response


async def api_quality_score_batch(request: Request) -> JSONResponse:
    body = await _json_body(request)
    if body is None:
        return JSONResponse(error_envelope(ERROR_INVALID_REQUEST))
    items = body.get("items")
    if not isinstance(items, list):
        return JSONResponse(error_envelope(ERROR_INVALID_REQUEST))
    try:
        result = await asyncio.to_thread(
            quality_service.score_batch,
            items,
            profile=str(body.get("profile", "default") or "default"),
            reason_language=str(body.get("reason_language", "") or ""),
            max_chars=_optional_int(body, "max_chars"),
            timeout=_optional_float(body, "timeout"),
            concurrency=_optional_int(body, "concurrency"),
            filter_types=_filter_types(body),
        )
    except Exception as e:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse(error_envelope(ERROR_INTERNAL, error=str(e)))
    response = JSONResponse(result)
    trace_id = result.get("trace_id")
    if trace_id:
        response.headers["X-Trace-Id"] = str(trace_id)
    return response


async def api_quality_stats(request: Request) -> JSONResponse:
    raw_days = request.query_params.get("days", "7")
    try:
        days = max(1, min(90, int(raw_days)))
    except (TypeError, ValueError):
        days = 7
    try:
        payload = await asyncio.to_thread(quality_service.stats, days)
    except Exception as e:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse(error_envelope(ERROR_INTERNAL, error=str(e)))
    return JSONResponse(success_envelope(stats=payload))


async def api_prompts_reload(request: Request) -> JSONResponse:
    try:
        cleared = prompt_loader.clear_cache()
    except Exception as e:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse({"ok": False, "error": str(e)})
    return JSONResponse(success_envelope(cleared=cleared))


REST_ROUTES = [
    Route("/api/prompts/reload", endpoint=api_prompts_reload, methods=["POST"]),
    Route("/api/summarize", endpoint=api_summarize, methods=["POST"]),
    Route("/api/read", endpoint=api_read, methods=["POST"]),
    Route("/api/llm/chat", endpoint=api_llm_chat, methods=["POST"]),
    Route("/api/quality/score", endpoint=api_quality_score, methods=["POST"]),
    Route(
        "/api/quality/score_batch",
        endpoint=api_quality_score_batch,
        methods=["POST"],
    ),
    Route("/api/quality/stats", endpoint=api_quality_stats, methods=["GET"]),
]
