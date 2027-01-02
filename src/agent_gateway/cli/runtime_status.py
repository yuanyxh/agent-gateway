"""Runtime status CLI for gateway-edge observability endpoints."""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request

from agent_gateway.core import config
from agent_gateway.core.conventions import DEFAULT_EDGE_PORT
from agent_gateway.core.tenant import TenantContext


def _build_request(url: str, *, tenant_id: str, token: str) -> urllib.request.Request:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    ctx = TenantContext.default_local()
    if tenant_id and tenant_id != ctx.tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    return urllib.request.Request(url, headers=headers, method="GET")


def fetch_status(
    url: str, *, tenant_id: str = "", token: str = ""
) -> dict[str, object]:
    request = _build_request(url, tenant_id=tenant_id, token=token)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            data = json.loads(body)
            if isinstance(data, dict):
                return {str(key): value for key, value in data.items()}
            return {"status": "invalid_response", "body": data}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return {"status": "error", "http_status": exc.code, "error": body[:2048]}
    except Exception as exc:  # noqa: BLE001 - CLI reports connection failures
        return {"status": "unreachable", "error": str(exc)}


def runtime_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent-gateway runtime")
    action = parser.add_subparsers(dest="action", required=True)
    for name in ("status", "health"):
        sub = action.add_parser(name)
        sub.add_argument("--json", action="store_true")
        sub.add_argument("--port", type=int, default=0)
        sub.add_argument("--url", default="")
        sub.add_argument("--tenant-id", default="")
        sub.add_argument("--token", default="")
    args = parser.parse_args(argv)

    context = TenantContext.default_local()
    port = args.port or int(
        config.cfg_int("server.mcp.port", DEFAULT_EDGE_PORT, context=context)
    )
    base = args.url.rstrip("/") if args.url else f"http://127.0.0.1:{port}"
    url = f"{base}/health" if args.action == "health" else f"{base}/api/runtime/status"
    token = args.token or str(
        config.raw("server.mesh.token", "", context=context) or ""
    )
    payload = fetch_status(url, tenant_id=args.tenant_id, token=token)
    if args.json or args.action == "health":
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"[agent-gateway] runtime {args.action}: {payload.get('status')}")
    return 0 if payload.get("status") in ("ok", "partial") else 1
