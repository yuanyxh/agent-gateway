import json
import re
import sys
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import conventions
from agent_gateway.core.types import JsonValue, require_object, require_string

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"
SNAKE_CASE = re.compile(r"^[a-z][a-z0-9_]*$")


class ConventionsContractTest(unittest.TestCase):
    def test_contract_file_matches_code_registry(self) -> None:
        payload: dict[str, JsonValue] = require_object(
            json.loads(
                (CONTRACTS_DIR / "conventions.json").read_text(encoding="utf-8")
            ),
            "conventions",
        )
        self.assertEqual(payload, conventions.conventions_contract())
        self.assertEqual(payload["package"], "agent-gateway")
        self.assertEqual(payload["contract_version"], 1)

    def test_error_registry_entries_are_valid(self) -> None:
        required = (
            "rest",
            "mesh",
            "quality",
            "read",
            "graph",
            "memory",
            "protocol",
        )
        contract = conventions.conventions_contract()
        errors = require_object(contract["errors"], "conventions.errors")
        namespaces = require_object(
            errors["namespaces"], "conventions.errors.namespaces"
        )
        for namespace in required:
            self.assertIn(namespace, namespaces)
        for namespace, raw_codes in namespaces.items():
            codes = require_object(
                raw_codes, f"conventions.errors.namespaces.{namespace}"
            )
            self.assertTrue(codes, namespace)
            for code, raw_spec in codes.items():
                spec = require_object(
                    raw_spec, f"conventions.errors.namespaces.{namespace}.{code}"
                )
                self.assertRegex(code, SNAKE_CASE)
                status = spec["http_status"]
                self.assertTrue(
                    status is None
                    or (isinstance(status, int) and 100 <= status <= 599),
                    f"{namespace}.{code}: {status!r}",
                )

    def test_registry_matches_domain_constants(self) -> None:
        from agent_gateway.services.mesh.models import MeshErrorCode
        from agent_gateway.services.quality import types as quality_types

        mesh = conventions.ERROR_NAMESPACES["mesh"]
        for item in MeshErrorCode:
            self.assertIn(item.value, mesh)
            self.assertEqual(
                conventions.error_http_status(item.value, "mesh"),
                mesh[item.value]["http_status"],
            )
        quality = conventions.ERROR_NAMESPACES["quality"]
        for name in (
            "ERROR_DISABLED",
            "ERROR_EMPTY_TEXT",
            "ERROR_EMPTY_ITEMS",
            "ERROR_UNKNOWN_PROFILE",
            "ERROR_TOO_MANY_ITEMS",
            "ERROR_TOO_MANY_CHARS",
            "ERROR_LLM_UNAVAILABLE",
            "ERROR_LLM_TIMEOUT",
            "ERROR_INVALID_RESPONSE",
            "ERROR_TRUNCATED_RESPONSE",
            "ERROR_DEADLINE_EXCEEDED",
            "ERROR_CIRCUIT_OPEN",
            "ERROR_NO_ENGINE",
            "ERROR_INTERNAL",
        ):
            self.assertIn(getattr(quality_types, name), quality)

    def test_http_status_mapping_matches_existing_behavior(self) -> None:
        self.assertEqual(conventions.error_http_status("invalid_card", "mesh"), 400)
        self.assertEqual(
            conventions.error_http_status("payload_too_large", "mesh"), 413
        )
        self.assertEqual(conventions.error_http_status("unauthorized", "mesh"), 401)
        self.assertEqual(conventions.error_http_status("invalid_origin", "mesh"), 403)
        self.assertEqual(conventions.error_http_status("invalid_host", "mesh"), 421)
        self.assertEqual(conventions.error_http_status("delivery_failed", "mesh"), 500)
        self.assertEqual(conventions.error_http_status("invalid_request", "rest"), 200)
        self.assertEqual(conventions.error_http_status("bad_request", "graph"), None)
        self.assertEqual(
            conventions.error_http_status("contract_version_mismatch"), 400
        )
        with self.assertRaises(KeyError):
            conventions.error_http_status("not_a_code", "mesh")

    def test_sections_cover_required_protocol_areas(self) -> None:
        payload = conventions.conventions_contract()
        for key in (
            "naming",
            "version_negotiation",
            "time",
            "ids",
            "errors",
            "response_envelopes",
            "pagination",
            "config",
            "persistence",
            "logging",
            "health",
            "security",
        ):
            self.assertIn(key, payload)
        config = require_object(payload["config"], "conventions.config")
        self.assertEqual(config["priority"], ["env", "yaml", "default"])
        naming = require_object(payload["naming"], "conventions.naming")
        self.assertEqual(naming["field_style"], "snake_case")
        self.assertEqual(naming["encoding"], "utf-8")
        health = require_object(payload["health"], "conventions.health")
        endpoints = require_object(health["endpoints"], "conventions.health.endpoints")
        mcp = require_object(endpoints["mcp"], "conventions.health.endpoints.mcp")
        self.assertIn(
            "/health", require_string(mcp["path"], "conventions.health.endpoints.mcp")
        )
        security = require_object(payload["security"], "conventions.security")
        self.assertEqual(security["loopback_hosts"], ["127.0.0.1", "::1"])


class ConventionsHelperTest(unittest.TestCase):
    def test_success_envelope(self) -> None:
        self.assertEqual(conventions.success_envelope(), {"ok": True})
        self.assertEqual(
            conventions.success_envelope(stats={"a": 1}),
            {"ok": True, "stats": {"a": 1}},
        )

    def test_error_envelope_preserves_shape(self) -> None:
        self.assertEqual(
            conventions.error_envelope("invalid_request"),
            {"ok": False, "error_code": "invalid_request"},
        )
        self.assertEqual(
            conventions.error_envelope("invalid_card", detail="bad"),
            {"ok": False, "error_code": "invalid_card", "detail": "bad"},
        )
        self.assertEqual(
            conventions.error_envelope("internal_error", error="boom"),
            {"ok": False, "error_code": "internal_error", "error": "boom"},
        )
        with self.assertRaises(ValueError):
            conventions.error_envelope("")

    def test_utc_timestamp_format_and_parse(self) -> None:
        moment = datetime(
            2026, 12, 21, 17, 3, 4, 123456, tzinfo=timezone(timedelta(hours=8))
        )
        self.assertEqual(
            conventions.format_utc_timestamp(moment), "2026-12-21T09:03:04.123Z"
        )
        parsed = conventions.parse_utc_timestamp("2026-12-21T09:03:04.123Z")
        self.assertEqual(parsed.tzinfo, timezone.utc)
        self.assertEqual(
            conventions.format_utc_timestamp(parsed), "2026-12-21T09:03:04.123Z"
        )
        offset = conventions.parse_utc_timestamp("2026-12-21T17:03:04+08:00")
        self.assertEqual(offset.hour, 9)
        for bad in ("", "2026-12-21T09:03:04", "not-a-time"):
            with self.assertRaises(ValueError):
                conventions.parse_utc_timestamp(bad)

    def test_trace_id_generation_and_validation(self) -> None:
        trace_id = conventions.new_trace_id(datetime(2026, 12, 21, 9, 3, 4))
        self.assertRegex(trace_id, conventions.TRACE_ID_PATTERN)
        self.assertTrue(conventions.is_valid_trace_id(trace_id))
        self.assertEqual(conventions.validate_trace_id(trace_id), trace_id)
        for bad in ("", "rt_bad", "xx_20261221_090304_abcdef", 123):
            self.assertFalse(conventions.is_valid_trace_id(bad))
            with self.assertRaises(ValueError):
                conventions.validate_trace_id(bad)

    def test_contract_version_negotiation(self) -> None:
        self.assertEqual(conventions.check_contract_version(1), 1)
        for bad in (2, 0, "1", None, True):
            with self.assertRaises(conventions.ContractVersionError) as ctx:
                conventions.check_contract_version(bad)
            self.assertEqual(
                ctx.exception.code, conventions.ERROR_CONTRACT_VERSION_MISMATCH
            )

    def test_pagination_and_truncation_validation(self) -> None:
        self.assertEqual(conventions.validate_pagination(20, 5), (20, 5))
        with self.assertRaises(ValueError):
            conventions.validate_pagination(0)
        with self.assertRaises(ValueError):
            conventions.validate_pagination(10, -1)
        with self.assertRaises(ValueError):
            conventions.validate_pagination(10, max_limit=5)
        pagination = cast(Callable[[object], object], conventions.validate_pagination)
        for bad in (True, "10", 1.5):
            with self.assertRaises(ValueError):
                pagination(bad)
        self.assertTrue(conventions.validate_truncation(True, "limit"))
        self.assertFalse(conventions.validate_truncation(False))
        with self.assertRaises(ValueError):
            conventions.validate_truncation(True, "other")
        with self.assertRaises(ValueError):
            conventions.validate_truncation(False, "limit")
        truncation = cast(Callable[..., object], conventions.validate_truncation)
        with self.assertRaises(ValueError):
            truncation("yes")

    def test_health_status_enum(self) -> None:
        self.assertIn(conventions.HEALTH_STATUS_OK, conventions.HEALTH_STATUSES)
        self.assertIn(conventions.HEALTH_STATUS_DEGRADED, conventions.HEALTH_STATUSES)
        self.assertEqual(conventions.HealthStatus.OK.value, "ok")
        self.assertEqual(conventions.HealthStatus.DEGRADED.value, "degraded")


if __name__ == "__main__":
    unittest.main()
