"""Identity attribution guards for logs, events, traces and usage."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from agent_gateway.core.identity import IDENTITY_FIELDS, current_identity
from agent_gateway.core.log_utils import (
    EMPTY_IDENTITY,
    _IdentityFormatter,
    log_unattributed,
    setup_logging,
)
from agent_gateway.core.observability import EVENTS, validate_event
from agent_gateway.core.principal import Principal
from agent_gateway.core.scope import bind_identity
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.proxy.usage_constants import db_path
from agent_gateway.services.proxy.usage_db import init_db
from agent_gateway.services.retrieval import trace as retrieval_trace
from agent_gateway.services.usage.scope import usage_scope_sql


@contextmanager
def _capture_lines(logger: logging.Logger) -> Iterator[list[str]]:
    lines: list[str] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = _Handler()
    old_handlers = list(logger.handlers)
    old_propagate = logger.propagate
    old_level = logger.level
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        logger.handlers = old_handlers
        logger.propagate = old_propagate
        logger.setLevel(old_level)


class IdentityContractTest(unittest.TestCase):
    def test_every_event_requires_identity_fields(self) -> None:
        self.assertEqual(
            IDENTITY_FIELDS, ("tenant_id", "user_id", "scope_id", "agent_id")
        )
        for spec in EVENTS:
            for field in IDENTITY_FIELDS:
                self.assertIn(field, spec.contract_required_fields)
                self.assertNotIn(field, spec.optional_fields)
        self.assertEqual(
            validate_event(
                "server",
                "tool_call",
                {
                    "name": "x",
                    "ok": True,
                    "elapsed_ms": 1,
                    "trace_id": "t",
                    **{field: "" for field in IDENTITY_FIELDS},
                },
            ),
            [],
        )
        self.assertEqual(
            validate_event(
                "server",
                "tool_call",
                {
                    "name": "x",
                    "ok": True,
                    "elapsed_ms": 1,
                    "trace_id": "t",
                    "user_id": "",
                    "scope_id": "",
                    "agent_id": "",
                },
            ),
            ["server.tool_call: missing required field 'tenant_id'"],
        )
        self.assertIn(
            "server.tool_call: missing required field 'tenant_id'",
            validate_event(
                "server",
                "tool_call",
                {
                    "name": "x",
                    "ok": True,
                    "elapsed_ms": 1,
                    "trace_id": "t",
                    "tenant_id": None,
                    "user_id": "",
                    "scope_id": "",
                    "agent_id": "",
                },
            ),
        )

    def test_unattributed_log_preserves_empty_identity_over_bound_context(self) -> None:
        with bind_tenant_context(
            TenantContext("tenant-z", "carol", tempfile.mkdtemp(prefix="aga-"))
        ):
            formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
            message = json.dumps(
                {
                    "ts": "2026-12-30T12:00:00.000Z",
                    "msg": "tenant_resolution_failed",
                    "event": "tenant_resolution_failed",
                    "error": "RuntimeError",
                    **EMPTY_IDENTITY,
                }
            )
            logger = logging.getLogger("identity_unattributed_probe")
            lines: list[str] = []

            class _CaptureHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    lines.append(formatter.format(record))

            handler = _CaptureHandler()
            old_handlers = list(logger.handlers)
            old_propagate = logger.propagate
            old_level = logger.level
            logger.handlers = [handler]
            logger.propagate = False
            logger.setLevel(logging.WARNING)
            try:
                log_unattributed(logger, logging.WARNING, message)
            finally:
                logger.handlers = old_handlers
                logger.propagate = old_propagate
                logger.setLevel(old_level)
            row = json.loads(lines[0])
            self.assertEqual(row["tenant_id"], "")
            self.assertEqual(row["user_id"], "")
            self.assertEqual(row["scope_id"], "")
            self.assertEqual(row["agent_id"], "")
            self.assertEqual(
                validate_event("server", "tenant_resolution_failed", row), []
            )

    def test_payload_cannot_override_bound_identity(self) -> None:
        with bind_tenant_context(
            TenantContext("tenant-a", "alice", tempfile.mkdtemp(prefix="aga-"))
        ):
            formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
            record = logging.LogRecord(
                "server",
                logging.INFO,
                "",
                0,
                '{"msg":"probe","tenant_id":"tenant-b","user_id":"mallory"}',
                (),
                None,
            )
            row = json.loads(formatter.format(record))
            self.assertEqual(row["tenant_id"], "tenant-a")
            self.assertEqual(row["user_id"], "alice")

    def test_json_formatter_preserves_exception_chain(self) -> None:
        formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
        try:
            raise ValueError("synthetic failure")
        except ValueError:
            import sys

            record = logging.LogRecord(
                "server", logging.ERROR, "", 0, '{"msg":"probe"}', (), sys.exc_info()
            )
        row = json.loads(formatter.format(record))
        self.assertIn("ValueError: synthetic failure", row["exc_info"])

    def test_write_error_log_carries_bound_identity(self) -> None:
        from agent_gateway.core.log_utils import write_error_log

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pipeline_error_log.jsonl")
            with bind_tenant_context(TenantContext("tenant-a", "alice", tmp)):
                write_error_log(path, {"code": "SYNTHETIC", "message": "probe"})
            row = json.loads(Path(path).read_text(encoding="utf-8").strip())
            self.assertEqual(row["tenant_id"], "tenant-a")
            self.assertEqual(row["user_id"], "alice")
            self.assertEqual(validate_event("summarize_error", "error_log", row), [])

    def test_formatter_injects_identity_into_json_and_text(self) -> None:
        ctx_a = TenantContext("tenant-a", "alice", tempfile.mkdtemp(prefix="aga-"))
        with bind_tenant_context(ctx_a):
            self.assertEqual(
                current_identity(),
                {
                    "tenant_id": "tenant-a",
                    "user_id": "alice",
                    "scope_id": "",
                    "agent_id": "",
                },
            )
            json_formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
            record = logging.LogRecord(
                "server", logging.INFO, "", 0, '{"msg":"tool_call"}', (), None
            )
            row = json.loads(json_formatter.format(record))
            for field in IDENTITY_FIELDS:
                self.assertIn(field, row)
            self.assertEqual(row["tenant_id"], "tenant-a")
            self.assertEqual(row["user_id"], "alice")

            text_formatter = _IdentityFormatter(json_format=False, fmt="%(message)s")
            line = text_formatter.format(record)
            self.assertIn("tenant_id=tenant-a", line)
            self.assertIn("user_id=alice", line)

    def test_principal_identity_binding_overrides_context(self) -> None:
        root = tempfile.mkdtemp(prefix="aga-")
        ctx_b = TenantContext("tenant-b", "bob", root)
        principal = Principal.local("tenant-b", "bob", agent_id="agent-b")
        with bind_tenant_context(ctx_b), bind_identity(principal, None, None):
            identity = current_identity()
            self.assertEqual(identity["tenant_id"], "tenant-b")
            self.assertEqual(identity["user_id"], "bob")
            self.assertEqual(identity["agent_id"], "agent-b")
            self.assertEqual(identity["scope_id"], "")

    def test_local_mode_identity_defaults_do_not_break_logs(self) -> None:
        with bind_tenant_context(TenantContext.default_local()):
            identity = current_identity()
            self.assertEqual(identity["tenant_id"], "local")
            self.assertEqual(identity["scope_id"], "")
            formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
            record = logging.LogRecord(
                "server", logging.INFO, "", 0, '{"msg":"probe"}', (), None
            )
            row = json.loads(formatter.format(record))
            self.assertEqual(row["tenant_id"], "local")
            self.assertEqual(row["msg"], "probe")

    def test_file_sink_writes_identity_on_every_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "probe.log")
            os.environ["GATEWAY_HOME"] = tmp
            try:
                with bind_tenant_context(TenantContext("tenant-a", "alice", tmp)):
                    logger = setup_logging(
                        "identity_probe", json_format=True, path=path
                    )
                    logger.info('{"msg":"probe"}')
                    for handler in logger.handlers:
                        handler.flush()
                    row = json.loads(Path(path).read_text(encoding="utf-8").strip())
                    self.assertEqual(row["tenant_id"], "tenant-a")
                    self.assertEqual(row["user_id"], "alice")
            finally:
                os.environ.pop("GATEWAY_HOME", None)


class IdentityIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._rings = retrieval_trace._rings
        retrieval_trace._rings = {}
        self.addCleanup(setattr, retrieval_trace, "_rings", self._rings)
        self._write_errors = retrieval_trace._write_errors
        retrieval_trace._write_errors = {}
        self.addCleanup(setattr, retrieval_trace, "_write_errors", self._write_errors)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root_a = os.path.join(self._tmp.name, "a")
        self.root_b = os.path.join(self._tmp.name, "b")
        os.makedirs(self.root_a)
        os.makedirs(self.root_b)
        self.ctx_a = TenantContext("tenant-a", "alice", self.root_a)
        self.ctx_b = TenantContext("tenant-b", "bob", self.root_b)

        self.principal_a = Principal(
            tenant_id="tenant-a",
            user_id="alice",
            agent_id="agent-a",
            mode="jwt",
            readable_scope_ids=("personal:tenant-a:alice",),
        )

    def test_schedule_and_runtime_events_carry_identity(self) -> None:
        from agent_gateway.services.memory import schedule_status
        from agent_gateway.services.runtime import scheduler_runtime

        self.addCleanup(schedule_status.reset)
        with (
            bind_tenant_context(self.ctx_a),
            bind_identity(self.principal_a, None, None),
            _capture_lines(schedule_status.logger) as lines,
        ):
            trace = schedule_status.start("archive", context=self.ctx_a)
            schedule_status.finish("archive", "ok", trace_id=trace, context=self.ctx_a)
            runtime = scheduler_runtime.SchedulerRuntime(self.ctx_a, None)  # type: ignore[arg-type]
            runtime._log("scheduler_started", jobs=["archive"])
        rows = [json.loads(line[line.find("{") :]) for line in lines]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["tenant_id"], "tenant-a")
            self.assertEqual(row["user_id"], "alice")
            self.assertEqual(row["agent_id"], "agent-a")
            self.assertEqual(row["scope_id"], "")
        self.assertEqual(validate_event("server", "schedule_run", rows[0]), [])

    def test_usage_scope_sql_excludes_missing_tenant_and_isolates_users(self) -> None:
        init_db(self.ctx_a)
        with sqlite3.connect(db_path(self.ctx_a)) as conn:
            conn.execute(
                "INSERT INTO api_usage (timestamp, model, tenant_id, user_id) "
                "VALUES (?,?,?,?)",
                ("2026-12-30T00:00:00Z", "m", "tenant-a", "alice"),
            )
            conn.execute(
                "INSERT INTO api_usage (timestamp, model, tenant_id, user_id) "
                "VALUES (?,?,?,?)",
                ("2026-12-30T00:00:00Z", "m", "tenant-a", "carol"),
            )
            conn.execute(
                "INSERT INTO api_usage (timestamp, model, tenant_id, user_id) "
                "VALUES (?,?,?,?)",
                ("2026-12-30T00:00:00Z", "m", "tenant-b", "bob"),
            )
            conn.execute(
                "INSERT INTO api_usage (timestamp, model, tenant_id, user_id) "
                "VALUES (?,?,?,?)",
                ("2026-12-30T00:00:00Z", "m", "", ""),
            )
            sql, params = usage_scope_sql(self.ctx_a, None, None)
            rows = conn.execute(
                f"SELECT user_id FROM api_usage WHERE {sql}", params
            ).fetchall()
        self.assertEqual(rows, [("alice",), ("carol",)])

        scoped_principal = Principal(
            tenant_id="tenant-a",
            user_id="alice",
            mode="jwt",
            readable_scope_ids=("personal:tenant-a:alice",),
        )
        scoped_sql, scoped_params = usage_scope_sql(self.ctx_a, scoped_principal, None)
        with sqlite3.connect(db_path(self.ctx_a)) as conn:
            scoped_rows = conn.execute(
                f"SELECT user_id FROM api_usage WHERE {scoped_sql}",
                scoped_params,
            ).fetchall()
        self.assertEqual(scoped_rows, [("alice",)])

        mismatched_principal = Principal(
            tenant_id="tenant-b",
            user_id="bob",
            mode="jwt",
            readable_scope_ids=("personal:tenant-b:bob",),
        )
        fallback_sql, fallback_params = usage_scope_sql(
            self.ctx_a, mismatched_principal, None
        )
        with sqlite3.connect(db_path(self.ctx_a)) as conn:
            fallback_rows = conn.execute(
                f"SELECT user_id FROM api_usage WHERE {fallback_sql}",
                fallback_params,
            ).fetchall()
        self.assertEqual(fallback_rows, [])

    def test_retrieval_trace_records_identity_per_tenant(self) -> None:
        with bind_tenant_context(self.ctx_a):
            retrieval_trace.record({"tool": "recall", "status": "ok"})
        with bind_tenant_context(self.ctx_b):
            retrieval_trace.record({"tool": "recall", "status": "ok"})
        with bind_tenant_context(self.ctx_a):
            rows_a = retrieval_trace.recent(10)
        with bind_tenant_context(self.ctx_b):
            rows_b = retrieval_trace.recent(10)
        self.assertEqual(len(rows_a), 1)
        self.assertEqual(rows_a[0]["tenant_id"], "tenant-a")
        self.assertEqual(rows_a[0]["user_id"], "alice")
        self.assertEqual(len(rows_b), 1)
        self.assertEqual(rows_b[0]["tenant_id"], "tenant-b")
        self.assertEqual(rows_b[0]["user_id"], "bob")

    def test_p3_storage_events_carry_identity_and_no_rule_body(self) -> None:
        from unittest.mock import patch

        from agent_gateway.core.memory_domain import (
            Claim,
            ClaimStatus,
            Diagnostics,
            Evidence,
            WikiPage,
        )
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage import wiki as wiki_layout
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
        from agent_gateway.services.storage.wiki_tools import wiki_search

        trace_id = "rt_20270101_190000_a1b2c3"
        scope_id = tenant_public_scope_id(self.ctx_a.tenant_id)
        diag = Diagnostics(trace_id=trace_id, request_id="req-p3-identity")
        claim = Claim(
            id="claim-p3-identity",
            claim="Synthetic shared topic",
            confidence=0.9,
            source="sources/synthetic.md",
            updated="2026-12-31T00:00:00.000Z",
            status=ClaimStatus.ACTIVE,
            evidence=(
                Evidence(
                    id="ev-p3-identity",
                    excerpt="Synthetic shared topic",
                    source_ref="sources/synthetic.md",
                    status="active",
                    diagnostics=diag,
                ),
            ),
            diagnostics=diag,
            authority="global",
        )
        page = WikiPage(
            id="page-p3-identity",
            path="sources/synthetic.md",
            title="Synthetic",
            scope=ScopeRef(tenant_id=self.ctx_a.tenant_id, scope_id=scope_id),
            owner="owner-a",
            acl=(scope_id,),
            version=1,
            content_hash="",
            claims=(claim,),
            status="active",
            diagnostics=diag,
        )
        rules_root = Path(self.ctx_a.root) / "wiki" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        (rules_root / "norms_global.rules").write_bytes(b"### Bad\n- Norm: \xff\xfe\n")
        with patch.object(wiki_layout, "notes_dir", return_value=self.ctx_a.root):
            target = Path(self.ctx_a.root) / "wiki" / page.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(wiki_layout.render_wiki_page(page), encoding="utf-8")
            principal = Principal(
                tenant_id=self.ctx_a.tenant_id,
                user_id="alice",
                agent_id="agent-a",
                readable_scope_ids=(scope_id, "personal:tenant-a:alice"),
                active_scope_id=scope_id,
                mode="jwt",
            )
            formatted: list[str] = []

            class _FormattedHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    formatted.append(self.format(record))

            handler = _FormattedHandler()
            handler.setFormatter(
                _IdentityFormatter(json_format=True, fmt="%(message)s")
            )
            logger = setup_logging("server", json_format=True)
            old_handlers = list(logger.handlers)
            old_propagate = logger.propagate
            logger.handlers = [handler]
            logger.propagate = False
            try:
                with (
                    bind_tenant_context(self.ctx_a),
                    bind_identity(principal, None, None),
                ):
                    hits = wiki_search(
                        "Synthetic shared topic",
                        scope=ScopeRef(self.ctx_a.tenant_id, scope_id),
                        mode="global",
                        trace_id=trace_id,
                    )
                    compile_rules_to_wiki(
                        rules_root,
                        Path(self.ctx_a.root) / "wiki",
                        trace_id=trace_id,
                    )
            finally:
                logger.handlers = old_handlers
                logger.propagate = old_propagate
        self.assertEqual(len(hits), 1)
        rows = [json.loads(line) for line in formatted]
        self.assertGreaterEqual(len(rows), 3)
        events = {row["event"] for row in rows}
        self.assertTrue({"storage.port.call", "storage.port.budget_exceeded"} <= events)
        for row in rows:
            for field in IDENTITY_FIELDS:
                self.assertIn(field, row)
            self.assertEqual(row["tenant_id"], "tenant-a")
            self.assertEqual(row["user_id"], "alice")
            self.assertEqual(row["agent_id"], "agent-a")
            self.assertEqual(row["trace_id"], trace_id)
            self.assertNotIn("\xff", json.dumps(row, ensure_ascii=False))
