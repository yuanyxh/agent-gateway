"""HTTP surface for the mesh, mounted next to the MCP routes."""

from __future__ import annotations

import hmac
from typing import Awaitable, Callable

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_gateway.services.mesh.models import (
    SERVICE_STATUSES,
    ServiceCard,
    MeshErrorCode,
    MeshMessage,
)
from agent_gateway.services.mesh.router import Router

LOCAL_HOSTS = {"127.0.0.1", "::1"}
STATUS_BY_ERROR = {
    MeshErrorCode.INVALID_CARD: 400,
    MeshErrorCode.INVALID_MESSAGE: 400,
    MeshErrorCode.PAYLOAD_TOO_LARGE: 413,
    MeshErrorCode.UNAUTHORIZED: 401,
    MeshErrorCode.TARGET_UNKNOWN: 404,
    MeshErrorCode.TARGET_OFFLINE: 409,
    MeshErrorCode.REGISTRY_FULL: 409,
    MeshErrorCode.PEER_UNREACHABLE: 502,
    MeshErrorCode.DELIVERY_FAILED: 500,
}


def error_response(code: MeshErrorCode, detail: str = "") -> JSONResponse:
    content = {"ok": False, "error_code": code.value}
    if detail:
        content["detail"] = detail
    return JSONResponse(content, status_code=STATUS_BY_ERROR.get(code, 400))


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
    token_ok = bool(token) and hmac.compare_digest(
        request.headers.get("authorization", ""), f"Bearer {token}"
    )
    if token_ok:
        return _valid_host_header(host)
    if not _host_matches(host, allowed_hosts):
        return False
    return _is_local(request)


def _guard(
    handler: Callable[[Request], Awaitable[JSONResponse]],
    token: str,
    allowed_hosts: set[str] | list[str] | None = None,
    allowed_origins: set[str] | list[str] | None = None,
):
    async def guarded(request: Request) -> JSONResponse:
        if not _authorized(request, token, allowed_hosts, allowed_origins):
            return error_response(MeshErrorCode.UNAUTHORIZED)
        return await handler(request)

    return guarded


async def _body(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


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
            card = ServiceCard.model_validate(payload.get("card", payload))
        except ValidationError as exc:
            return error_response(MeshErrorCode.INVALID_CARD, str(exc))
        result = await run_in_threadpool(router.register, card)
        code = MeshErrorCode(result["error_code"]) if not result["ok"] else None
        status = STATUS_BY_ERROR.get(code, 409) if code else 200
        return JSONResponse(result, status_code=status)

    async def deregister(request: Request) -> JSONResponse:
        if not _is_local(request):
            return error_response(MeshErrorCode.UNAUTHORIZED)
        payload = await _body(request)
        result = await run_in_threadpool(
            router.deregister, str(payload.get("service_id") or "")
        )
        return JSONResponse(result, status_code=200 if result["ok"] else 404)

    async def send(request: Request) -> JSONResponse:
        payload = await _body(request)
        try:
            message = MeshMessage.model_validate(payload.get("message", payload))
        except ValidationError as exc:
            code = (
                MeshErrorCode.PAYLOAD_TOO_LARGE
                if "payload exceeds" in str(exc)
                else MeshErrorCode.INVALID_MESSAGE
            )
            return error_response(code, str(exc))
        if not _is_local(request):
            sender_card = payload.get("sender_card")
            if isinstance(sender_card, dict):
                try:
                    router.absorb(ServiceCard.model_validate(sender_card))
                except ValidationError:
                    pass
        result = await run_in_threadpool(router.send, message)
        if result["ok"]:
            return JSONResponse(result)
        code = MeshErrorCode(result["error_code"])
        content: dict = {"ok": False, "error_code": code.value}
        for key in ("detail", "startable"):
            if key in result:
                content[key] = result[key]
        return JSONResponse(content, status_code=STATUS_BY_ERROR.get(code, 400))

    async def heartbeat(request: Request) -> JSONResponse:
        payload = await _body(request)
        service_id = str(payload.get("service_id") or "")
        status = payload.get("status")
        if status is not None and status not in SERVICE_STATUSES:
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
            name="agent-gateway",
            kind="gateway",
            owner_gateway=gateway_id,
            transport="http",
            endpoint=endpoint_base,
            capabilities=["mesh"],
            status="ready",
        )
        return JSONResponse(card.model_dump(mode="json"))

    routes = [
        Route(
            "/mesh/register",
            _guard(register, token, trusted_hosts, trusted_origins),
            methods=["POST"],
        ),
        Route(
            "/mesh/deregister",
            _guard(deregister, token, trusted_hosts, trusted_origins),
            methods=["POST"],
        ),
        Route(
            "/mesh/send",
            _guard(send, token, trusted_hosts, trusted_origins),
            methods=["POST"],
        ),
        Route(
            "/mesh/heartbeat",
            _guard(heartbeat, token, trusted_hosts, trusted_origins),
            methods=["POST"],
        ),
        Route(
            "/mesh/services",
            _guard(services, token, trusted_hosts, trusted_origins),
            methods=["GET"],
        ),
        Route(
            "/mesh/services/{service_id}",
            _guard(service, token, trusted_hosts, trusted_origins),
            methods=["GET"],
        ),
        Route(
            "/mesh/health",
            _guard(health, token, trusted_hosts, trusted_origins),
            methods=["GET"],
        ),
        Route(
            "/.well-known/agent-card.json",
            _guard(agent_card, token, trusted_hosts, trusted_origins),
            methods=["GET"],
        ),
    ]
    return routes


def remote_token_middleware(
    app,
    token: str,
    allowed_hosts: set[str] | list[str] | None = None,
    allowed_origins: set[str] | list[str] | None = None,
):
    """Reject untrusted hosts/origins and unauthorized non-trusted clients."""

    async def wrapped(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        client = scope.get("client") or ("", 0)
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin", b"").decode("latin-1")

        async def deny(code: str, status: int):
            response = JSONResponse(
                {"ok": False, "error_code": code}, status_code=status
            )
            return await response(scope, receive, send)

        if allowed_origins is not None and not _origin_matches(origin, allowed_origins):
            return await deny("invalid_origin", 403)
        expected = f"Bearer {token}".encode()
        token_ok = bool(token) and hmac.compare_digest(
            headers.get(b"authorization", b""), expected
        )
        if token_ok:
            if not _valid_host_header(host):
                return await deny("invalid_host", 421)
            return await app(scope, receive, send)
        if allowed_hosts is not None and not _host_matches(host, allowed_hosts):
            return await deny("invalid_host", 421)
        local = client[0] in LOCAL_HOSTS
        if local:
            return await app(scope, receive, send)
        return await deny("unauthorized", 401)

    return wrapped
