"""Enterprise DocumentStore and BlobStore tests over SQLite and in-memory S3."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import httpx
import psycopg

from agent_gateway.core.identity import IDENTITY_FIELDS
from agent_gateway.core.log_utils import _IdentityFormatter
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    WikiPage,
)
from agent_gateway.core.observability import validate_event
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.storage_ports import PortBudget
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.core.types import JsonValue
from agent_gateway.services.storage import enterprise_document
from agent_gateway.services.storage.enterprise_connection import (
    EnterpriseConnection,
    EnterpriseDb,
    enterprise_session,
)
from agent_gateway.services.storage.enterprise_document import (
    BLOB_PREFIX,
    MAX_OBJECT_BYTES,
    S3ObjectClient,
    EnterpriseBlobStore,
    EnterpriseDocumentStore,
    _document_key,
    _document_mirror_key,
)
from tests.test_p2_enterprise_ports import _sqlite_schema, cast_any

TRACE_ID = "rt_20270101_020000_a1b2c3"
DIAG = Diagnostics(trace_id=TRACE_ID, request_id="req-p2-doc")
SCOPE = tenant_public_scope_id("acme")
FOREIGN_SCOPE = tenant_public_scope_id("globex")
DSN = "postgresql://local-test@127.0.0.1:5432/synthetic"
BUCKET = "gateway-objects"
S3_ENDPOINT_URL = "http://127.0.0.1:9000"
ACCESS_KEY = "synthetic-access-key"
SECRET_KEY = "synthetic-secret-key"
BODY_MARKER = "secret-document-body-marker"


class FakeDb(EnterpriseDb):
    """Translates enterprise SQL to SQLite for deterministic unit tests."""

    def __init__(self, conn: sqlite3.Connection, tenant_id: str, scope_id: str) -> None:
        super().__init__(cast_any(conn), tenant_id, scope_id)
        self._conn = conn
        self.executed: list[str] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "set_config" in sql:
            return []
        translated = sql.replace("%s", "?").replace(" FOR UPDATE", "")
        translated = translated.replace("::jsonb", "").replace("::integer", "")
        translated = translated.replace(
            "content ->> 'id'", "json_extract(content, '$.id')"
        )
        translated = translated.replace(
            "payload ->> ?", "json_extract(payload, '$.' || ?)"
        )
        self.executed.append(translated)
        try:
            cur = self._conn.execute(translated, params)
        except sqlite3.IntegrityError as exc:
            raise psycopg.errors.UniqueViolation("duplicate key") from exc
        if cur.description is None:
            return []
        columns = [col[0] for col in cur.description]
        return [dict(zip(columns, row, strict=False)) for row in cur.fetchall()]

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        return None


class FakeS3Transport(httpx.BaseTransport):
    """In-memory S3-compatible service behind httpx transport."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.etags: dict[str, str] = {}
        self.requests: list[httpx.Request] = []
        self.put_requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        auth = request.headers.get("authorization", "")
        if not auth.startswith("AWS4-HMAC-SHA256 Credential="):
            return httpx.Response(403, request=request)
        payload_hash = hashlib.sha256(request.content).hexdigest()
        if request.headers.get("x-amz-content-sha256") != payload_hash:
            return httpx.Response(400, request=request)
        parts = request.url.path.lstrip("/").split("/", 1)
        if len(parts) != 2:
            return httpx.Response(404, request=request)
        full_key = f"{parts[0]}/{parts[1]}"
        method = request.method
        if method == "PUT":
            if request.headers.get("if-none-match") == "*" and full_key in self.objects:
                return httpx.Response(412, request=request)
            if_match = request.headers.get("if-match")
            if if_match and self.etags.get(full_key) != if_match:
                return httpx.Response(412, request=request)
            self.put_requests.append(request)
            self.objects[full_key] = request.content
            self.etags[full_key] = f'"{hashlib.md5(request.content).hexdigest()}"'
            return httpx.Response(
                200, headers={"etag": self.etags[full_key]}, request=request
            )
        if method == "GET":
            if full_key not in self.objects:
                return httpx.Response(404, request=request)
            return httpx.Response(
                200,
                content=self.objects[full_key],
                headers={"etag": self.etags.get(full_key, "")},
                request=request,
            )
        if method == "HEAD":
            if full_key not in self.objects:
                return httpx.Response(404, request=request)
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(self.objects[full_key])),
                    "etag": self.etags.get(full_key, ""),
                },
                request=request,
            )
        if method == "DELETE":
            self.objects.pop(full_key, None)
            self.etags.pop(full_key, None)
            return httpx.Response(204, request=request)
        return httpx.Response(405, request=request)

    def close(self) -> None:
        return None


class _Harness:
    def __init__(self, *, tenant_id: str = "acme", scope_id: str = SCOPE) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        sqlite_path = Path(self.tmp.name) / "enterprise.db"
        self.sqlite = sqlite3.connect(
            str(sqlite_path), isolation_level=None, check_same_thread=False
        )
        self.sqlite.row_factory = sqlite3.Row
        self.sqlite.executescript(_sqlite_schema())
        self.tenant_id = tenant_id
        self.scope_id = scope_id
        self.context = TenantContext(
            tenant_id=tenant_id, user_id="u1", root=self.tmp.name
        )
        object.__setattr__(self.context, "scope_id", scope_id)
        self.transport = FakeS3Transport()
        self.values = {
            "STORAGE_BACKEND_DRIVER": "enterprise",
            "STORAGE_PG_DSN": DSN,
            "STORAGE_BUCKET": BUCKET,
            "STORAGE_S3_ENDPOINT": S3_ENDPOINT_URL,
            "STORAGE_S3_REGION": "us-east-1",
            "STORAGE_S3_ACCESS_KEY": ACCESS_KEY,
            "STORAGE_S3_SECRET_KEY": SECRET_KEY,
        }
        self.config_patch = patch(
            "agent_gateway.services.storage.enterprise_document.config.get",
            side_effect=lambda key, default="", **_: self.values.get(key, default),
        )
        self.notes_patch = patch(
            "agent_gateway.services.storage.local_ports.notes_dir",
            side_effect=lambda ctx: (
                str(Path(ctx.root) / "notes") if ctx is not None else ""
            ),
        )
        self.scope_patch = patch(
            "agent_gateway.services.storage.local_ports.bound_scope_id",
            side_effect=lambda ctx: getattr(ctx, "scope_id", ""),
        )
        self.config_patch.start()
        self.notes_patch.start()
        self.scope_patch.start()

    def factory(self) -> FakeDb:
        self.sqlite.execute("BEGIN IMMEDIATE")
        return FakeDb(self.sqlite, self.tenant_id, self.scope_id)

    @contextmanager
    def session_factory(self) -> Iterator[EnterpriseDb]:
        with enterprise_session(
            EnterpriseConnection(driver="enterprise", pg_dsn=DSN, bucket=BUCKET),
            self.tenant_id,
            self.scope_id,
            db_factory=self.factory,
        ) as db:
            yield db

    def close(self) -> None:
        self.scope_patch.stop()
        self.notes_patch.stop()
        self.config_patch.stop()
        self.sqlite.close()
        self.tmp.cleanup()


def _access(tenant_id: str = "acme", scope_id: str = SCOPE) -> AccessPolicy:
    return AccessPolicy(
        principal=Principal(
            tenant_id=tenant_id,
            user_id="u1",
            readable_scope_ids=(scope_id,),
            agent_id="agent-1",
        ),
        scope_filter=ScopeFilter(tenant_id=tenant_id, readable_scope_ids=(scope_id,)),
        mode="personal",
        diagnostics=DIAG,
    )


def _page(
    index: int,
    *,
    version: int = 1,
    title: str = "",
    claim_text: str = "",
    scope: ScopeRef | None = None,
) -> WikiPage:
    evidence = Evidence(
        id="ev-1",
        excerpt="synthetic excerpt",
        source_ref=f"sources/doc-{index}.md",
        status="active",
        diagnostics=DIAG,
    )
    claim = Claim(
        id=f"claim-{index}",
        claim=claim_text or f"Synthetic claim {index}",
        confidence=0.9,
        source=f"sources/doc-{index}.md",
        updated="2027-01-01T00:00:00Z",
        status=ClaimStatus.ACTIVE,
        evidence=(evidence,),
        diagnostics=DIAG,
    )
    return WikiPage(
        id=f"page-{index}",
        path=f"sources/doc-{index}.md",
        title=title or f"Synthetic title {index}",
        scope=scope or ScopeRef(tenant_id="acme", scope_id=SCOPE),
        owner="u1",
        acl=("acme",),
        version=version,
        content_hash="",
        claims=(claim,),
        status="active",
        diagnostics=DIAG,
    )


def _out(result: dict[str, JsonValue]) -> dict[str, Any]:
    return dict(result)


def _large_budget(*, cursor: bool = True) -> PortBudget:
    return PortBudget(
        default_batch_size=32,
        max_batch_size=128,
        timeout_seconds=30,
        max_item_chars=8 * 1024 * 1024,
        pagination_mode="cursor" if cursor else "none",
        truncation_policy="continue" if cursor else "reject",
        trace_id=TRACE_ID,
        request_id="req-p2-doc",
    )


def _small_item_budget(*, cursor: bool = True) -> PortBudget:
    return PortBudget(
        default_batch_size=32,
        max_batch_size=128,
        timeout_seconds=30,
        max_item_chars=32768,
        pagination_mode="cursor" if cursor else "none",
        truncation_policy="continue" if cursor else "reject",
        trace_id=TRACE_ID,
        request_id="req-p2-doc",
    )


class EnterpriseDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        connection = EnterpriseConnection(
            driver="enterprise", pg_dsn=DSN, bucket=BUCKET
        )
        self.store = EnterpriseDocumentStore(
            self.harness.context,
            connection=connection,
            session_factory=self.harness.session_factory,
            transport=self.harness.transport,
        )
        self.blobs = EnterpriseBlobStore(
            self.harness.context,
            connection=connection,
            session_factory=self.harness.session_factory,
            transport=self.harness.transport,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_document_put_get_cas_duplicate_and_event_count(self) -> None:
        page = _page(1, claim_text=BODY_MARKER)
        with self.assertLogs("server", level="INFO") as logs:
            first = self.store.put(
                page, access=_access(), diagnostics=DIAG, expected_version=0
            )
        self.assertTrue(first.ok)
        self.assertEqual(first.reason_code, "")
        self.assertEqual(first.trace_id, TRACE_ID)
        self.assertEqual(first.path, page.path)
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.call"', logs.records[0].getMessage())
        puts_after_first = len(self.harness.transport.put_requests)
        self.assertEqual(puts_after_first, 1)

        fetched = self.store.get(page.path, access=_access(), diagnostics=DIAG)
        self.assertEqual(fetched.id, page.id)
        self.assertEqual(fetched.version, 1)
        self.assertIn(BODY_MARKER, fetched.claims[0].claim)
        by_id = self.store.get(page.id, access=_access(), diagnostics=DIAG)
        self.assertEqual(by_id.path, page.path)

        with self.assertLogs("server", level="INFO") as logs:
            duplicate = self.store.put(
                page, access=_access(), diagnostics=DIAG, expected_version=1
            )
        self.assertTrue(duplicate.ok)
        self.assertEqual(len(self.harness.transport.put_requests), puts_after_first)
        self.assertEqual(len(logs.records), 1)

        version_conflict = self.store.put(
            page, access=_access(), diagnostics=DIAG, expected_version=0
        )
        self.assertFalse(version_conflict.ok)
        self.assertEqual(version_conflict.reason_code, "version_conflict")
        self.assertEqual(len(self.harness.transport.put_requests), puts_after_first)
        prefix = f"{BUCKET}/{_document_key('acme', SCOPE, page.path)}"
        mirrors = [
            key for key in self.harness.transport.objects if key.startswith(prefix)
        ]
        self.assertEqual(len(mirrors), 1)
        row = self.harness.sqlite.execute(
            "SELECT content FROM gateway_documents WHERE path = ?", (page.path,)
        ).fetchone()
        digest = json.loads(row["content"])["sha256"]
        expected = (
            f"{BUCKET}/{_document_mirror_key('acme', SCOPE, page.path, 1, digest)}"
        )
        self.assertEqual(mirrors, [expected])
        self.assertIn(BODY_MARKER, self.harness.transport.objects[expected].decode())

        updated = self.store.put(
            replace(page, version=2, title="Updated"),
            access=_access(),
            diagnostics=DIAG,
            expected_version=1,
        )
        self.assertTrue(updated.ok)
        self.assertEqual(
            self.store.get(page.path, access=_access(), diagnostics=DIAG).version, 2
        )
        mirrors = [
            key for key in self.harness.transport.objects if key.startswith(prefix)
        ]
        self.assertEqual(len(mirrors), 2)
        self.assertTrue(any("/v2/" in key for key in mirrors))
        self.assertIn(BODY_MARKER, self.harness.transport.objects[mirrors[0]].decode())

    def test_document_oversize_rejects_without_object_write(self) -> None:
        self.assertEqual(MAX_OBJECT_BYTES, 5 * 1024 * 1024)
        big = "x" * (MAX_OBJECT_BYTES + 1)
        page = replace(
            _page(1),
            claims=(replace(_page(1).claims[0], claim=big),),
        )
        with (
            patch(
                "agent_gateway.services.storage.local_ports.calibrated_budget",
                return_value=_large_budget(),
            ),
            self.assertLogs("server", level="INFO") as logs,
        ):
            result = self.store.put(
                page, access=_access(), diagnostics=DIAG, expected_version=0
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason_code, "budget_exceeded")
        self.assertEqual(self.harness.transport.put_requests, [])
        self.assertEqual(
            self.harness.sqlite.execute(
                "SELECT COUNT(*) FROM gateway_documents"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            '"event": "storage.port.budget_exceeded"', logs.records[0].getMessage()
        )

    def test_document_mirror_404_does_not_affect_committed_reads(self) -> None:
        page = _page(2, claim_text=BODY_MARKER)
        self.assertTrue(self.store.put(page, access=_access(), diagnostics=DIAG).ok)
        prefix = f"{BUCKET}/{_document_key('acme', SCOPE, page.path)}"
        for key in list(self.harness.transport.objects):
            if key.startswith(prefix):
                del self.harness.transport.objects[key]
        with self.assertLogs("server", level="INFO") as logs:
            fetched = self.store.get(page.path, access=_access(), diagnostics=DIAG)
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.call"', logs.records[0].getMessage())
        self.assertIn(BODY_MARKER, fetched.claims[0].claim)
        self.assertEqual(list((Path(self.harness.tmp.name) / "wiki").rglob("*.md")), [])

        search = _out(
            self.store.search(BODY_MARKER, access=_access(), diagnostics=DIAG)
        )
        self.assertTrue(search["ok"])
        self.assertEqual(search["total"], 1)

    def test_document_scope_isolation(self) -> None:
        page = _page(3)
        foreign_access = _access("globex", FOREIGN_SCOPE)
        with self.assertLogs("server", level="INFO") as logs:
            denied = self.store.put(
                page, access=foreign_access, diagnostics=DIAG, expected_version=0
            )
        self.assertFalse(denied.ok)
        self.assertEqual(denied.reason_code, "scope_invalid")
        self.assertEqual(self.harness.transport.put_requests, [])
        self.assertEqual(len(logs.records), 1)

        self.assertTrue(self.store.put(page, access=_access(), diagnostics=DIAG).ok)
        with self.assertRaises(Exception) as caught:
            self.store.get(page.path, access=foreign_access, diagnostics=DIAG)
        self.assertEqual(getattr(caught.exception, "reason_code", ""), "scope_invalid")
        listed = _out(
            self.store.list(
                ScopeRef(tenant_id="acme", scope_id=SCOPE),
                access=foreign_access,
                diagnostics=DIAG,
            )
        )
        self.assertEqual(listed["reason_code"], "scope_invalid")
        searched = _out(
            self.store.search("Synthetic", access=foreign_access, diagnostics=DIAG)
        )
        self.assertEqual(searched["reason_code"], "scope_invalid")

        foreign_page = _page(
            4, scope=ScopeRef(tenant_id="globex", scope_id=FOREIGN_SCOPE)
        )
        wrong_scope = self.store.put(foreign_page, access=_access(), diagnostics=DIAG)
        self.assertEqual(wrong_scope.reason_code, "scope_invalid")

    def test_document_cursor_continuation_for_list_and_search(self) -> None:
        for index in range(5):
            result = self.store.put(
                _page(index, claim_text=f"Keyword marker {index}"),
                access=_access(),
                diagnostics=DIAG,
                expected_version=0,
            )
            self.assertTrue(result.ok)

        with self.assertLogs("server", level="INFO") as logs:
            first = _out(
                self.store.list(
                    ScopeRef(tenant_id="acme", scope_id=SCOPE),
                    access=_access(),
                    diagnostics=DIAG,
                    cursor="",
                    limit=2,
                )
            )
        self.assertTrue(first["ok"])
        self.assertEqual(len(first["items"]), 2)
        self.assertEqual(first["total"], 5)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["next_cursor"], "2")
        self.assertEqual(first["reason_code"], "budget_exceeded")
        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            '"event": "storage.port.budget_exceeded"', logs.records[0].getMessage()
        )

        second = _out(
            self.store.list(
                ScopeRef(tenant_id="acme", scope_id=SCOPE),
                access=_access(),
                diagnostics=DIAG,
                cursor="2",
                limit=2,
            )
        )
        self.assertEqual(
            [item["path"] for item in second["items"]],
            [
                "sources/doc-2.md",
                "sources/doc-3.md",
            ],
        )
        self.assertEqual(second["next_cursor"], "4")
        third = _out(
            self.store.list(
                ScopeRef(tenant_id="acme", scope_id=SCOPE),
                access=_access(),
                diagnostics=DIAG,
                cursor="4",
                limit=2,
            )
        )
        self.assertEqual(
            [item["path"] for item in third["items"]], ["sources/doc-4.md"]
        )
        self.assertFalse(third["truncated"])
        self.assertEqual(third["next_cursor"], "")

        found = _out(
            self.store.search(
                "Keyword marker", access=_access(), diagnostics=DIAG, limit=2
            )
        )
        self.assertEqual(found["total"], 5)
        self.assertEqual(len(found["items"]), 2)
        self.assertEqual(found["next_cursor"], "2")
        found_next = _out(
            self.store.search(
                "Keyword marker",
                access=_access(),
                diagnostics=DIAG,
                cursor="2",
                limit=2,
            )
        )
        self.assertEqual(
            [item["path"] for item in found_next["items"]],
            ["sources/doc-2.md", "sources/doc-3.md"],
        )
        over = _out(
            self.store.list(
                ScopeRef(tenant_id="acme", scope_id=SCOPE),
                access=_access(),
                diagnostics=DIAG,
                limit=999,
            )
        )
        self.assertEqual(over["reason_code"], "budget_exceeded")

    def test_events_and_logs_have_no_credentials_or_body(self) -> None:
        page = _page(9, claim_text=BODY_MARKER)
        with (
            bind_tenant_context(self.harness.context),
            self.assertLogs("server", level="INFO") as logs,
        ):
            self.store.put(page, access=_access(), diagnostics=DIAG)
        formatter = _IdentityFormatter(json_format=True, fmt="%(message)s")
        formatted = formatter.format(logs.records[0])
        payload = json.loads(formatted)
        self.assertEqual(payload["event"], "storage.port.call")
        for identity in IDENTITY_FIELDS:
            self.assertIn(identity, payload)
        self.assertEqual(validate_event("server", "storage.port.call", payload), [])
        for secret in (DSN, SECRET_KEY, ACCESS_KEY, S3_ENDPOINT_URL, BODY_MARKER):
            self.assertNotIn(secret, formatted)

    def test_document_db_rollback_does_not_expose_uncommitted_body(self) -> None:
        page = _page(6, claim_text=BODY_MARKER)
        self.assertTrue(
            self.store.put(
                page, access=_access(), diagnostics=DIAG, expected_version=0
            ).ok
        )
        puts_before = len(self.harness.transport.put_requests)

        class _FailingCommitDb(FakeDb):
            def commit(self) -> None:
                raise psycopg.OperationalError("synthetic commit failure")

        @contextmanager
        def failing_factory() -> Iterator[EnterpriseDb]:
            self.harness.sqlite.execute("BEGIN IMMEDIATE")
            self.harness.sqlite.execute("SAVEPOINT failing_put")
            db = _FailingCommitDb(
                self.harness.sqlite, self.harness.tenant_id, self.harness.scope_id
            )
            try:
                yield db
                db.commit()
            finally:
                self.harness.sqlite.execute("ROLLBACK TO SAVEPOINT failing_put")
                self.harness.sqlite.execute("RELEASE SAVEPOINT failing_put")
                self.harness.sqlite.execute("COMMIT")

        failing_store = EnterpriseDocumentStore(
            self.harness.context,
            connection=EnterpriseConnection(
                driver="enterprise", pg_dsn=DSN, bucket=BUCKET
            ),
            session_factory=failing_factory,
            transport=self.harness.transport,
        )
        uncommitted = replace(
            page,
            version=2,
            title="Uncommitted",
            claims=(replace(page.claims[0], claim="UNCOMMITTED_BODY_MARKER"),),
        )
        with self.assertLogs("server", level="INFO") as logs:
            result = failing_store.put(
                uncommitted,
                access=_access(),
                diagnostics=DIAG,
                expected_version=1,
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason_code, "invalid_request")
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.reject"', logs.records[0].getMessage())
        self.assertEqual(len(self.harness.transport.put_requests), puts_before)
        for content in self.harness.transport.objects.values():
            self.assertNotIn(b"UNCOMMITTED_BODY_MARKER", content)

        fetched = self.store.get(page.path, access=_access(), diagnostics=DIAG)
        self.assertEqual(fetched.version, 1)
        self.assertIn(BODY_MARKER, fetched.claims[0].claim)
        self.assertEqual(
            _out(
                self.store.search(
                    "UNCOMMITTED_BODY_MARKER", access=_access(), diagnostics=DIAG
                )
            )["total"],
            0,
        )

    def test_missing_s3_config_returns_capability_unsupported(self) -> None:
        del self.harness.values["STORAGE_S3_ENDPOINT"]
        with self.assertLogs("server", level="INFO") as logs:
            result = self.store.put(
                _page(5), access=_access(), diagnostics=DIAG, expected_version=0
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason_code, "capability_unsupported")
        self.assertEqual(self.harness.transport.requests, [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.reject"', logs.records[0].getMessage())

    def test_document_get_and_search_detect_sha256_mismatch(self) -> None:
        page = _page(8, claim_text=BODY_MARKER)
        self.assertTrue(self.store.put(page, access=_access(), diagnostics=DIAG).ok)
        row = self.harness.sqlite.execute(
            "SELECT content FROM gateway_documents WHERE path = ?", (page.path,)
        ).fetchone()
        content = json.loads(row["content"])
        content["body"] = "tampered-body-marker"
        self.harness.sqlite.execute(
            "UPDATE gateway_documents SET content = ? WHERE path = ?",
            (json.dumps(content), page.path),
        )
        with self.assertLogs("server", level="INFO") as logs:
            with self.assertRaises(Exception) as caught:
                self.store.get(page.path, access=_access(), diagnostics=DIAG)
        self.assertEqual(getattr(caught.exception, "reason_code", ""), "state_corrupt")
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"reason_code": "state_corrupt"', logs.records[0].getMessage())
        self.assertNotIn("tampered-body-marker", logs.records[0].getMessage())

        with self.assertLogs("server", level="INFO") as logs:
            search = _out(
                self.store.search("Synthetic", access=_access(), diagnostics=DIAG)
            )
        self.assertFalse(search["ok"])
        self.assertEqual(search["reason_code"], "state_corrupt")
        self.assertEqual(len(logs.records), 1)

    def test_document_search_reads_db_without_s3_get_requests(self) -> None:
        for index in range(3):
            self.assertTrue(
                self.store.put(
                    _page(index, claim_text=f"Body keyword {index}"),
                    access=_access(),
                    diagnostics=DIAG,
                ).ok
            )
        self.harness.transport.requests.clear()
        with self.assertLogs("server", level="INFO") as logs:
            found = _out(
                self.store.search("Body keyword 1", access=_access(), diagnostics=DIAG)
            )
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.call"', logs.records[0].getMessage())
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["items"][0]["path"], "sources/doc-1.md")
        self.assertEqual(self.harness.transport.requests, [])

        titles = _out(
            self.store.search("Synthetic title", access=_access(), diagnostics=DIAG)
        )
        self.assertEqual(titles["total"], 3)
        self.assertEqual(self.harness.transport.requests, [])

    def test_document_put_accepts_large_body_with_small_item_chars(self) -> None:
        marker = "NEEDLE_IN_LARGE_BODY"
        page = replace(
            _page(10),
            claims=(replace(_page(10).claims[0], claim="x" * 100_000 + marker),),
        )
        with (
            patch(
                "agent_gateway.services.storage.local_ports.calibrated_budget",
                return_value=_small_item_budget(),
            ),
            self.assertLogs("server", level="INFO") as logs,
        ):
            result = self.store.put(
                page, access=_access(), diagnostics=DIAG, expected_version=0
            )
        self.assertTrue(result.ok)
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.call"', logs.records[0].getMessage())
        fetched = self.store.get(page.path, access=_access(), diagnostics=DIAG)
        self.assertIn(marker, fetched.claims[0].claim)
        found = _out(self.store.search(marker, access=_access(), diagnostics=DIAG))
        self.assertEqual(found["total"], 1)


class EnterpriseBlobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _Harness()
        connection = EnterpriseConnection(
            driver="enterprise", pg_dsn=DSN, bucket=BUCKET
        )
        self.blobs = EnterpriseBlobStore(
            self.harness.context,
            connection=connection,
            session_factory=self.harness.session_factory,
            transport=self.harness.transport,
        )
        self.docs = EnterpriseDocumentStore(
            self.harness.context,
            connection=connection,
            session_factory=self.harness.session_factory,
            transport=self.harness.transport,
        )

    def tearDown(self) -> None:
        self.harness.close()

    def test_blob_put_get_duplicate_cas_and_scope(self) -> None:
        payload = b"synthetic blob payload"
        digest = hashlib.sha256(payload).hexdigest()
        key = f"{BLOB_PREFIX}{digest}"
        with self.assertLogs("server", level="INFO") as logs:
            first = _out(
                self.blobs.put(
                    payload, access=_access(), diagnostics=DIAG, expected_version=0
                )
            )
        self.assertTrue(first["ok"])
        self.assertEqual(first["digest"], digest)
        self.assertEqual(first["key"], key)
        self.assertEqual(first["size"], len(payload))
        self.assertFalse(first["duplicate"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.call"', logs.records[0].getMessage())
        self.assertEqual(len(self.harness.transport.put_requests), 1)

        duplicate = _out(
            self.blobs.put(
                payload, access=_access(), diagnostics=DIAG, expected_version=1
            )
        )
        self.assertTrue(duplicate["ok"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(self.harness.transport.put_requests), 1)

        conflict = _out(
            self.blobs.put(
                payload, access=_access(), diagnostics=DIAG, expected_version=0
            )
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason_code"], "version_conflict")
        self.assertEqual(len(self.harness.transport.put_requests), 1)

        fetched = _out(self.blobs.get(digest, access=_access(), diagnostics=DIAG))
        self.assertTrue(fetched["ok"])
        self.assertEqual(base64.b64decode(str(fetched["blob"])), payload)
        self.assertEqual(
            _out(self.blobs.get(key, access=_access(), diagnostics=DIAG))["digest"],
            digest,
        )

        foreign = _access("globex", FOREIGN_SCOPE)
        denied = _out(self.blobs.put(payload, access=foreign, diagnostics=DIAG))
        self.assertEqual(denied["reason_code"], "scope_invalid")
        denied_get = _out(self.blobs.get(digest, access=foreign, diagnostics=DIAG))
        self.assertEqual(denied_get["reason_code"], "scope_invalid")
        invalid_key = _out(self.blobs.get("../etc", access=_access(), diagnostics=DIAG))
        self.assertEqual(invalid_key["reason_code"], "invalid_request")

    def test_blob_oversize_and_object_404(self) -> None:
        oversized = b"x" * (MAX_OBJECT_BYTES + 1)
        with (
            patch(
                "agent_gateway.services.storage.local_ports.calibrated_budget",
                return_value=_large_budget(cursor=False),
            ),
            self.assertLogs("server", level="INFO") as logs,
        ):
            result = _out(self.blobs.put(oversized, access=_access(), diagnostics=DIAG))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "budget_exceeded")
        self.assertEqual(self.harness.transport.put_requests, [])
        self.assertEqual(
            self.harness.sqlite.execute(
                "SELECT COUNT(*) FROM gateway_blobs"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(len(logs.records), 1)

        payload = b"blob-to-disappear"
        digest = hashlib.sha256(payload).hexdigest()
        self.assertTrue(
            _out(self.blobs.put(payload, access=_access(), diagnostics=DIAG))["ok"]
        )
        del self.harness.transport.objects[f"{BUCKET}/{BLOB_PREFIX}{digest}"]
        with self.assertLogs("server", level="INFO") as logs:
            missing = _out(self.blobs.get(digest, access=_access(), diagnostics=DIAG))
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason_code"], "invalid_request")
        self.assertEqual(len(logs.records), 1)
        self.assertIn('"event": "storage.port.reject"', logs.records[0].getMessage())

    def test_blob_corrupt_object_and_missing_metadata(self) -> None:
        payload = b"integrity-check"
        digest = hashlib.sha256(payload).hexdigest()
        self.assertTrue(
            _out(self.blobs.put(payload, access=_access(), diagnostics=DIAG))["ok"]
        )
        self.harness.transport.objects[f"{BUCKET}/{BLOB_PREFIX}{digest}"] = b"tampered"
        corrupt = _out(self.blobs.get(digest, access=_access(), diagnostics=DIAG))
        self.assertEqual(corrupt["reason_code"], "invalid_request")
        absent = "0" * 64
        not_found = _out(self.blobs.get(absent, access=_access(), diagnostics=DIAG))
        self.assertEqual(not_found["reason_code"], "not_found")

    def test_blob_put_accepts_payload_above_item_chars_within_5mb(self) -> None:
        payload = b"z" * 100_000 + b"BLOB_NEEDLE"
        with (
            patch(
                "agent_gateway.services.storage.local_ports.calibrated_budget",
                return_value=_small_item_budget(cursor=False),
            ),
            self.assertLogs("server", level="INFO") as logs,
        ):
            result = _out(self.blobs.put(payload, access=_access(), diagnostics=DIAG))
        self.assertTrue(result["ok"])
        self.assertEqual(result["size"], len(payload))
        self.assertEqual(len(logs.records), 1)
        fetched = _out(
            self.blobs.get(str(result["digest"]), access=_access(), diagnostics=DIAG)
        )
        self.assertEqual(base64.b64decode(str(fetched["blob"])), payload)


class S3ClientTests(unittest.TestCase):
    def test_sigv4_methods_and_sanitized_error(self) -> None:
        transport = FakeS3Transport()
        client = S3ObjectClient(
            endpoint=S3_ENDPOINT_URL,
            bucket=BUCKET,
            region="us-east-1",
            access_key=ACCESS_KEY,
            secret_key=SECRET_KEY,
            transport=transport,
        )
        self.assertTrue(client.configured)
        client.put("documents/example", b"abc", content_type="text/markdown")
        put_request = transport.requests[-1]
        self.assertEqual(put_request.method, "PUT")
        self.assertEqual(put_request.url.path, f"/{BUCKET}/documents/example")
        auth = str(put_request.headers["authorization"])
        self.assertIn(f"Credential={ACCESS_KEY}/", auth)
        self.assertIn("/us-east-1/s3/aws4_request", auth)
        self.assertIn("SignedHeaders=", auth)
        self.assertEqual(
            put_request.headers["x-amz-content-sha256"],
            hashlib.sha256(b"abc").hexdigest(),
        )
        self.assertEqual(client.get("documents/example"), b"abc")
        info = client.head("documents/example")
        self.assertEqual(info.size, 3)
        self.assertTrue(info.etag)
        with self.assertRaises(enterprise_document.S3ObjectError) as conflict:
            client.put("documents/example", b"other", if_none_match="*")
        self.assertEqual(conflict.exception.status, 412)
        self.assertIn(
            "if-none-match", str(transport.requests[-1].headers["authorization"])
        )
        with self.assertRaises(enterprise_document.S3ObjectError) as stale:
            client.put("documents/example", b"other", if_match='"stale"')
        self.assertEqual(stale.exception.status, 412)
        client.put("documents/example", b"def", if_match=info.etag)
        self.assertEqual(client.get("documents/example"), b"def")
        client.delete("documents/example")
        with self.assertRaises(enterprise_document.S3ObjectError) as caught:
            client.get("documents/example")
        self.assertEqual(caught.exception.status, 404)
        self.assertNotIn(SECRET_KEY, str(caught.exception))
        self.assertIsNotNone(client._http)
        client.close()
        self.assertIsNone(client._http)

    def test_client_reuses_httpx_client_with_injected_transport(self) -> None:
        transport = FakeS3Transport()
        client = S3ObjectClient(
            endpoint=S3_ENDPOINT_URL,
            bucket=BUCKET,
            access_key=ACCESS_KEY,
            secret_key=SECRET_KEY,
            transport=transport,
        )
        client.put("documents/pool", b"abc")
        pooled = client._http
        self.assertIsNotNone(pooled)
        client.get("documents/pool")
        client.head("documents/pool")
        self.assertIs(client._http, pooled)
        client.close()
        self.assertIsNone(client._http)
        self.assertEqual(len(transport.requests), 3)


if __name__ == "__main__":
    unittest.main()
