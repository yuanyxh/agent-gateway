#!/usr/bin/env python3
"""Observability drill for gateway-edge health, runtime status and metrics."""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from typing import Any


def _get(url: str, headers: dict[str, str]) -> tuple[int, str]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return int(response.status), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def _parse_json(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _metrics_ok(text: str) -> tuple[bool, list[str]]:
    required = (
        "agent_gateway_up",
        "agent_gateway_components_ready",
        "agent_gateway_component_ready",
        "agent_gateway_queue_remaining",
        "agent_gateway_queue_quarantine",
        "agent_gateway_queue_oldest_age_seconds",
    )
    missing = [name for name in required if name not in text]
    forbidden = [label for label in ("tenant_id=", "user_id=") if label in text]
    return not missing and not forbidden, [*missing, *forbidden]


def run_drill(base_url: str, *, tenant_id: str = "", token: str = "") -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = base_url.rstrip("/")
    health_code, health_text = _get(f"{base}/health", headers)
    health = _parse_json(health_text)
    status_code, status_text = _get(f"{base}/api/runtime/status", headers)
    status = _parse_json(status_text)
    metrics_code, metrics_text = _get(f"{base}/metrics", headers)
    metrics_valid, metrics_problems = _metrics_ok(metrics_text)
    checks = {
        "health_http": health_code == 200,
        "health_fields": all(
            key in health for key in ("status", "ready", "components")
        ),
        "status_http": status_code == 200,
        "status_fields": all(
            key in status
            for key in ("status", "ready", "components", "queue", "memory", "scheduler")
        ),
        "metrics_http": metrics_code == 200,
        "metrics_low_cardinality": metrics_valid,
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "metrics_problems": metrics_problems,
        "health": {
            "http_status": health_code,
            "status": health.get("status"),
            "ready": health.get("ready"),
            "components": health.get("components"),
        },
        "runtime": {
            "http_status": status_code,
            "status": status.get("status"),
            "ready": status.get("ready"),
            "queue": status.get("queue"),
            "components": status.get("components"),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:9001")
    parser.add_argument("--tenant-id", default="")
    parser.add_argument("--token", default="")
    args = parser.parse_args()
    report = run_drill(args.url, tenant_id=args.tenant_id, token=args.token)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
