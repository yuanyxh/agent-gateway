#!/usr/bin/env python3
"""Isolated dual-tenant role topology smoke test."""

from __future__ import annotations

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

ROOT = Path(__file__).resolve().parents[1]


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
    tmp = Path(tempfile.mkdtemp(prefix="gateway-dual-e2e-", dir="/tmp"))
    port = _free_port()
    home = tmp / "home"
    cache = tmp / "cache"
    home.mkdir(parents=True)
    cache.mkdir(parents=True)
    tenants = [
        ("acme", "user-a", "token-a"),
        ("beta", "user-b", "token-b"),
    ]
    contexts = []
    for tenant_id, user_id, token in tenants:
        root = tmp / tenant_id
        root.mkdir(parents=True)
        (root / "agent-gateway.yaml").write_text(
            "server:\n"
            "  mcp:\n"
            "    enabled: true\n"
            f"    port: {port}\n"
            "  mesh:\n"
            f"    token: {token}\n",
            encoding="utf-8",
        )
        contexts.append({"tenant_id": tenant_id, "user_id": user_id, "root": str(root)})
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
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
        for tenant_id, _, token in tenants:
            health = _wait_health(port, tenant_id, token)
            headers = {
                "x-tenant-id": tenant_id,
                "Authorization": f"Bearer {token}",
            }
            code, status = _request(
                f"http://127.0.0.1:{port}/api/runtime/status", headers=headers
            )
            checks["tenants"][tenant_id] = {
                "health_ready": isinstance(health, dict)
                and health.get("ready") is True,
                "health_tenant": health.get("tenant_id")
                if isinstance(health, dict)
                else None,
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
                "Authorization": "Bearer token-b",
            },
        )
        checks["cross_tenant_rejected"] = bad_code == 401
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
