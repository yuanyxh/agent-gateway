#!/usr/bin/env python3
"""Isolated dual-tenant role topology smoke test."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[1]


def _pythonpath() -> str:
    existing = os.environ.get("PYTHONPATH", "")
    return str(ROOT / "src") + (os.pathsep + existing if existing else "")


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwk() -> dict[str, Any]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.public_key().public_numbers()
    return {
        "private": private,
        "jwk": {
            "kty": "RSA",
            "kid": "stage4",
            "use": "sig",
            "alg": "RS256",
            "n": _b64(numbers.n),
            "e": _b64(numbers.e),
        },
    }


def _token(private: Any, tenant_id: str, user_id: str, scope_ids: list[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": "https://issuer.test",
            "aud": "gateway",
            "sub": user_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "scope_ids": scope_ids,
            "agent_id": "agent-1",
            "exp": now + 600,
            "iat": now,
        },
        private,
        algorithm="RS256",
        headers={"kid": "stage4"},
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any] | str]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8")
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)
    try:
        data = json.loads(text)
    except ValueError:
        return status, text
    return status, data if isinstance(data, dict) else {}


def _wait_health(
    port: int, tenant_id: str, token: str, timeout: float = 45.0
) -> dict[str, Any]:
    headers = {
        "x-tenant-id": tenant_id,
        "Authorization": f"Bearer {token}",
    }
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {"status": "starting"}
    while time.monotonic() < deadline:
        code, body = _request(
            f"http://127.0.0.1:{port}/health", headers=headers, timeout=2.0
        )
        if code == 200 and isinstance(body, dict):
            last = body
            if body.get("ready") is True:
                return body
        time.sleep(0.5)
    return last


def _terminate(procs: list[subprocess.Popen[bytes]]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def run_e2e() -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="gateway-dual-e2e-"))
    port = _free_port()
    home = tmp / "home"
    cache = tmp / "cache"
    home.mkdir(parents=True)
    cache.mkdir(parents=True)
    tenants = [
        ("acme", ("alice", "bob")),
        ("beta", ("carol", "dave")),
    ]
    contexts = []
    tokens: dict[str, dict[str, str]] = {}
    for tenant_id, users in tenants:
        root = tmp / tenant_id
        root.mkdir(parents=True)
        key = _jwk()
        (root / "jwks.json").write_text(
            json.dumps({"keys": [key["jwk"]]}), encoding="utf-8"
        )
        tokens[tenant_id] = {
            user: _token(
                key["private"],
                tenant_id,
                user,
                [
                    f"personal:{tenant_id}:{user}",
                    f"tenant_public:{tenant_id}",
                ],
            )
            for user in users
        }
        (root / "agent-gateway.yaml").write_text(
            "server:\n"
            "  auth:\n"
            "    mode: jwt\n"
            '    members: ["*"]\n'
            "    jwt:\n"
            "      issuer: https://issuer.test\n"
            "      audience: gateway\n"
            "      jwksFile: jwks.json\n"
            "      clockSkewSeconds: 30\n"
            "  mcp:\n"
            "    enabled: true\n"
            "    bind: 127.0.0.1\n"
            f"    port: {port}\n",
            encoding="utf-8",
        )
        contexts.append(
            {"tenant_id": tenant_id, "user_id": users[0], "root": str(root)}
        )
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": _pythonpath(),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GATEWAY_HOME": str(home),
            "GATEWAY_CACHE": str(cache),
            "GATEWAY_TENANTS": json.dumps(contexts),
            "FASTEMBED_CACHE_PATH": str(cache / "fastembed"),
            "MCP_PORT": str(port),
        }
    )
    env.pop("GATEWAY_TENANT_ID", None)
    env.pop("GATEWAY_TENANT_ROOT", None)
    python = sys.executable
    scheduler_code = (
        "import asyncio;"
        "from agent_gateway.core.tenant import tenant_contexts_from_env;"
        "from agent_gateway.services.scheduler.worker import serve;"
        "raise SystemExit(asyncio.run(serve("
        "contexts=tenant_contexts_from_env(),"
        "selected=['projection_drain'],"
        "initial_delays={'projection_drain': 3600.0})))"
    )
    commands = [
        [python, "-m", "agent_gateway.services.memory.worker"],
        [python, "-c", scheduler_code],
        [python, "-m", "agent_gateway.services.edge.server"],
    ]
    procs: list[subprocess.Popen[bytes]] = []
    checks: dict[str, Any] = {"checks": {}, "processes": [], "tenants": {}}
    try:
        for cmd in commands:
            procs.append(
                subprocess.Popen(
                    cmd,
                    env=env,
                    cwd=str(ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            )
        checks["processes"] = [proc.pid for proc in procs]
        for tenant_id, users in tenants:
            primary = tokens[tenant_id][users[0]]
            health = _wait_health(port, tenant_id, primary)
            headers = {
                "x-tenant-id": tenant_id,
                "Authorization": f"Bearer {primary}",
            }
            code, status = _request(
                f"http://127.0.0.1:{port}/api/runtime/status", headers=headers
            )
            second_health = _wait_health(port, tenant_id, tokens[tenant_id][users[1]])
            checks["tenants"][tenant_id] = {
                "health_ready": isinstance(health, dict)
                and health.get("ready") is True,
                "health_tenant": health.get("tenant_id")
                if isinstance(health, dict)
                else None,
                "second_user_health": isinstance(second_health, dict)
                and second_health.get("ready") is True,
                "status_http": code,
                "status_tenant": status.get("tenant_id")
                if isinstance(status, dict)
                else None,
                "status_ok": code == 200
                and isinstance(status, dict)
                and status.get("status") == "ok",
            }
        bad_code, _ = _request(
            f"http://127.0.0.1:{port}/health",
            headers={
                "x-tenant-id": "acme",
                "Authorization": f"Bearer {tokens['beta']['carol']}",
            },
        )
        checks["cross_tenant_rejected"] = bad_code in (401, 403)
        checks["checks"] = {
            "tenant_health": all(
                item["health_ready"] for item in checks["tenants"].values()
            ),
            "tenant_status": all(
                item["status_ok"] for item in checks["tenants"].values()
            ),
            "tenant_status_identity": all(
                item["status_tenant"] == tenant_id
                for tenant_id, item in checks["tenants"].items()
            ),
            "cross_tenant_rejected": checks["cross_tenant_rejected"],
        }
        checks["ok"] = all(checks["checks"].values())
    finally:
        _terminate(procs)
        stderr_snips = []
        for proc in procs:
            if proc.stderr is not None:
                stderr_snips.append(
                    proc.stderr.read().decode("utf-8", errors="replace")[-1500:]
                )
                proc.stderr.close()
        checks["stderr_tail"] = stderr_snips
        roots = [Path(item["root"]) for item in contexts]
        checks["sockets_cleaned"] = not any(
            item for root in roots for item in (root / "run").glob("*.sock")
        )
        checks["locks_cleaned"] = not any(
            item for root in roots for item in (root / "run").glob("*.lock")
        )
        checks["ok"] = bool(
            checks.get("ok") and checks["sockets_cleaned"] and checks["locks_cleaned"]
        )
        shutil.rmtree(tmp, ignore_errors=True)
    return checks


def main() -> int:
    report = run_e2e()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
