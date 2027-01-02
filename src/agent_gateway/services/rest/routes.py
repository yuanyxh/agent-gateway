"""Stateless REST endpoints and memory REST forwarding for gateway-edge."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from time import monotonic
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from agent_gateway.core import config as gateway_config, prompt_loader, rate_limit
from agent_gateway.core.access import is_admin
from agent_gateway.core.auth import auth_denied_counts, jwks_age_seconds
from agent_gateway.core.conventions import (
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_LLM_UNAVAILABLE,
    ERROR_CAPABILITY_UNSUPPORTED,
    ERROR_RATE_LIMITED,
    ERROR_UNAUTHORIZED,
    HEALTH_STATUS_DEGRADED,
    HEALTH_STATUS_OK,
    MCP_SERVICE_NAME,
    error_envelope,
    error_http_status,
    success_envelope,
)
from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.numbers import optional_float, optional_int
from agent_gateway.core.principal import ScopeError, validate_scope_id
from agent_gateway.core.scope import current_principal
from agent_gateway.core.tenant import current_tenant_context
from agent_gateway.llm import client as llm_client
from agent_gateway.services.protocol.args import int_arg
from agent_gateway.services.protocol.tool_schema import (
    DEFAULT_READ_MAX_CHARS,
    DEFAULT_SUMMARIZE_MAX_TOKENS,
)
from agent_gateway.services.ipc.protocol import HEALTH_TIMEOUT_S
from agent_gateway.services.quality import service as quality_service
from agent_gateway.services.quality.config import normalize_filter_types
from agent_gateway.services.read.read_service import normalize_max_chars, read_url
from agent_gateway.services.summarize import text as summarize_service

HEALTH_PROBE_BUDGET_S = HEALTH_TIMEOUT_S + 0.2
HEALTH_READINESS_MIN_INTERVAL_S = 2.0

_logger = logging.getLogger(__name__)


def read_args(arguments: dict[str, Any]) -> tuple[str, int, bool]:
    """Shared by the `read_url` MCP tool and `/api/read`; one place owns defaults."""
    return (
        str(arguments.get("url", "")).strip(),
        normalize_max_chars(int_arg(arguments, "max_chars", DEFAULT_READ_MAX_CHARS)),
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


def _admin_denied() -> JSONResponse | None:
    if is_admin(current_principal()):
        return None
    return JSONResponse(error_envelope(ERROR_UNAUTHORIZED), status_code=403)


def _rate_limited(bucket: str) -> JSONResponse | None:
    allowed, retry_after = rate_limit.allow(bucket, current_principal())
    if allowed:
        return None
    response = JSONResponse(error_envelope(ERROR_RATE_LIMITED), status_code=429)
    response.headers["Retry-After"] = str(retry_after)
    return response


async def api_summarize(request: Request) -> JSONResponse:
    limited = _rate_limited("summarize")
    if limited is not None:
        return limited
    text, instruction, max_tokens = summarize_args(await request.json())
    result = await asyncio.to_thread(
        summarize_service.summarize_text, text, instruction, max_tokens
    )
    return JSONResponse(result)


async def api_read(request: Request) -> JSONResponse:
    limited = _rate_limited("read")
    if limited is not None:
        return limited
    result = await asyncio.to_thread(read_url, *read_args(await request.json()))
    return JSONResponse(result)


async def api_llm_chat(request: Request) -> JSONResponse:
    limited = _rate_limited("llm_chat")
    if limited is not None:
        return limited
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
                {"ok": False, "error": ERROR_LLM_UNAVAILABLE, "kind": result.kind.value}
            )
        return JSONResponse({"ok": False, "error": ERROR_LLM_UNAVAILABLE})
    return JSONResponse(success_envelope(text=result.text))


def _optional_int(body: dict[str, Any], key: str) -> int | None:
    return optional_int(body.get(key))


def _optional_float(body: dict[str, Any], key: str) -> float | None:
    return optional_float(body.get(key))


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
    return list(normalize_filter_types(body.get("filter_types")))


async def api_quality_score(request: Request) -> JSONResponse:
    limited = _rate_limited("quality_score")
    if limited is not None:
        return limited
    body = await _json_body(request)
    if body is None:
        return JSONResponse(error_envelope(ERROR_INVALID_REQUEST))
    try:
        result = await asyncio.to_thread(
            quality_service.score_text, **quality_score_args(body)
        )
    except Exception as exc:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse(error_envelope(ERROR_INTERNAL, error=str(exc)))
    response = JSONResponse(result)
    trace_id = result.get("trace_id")
    if trace_id:
        response.headers["X-Trace-Id"] = str(trace_id)
    return response


async def api_quality_score_batch(request: Request) -> JSONResponse:
    limited = _rate_limited("quality_score_batch")
    if limited is not None:
        return limited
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
    except Exception as exc:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse(error_envelope(ERROR_INTERNAL, error=str(exc)))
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
    except Exception as exc:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse(error_envelope(ERROR_INTERNAL, error=str(exc)))
    return JSONResponse(success_envelope(stats=payload))


async def api_prompts_reload(request: Request) -> JSONResponse:
    denied = _admin_denied()
    if denied is not None:
        return denied
    try:
        cleared = prompt_loader.clear_cache(context=current_tenant_context())
    except Exception as exc:  # noqa: BLE001 - endpoint must not return 500
        return JSONResponse({"ok": False, "error": str(exc)})
    return JSONResponse(success_envelope(cleared=cleared))


async def _storage_admin_body(request: Request) -> dict[str, Any]:
    if request.method == "GET":
        return {}
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _storage_admin_response(result: dict[str, Any], *, path: str = "") -> JSONResponse:
    if path == "/api/storage/health":
        status = 503 if not result.get("ready", False) else 200
        return JSONResponse(result, status_code=status)
    reason = str(result.get("reason_code") or "")
    if not result.get("ok"):
        try:
            status = (
                501
                if reason == ERROR_CAPABILITY_UNSUPPORTED
                else error_http_status(reason, "storage") or 400
            )
        except (KeyError, ValueError):
            reason = ERROR_INVALID_REQUEST
            status = 400
        return JSONResponse(error_envelope(reason, detail=reason), status_code=status)
    return JSONResponse(result)


async def _storage_admin_call(
    operation: Callable[..., dict[str, Any]],
    *args: Any,
    path: str,
) -> JSONResponse:
    from agent_gateway.core.memory_domain import DomainBoundaryError
    from agent_gateway.services.storage import admin as storage_admin
    from agent_gateway.services.storage.enterprise_connection import EnterpriseDbError

    denied = _admin_denied()
    if denied is not None:
        storage_admin.audit(
            "denied",
            trace_id=new_trace_id(),
            request_id="req-storage-admin",
            reason_code=ERROR_UNAUTHORIZED,
        )
        return denied
    try:
        result = await asyncio.to_thread(operation, *args)
    except DomainBoundaryError as exc:
        storage_admin.audit(
            "request",
            trace_id=exc.trace_id or new_trace_id(),
            request_id="req-storage-admin",
            reason_code=str(exc.reason_code or ERROR_INVALID_REQUEST),
        )
        reason = str(exc.reason_code or ERROR_INVALID_REQUEST)
        return JSONResponse(
            error_envelope(reason, detail="invalid storage configuration"),
            status_code=501 if reason == ERROR_CAPABILITY_UNSUPPORTED else 400,
        )
    except (EnterpriseDbError, ValueError, TypeError):
        tid = new_trace_id()
        storage_admin.audit(
            "request",
            trace_id=tid,
            request_id="req-storage-admin",
            reason_code=ERROR_INVALID_REQUEST,
        )
        return JSONResponse(
            error_envelope(ERROR_INVALID_REQUEST, detail=ERROR_INVALID_REQUEST),
            status_code=400,
        )
    return _storage_admin_response(result, path=path)


async def api_storage_health(request: Request) -> JSONResponse:
    from agent_gateway.services.storage import admin

    return await _storage_admin_call(admin.admin_health, path="/api/storage/health")


async def api_storage_capabilities(request: Request) -> JSONResponse:
    from agent_gateway.services.storage import admin

    return await _storage_admin_call(
        admin.admin_capabilities, path="/api/storage/capabilities"
    )


async def api_storage_migrate(request: Request) -> JSONResponse:
    from agent_gateway.services.storage import admin

    return await _storage_admin_call(
        admin.admin_migrate,
        await _storage_admin_body(request),
        path="/api/storage/migrate",
    )


async def api_storage_backup(request: Request) -> JSONResponse:
    from agent_gateway.services.storage import admin

    return await _storage_admin_call(
        admin.admin_backup,
        await _storage_admin_body(request),
        path="/api/storage/backup",
    )


async def api_storage_restore(request: Request) -> JSONResponse:
    from agent_gateway.services.storage import admin

    return await _storage_admin_call(
        admin.admin_restore,
        await _storage_admin_body(request),
        path="/api/storage/restore",
    )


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
    Route("/api/storage/health", endpoint=api_storage_health, methods=["GET"]),
    Route(
        "/api/storage/capabilities",
        endpoint=api_storage_capabilities,
        methods=["GET"],
    ),
    Route("/api/storage/migrate", endpoint=api_storage_migrate, methods=["POST"]),
    Route("/api/storage/backup", endpoint=api_storage_backup, methods=["POST"]),
    Route("/api/storage/restore", endpoint=api_storage_restore, methods=["POST"]),
]

MEMORY_REST_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("/api/memory/add_knowledge", ("POST",), "rest.memory.add_knowledge"),
    ("/api/memories/recent", ("GET",), "rest.memories.recent"),
    ("/api/memories/processed", ("POST",), "rest.memories.processed"),
    ("/api/memories/status", ("POST",), "rest.memories.status"),
    ("/api/memories/archive", ("GET", "POST"), "rest.memories.archive"),
    ("/api/memories/promote", ("POST",), "rest.memories.promote"),
    ("/api/memory/network/promote", ("POST",), "rest.memory.network_promote"),
    ("/api/memory/schedules", ("GET",), "rest.memory.schedules"),
    ("/api/memory/anchor-summaries", ("GET",), "rest.memory.anchor_summaries"),
    ("/api/memory/snapshot/export", ("POST",), "rest.memory.snapshot_export"),
    ("/api/memory/snapshot/restore", ("POST",), "rest.memory.snapshot_restore"),
    ("/api/consolidation/run", ("POST",), "rest.consolidation.run"),
    ("/api/retrieval/stats", ("GET",), "rest.retrieval.stats"),
    ("/api/retrieval/rebuild", ("POST",), "rest.retrieval.rebuild"),
    ("/api/retrieval/rebuild/status", ("GET",), "rest.retrieval.rebuild_status"),
    ("/api/retrieval/diagnose", ("POST",), "rest.retrieval.diagnose"),
    ("/api/retrieval/calibrate", ("POST",), "rest.retrieval.calibrate"),
)


def _tenant_error() -> JSONResponse:
    return JSONResponse(error_envelope("tenant_invalid"), status_code=400)


async def _request_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _memory_rest_endpoint(
    method_name: str,
) -> Callable[[Request], Awaitable[JSONResponse]]:
    async def endpoint(request: Request) -> JSONResponse:
        context = current_tenant_context()
        if context is None:
            return _tenant_error()
        if method_name in (
            "rest.memories.promote",
            "rest.memory.network_promote",
        ):
            denied = _admin_denied()
            if denied is not None:
                return denied
        if method_name in (
            "rest.retrieval.diagnose",
            "rest.memory.snapshot_export",
        ):
            limited = _rate_limited(method_name)
            if limited is not None:
                return limited
        client = request.app.state.memory_client
        body = await _request_body(request) if request.method != "GET" else {}
        try:
            result = await client.rest(
                method_name,
                context,
                http_method=request.method,
                query=dict(request.query_params),
                body=body,
            )
        except Exception as exc:  # noqa: BLE001
            code = str(getattr(exc, "code", "ipc_protocol_error"))
            try:
                status = error_http_status(code, "ipc") or 500
            except (KeyError, ValueError):
                status = 500
            payload = error_envelope(code, detail=str(exc))
            retry_after = getattr(exc, "retry_after_ms", None)
            if isinstance(retry_after, int):
                response = JSONResponse(payload, status_code=status)
                response.headers["Retry-After"] = str(
                    max(1, (retry_after + 999) // 1000)
                )
                return response
            return JSONResponse(payload, status_code=status)
        response = JSONResponse(
            result.get("body", {}),
            status_code=int(result.get("status_code", 200)),
        )
        headers = result.get("headers")
        if isinstance(headers, Mapping):
            for key, value in headers.items():
                response.headers[str(key)] = str(value)
        return response

    return endpoint


def build_memory_rest_routes() -> list[Route]:
    return [
        Route(
            path,
            endpoint=_memory_rest_endpoint(method_name),
            methods=list(methods),
        )
        for path, methods, method_name in MEMORY_REST_SPECS
    ]


def health_route(memory_client: Any, scheduler_client: Any | None = None) -> Route:
    readiness_by_tenant: dict[tuple[str, str], dict[str, Any]] = {}
    refresh_tasks: dict[tuple[str, str], asyncio.Task[Any]] = {}
    last_refresh: dict[tuple[str, str], float] = {}

    def _finish_refresh(
        key: tuple[str, str], expected: asyncio.Task[Any], done: asyncio.Task[Any]
    ) -> None:
        if refresh_tasks.get(key) is expected:
            refresh_tasks.pop(key, None)
        try:
            error = done.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            _logger.warning("health readiness probe failed: %s", error)

    def _schedule_refresh(context: Any, key: tuple[str, str]) -> None:
        task = refresh_tasks.get(key)
        if task is not None and not task.done():
            return
        now = monotonic()
        if (
            readiness_by_tenant.get(key) is not None
            and now - last_refresh.get(key, 0.0) < HEALTH_READINESS_MIN_INTERVAL_S
        ):
            return
        last_refresh[key] = now
        task = asyncio.create_task(_refresh_readiness(context, key))
        refresh_tasks[key] = task

        def _on_done(done: asyncio.Task[Any]) -> None:
            _finish_refresh(key, task, done)

        task.add_done_callback(_on_done)

    async def _refresh_readiness(context: Any, key: tuple[str, str]) -> None:
        worker_ok = False
        scheduler_ok = scheduler_client is None
        snapshot: dict[str, Any] = {
            "ready": False,
            "status": HEALTH_STATUS_DEGRADED,
            "components": {},
        }

        async def _memory_probe() -> None:
            nonlocal worker_ok
            try:
                if hasattr(memory_client, "service_health"):
                    call: Awaitable[Any] = memory_client.service_health(context)
                else:
                    call = memory_client.call(
                        "health", {}, context, timeout_s=HEALTH_PROBE_BUDGET_S
                    )
                service_health = await asyncio.wait_for(
                    call, timeout=HEALTH_PROBE_BUDGET_S
                )
            except Exception as exc:  # noqa: BLE001 - health must answer
                code = getattr(exc, "code", type(exc).__name__)
                snapshot["memory_network"] = {"error": str(exc)}
                snapshot["quality"] = {"error": str(exc)}
                snapshot["components"]["memory_worker"] = {
                    "status": "unavailable",
                    "error_code": str(code),
                }
                return
            if isinstance(service_health, dict):
                worker_ok = True
                snapshot["memory_network"] = service_health.get("memory_network", {})
                snapshot["quality"] = service_health.get("quality", {})
                snapshot["schedules"] = service_health.get("schedules", {})

        async def _scheduler_probe() -> None:
            nonlocal scheduler_ok
            if scheduler_client is None:
                return
            try:
                await asyncio.wait_for(
                    scheduler_client.status(context), timeout=HEALTH_PROBE_BUDGET_S
                )
                scheduler_ok = True
                snapshot["components"]["scheduler_worker"] = {
                    "status": HEALTH_STATUS_OK
                }
            except Exception as exc:  # noqa: BLE001
                snapshot["components"]["scheduler_worker"] = {
                    "status": "unavailable",
                    "error_code": str(getattr(exc, "code", type(exc).__name__)),
                }

        await asyncio.gather(
            _memory_probe(), _scheduler_probe(), return_exceptions=True
        )
        if worker_ok:
            snapshot["components"]["memory_worker"] = {"status": HEALTH_STATUS_OK}
        snapshot["ready"] = bool(worker_ok and scheduler_ok)
        snapshot["status"] = (
            HEALTH_STATUS_OK if snapshot["ready"] else HEALTH_STATUS_DEGRADED
        )
        readiness_by_tenant[key] = snapshot
        last_refresh[key] = monotonic()

    async def edge_health(request: Request) -> JSONResponse:
        context = current_tenant_context()
        payload: dict[str, Any] = {
            "status": HEALTH_STATUS_DEGRADED,
            "service": MCP_SERVICE_NAME,
            "ready": False,
            "liveness": {"status": HEALTH_STATUS_OK, "ready": True},
            "components": {},
        }
        if context is None:
            payload["components"] = {
                "tenant": {"status": "invalid", "error_code": "tenant_invalid"}
            }
            return JSONResponse(payload, status_code=400)
        payload["tenant_id"] = context.tenant_id
        payload["auth_mode"] = gateway_config.auth_mode(context)
        key = (str(context.tenant_id), str(context.user_id))
        _schedule_refresh(context, key)
        snapshot = readiness_by_tenant.get(key) or {
            "ready": False,
            "status": HEALTH_STATUS_DEGRADED,
            "components": {},
        }
        payload["status"] = snapshot["status"]
        payload["ready"] = bool(snapshot["ready"])
        payload["readiness"] = dict(snapshot)
        payload["components"] = dict(snapshot.get("components") or {})
        payload["components"]["gateway_edge"] = {
            "status": HEALTH_STATUS_OK,
            "pid": os.getpid(),
        }
        for name in ("memory_network", "quality", "schedules"):
            if name in snapshot:
                payload[name] = snapshot[name]
        return JSONResponse(payload)

    return Route("/health", endpoint=edge_health, methods=["GET"])


async def _fetch_component(client: Any, context: Any) -> tuple[dict[str, Any], str]:
    try:
        result = await asyncio.wait_for(client.status(context), timeout=1.0)
        return (result if isinstance(result, dict) else {}), ""
    except Exception as exc:  # noqa: BLE001 - status must report partial data
        return {}, str(getattr(exc, "code", type(exc).__name__))


async def _runtime_status_payload(
    context: Any, memory_client: Any, scheduler_client: Any | None
) -> dict[str, Any]:
    components: dict[str, Any] = {
        "gateway_edge": {"status": HEALTH_STATUS_OK, "pid": __import__("os").getpid()},
    }
    partial = False
    memory_status: dict[str, Any] = {}
    scheduler_status: dict[str, Any] = {}
    memory_error = ""
    scheduler_error = ""
    tasks = [asyncio.create_task(_fetch_component(memory_client, context))]
    if scheduler_client is not None:
        tasks.append(asyncio.create_task(_fetch_component(scheduler_client, context)))
    collected: list[tuple[dict[str, Any], str]]
    try:
        collected = await asyncio.wait_for(asyncio.gather(*tasks), timeout=1.0)
    except Exception as exc:  # noqa: BLE001
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        collected = [({}, str(getattr(exc, "code", type(exc).__name__)))] * len(tasks)
    memory_status, memory_error = collected[0][0], collected[0][1]
    if memory_error:
        partial = True
        components["memory_worker"] = {
            "status": "unavailable",
            "error_code": memory_error,
        }
    else:
        components["memory_worker"] = {"status": HEALTH_STATUS_OK}
    if scheduler_client is not None:
        scheduler_status, scheduler_error = collected[1][0], collected[1][1]
        if scheduler_error:
            partial = True
            components["scheduler_worker"] = {
                "status": "unavailable",
                "error_code": scheduler_error,
            }
        else:
            components["scheduler_worker"] = {"status": HEALTH_STATUS_OK}
    queue = memory_status.get("queue")
    if not isinstance(queue, dict):
        queue = (
            memory_status.get("queue_stats") if isinstance(memory_status, dict) else {}
        )
    if not isinstance(queue, dict):
        queue = {}
    quarantine = queue.get("quarantined", queue.get("quarantine", 0))
    return {
        "status": "partial" if partial else HEALTH_STATUS_OK,
        "ready": not partial,
        "tenant_id": getattr(context, "tenant_id", ""),
        "components": components,
        "memory": memory_status,
        "scheduler": scheduler_status,
        "queue": {
            "remaining": int(queue.get("remaining") or 0),
            "quarantine": int(quarantine or 0),
            "oldest_age_s": float(queue.get("oldest_age_s") or 0.0),
        },
        "migrations": {
            "scope_backfill_remaining": _scope_backfill_remaining(context),
            "claim_authority_pending": _claim_authority_pending(context),
        },
    }


def _claim_authority_pending(context: Any) -> int:
    from agent_gateway.services.storage import wiki as wiki_layout
    from agent_gateway.services.storage.wiki_tools import wiki_dir

    try:
        root = wiki_dir(context)
    except Exception:  # noqa: BLE001 - metrics must answer
        return 0
    fields = ("authority", "valid_from", "valid_until")
    pending = 0
    for path in sorted(root.rglob("*.md")):
        if ".corrupt-" in path.name:
            continue
        try:
            payload, _body = wiki_layout._split_frontmatter(
                path.read_text(encoding="utf-8")
            )
        except Exception:  # noqa: BLE001 - skip corrupt page
            continue
        if any(field not in payload for field in fields):
            pending += 1
            continue
        for claim in payload.get("claims") or ():
            if isinstance(claim, dict) and any(field not in claim for field in fields):
                pending += 1
    return pending


def _scope_backfill_remaining(context: Any) -> int:
    from pathlib import Path

    from agent_gateway.core import storage
    from agent_gateway.services.memory import scope_store, store

    path = Path(getattr(context, "root", "")) / storage.MEMORY_GRAPH_DB
    if not path.is_file():
        return 0
    try:
        with store.readonly_connect(str(path)) as connection:
            return sum(scope_store.scope_backfill_status(connection).values())
    except Exception:  # noqa: BLE001 - metrics must answer
        return 0


def runtime_status_route(
    memory_client: Any, scheduler_client: Any | None = None
) -> Route:
    async def runtime_status(request: Request) -> JSONResponse:
        context = current_tenant_context()
        if context is None:
            return JSONResponse(
                error_envelope("tenant_invalid", detail="missing tenant context"),
                status_code=400,
            )
        scope_id = request.query_params.get("scope_id")
        if scope_id is not None:
            try:
                scope_id = validate_scope_id(scope_id)
            except ScopeError:
                return JSONResponse(error_envelope("scope_invalid"), status_code=400)
        payload = await _runtime_status_payload(
            context, memory_client, scheduler_client
        )
        if scope_id:
            payload["scope_id"] = scope_id
        return JSONResponse(payload)

    return Route("/api/runtime/status", endpoint=runtime_status, methods=["GET"])


def runtime_metrics_route(
    memory_client: Any, scheduler_client: Any | None = None
) -> Route:
    async def runtime_metrics(_request: Request) -> Response:
        context = current_tenant_context()
        if context is None:
            return JSONResponse(
                error_envelope("tenant_invalid", detail="missing tenant context"),
                status_code=400,
            )
        payload = await _runtime_status_payload(
            context, memory_client, scheduler_client
        )
        queue = payload.get("queue", {})
        components = payload.get("components", {})
        memory_ready = (
            components.get("memory_worker", {}).get("status") == HEALTH_STATUS_OK
        )
        scheduler_ready = (
            components.get("scheduler_worker", {}).get("status") == HEALTH_STATUS_OK
        )
        lines = [
            "# TYPE agent_gateway_up gauge",
            "agent_gateway_up 1",
            "# TYPE agent_gateway_components_ready gauge",
            f"agent_gateway_components_ready {1 if payload.get('ready') else 0}",
            f'agent_gateway_components_ready{{component="memory_worker"}} {1 if memory_ready else 0}',
            f'agent_gateway_components_ready{{component="scheduler_worker"}} {1 if scheduler_ready else 0}',
            "# TYPE agent_gateway_component_ready gauge",
            f'agent_gateway_component_ready{{component="memory_worker"}} {1 if memory_ready else 0}',
            f'agent_gateway_component_ready{{component="scheduler_worker"}} {1 if scheduler_ready else 0}',
            "# TYPE agent_gateway_queue_remaining gauge",
            f"agent_gateway_queue_remaining {int(queue.get('remaining') or 0)}",
            "# TYPE agent_gateway_queue_quarantine gauge",
            f"agent_gateway_queue_quarantine {int(queue.get('quarantine') or 0)}",
            "# TYPE agent_gateway_queue_oldest_age_seconds gauge",
            f"agent_gateway_queue_oldest_age_seconds {float(queue.get('oldest_age_s') or 0.0)}",
            "# TYPE agent_gateway_auth_denied_total counter",
        ]
        for reason, count in sorted(auth_denied_counts(context.tenant_id).items()):
            lines.append(
                f'agent_gateway_auth_denied_total{{reason="{reason}"}} {int(count)}'
            )
        lines.append("# TYPE agent_gateway_jwks_age_seconds gauge")
        for source, age in sorted(jwks_age_seconds(context.tenant_id).items()):
            lines.append(
                f'agent_gateway_jwks_age_seconds{{source="{source}"}} {float(age):.3f}'
            )
        lines.append("# TYPE agent_gateway_rate_limited_total counter")
        lines.append(
            "agent_gateway_rate_limited_total "
            f"{rate_limit.rejected_total(context.tenant_id)}"
        )
        migrations = payload.get("migrations", {})
        remaining = int(migrations.get("scope_backfill_remaining") or 0)
        claim_pending = int(migrations.get("claim_authority_pending") or 0)
        lines.extend(
            [
                "# TYPE agent_gateway_scope_backfill_remaining gauge",
                f"agent_gateway_scope_backfill_remaining {remaining}",
                "# TYPE agent_gateway_claim_authority_pending gauge",
                f"agent_gateway_claim_authority_pending {claim_pending}",
            ]
        )
        return PlainTextResponse("\n".join(lines) + "\n")

    return Route("/metrics", endpoint=runtime_metrics, methods=["GET"])
