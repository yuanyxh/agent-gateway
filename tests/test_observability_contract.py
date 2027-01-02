from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import httpx

_QDRANT_TMP = tempfile.TemporaryDirectory(prefix="observability-test-qdrant-")
_ORIG_QDRANT_PATH = os.environ.get("QDRANT_PATH")
os.environ.setdefault("QDRANT_PATH", _QDRANT_TMP.name)

from agent_gateway.cli.contracts import CONTRACT_FILES, check_contracts, manifest  # noqa: E402
from agent_gateway.cli.memory_contract import memory_contract  # noqa: E402
from agent_gateway.cli.proxy_contract import proxy_contract  # noqa: E402
from agent_gateway.cli.quality_contract import quality_contract  # noqa: E402
from agent_gateway.cli.runtime_contracts import graph_protocol_contract  # noqa: E402
from agent_gateway.core.identity import IDENTITY_FIELDS  # noqa: E402
from agent_gateway.core.log_utils import _IdentityFormatter  # noqa: E402
from agent_gateway.core.conventions import (  # noqa: E402
    DOMAIN_STATUSES,
    TIMESTAMP_PATTERN,
    TRACE_ID_PATTERN,
    conventions_contract,
)

from agent_gateway.core.observability import (  # noqa: E402
    CHANNELS,
    EVENTS,
    LLM_FAILURE_KINDS,
    LLM_RETRYABLE_KINDS,
    PRIVACY,
    SUMMARIZE_ERROR_CODES,
    TABLE_FIELDS,
    Event,
    event_fields,
    legacy_logging_fields,
    observability_contract,
    validate_event,
)


def tearDownModule() -> None:
    _QDRANT_TMP.cleanup()
    if _ORIG_QDRANT_PATH is None:
        os.environ.pop("QDRANT_PATH", None)
    else:
        os.environ["QDRANT_PATH"] = _ORIG_QDRANT_PATH


@contextmanager
def _capture(logger: logging.Logger) -> Iterator[list[logging.LogRecord]]:
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            from agent_gateway.core.identity import identity_for_payload

            message = record.getMessage()
            identity = getattr(record, "explicit_identity", None)
            if identity is None:
                identity = identity_for_payload()
            if message.startswith("{"):
                line = _IdentityFormatter(json_format=True, fmt="%(message)s").format(
                    record
                )
            else:
                line = f"{' '.join(f'{k}={identity[k]}' for k in IDENTITY_FIELDS)} {message}"
            record.msg = line
            record.args = ()
            records.append(record)

    handler = _Handler()
    old_handlers = list(logger.handlers)
    old_propagate = logger.propagate
    old_level = logger.level
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.handlers = old_handlers
        logger.propagate = old_propagate
        logger.setLevel(old_level)


def _with_identity(payload: dict[str, Any]) -> dict[str, Any]:
    from agent_gateway.core.identity import identity_for_payload

    return {**payload, **identity_for_payload()}


def _json_records(records: list[logging.LogRecord]) -> list[dict[str, Any]]:
    return [json.loads(record.getMessage()) for record in records]


def _apply_env_kv(fields: dict[str, str], line: str, marker: str) -> None:
    payload = line[len(marker) :].strip() if line.startswith(marker) else line
    for key, value in re.findall(r"(\w+)=(\S*)", payload):
        fields[key] = value


class ObservabilityStructureTest(unittest.TestCase):
    def test_manifest_and_contract_file_registry(self) -> None:
        names = [name for name, _ in CONTRACT_FILES]
        self.assertEqual(len(names), 19)
        self.assertIn("observability", names)
        self.assertIn("storage", names)
        self.assertIn("maintenance", names)
        manifest_names = [entry["name"] for entry in manifest()["contracts"]]
        self.assertEqual(manifest_names, names)
        self.assertEqual(check_contracts(), [])

    def test_channels_and_events_cover_all_emitters(self) -> None:
        contract = observability_contract()
        self.assertEqual(
            list(contract["channels"]),
            [
                "server",
                "llm_client",
                "token_proxy",
                "quality",
                "graph",
                "summarize_error",
                "retrieval_trace",
                "swift_debug_llm",
            ],
        )
        proxy = contract["events"]["token_proxy"]
        self.assertEqual(len(proxy), 54)
        self.assertEqual(len(contract["events"]["swift_debug_llm"]), 3)
        self.assertEqual(
            set(contract["events"]["server"]),
            {
                "tool_call",
                "anchor_summary_refresh",
                "anchors_relevance",
                "fact_embedding_backfill",
                "schedule_run",
                "snapshot",
                "memory_consistency",
                "auth_denied",
                "invalid_token",
                "jwks_refresh",
                "jwks_fetch_failed",
                "jwks_stale",
                "scope_resolved",
                "agent_id_unverified",
                "scope_invalid",
                "tenant_resolution_failed",
                "cross_scope_denied",
                "migration_started",
                "migration_progress",
                "migration_completed",
                "migration_backup_failed",
                "legacy_scope_backfill",
                "entity_merge_blocked_cross_scope",
                "promotion_started",
                "promotion_completed",
                "promotion_denied",
                "consolidate_truncated",
                "network_build_truncated",
                "proxy_auth_denied",
                "usage_scope_missing",
                "scope_rebuild",
                "storage.port.call",
                "storage.port.reject",
                "storage.port.budget_exceeded",
                "storage.admin.audit",
                "maintenance.phase.start",
                "maintenance.phase.finish",
                "maintenance.phase.skip",
                "maintenance.phase.fail",
            },
        )
        self.assertEqual(
            set(contract["events"]["graph"]),
            {
                "graph_indexer",
                "graph_partial_parse",
                "skipped_large",
                "skipped_dir",
                "index_failed",
                "graph_marker_error",
                "graph_parser_unavailable",
                "graph_internal_error",
                "project_config_invalid",
                "project_config_loaded",
                "project_path_denied",
            },
        )
        enum_values = {item.value for item in Event}
        self.assertEqual(
            enum_values,
            {spec.name for spec in EVENTS},
        )

    def test_specs_are_unique_and_consistent(self) -> None:
        seen: set[tuple[str, str]] = set()
        channel_names = {channel.name for channel in CHANNELS}
        for spec in EVENTS:
            key = (spec.channel, spec.name)
            self.assertNotIn(key, seen)
            seen.add(key)
            self.assertIn(spec.channel, channel_names)
            fields = spec.all_fields
            self.assertTrue(fields)
            self.assertEqual(len(fields), len(set(fields)))
            self.assertTrue(set(spec.controlled_fields) <= set(fields))
            outside_controlled = set(fields) - set(spec.controlled_fields)
            self.assertFalse(outside_controlled & set(PRIVACY.forbidden_fields))
        for channel in CHANNELS:
            self.assertEqual(len(channel.events), len(set(channel.events)))
            for name in channel.events:
                self.assertIn((channel.name, name), seen)

    def test_controlled_fields_are_internal_only(self) -> None:
        privacy = observability_contract()["privacy"]
        controlled = privacy["controlled_trace_fields"]
        self.assertEqual(
            controlled["token_proxy"],
            {
                "first_request_body": ["body_debug"],
                "proxy_http_error_body": ["body"],
                "client_text_miss": ["sample"],
            },
        )
        self.assertEqual(
            controlled["retrieval_trace"],
            {
                "retrieval_trace": [
                    "query",
                    "semantic_query",
                    "returned",
                    "lead",
                    "related",
                ]
            },
        )
        for channel, events in privacy["controlled_trace_fields"].items():
            for name, fields in events.items():
                spec = next(
                    item
                    for item in EVENTS
                    if item.channel == channel and item.name == name
                )
                self.assertTrue(spec.internal_trace)
                self.assertEqual(list(spec.controlled_fields), fields)
        self.assertIn("prompt", privacy["forbidden_fields"])
        self.assertIn("body_debug", privacy["forbidden_fields"])


class ObservabilityValidationTest(unittest.TestCase):
    def test_validate_event_accepts_and_rejects(self) -> None:
        ok = {
            "name": "tool_call",
            "ok": True,
            "elapsed_ms": 3,
            "trace_id": "rt_20261223_120000_abcdef",
        }
        self.assertEqual(validate_event("server", "tool_call", _with_identity(ok)), [])
        missing = {key: value for key, value in ok.items() if key != "trace_id"}
        errors = validate_event("server", "tool_call", _with_identity(missing))
        self.assertTrue(any("missing required field 'trace_id'" in e for e in errors))
        self.assertEqual(
            validate_event("server", "unknown_event", {}),
            ["unknown event 'unknown_event' for channel 'server'"],
        )
        self.assertEqual(
            validate_event("nope", "tool_call", {}),
            ["unknown channel: nope"],
        )
        self.assertTrue(
            any(
                "controlled field 'query' not allowed" in e
                for e in validate_event(
                    "server", "tool_call", {**ok, "query": "synthetic"}
                )
            )
        )
        self.assertTrue(
            any(
                "forbidden field 'content'" in e
                for e in validate_event("server", "tool_call", {**ok, "content": "x"})
            )
        )
        extra_errors = validate_event(
            "quality",
            "quality_batch",
            {
                "msg": "quality_batch",
                "trace_id": "x",
                "profile": "p",
                "caller": "c",
                "total": 1,
                "ok": 1,
                "failed": 0,
                "elapsed_ms": 1,
                "extra": {"gate": {"content": "x"}},
            },
        )
        self.assertIn("quality.quality_batch: unknown field 'extra'", extra_errors)
        self.assertIn("forbidden field at extra.gate.content", extra_errors)
        nested = validate_event(
            "quality",
            "quality_batch",
            {
                "msg": "quality_batch",
                "trace_id": "x",
                "profile": "p",
                "caller": "c",
                "total": 1,
                "ok": 1,
                "failed": 0,
                "elapsed_ms": 1,
                "types": [{"content": "x"}],
            },
        )
        self.assertTrue(any("forbidden field at types[0].content" in e for e in nested))

    def test_controlled_trace_events_allow_only_declared_fields(self) -> None:
        row = {
            "trace_id": "rt_20261223_120000_abcdef",
            "tool": "recall",
            "profile": "default",
            "query": "synthetic query",
            "semantic_query": "synthetic semantic",
            "returned": [{"id": "1"}],
            "lead": {"id": "1"},
            "related": [],
            "status": "ok",
            "latency_ms": {"total": 1.2},
        }
        self.assertEqual(
            validate_event("retrieval_trace", "retrieval_trace", _with_identity(row)),
            [],
        )
        bad = {**row, "extra_content": "x"}
        errors = validate_event("retrieval_trace", "retrieval_trace", bad)
        self.assertTrue(any("unknown field 'extra_content'" in e for e in errors))
        proxy_body = {
            "msg": "first_request_body",
            "api_format": "anthropic",
            "body_debug": "synthetic prompt",
        }
        self.assertEqual(
            validate_event(
                "token_proxy", "first_request_body", _with_identity(proxy_body)
            ),
            [],
        )
        proxy_bad = {**proxy_body, "content": "x"}
        errors = validate_event("token_proxy", "first_request_body", proxy_bad)
        self.assertTrue(any("forbidden field 'content'" in e for e in errors))
        self.assertTrue(
            validate_event(
                "token_proxy",
                "proxy_request",
                {
                    "msg": "proxy_request",
                    "method": "POST",
                    "path": "/v1/messages",
                    "status": 200,
                    "model": "m",
                    "latency_ms": 1,
                    "body_debug": "x",
                },
            )
        )

    def test_validation_latency_is_bounded(self) -> None:
        row: dict[str, Any] = {
            "trace_id": "rt_20261223_120000_abcdef",
            "tool": "recall",
            "query": "synthetic",
            "status": "ok",
            "returned": [],
            "lead": None,
            "latency_ms": {"total": 1.0},
        }
        started = time.perf_counter()
        for _ in range(50):
            self.assertEqual(
                validate_event(
                    "retrieval_trace", "retrieval_trace", _with_identity(row)
                ),
                [],
            )
        elapsed = (time.perf_counter() - started) / 50
        self.assertLess(elapsed, 0.01)


class LegacyFieldDerivationTest(unittest.TestCase):
    def test_old_contracts_derive_from_single_source(self) -> None:
        logging_section = conventions_contract()["logging"]
        assert isinstance(logging_section, dict)
        self.assertEqual(logging_section["fields"], legacy_logging_fields())
        self.assertEqual(
            memory_contract()["schedules"]["log_fields"],
            list(event_fields("schedule_run")),
        )
        self.assertEqual(
            proxy_contract()["response"]["logging"]["fields"],
            list(TABLE_FIELDS["gateway_log"]),
        )
        quality_events = quality_contract()["logs"]["events"]
        self.assertEqual(
            quality_events["quality_score"]["fields"],
            list(event_fields("quality_score")),
        )
        self.assertEqual(
            quality_events["quality_batch"]["fields"],
            list(event_fields("quality_batch")),
        )
        self.assertEqual(
            graph_protocol_contract()["transport"]["log"]["fields"],
            list(event_fields("graph_indexer")),
        )


class StaticEmitterContractTest(unittest.TestCase):
    def test_all_python_structured_emitters_match_contract(self) -> None:
        root = Path(__file__).resolve().parents[1] / "src" / "agent_gateway"
        found: dict[str, set[str]] = {}
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            channel = None
            if rel.startswith("services/proxy/") or rel.startswith(
                "services/classifier/"
            ):
                channel = "token_proxy"
            elif rel.startswith("services/quality/"):
                channel = "quality"
            elif rel.startswith("services/graph/"):
                channel = "graph"
            elif rel == "llm/client.py":
                channel = "llm_client"
            elif rel in (
                "services/memory/schedule_status.py",
                "services/memory/snapshot.py",
            ):
                channel = "server"
            if channel is None:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict):
                    self._check_dict(node, channel, rel, found)
                elif isinstance(node, ast.Call):
                    self._check_call(node, channel, rel, found)
        expected_proxy = {spec.name for spec in EVENTS if spec.channel == "token_proxy"}
        self.assertEqual(found.get("token_proxy", set()), expected_proxy)
        self.assertEqual(
            found.get("quality", set()),
            {"quality_score", "quality_batch", "quality_warning"},
        )
        self.assertEqual(
            found.get("graph", set()),
            {
                "graph_indexer",
                "graph_partial_parse",
                "skipped_large",
                "skipped_dir",
                "index_failed",
                "graph_marker_error",
                "graph_parser_unavailable",
                "graph_internal_error",
            },
        )
        self.assertEqual(
            found.get("llm_client", set()),
            {
                "llm_call_ok",
                "llm_call_retry",
                "llm_call_failed",
                "llm_not_configured",
            },
        )
        self.assertEqual(found.get("server", set()), {"schedule_run", "snapshot"})

    def _event_name(self, node: ast.expr) -> str | None:
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "Event"
        ):
            return str(getattr(Event, node.attr).value)
        return None

    def _check_spec(
        self,
        channel: str,
        event_name: str,
        keys: set[str],
        rel: str,
        found: dict[str, set[str]],
    ) -> None:
        spec = next(
            (
                item
                for item in EVENTS
                if item.channel == channel and item.name == event_name
            ),
            None,
        )
        self.assertIsNotNone(
            spec, f"{rel}: event {channel}.{event_name} missing from contract"
        )
        assert spec is not None
        allowed = set(spec.all_fields)
        self.assertTrue(
            set(spec.required_fields) <= keys,
            f"{rel}: {event_name} missing required fields "
            f"{sorted(set(spec.required_fields) - keys)}",
        )
        self.assertTrue(
            keys <= allowed,
            f"{rel}: {event_name} unknown fields {sorted(keys - allowed)}",
        )
        found.setdefault(channel, set()).add(event_name)

    def _check_dict(
        self,
        node: ast.Dict,
        channel: str,
        rel: str,
        found: dict[str, set[str]],
    ) -> None:
        msg_node = None
        keys: set[str] = set()
        for key, value in zip(node.keys, node.values):
            if key is None:
                continue
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                keys.add(key.value)
                if key.value == "msg":
                    msg_node = value
        event_name = self._event_name(msg_node) if msg_node is not None else None
        if event_name is None:
            return
        self._check_spec(channel, event_name, keys, rel, found)

    def _check_call(
        self,
        node: ast.Call,
        channel: str,
        rel: str,
        found: dict[str, set[str]],
    ) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if rel == "llm/client.py" and name == "_emit_log" and node.args:
            event_name = self._event_name(node.args[0])
            if event_name is not None:
                keys = {kw.arg for kw in node.keywords if kw.arg and kw.arg != "level"}
                keys.update({"msg", "timestamp"})
                self._check_spec(channel, event_name, keys, rel, found)
        if rel == "llm/client.py" and name == "_log_attempt_failure":
            for kw in node.keywords:
                if kw.arg == "event":
                    event_name = self._event_name(kw.value)
                    if event_name is not None:
                        found.setdefault(channel, set()).add(event_name)
        if rel.startswith("services/proxy/") and name == "parse_client_json":
            for kw in node.keywords:
                if kw.arg == "invalid_event":
                    event_name = self._event_name(kw.value)
                    if event_name is not None:
                        self._check_spec(
                            channel,
                            event_name,
                            {"msg", "effect"},
                            rel,
                            found,
                        )

    def test_output_filter_dynamic_fields_match_contract(self) -> None:
        path = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "agent_gateway"
            / "services"
            / "proxy"
            / "proxy_output_filter.py"
        )
        tree = ast.parse(path.read_text(encoding="utf-8"))
        keys: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "filter_tool_outputs":
                for child in ast.walk(node):
                    if isinstance(child, ast.Return) and isinstance(
                        child.value, ast.Dict
                    ):
                        for key in child.value.keys:
                            if isinstance(key, ast.Constant) and isinstance(
                                key.value, str
                            ):
                                keys.add(key.value)
        spec = next(
            item
            for item in EVENTS
            if item.channel == "token_proxy" and item.name == "output_filter"
        )
        self.assertEqual(keys, set(spec.optional_fields))

    def test_summarize_error_codes_are_registered(self) -> None:
        root = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "agent_gateway"
            / "services"
            / "summarize"
        )
        seen: set[str] = set()
        for path in sorted(root.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else getattr(func, "attr", None)
                )
                if name != "write_error_log":
                    continue
                code = None
                for kw in node.keywords:
                    if kw.arg == "code" and isinstance(kw.value, ast.Constant):
                        code = kw.value.value
                self.assertIn(
                    code,
                    SUMMARIZE_ERROR_CODES,
                    f"{path.name}:{node.lineno}: unregistered error code {code!r}",
                )
                seen.add(str(code))
        self.assertTrue(seen)

    def test_error_vocabulary_matches_runtime_enums(self) -> None:
        from agent_gateway.llm import client as llm_client

        self.assertEqual(
            set(LLM_FAILURE_KINDS),
            {kind.value for kind in llm_client.FailureKind},
        )
        self.assertEqual(
            set(LLM_RETRYABLE_KINDS), set(llm_client.RETRYABLE_FAILURE_KINDS)
        )
        contract = observability_contract()["error_vocabulary"]
        self.assertEqual(
            contract["schedule_run_statuses"],
            list(DOMAIN_STATUSES["schedule_run_status"]),
        )
        self.assertEqual(
            contract["quality_log_statuses"],
            list(DOMAIN_STATUSES["quality_log"]),
        )
        self.assertEqual(contract["swift_llm_failure_kinds"][-1], "unknown")
        self.assertEqual(len(SUMMARIZE_ERROR_CODES), 21)
        from agent_gateway.cli.summarize_contract import summarize_contract

        summarize = summarize_contract()["outputs"]["error_log"]
        self.assertEqual(set(SUMMARIZE_ERROR_CODES), set(summarize["legacy_codes"]))


class ServerEventCaptureTest(unittest.IsolatedAsyncioTestCase):
    async def test_tool_call_event(self) -> None:
        from mcp.types import TextContent

        from agent_gateway.services.edge import routes as edge_routes

        async def probe(_args: dict[str, Any]) -> list[TextContent]:
            return []

        dispatcher = edge_routes.EdgeToolDispatcher(None)
        with mock.patch.object(dispatcher, "_impl", return_value=probe):
            with _capture(edge_routes.logger) as records:
                await dispatcher.dispatch("obs_probe", {})
        lines = [
            record.getMessage().split("agent_id= ", 1)[-1]
            for record in records
            if "agent_id= tool_call " in record.getMessage()
        ]
        self.assertEqual(len(lines), 1)
        fields: dict[str, str] = {}
        _apply_env_kv(fields, lines[0], "tool_call")
        self.assertEqual(
            validate_event("server", "tool_call", _with_identity(fields)), []
        )
        self.assertRegex(fields["trace_id"], TRACE_ID_PATTERN)

    def test_anchor_summary_and_relevance_events(self) -> None:
        from agent_gateway.services.memory import anchor_summary_store, fact_relevance

        with _capture(logging.getLogger("server")) as records:
            anchor_summary_store._log_refresh(
                "anchor_synthetic",
                "zh-Hans",
                "access",
                "ok",
                mode="delta",
                facts_total=2,
                delta_added=1,
                delta_changed=0,
                delta_removed=0,
                chunks=1,
                llm_calls=0,
                latency_ms=1.5,
                error_code="",
            )
            fact_relevance._log_selection(
                {
                    "engine": "local",
                    "degraded": False,
                    "facts_total": 2,
                    "pool_size": 2,
                    "kept": 1,
                    "filtered": 1,
                    "vector_ready": True,
                    "vector_missing": 0,
                    "vector_embedded": 0,
                    "rerank_scored": 2,
                    "latency_ms": 1.2,
                }
            )
        messages = [
            record.getMessage().split("agent_id= ", 1)[-1] for record in records
        ]
        refresh = next(
            msg for msg in messages if msg.startswith("[anchor_summary] refresh")
        )
        fields: dict[str, str] = {}
        _apply_env_kv(fields, refresh, "[anchor_summary] refresh")
        self.assertEqual(
            validate_event("server", "anchor_summary_refresh", _with_identity(fields)),
            [],
        )
        relevance = next(
            msg for msg in messages if msg.startswith("[anchors] relevance")
        )
        payload = json.loads(relevance.split("[anchors] relevance", 1)[1])
        self.assertEqual(
            validate_event("server", "anchors_relevance", _with_identity(payload)), []
        )

    def test_schedule_run_event(self) -> None:
        from agent_gateway.services.memory import schedule_status

        self.addCleanup(schedule_status.reset)
        with _capture(schedule_status.logger) as records:
            trace_id = schedule_status.start("archive")
            schedule_status.finish(
                "archive", "ok", trace_id=trace_id, result={"unit": True}
            )
        rows = [
            row for row in _json_records(records) if row.get("msg") == "schedule_run"
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(validate_event("server", "schedule_run", rows[0]), [])
        self.assertRegex(str(rows[0]["trace_id"]), TRACE_ID_PATTERN)
        self.assertIn(rows[0]["status"], DOMAIN_STATUSES["schedule_run_status"])

    def test_fact_embedding_backfill_event(self) -> None:
        from agent_gateway.services.memory import fact_relevance, store

        with (
            mock.patch.object(
                fact_relevance, "_db_fact_rows", return_value=[(1, "fact")]
            ),
            mock.patch.object(store, "connect"),
            mock.patch.object(fact_relevance, "load_vectors", return_value={}),
            mock.patch.object(fact_relevance, "_embed_texts", return_value=[[]]),
            mock.patch.object(fact_relevance, "_encode_vector", return_value=b"x"),
            mock.patch.object(fact_relevance, "_store_vectors", return_value=1),
            _capture(fact_relevance.logger) as records,
        ):
            result = fact_relevance.backfill_fact_embeddings(
                db_path="synthetic.db", dry_run=False
            )
        self.assertEqual(result["embedded"], 1)
        line = next(
            record.getMessage().split("agent_id= ", 1)[-1]
            for record in records
            if "agent_id= [anchors] fact embedding backfill" in record.getMessage()
        )
        payload = json.loads(line.split("[anchors] fact embedding backfill", 1)[1])
        self.assertEqual(
            validate_event(
                "server", "fact_embedding_backfill", _with_identity(payload)
            ),
            [],
        )
        with (
            mock.patch.object(fact_relevance, "_db_fact_rows", return_value=[]),
            mock.patch.object(store, "readonly_connect"),
            mock.patch.object(fact_relevance, "load_vectors", return_value={}),
            _capture(fact_relevance.logger) as records,
        ):
            dry = fact_relevance.backfill_fact_embeddings(
                db_path="synthetic.db", dry_run=True
            )
        self.assertTrue(dry["dry_run"])
        line = next(
            record.getMessage().split("agent_id= ", 1)[-1]
            for record in records
            if "agent_id= [anchors] fact embedding backfill" in record.getMessage()
        )
        payload = json.loads(line.split("[anchors] fact embedding backfill", 1)[1])
        self.assertIs(payload["dry_run"], True)
        self.assertEqual(
            validate_event(
                "server", "fact_embedding_backfill", _with_identity(payload)
            ),
            [],
        )

    def test_snapshot_error_event_and_schedule_run(self) -> None:
        from agent_gateway.services.memory import schedule_status, snapshot

        self.addCleanup(schedule_status.reset)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                snapshot,
                "_embedder_identity",
                side_effect=RuntimeError("synthetic failure"),
            ):
                with _capture(logging.getLogger("server")) as records:
                    with self.assertRaises(RuntimeError):
                        snapshot.export_snapshot(
                            str(Path(tmp) / "target"),
                            cold_path=str(Path(tmp) / "cold"),
                            hot_path=str(Path(tmp) / "hot"),
                        )
        rows = _json_records(records)
        snapshots = [row for row in rows if row.get("msg") == "snapshot"]
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(validate_event("server", "snapshot", snapshots[0]), [])
        self.assertEqual(snapshots[0]["status"], "error")
        schedules = [row for row in rows if row.get("msg") == "schedule_run"]
        self.assertTrue(schedules)
        for row in schedules:
            self.assertEqual(validate_event("server", "schedule_run", row), [])


class LLMClientCaptureTest(unittest.TestCase):
    def _target(self) -> Any:
        from agent_gateway.llm import client

        return client.LLMTarget(
            endpoint="https://api.example.invalid/v1/chat/completions",
            model="m",
            api_format=client.API_OPENAI,
        )

    def _logs(self, log_mock: mock.MagicMock) -> list[tuple[int, dict[str, Any]]]:
        from agent_gateway.core.identity import identity_for_payload

        identity = identity_for_payload()
        return [
            (int(call.args[0]), {**json.loads(call.args[1]), **identity})
            for call in log_mock.call_args_list
        ]

    def test_ok_retry_failed_and_not_configured_events(self) -> None:
        from agent_gateway.llm import client

        class _Fake:
            def __init__(self, outcomes: list[Any]) -> None:
                self._outcomes = outcomes

            def post(self, *args: object, **kwargs: object) -> Any:
                outcome = self._outcomes.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

        response = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]
            },
            text="",
        )
        for outcomes, retry, expected in (
            ([response], None, ["llm_call_ok"]),
            (
                [httpx.ReadTimeout("slow"), response],
                client.BACKGROUND_RETRY,
                ["llm_call_retry", "llm_call_ok"],
            ),
            (
                [httpx.ReadTimeout("slow")],
                None,
                ["llm_call_failed"],
            ),
        ):
            with self.subTest(expected=expected):
                fake = _Fake(list(outcomes))
                with (
                    mock.patch.object(client, "_SYNC_CLIENT", fake),
                    mock.patch.object(time, "sleep"),
                    mock.patch.object(client.logger, "log") as log,
                ):
                    client.chat(
                        "synthetic", target=self._target(), label="obs", retry=retry
                    )
                entries = self._logs(log)
                self.assertEqual([entry[1]["msg"] for entry in entries], expected)
                for level, payload in entries:
                    self.assertGreaterEqual(level, logging.INFO)
                    self.assertEqual(
                        validate_event("llm_client", payload["msg"], payload), []
                    )
                    self.assertRegex(payload["timestamp"], TIMESTAMP_PATTERN)

        unconfigured = client.LLMTarget(
            endpoint="", model="", api_format=client.API_OPENAI
        )
        with mock.patch.object(client.logger, "log") as log:
            self.assertIsNone(
                client.chat("synthetic", target=unconfigured, label="obs")
            )
        entries = self._logs(log)
        self.assertEqual(len(entries), 1)
        level, payload = entries[0]
        self.assertGreaterEqual(level, logging.INFO)
        self.assertEqual(payload["msg"], "llm_not_configured")
        self.assertEqual(
            validate_event("llm_client", "llm_not_configured", payload), []
        )


class ProxyEventCaptureTest(unittest.IsolatedAsyncioTestCase):
    def test_client_text_miss_controlled_capture(self) -> None:
        from agent_gateway.services.proxy import usage_extract

        sample = "S" * 80
        with (
            mock.patch.object(usage_extract, "_OBSERVED_BLOBS", set()),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            usage_extract._observe_unregistered_blob("S" * 2500)
        rows = _json_records(records)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["msg"], "client_text_miss")
        self.assertEqual(rows[0]["sample"], sample)
        self.assertEqual(len(rows[0]["sample"]), 80)
        self.assertEqual(validate_event("token_proxy", "client_text_miss", rows[0]), [])

    async def test_first_request_body_controlled_capture(self) -> None:
        from agent_gateway.services.proxy import proxy_config, proxy_state

        class _Request:
            path = "/v1/messages"
            method = "POST"
            headers: dict[str, str] = {}
            query_string = ""

            async def read(self) -> bytes:
                return json.dumps(
                    {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
                ).encode()

        providers = [
            {
                "name": "synthetic",
                "url": "https://api.example.invalid",
                "api_format": "anthropic",
                "api_key": "",
                "models": ["m"],
            }
        ]
        from dataclasses import replace

        from agent_gateway.services.proxy.proxy_config import ProxyConfig

        cfg = replace(
            ProxyConfig.from_config(),
            providers_json=json.dumps(providers),
            providers=tuple(providers),
        )
        with (
            mock.patch.object(proxy_state, "get_proxy_config", return_value=cfg),
            mock.patch.object(proxy_config, "get_proxy_config", return_value=cfg),
            mock.patch.object(proxy_state, "_logged_first_body", False),
            mock.patch.object(proxy_state, "resolve_request_policy", return_value=None),
            _capture(proxy_config.logger) as records,
        ):
            await proxy_state._prepare_request(
                cast(Any, _Request()), "v1/messages", raw=True
            )
        rows = _json_records(records)
        first = [row for row in rows if row.get("msg") == "first_request_body"]
        self.assertEqual(len(first), 1)
        self.assertIn("body_debug", first[0])
        self.assertEqual(
            validate_event("token_proxy", "first_request_body", first[0]), []
        )

    def test_controlled_field_privacy_gate(self) -> None:
        standard = {
            "msg": "proxy_request",
            "method": "POST",
            "path": "/v1/messages",
            "status": 200,
            "latency_ms": 1,
            "model": "m",
            "body_debug": "synthetic prompt",
        }
        errors = validate_event("token_proxy", "proxy_request", standard)
        self.assertTrue(
            any("controlled field 'body_debug' not allowed" in e for e in errors)
        )
        controlled = {
            "msg": "proxy_http_error_body",
            "model": "m",
            "status": 500,
            "latency_ms": 1,
            "body": "synthetic body",
        }
        self.assertEqual(
            validate_event(
                "token_proxy", "proxy_http_error_body", _with_identity(controlled)
            ),
            [],
        )
        self.assertTrue(
            validate_event(
                "token_proxy",
                "client_text_miss",
                {"msg": "client_text_miss", "length": 1},
            )
        )


class QualityGraphSummarizeRetrievalCaptureTest(unittest.TestCase):
    def test_quality_events(self) -> None:
        from agent_gateway.services.quality import config as quality_config
        from agent_gateway.services.quality import service

        with tempfile.TemporaryDirectory() as tmp:
            cfg = quality_config.QualityConfig(
                enabled=True,
                db_path=str(Path(tmp) / "quality.sqlite"),
                pipeline=("rules",),
                profiles={"default": quality_config.default_profile()},
                llm=quality_config.LlmConfig(
                    timeout=5.0,
                    max_tokens=512,
                    concurrency=1,
                    max_attempts=1,
                    circuit_threshold=2,
                    circuit_cooldown=30.0,
                ),
                rules=quality_config.RuleConfig(min_chars=200),
                cache=quality_config.CacheConfig(
                    enabled=False, ttl_days=1, max_entries=10
                ),
                observe=quality_config.ObserveConfig(stats_retention_days=1),
            )
            service.reset_state()
            try:
                with (
                    mock.patch.object(
                        quality_config,
                        "load_quality_config",
                        return_value=cfg,
                    ),
                    _capture(service.logger) as records,
                ):
                    service.score_text("short body")
                    service.score_batch(
                        [{"id": "1", "text": "short body"}], caller="unit"
                    )
            finally:
                service.reset_state()
        rows = _json_records(records)
        names = {row["msg"] for row in rows}
        self.assertIn("quality_score", names)
        self.assertIn("quality_batch", names)
        for row in rows:
            self.assertEqual(validate_event("quality", row["msg"], row), [])

    def test_graph_events(self) -> None:
        from agent_gateway.services.graph import (
            analysis,
            indexer,
            logging_setup,
            parsers,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "out").mkdir()
            (root / "keep.py").write_text("def keep():\n    pass\n")
            (root / "big.py").write_bytes(b"#" * (analysis.MAX_FILE_BYTES + 1))
            fake_logger = logging.Logger("obs_graph_capture")
            with (
                mock.patch.object(analysis, "logger", fake_logger),
                mock.patch.object(indexer, "logger", fake_logger),
                _capture(fake_logger) as records,
            ):
                list(analysis.walk_files(str(root)))
                index = analysis.ProjectIndex(str(root))
                index.ensure_loaded()
                bad = root / "bad.py"
                bad.write_text("def bad(:\n")
                analysis_parsers = cast(dict[str, Any], getattr(analysis, "PARSERS"))
                original = analysis_parsers.get("python")
                broken = dict(analysis_parsers)
                broken["python"] = lambda data, rel: (_ for _ in ()).throw(
                    ValueError("synthetic parse failure")
                )
                with mock.patch.object(analysis, "PARSERS", broken):
                    index._load("bad.py")
                if original is not None:
                    analysis_parsers["python"] = original
                indexer.handle_line(json.dumps({"op": "ping"}))
                with mock.patch.object(logging, "getLogger", return_value=fake_logger):
                    logging_setup.log_partial_parse("synthetic.py")
                with mock.patch.object(
                    indexer, "_dispatch", side_effect=RuntimeError("synthetic")
                ):
                    indexer.handle_line(json.dumps({"op": "ping"}))
                indexer._log_marker_error("register", OSError("synthetic marker"))
                with mock.patch.object(
                    parsers, "graph_logger", return_value=fake_logger
                ):
                    parsers._log_parser_unavailable(
                        "python", RuntimeError("synthetic grammar")
                    )
            graph_messages = _json_records(records)
        names = {row.get("msg") for row in graph_messages}
        self.assertEqual(
            names,
            {
                "skipped_dir",
                "skipped_large",
                "index_failed",
                "graph_indexer",
                "graph_partial_parse",
                "graph_marker_error",
                "graph_parser_unavailable",
                "graph_internal_error",
            },
        )
        for row in graph_messages:
            self.assertIn("ts", row)
            self.assertRegex(row["ts"], TIMESTAMP_PATTERN)
            if row["msg"] in {"skipped_dir", "skipped_large", "index_failed"}:
                self.assertIn("event", row)
            self.assertEqual(validate_event("graph", row["msg"], row), [])

    def test_summarize_error_log(self) -> None:
        from agent_gateway.services.summarize import summary_llm

        from agent_gateway.core.paths import gateway_cache

        self.assertEqual(summary_llm.error_log_path().name, "pipeline_error_log.jsonl")
        self.assertEqual(summary_llm.error_log_path().parent, gateway_cache())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "errors.jsonl"
            with mock.patch.object(summary_llm, "error_log_path", return_value=path):
                summary_llm.write_error_log("synthetic failure", code="WRITE")
                with self.assertRaises(ValueError):
                    summary_llm.write_error_log("synthetic", code="NOT_REGISTERED")
            row = json.loads(path.read_text(encoding="utf-8").strip())
        self.assertEqual(row["code"], "WRITE")
        self.assertEqual(row["message"], "synthetic failure")
        self.assertEqual(validate_event("summarize_error", "error_log", row), [])
        self.assertRegex(row["timestamp"], TIMESTAMP_PATTERN)
        self.assertIn(row["code"], SUMMARIZE_ERROR_CODES)

    def test_retrieval_trace_web_and_pipeline_payloads(self) -> None:
        from agent_gateway.services.edge import routes as server
        from agent_gateway.services.retrieval import trace as retrieval_trace
        from agent_gateway.services.retrieval.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(retrieval_trace, "trace_dir", return_value=tmp),
                mock.patch.object(retrieval_trace, "_ENABLED", True),
                mock.patch.object(retrieval_trace, "_rings", {}),
            ):
                trace_id = server._record_web_trace(
                    "websearch_engine",
                    "synthetic query",
                    {
                        "results": [
                            {
                                "id": "1",
                                "url": "https://example.invalid",
                                "title": "Synthetic",
                            }
                        ]
                    },
                    time.perf_counter(),
                    status="ok",
                )
            self.assertRegex(trace_id, TRACE_ID_PATTERN)
            files = list(Path(tmp).glob("*.jsonl"))
            self.assertEqual(len(files), 1)
            rows = [
                json.loads(line)
                for line in files[0].read_text(encoding="utf-8").splitlines()
            ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            validate_event("retrieval_trace", "retrieval_trace", rows[0]), []
        )
        fake = SimpleNamespace(
            name="profile",
            semantic_fusion=SimpleNamespace(name="fusion"),
            fusion=SimpleNamespace(name="fusion"),
            reranker=None,
        )
        payload = Pipeline._trace_payload(
            cast(Any, fake),
            cast(
                Any,
                SimpleNamespace(
                    text="synthetic", semantic_text="semantic", language="en"
                ),
            ),
            [],
            SimpleNamespace(status="ok", reason="synthetic"),
            [],
            [],
            {"total": 1.0},
            "recall",
        )
        self.assertEqual(
            validate_event(
                "retrieval_trace", "retrieval_trace", _with_identity(payload)
            ),
            [],
        )
        layered = {
            **payload,
            "candidate_count": 2,
            "candidate_ids": ["a", "b"],
            "rerank_rescued_count": 1,
            "rerank_rejected_count": 1,
            "rerank_rejected_ids": ["c"],
            "promoted_count": 1,
            "promoted_ids": ["b"],
            "promoted_lead": False,
        }
        self.assertEqual(
            validate_event(
                "retrieval_trace", "retrieval_trace", _with_identity(layered)
            ),
            [],
        )

    def test_retrieval_stats_api_hides_controlled_fields(self) -> None:
        from types import SimpleNamespace

        from agent_gateway.core.tenant import TenantContext
        from agent_gateway.services.memory.service import MemoryService
        from agent_gateway.services.retrieval import trace as retrieval_trace

        row = {
            "trace_id": "rt_20261223_120000_abcdef",
            "tool": "recall",
            "profile": "default",
            "query": "synthetic query",
            "semantic_query": "synthetic semantic",
            "returned": [{"id": "1"}],
            "lead": {"id": "1"},
            "related": [{"id": "2"}],
            "status": "ok",
            "latency_ms": {"total": 1.0},
        }
        with (
            mock.patch.object(retrieval_trace, "_ENABLED", False),
            mock.patch.object(retrieval_trace, "_rings", {}),
        ):
            retrieval_trace.record(dict(row))
            service = MemoryService(
                TenantContext.default_local(), cast(Any, SimpleNamespace())
            )
            response = asyncio.run(service.retrieval_stats(5))
        payload = response.body
        self.assertIn("stats", payload)
        recent = payload["recent"]
        self.assertEqual(len(recent), 1)
        for hidden in (
            "query",
            "semantic_query",
            "returned",
            "lead",
            "related",
        ):
            self.assertNotIn(hidden, recent[0])
        self.assertEqual(recent[0]["trace_id"], row["trace_id"])
        self.assertEqual(recent[0]["status"], "ok")


class FileSinkTest(unittest.TestCase):
    def test_schedule_run_and_llm_not_configured_write_files(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(project_root / "src")
            env["HOME"] = str(Path(tmp) / "home")
            env["GATEWAY_HOME"] = str(Path(tmp) / "home")
            env["GATEWAY_CACHE"] = str(Path(tmp) / "cache")
            script = (
                "from agent_gateway.services.memory import schedule_status\n"
                "from agent_gateway.llm import client\n"
                "trace = schedule_status.start('archive')\n"
                "schedule_status.finish('archive', 'ok', trace_id=trace, result={'ok': True})\n"
                "target = client.LLMTarget(endpoint='', model='', api_format='openai')\n"
                "client.chat('synthetic', target=target, label='unit_file')\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            cache = Path(tmp) / "cache"
            server_lines = (
                (cache / "server.log").read_text(encoding="utf-8").splitlines()
            )
            llm_lines = (
                (cache / "llm_client.log").read_text(encoding="utf-8").splitlines()
            )
        server_rows = []
        for line in server_lines:
            if "schedule_run" not in line:
                continue
            start = line.find("{")
            self.assertGreaterEqual(start, 0)
            server_rows.append(json.loads(line[start:]))
        self.assertEqual(len(server_rows), 1)
        self.assertEqual(validate_event("server", "schedule_run", server_rows[0]), [])
        llm_rows = [json.loads(line) for line in llm_lines if line.strip()]
        not_configured = [
            row for row in llm_rows if row.get("msg") == "llm_not_configured"
        ]
        self.assertEqual(len(not_configured), 1)
        self.assertEqual(
            validate_event("llm_client", "llm_not_configured", not_configured[0]),
            [],
        )

    def test_quality_log_is_jsonl_with_json_formatter(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(project_root / "src")
            env["HOME"] = str(Path(tmp) / "home")
            env["GATEWAY_HOME"] = str(Path(tmp) / "home")
            env["GATEWAY_CACHE"] = str(Path(tmp) / "cache")
            script = (
                "from agent_gateway.services.quality import store\n"
                "from agent_gateway.services.quality import service\n"
                "class Dummy:\n"
                "    def record_event(self, *args, **kwargs):\n"
                "        return None\n"
                "result = {'trace_id': 'rt_20261223_120000_abcdef', 'ok': True, "
                "'score': 80, 'category': 'c', 'types': [], 'engine': 'rules', "
                "'cached': False, 'truncated': False, 'error_code': '', "
                "'elapsed_ms': 1}\n"
                "service._emit(result, 'default', Dummy(), 1)\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            lines = (
                (Path(tmp) / "cache" / "quality.log")
                .read_text(encoding="utf-8")
                .splitlines()
            )
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["msg"], "quality_score")
        self.assertEqual(validate_event("quality", "quality_score", row), [])


class ProxyRemainingEventCaptureTest(unittest.IsolatedAsyncioTestCase):
    def _assert_events(
        self, records: list[logging.LogRecord], names: set[str]
    ) -> list[dict[str, Any]]:
        rows = _json_records(records)
        matched = [row for row in rows if row.get("msg") in names]
        self.assertEqual({row["msg"] for row in matched}, names)
        for row in matched:
            self.assertEqual(validate_event("token_proxy", row["msg"], row), [])
        return matched

    def test_config_parsing_warnings(self) -> None:
        from agent_gateway.services.classifier import adapters
        from agent_gateway.services.proxy import (
            proxy_client,
            proxy_config,
            proxy_provider,
        )

        with _capture(logging.getLogger("token_proxy")) as records:
            adapters.load_adapters("{")
            adapters.load_adapters("{}")
            adapters.load_adapters('[{"id": "Bad ID"}]')
            proxy_client.ClientText.from_mapping("x")
            proxy_client.load_client_text("{")
            proxy_client.load_client_text("{}")
            proxy_provider.api_format_of({"name": "p", "api_format": "bad"})
            proxy_config._load_providers("{")
            proxy_config._load_providers(
                json.dumps([{"name": "p", "url": "http://localhost"}])
            )
        self._assert_events(
            records,
            {
                "classifier_adapters_not_list",
                "classifier_adapters_json_invalid",
                "classifier_adapter_config_invalid",
                "client_text_not_object",
                "client_text_json_invalid",
                "client_config_missing",
                "provider_api_format_invalid",
                "providers_json_invalid",
                "provider_config_missing",
            },
        )

    def test_models_output_filter_and_system_prompt_warnings(self) -> None:
        from agent_gateway.services.proxy import (
            proxy_models,
            proxy_rule_injection,
            proxy_rewrite,
        )

        from dataclasses import replace

        from agent_gateway.services.proxy.proxy_config import ProxyConfig

        cfg = replace(
            ProxyConfig.from_config(),
            tool_output_dedup_enabled=False,
            response_note_enabled=False,
        )
        state = SimpleNamespace(
            request_body={"messages": [{"role": "user", "content": "hi"}]},
            api_format="anthropic",
            provider_format="anthropic",
            skip_rewrites=False,
            note_parts=[],
            body_bytes=b"{}",
            proxy_config=cfg,
        )
        with _capture(logging.getLogger("token_proxy")) as records:
            proxy_models._models_schema_for(
                cast(Any, SimpleNamespace(headers={}, path="/open/v1/models"))
            )
            with (
                mock.patch.object(
                    proxy_rewrite,
                    "filter_tool_outputs",
                    return_value={"saved_bytes": 10, "minified": 1},
                ),
            ):
                proxy_rewrite._apply_rewrites(cast(Any, state))
            with tempfile.TemporaryDirectory() as tmp:
                prompt_file = Path(tmp) / "prompt.md"
                prompt_file.write_text("system rules", encoding="utf-8")
                with (
                    mock.patch.object(
                        proxy_rule_injection, "SYSTEM_PROMPTS_FILE", str(prompt_file)
                    ),
                    mock.patch.object(proxy_rule_injection, "_sys_prompt_mtime", None),
                    mock.patch.object(
                        proxy_rule_injection, "_sys_prompt_content", None
                    ),
                ):
                    proxy_rule_injection._inject_system_prompt({"messages": []})
                prompt_file.write_text("system rules\n--rule_end\n", encoding="utf-8")
                with (
                    mock.patch.object(
                        proxy_rule_injection, "SYSTEM_PROMPTS_FILE", str(prompt_file)
                    ),
                    mock.patch.object(proxy_rule_injection, "_sys_prompt_mtime", None),
                    mock.patch.object(
                        proxy_rule_injection, "_sys_prompt_content", None
                    ),
                ):
                    proxy_rule_injection._inject_system_prompt(
                        {"messages": [{"role": "user", "content": "hello"}]}
                    )
                with (
                    mock.patch.object(proxy_rule_injection, "SYSTEM_PROMPTS_FILE", tmp),
                    mock.patch.object(proxy_rule_injection, "_sys_prompt_mtime", None),
                    mock.patch.object(
                        proxy_rule_injection, "_sys_prompt_content", None
                    ),
                ):
                    proxy_rule_injection._inject_system_prompt({"messages": []})
        self._assert_events(
            records,
            {
                "models_schema_fallback",
                "output_filter",
                "rule_inject_no_target",
                "system_prompt_contains_end_mark",
                "system_prompt_read_failed",
            },
        )

    async def test_prepare_first_body_log_failed(self) -> None:
        from agent_gateway.services.proxy import proxy_config, proxy_state

        payload = {
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
        }

        class _Request:
            method = "POST"
            path = "/v1/messages"
            query_string = ""
            headers: dict[str, str] = {}

            async def read(self) -> bytes:
                return b"{}"

        calls = {"count": 0}

        def _loads(_raw: object) -> dict[str, Any]:
            calls["count"] += 1
            if calls["count"] == 2:
                raise ValueError("bad body")
            return payload

        provider = {
            "name": "fake",
            "url": "http://localhost",
            "api_format": "anthropic",
            "models": ["test-model"],
        }
        from dataclasses import replace

        from agent_gateway.services.proxy.proxy_config import ProxyConfig

        cfg = replace(
            ProxyConfig.from_config(),
            providers_json=json.dumps([provider]),
            providers=(provider,),
        )
        with (
            mock.patch.object(proxy_state, "get_proxy_config", return_value=cfg),
            mock.patch.object(proxy_config, "get_proxy_config", return_value=cfg),
            mock.patch.object(proxy_state, "_logged_first_body", False),
            mock.patch.object(
                proxy_state,
                "_inject_system_prompt",
                return_value=(None, 0),
            ),
            mock.patch.object(
                proxy_state,
                "json",
                SimpleNamespace(loads=_loads, dumps=json.dumps),
            ),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            await proxy_state._prepare_request(cast(Any, _Request()), "v1/messages")
        self._assert_events(records, {"first_body_log_failed"})

    async def test_middleware_slow_request_and_startup_events(self) -> None:
        from agent_gateway.services.proxy import token_proxy

        class _Request(dict[str, Any]):
            method = "POST"
            path = "/v1/messages"
            content_length = 12
            remote = "127.0.0.1"
            headers = {"X-Trace-Id": "rt_20261223_120000_abcdef"}

        response = SimpleNamespace(status=200, prepared=False, headers={})

        async def _handler(_request: object) -> object:
            return response

        request = _Request()
        with (
            mock.patch.object(token_proxy, "SLOW_REQUEST_MS", -1),
            mock.patch.object(token_proxy, "record_gateway_log"),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            await token_proxy.gateway_log_middleware(
                cast(Any, request), cast(Any, _handler)
            )
        self.assertEqual(response.headers["X-Trace-Id"], "rt_20261223_120000_abcdef")
        self._assert_events(records, {"gateway_slow_request"})

        from dataclasses import replace

        from agent_gateway.services.proxy.proxy_config import ProxyConfig

        empty_cfg = replace(
            ProxyConfig.from_config(),
            providers_json="",
            providers=(),
        )
        with (
            mock.patch.object(token_proxy, "get_proxy_config", return_value=empty_cfg),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            with self.assertRaises(SystemExit):
                token_proxy.main()
        self._assert_events(records, {"startup_failed"})

        running_cfg = replace(
            empty_cfg,
            providers_json=json.dumps([{"name": "p"}]),
            providers=({"name": "p"},),
        )
        with (
            mock.patch.object(
                token_proxy, "get_proxy_config", return_value=running_cfg
            ),
            mock.patch.object(token_proxy, "init_db"),
            mock.patch.object(token_proxy, "init_tool_output_db"),
            mock.patch.object(token_proxy, "create_app", return_value=object()),
            mock.patch.object(
                token_proxy,
                "web",
                SimpleNamespace(run_app=mock.Mock()),
            ),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            token_proxy.main()
        self._assert_events(records, {"startup"})

    async def test_usage_record_and_resolver_events(self) -> None:
        from agent_gateway.services.proxy import usage_record, usage_resolver

        with _capture(logging.getLogger("token_proxy")) as records:
            with mock.patch.object(
                usage_record, "dbconn", side_effect=RuntimeError("disk")
            ):
                usage_record.record_tool_outputs(
                    [{"tool_name": "t"}],
                    api_usage_id=1,
                    stop_reason="end_turn",
                    model="m",
                    session_key="s",
                )
                with mock.patch(
                    "agent_gateway.services.proxy.usage_record.resolver.resolve",
                    new=mock.AsyncMock(
                        return_value={
                            "input_tokens": 1,
                            "output_tokens": 2,
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                        }
                    ),
                ):
                    await usage_record.record_usage({}, {"model": "m"}, 200, 5)
        self._assert_events(
            records, {"tool_output_record_failed", "usage_record_failed"}
        )

        paths = {
            "input_path": "usage.input_tokens",
            "output_path": "usage.output_tokens",
            "cache_read_path": "",
            "cache_write_path": "",
        }
        resolver = usage_resolver.UsageFieldResolver()
        with (
            mock.patch.object(resolver, "_load_from_db", return_value=None),
            mock.patch.object(resolver, "_save_to_db"),
            mock.patch.object(
                resolver,
                "_ask_model",
                new=mock.AsyncMock(return_value=paths),
            ),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            await resolver.resolve({"model": "m", "usage": {}})
        self._assert_events(records, {"usage_resolver_new_model"})

        stale = {
            "input_path": "usage.missing",
            "output_path": "usage.missing2",
            "cache_read_path": "",
            "cache_write_path": "",
        }
        from agent_gateway.core.tenant import TenantContext

        refreshed = usage_resolver.UsageFieldResolver()
        refreshed._cache[("default", "m", TenantContext.default_local().root)] = stale
        with (
            mock.patch.object(refreshed, "_save_to_db"),
            mock.patch.object(
                refreshed,
                "_ask_model",
                new=mock.AsyncMock(return_value=paths),
            ),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            await refreshed.resolve(
                {"model": "m", "usage": {"input_tokens": 3, "output_tokens": 4}}
            )
        self._assert_events(records, {"usage_resolver_refreshed"})

    def test_upstream_balance_exhausted_event(self) -> None:
        from agent_gateway.services.proxy import proxy_rewrite

        state = SimpleNamespace(
            provider={"name": "deepseek"},
            upstream="https://api.example.test/anthropic/v1/messages",
        )
        with (
            mock.patch.object(proxy_rewrite, "_balance_alerts", {}),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            proxy_rewrite._note_balance_exhausted(
                cast(Any, state), 402, b'{"error":"Insufficient Balance"}'
            )
        self._assert_events(records, {"upstream_balance_exhausted"})

    async def test_forward_stream_events(self) -> None:
        from agent_gateway.services.proxy import proxy_rewrite

        class _Content:
            async def iter_any(self) -> Any:
                yield b'event: message_start\ndata: {"type":"message_start"}\n\n'

        class _UpstreamResponse:
            status = 200
            headers = {"content-type": "text/event-stream"}

            def __init__(self) -> None:
                self.content = _Content()

            async def __aenter__(self) -> _UpstreamResponse:
                return self

            async def __aexit__(self, *_exc: object) -> bool:
                return False

        class _Session:
            def request(self, *_args: object, **_kwargs: object) -> _UpstreamResponse:
                return _UpstreamResponse()

        class _SharedSession:
            async def __aenter__(self) -> _Session:
                return _Session()

            async def __aexit__(self, *_exc: object) -> bool:
                return False

        class _FailingResponse:
            def __init__(self, status: int, headers: dict[str, str]) -> None:
                self.status = status
                self.headers = headers
                self.prepared = False

            async def prepare(self, _request: object) -> None:
                self.prepared = True

            async def write(self, _data: bytes) -> None:
                raise ConnectionResetError("client gone")

            async def write_eof(self) -> None:
                raise RuntimeError("eof failed")

        class _SafeResponse:
            def __init__(self, status: int, headers: dict[str, str]) -> None:
                self.status = status
                self.headers = headers
                self.prepared = False

            async def prepare(self, _request: object) -> None:
                self.prepared = True

            async def write(self, _data: bytes) -> None:
                return None

            async def write_eof(self) -> None:
                return None

        class _Sink:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                self.message_starts = 2

            def feed(self, chunk: bytes) -> bytes:
                return chunk

            def finish(self) -> bytes:
                return b""

        class _Request(dict[str, Any]):
            method = "POST"
            path = "/v1/messages"
            query_string = ""
            headers: dict[str, str] = {}

        from dataclasses import replace

        from agent_gateway.services.proxy.proxy_config import ProxyConfig

        def _state(*, response_note: bool = False) -> Any:
            request = _Request()
            cfg = replace(
                ProxyConfig.from_config(), response_note_enabled=response_note
            )
            return SimpleNamespace(
                request=request,
                path="v1/messages",
                api_format="anthropic",
                provider={"name": "fake"},
                provider_format="anthropic",
                request_body={
                    "model": "test-model",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                requested_model="test-model",
                body_bytes=b"{}",
                record_request_body={
                    "model": "test-model",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                note_parts=[],
                upstream="http://upstream/v1/messages",
                raw=False,
                skip_rewrites=False,
                route_tier="fake",
                route_reason="model_match",
                route_detail="requested=test-model",
                proxy_config=cfg,
                policy=None,
            )

        with (
            mock.patch.object(proxy_rewrite, "_SharedSession", _SharedSession),
            mock.patch.object(
                proxy_rewrite,
                "web",
                SimpleNamespace(StreamResponse=_FailingResponse),
            ),
            mock.patch.object(proxy_rewrite, "record_usage", new=mock.AsyncMock()),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            await proxy_rewrite._forward(_state(response_note=False))
        self._assert_events(records, {"stream_interrupted", "write_eof_failed"})

        with (
            mock.patch.object(proxy_rewrite, "_SharedSession", _SharedSession),
            mock.patch.object(
                proxy_rewrite,
                "web",
                SimpleNamespace(StreamResponse=_SafeResponse),
            ),
            mock.patch.object(proxy_rewrite, "create_sse_note_injector", _Sink),
            mock.patch.object(proxy_rewrite, "record_usage", new=mock.AsyncMock()),
            _capture(logging.getLogger("token_proxy")) as records,
        ):
            await proxy_rewrite._forward(_state(response_note=True))
        self._assert_events(records, {"stream_multiple_message_start"})


if __name__ == "__main__":
    unittest.main()
