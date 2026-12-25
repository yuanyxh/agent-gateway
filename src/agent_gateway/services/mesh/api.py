"""HTTP surface for the mesh, mounted next to the MCP routes."""

from __future__ import annotations

import hmac
from typing import Awaitable, Callable, TypedDict

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_gateway.core.conventions import (
    ERROR_INVALID_HOST,
    ERROR_INVALID_ORIGIN,
    ERROR_UNAUTHORIZED,
    MESH_ERROR_HTTP_STATUS,
    MESH_GATEWAY_NAME,
    error_envelope,
    error_http_status,
)
from agent_gateway.core.types import JsonValue, require_object
from agent_gateway.services.mesh.models import (
    MeshErrorCode,
    ServiceCard,
    heartbeat_status_from,
    optional_sender_card,
    parse_mesh_message,
    parse_service_card,
    service_id_from,
)
from agent_gateway.services.mesh.router import Router

LOCAL_HOSTS = {"127.0.0.1", "::1"}
STATUS_BY_ERROR = {code: MESH_ERROR_HTTP_STATUS[code.value] for code in MeshErrorCode}


def error_response(code: MeshErrorCode, detail: str = "") -> JSONResponse:
    return JSONResponse(
        error_envelope(code.value, detail=detail),
        status_code=STATUS_BY_ERROR.get(code) or 400,
    )


def _is_local(request: Request) -> bool:
    client = request.client.host if request.client else ""
    return client in LOCAL_HOSTS


def _host_matches(host: str, allowed_hosts: set[str] | list[str] | None) -> bool:
    if allowed_hosts is None:
        return True
    return bool(host) and host.strip().lower() in {
        item.lower() for item in allowed_hosts
    }


def _valid_host_header(host: str) -> bool:
    return bool(host) and not any(ch.isspace() for ch in host)


def _origin_matches(origin: str, allowed_origins: set[str] | list[str] | None) -> bool:
    if allowed_origins is None:
        return True
    if not origin:
        return True
    allowed = {item.rstrip("/").lower() for item in allowed_origins}
    return origin.rstrip("/").lower() in allowed


def _authorized(
    request: Request,
    token: str,
    allowed_hosts: set[str] | list[str] | None = None,
    allowed_origins: set[str] | list[str] | None = None,
) -> bool:
    host = request.headers.get("host", "")
    origin = request.headers.get("origin", "")
    if not _origin_matches(origin, allowed_origins):
        return False
    authorization = request.headers.get("authorization", "")
    if authorization:
        if not token or not hmac.compare_digest(authorization, f"Bearer {token}"):
            return False
        return _valid_host_header(host)
    if not _host_matches(host, allowed_hosts):
        return False
    return _is_local(request)


def _guard(
    handler: Callable[[Request], Awaitable[JSONResponse]],
    token: str,
    allowed_hosts: set[str] | list[str] | None = None,
    allowed_origins: set[str] | list[str] | None = None,
) -> Callable[[Request], Awaitable[JSONResponse]]:
    async def guarded(request: Request) -> JSONResponse:
        if not _authorized(request, token, allowed_hosts, allowed_origins):
            return error_response(MeshErrorCode.UNAUTHORIZED)
        return await handler(request)

    return guarded


async def _body(request: Request) -> dict[str, JsonValue]:
    try:
        payload: object = await request.json()
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    return require_object(payload, "mesh.body")


class _RouteSpec(TypedDict):
    path: str
    methods: tuple[str, ...]
    handler: str


MESH_ROUTE_SPECS: tuple[_RouteSpec, ...] = (
    {"path": "/mesh/register", "methods": ("POST",), "handler": "register"},
    {"path": "/mesh/deregister", "methods": ("POST",), "handler": "deregister"},
    {"path": "/mesh/send", "methods": ("POST",), "handler": "send"},
    {"path": "/mesh/heartbeat", "methods": ("POST",), "handler": "heartbeat"},
    {"path": "/mesh/services", "methods": ("GET",), "handler": "services"},
    {
        "path": "/mesh/services/{service_id}",
        "methods": ("GET",),
        "handler": "service",
    },
    {"path": "/mesh/health", "methods": ("GET",), "handler": "health"},
    {
        "path": "/.well-known/agent-card.json",
        "methods": ("GET",),
        "handler": "agent_card",
    },
)


def build_mesh_routes(
    router: Router,
    token: str,
    gateway_id: str,
    endpoint_base: str,
    *,
    trusted_hosts: set[str] | list[str] | None = None,
    trusted_origins: set[str] | list[str] | None = None,
) -> list[Route]:
    async def register(request: Request) -> JSONResponse:
        if not _is_local(request):
            return error_response(MeshErrorCode.UNAUTHORIZED)
        payload = await _body(request)
        try:
            card = parse_service_card(payload)
        except ValidationError as exc:
            return error_response(MeshErrorCode.INVALID_CARD, str(exc))
        result = await run_in_threadpool(router.register, card)
        code = MeshErrorCode(result["error_code"]) if not result["ok"] else None
        status = (STATUS_BY_ERROR.get(code) or 409) if code else 200
        return JSONResponse(result, status_code=status)

    async def deregister(request: Request) -> JSONResponse:
        if not _is_local(request):
            return error_response(MeshErrorCode.UNAUTHORIZED)
        payload = await _body(request)
        result = await run_in_threadpool(router.deregister, service_id_from(payload))
        return JSONResponse(result, status_code=200 if result["ok"] else 404)

    async def send(request: Request) -> JSONResponse:
        payload = await _body(request)
        try:
            message = parse_mesh_message(payload)
        except ValidationError as exc:
            code = (
                MeshErrorCode.PAYLOAD_TOO_LARGE
                if "payload exceeds" in str(exc)
                else MeshErrorCode.INVALID_MESSAGE
            )
            return error_response(code, str(exc))
        if not _is_local(request):
            sender_card = optional_sender_card(payload)
            if sender_card is not None:
                router.absorb(sender_card)
        result = await run_in_threadpool(router.send, message)
        if result["ok"]:
            return JSONResponse(result)
        code = MeshErrorCode(result["error_code"])
        content: dict[str, JsonValue] = {"ok": False, "error_code": code.value}
        for key in ("detail", "startable"):
            if key in result:
                content[key] = result[key]
        return JSONResponse(content, status_code=STATUS_BY_ERROR.get(code) or 400)

    async def heartbeat(request: Request) -> JSONResponse:
        payload = await _body(request)
        service_id = service_id_from(payload)
        try:
            status = heartbeat_status_from(payload)
        except ValueError:
            return error_response(MeshErrorCode.INVALID_MESSAGE, "bad status")
        updated = await run_in_threadpool(router.registry.touch, service_id, status)
        if not updated:
            return error_response(MeshErrorCode.TARGET_UNKNOWN)
        return JSONResponse({"ok": True})

    async def services(request: Request) -> JSONResponse:
        include_remote = request.query_params.get("remote", "1") != "0"
        cards = await run_in_threadpool(router.list, include_remote)
        return JSONResponse({"ok": True, "services": cards})

    async def service(request: Request) -> JSONResponse:
        card = router.registry.get(
            request.path_params["service_id"], include_expired=True
        )
        if card is None:
            return error_response(MeshErrorCode.TARGET_UNKNOWN)
        return JSONResponse({"ok": True, "card": card.model_dump(mode="json")})

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "gateway": gateway_id})

    async def agent_card(request: Request) -> JSONResponse:
        card = ServiceCard(
            id=gateway_id,
            name=MESH_GATEWAY_NAME,
            kind="gateway",
            owner_gateway=gateway_id,
            transport="http",
            endpoint=endpoint_base,
            capabilities=["mesh"],
            status="ready",
        )
        return JSONResponse(card.model_dump(mode="json"))

    handlers = {
        "register": register,
        "deregister": deregister,
        "send": send,
        "heartbeat": heartbeat,
        "services": services,
        "service": service,
        "health": health,
        "agent_card": agent_card,
    }
    return [
        Route(
            spec["path"],
            _guard(handlers[spec["handler"]], token, trusted_hosts, trusted_origins),
            methods=list(spec["methods"]),
        )
        for spec in MESH_ROUTE_SPECS
    ]


def remote_token_middleware(
    app: ASGIApp,
    token: str,
    allowed_hosts: set[str] | list[str] | None = None,
    allowed_origins: set[str] | list[str] | None = None,
) -> ASGIApp:
    """Reject untrusted hosts/origins and unauthorized non-trusted clients."""

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        client = scope.get("client") or ("", 0)
        raw_headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
        headers = {key.lower(): value for key, value in raw_headers}
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin", b"").decode("latin-1")

        async def deny(code: str) -> None:
            response = JSONResponse(
                error_envelope(code),
                status_code=error_http_status(code, "mesh") or 400,
            )
            await response(scope, receive, send)

        if allowed_origins is not None and not _origin_matches(origin, allowed_origins):
            await deny(ERROR_INVALID_ORIGIN)
            return
        expected = f"Bearer {token}".encode()
        authorization = headers.get(b"authorization", b"")
        if authorization:
            if not token or not hmac.compare_digest(authorization, expected):
                await deny(ERROR_UNAUTHORIZED)
                return
            if not _valid_host_header(host):
                await deny(ERROR_INVALID_HOST)
                return
            await app(scope, receive, send)
            return
        if allowed_hosts is not None and not _host_matches(host, allowed_hosts):
            await deny(ERROR_INVALID_HOST)
            return
        local = client[0] in LOCAL_HOSTS
        if local:
            await app(scope, receive, send)
            return
        await deny(ERROR_UNAUTHORIZED)

    return wrapped


def host_origin_middleware(
    app: ASGIApp,
    allowed_hosts: set[str] | list[str] | None = None,
    allowed_origins: set[str] | list[str] | None = None,
) -> ASGIApp:
    """Reject untrusted Host/Origin headers for the edge main app."""

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        raw_headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
        headers = {key.lower(): value for key, value in raw_headers}
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin", b"").decode("latin-1")

        async def deny(code: str) -> None:
            response = JSONResponse(
                error_envelope(code),
                status_code=error_http_status(code, "mesh") or 400,
            )
            await response(scope, receive, send)

        if allowed_origins is not None and not _origin_matches(origin, allowed_origins):
            await deny(ERROR_INVALID_ORIGIN)
            return
        if allowed_hosts is not None and not _host_matches(host, allowed_hosts):
            await deny(ERROR_INVALID_HOST)
            return
        await app(scope, receive, send)

    return wrapped
