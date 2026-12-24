#!/usr/bin/env python3
"""Isolated end-to-end smoke test for the four-role process topology."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http(url: str, timeout: float = 5.0) -> tuple[int, dict[str, Any] | str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            text = response.read().decode("utf-8")
            status = int(response.status)
    except Exception as exc:  # noqa: BLE001 - drill reports failures
        return 0, str(exc)
    try:
        data = json.loads(text)
    except ValueError:
        return status, text
    return status, data if isinstance(data, dict) else {}


def _wait_health(port: int, timeout: float = 45.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {"status": "starting"}
    while time.monotonic() < deadline:
        code, body = _http(f"http://127.0.0.1:{port}/health", timeout=2.0)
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
    tmp = Path(tempfile.mkdtemp(prefix="gateway-e2e-"))
    port = _free_port()
    home = tmp / "home"
    cache = tmp / "cache"
    home.mkdir(parents=True)
    cache.mkdir(parents=True)
    (home / "agent-gateway.yaml").write_text(
        f"server:\n  mcp:\n    enabled: true\n    port: {port}\n"
        "  proxy:\n    enabled: false\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GATEWAY_HOME": str(home),
            "GATEWAY_CACHE": str(cache),
            "QDRANT_PATH": str(home / "data" / "qdrant"),
            "FASTEMBED_CACHE_PATH": str(cache / "fastembed"),
            "MCP_PORT": str(port),
        }
    )
    python = sys.executable
    scheduler_code = (
        "import asyncio;"
        "from agent_gateway.services.scheduler.worker import serve;"
        "raise SystemExit(asyncio.run(serve("
        "selected=['projection_drain'], initial_delays={'projection_drain': 3600.0})))"
    )
    commands = [
        [python, "-m", "agent_gateway.services.memory.worker"],
        [python, "-c", scheduler_code],
        [python, "-m", "agent_gateway.services.edge.server"],
    ]
    procs: list[subprocess.Popen[bytes]] = []
    checks: dict[str, Any] = {"checks": {}, "processes": []}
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
        health = _wait_health(port)
        checks["health"] = health
        code, status = _http(f"http://127.0.0.1:{port}/api/runtime/status")
        checks["runtime_status"] = {"http_status": code, "body": status}
        metrics_code, metrics = _http(f"http://127.0.0.1:{port}/metrics")
        checks["metrics"] = {
            "http_status": metrics_code,
            "has_component_metric": "agent_gateway_component_ready" in str(metrics),
            "has_queue_metric": "agent_gateway_queue_remaining" in str(metrics),
        }
        checks["checks"] = {
            "health_ready": isinstance(health, dict) and health.get("ready") is True,
            "health_components": isinstance(health, dict)
            and all(
                name in health.get("components", {})
                for name in ("memory_worker", "scheduler_worker", "gateway_edge")
            ),
            "status_ok": code == 200
            and isinstance(status, dict)
            and status.get("status") == "ok",
            "metrics_ok": checks["metrics"]["has_component_metric"]
            and checks["metrics"]["has_queue_metric"],
        }
        checks["ok"] = all(checks["checks"].values())
    finally:
        _terminate(procs)
        stderr_snips = []
        for proc in procs:
            if proc.stderr is not None:
                stderr_snips.append(
                    proc.stderr.read().decode("utf-8", errors="replace")[-2000:]
                )
                proc.stderr.close()
        checks["stderr_tail"] = stderr_snips
        checks["sockets_cleaned"] = not any((home / "run").glob("*.sock"))
        checks["lock_cleaned"] = not any((home / "run").glob("*.lock"))
        shutil.rmtree(tmp, ignore_errors=True)
    return checks


def main() -> int:
    report = run_e2e()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
