"""Observability drill checks health/status fields and low-cardinality metrics."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "observability_drill.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("observability_drill", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ObservabilityDrillTest(unittest.TestCase):
    def test_drill_passes_when_endpoints_and_metrics_are_complete(self) -> None:
        module = _load()
        metrics = "\n".join(
            [
                "agent_gateway_up 1",
                "agent_gateway_components_ready 1",
                'agent_gateway_component_ready{component="memory_worker"} 1',
                "agent_gateway_queue_remaining 0",
                "agent_gateway_queue_quarantine 0",
                "agent_gateway_queue_oldest_age_seconds 0.0",
            ]
        )
        responses = {
            "/health": (
                200,
                '{"status":"ok","ready":true,"components":{}}',
            ),
            "/api/runtime/status": (
                200,
                '{"status":"ok","ready":true,"components":{},"queue":{},'
                '"memory":{},"scheduler":{}}',
            ),
            "/metrics": (200, metrics),
        }

        def fake_get(url: str, headers: dict[str, str]) -> tuple[int, str]:
            for suffix, response in responses.items():
                if url.endswith(suffix):
                    return response
            raise AssertionError(url)

        with mock.patch.object(module, "_get", side_effect=fake_get):
            report = module.run_drill(
                "http://127.0.0.1:9001", tenant_id="t1", token="x"
            )
        self.assertTrue(report["ok"], report)

    def test_metrics_with_tenant_label_fails(self) -> None:
        module = _load()
        ok, problems = module._metrics_ok(
            'agent_gateway_up 1\nagent_gateway_up{tenant_id="t1"} 1\n'
            "agent_gateway_components_ready 1\n"
            "agent_gateway_component_ready 1\n"
            "agent_gateway_queue_remaining 0\n"
            "agent_gateway_queue_quarantine 0\n"
            "agent_gateway_queue_oldest_age_seconds 0\n"
        )
        self.assertFalse(ok)
        self.assertIn("tenant_id=", problems)


if __name__ == "__main__":
    unittest.main()
