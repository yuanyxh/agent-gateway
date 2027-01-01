"""Postgres metadata and S3-compatible object ports for documents and blobs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

import httpx

from agent_gateway.core import config
from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Diagnostics,
    DomainBoundaryError,
    WikiPage,
)
from agent_gateway.core.principal import ScopeRef
from agent_gateway.core.storage_ports import Capability
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.types import BoundaryError, JsonValue
from agent_gateway.services.storage.document import (
    SEARCH_BATCH,
    PutResult,
)
from agent_gateway.services.storage.enterprise_connection import (
    EnterpriseConnection,
    EnterpriseDb,
)
from agent_gateway.services.storage.enterprise_relational import (
    SessionFactory,
    _EnterprisePort,
    _now,
)
from agent_gateway.services.storage.local_ports import (
    CAPABILITY_UNSUPPORTED,
    INVALID_REQUEST,
    SCOPE_INVALID,
    _ok,
    port_access,
)
from agent_gateway.services.storage.wiki import (
    MAX_PAGE_CHARS,
    _parse_wiki_text,
    render_wiki_page,
)

MAX_OBJECT_BYTES = 5 * 1024 * 1024
S3_ENDPOINT_ENV = "STORAGE_S3_ENDPOINT"
S3_REGION_ENV = "STORAGE_S3_REGION"
S3_ACCESS_KEY_ENV = "STORAGE_S3_ACCESS_KEY"
S3_SECRET_KEY_ENV = "STORAGE_S3_SECRET_KEY"
S3_BUCKET = "STORAGE_BUCKET"
S3_SERVICE = "s3"
S3_TIMEOUT_S = 10.0
DEFAULT_REGION = "us-east-1"
BLOB_PREFIX = "blobs/"
DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}\Z")


class S3ObjectError(Exception):
    """Sanitized object-store failure carrying only the HTTP status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"object store status {status}")
        self.status = status


@dataclass(frozen=True)
class S3ObjectInfo:
    size: int
    etag: str


class S3ObjectClient:
    """Minimal S3-compatible client with AWS SigV4 over httpx."""

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        region: str = DEFAULT_REGION,
        access_key: str = "",
        secret_key: str = "",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.bucket = bucket
        self.region = region or DEFAULT_REGION
        self.access_key = access_key
        self.secret_key = secret_key
        self.transport = transport
        self._http: httpx.Client | None = None

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    @property
    def configured(self) -> bool:
        return bool(
            self.endpoint and self.bucket and self.access_key and self.secret_key
        )

    def _url(self, key: str) -> str:
        bucket = urllib.parse.quote(self.bucket, safe="")
        path = urllib.parse.quote(key, safe="/-_.~")
        return f"{self.endpoint}/{bucket}/{path}"

    def _headers(
        self,
        method: str,
        url: str,
        body: bytes,
        content_type: str,
        conditional: dict[str, str] | None = None,
    ) -> dict[str, str]:
        parsed = urllib.parse.urlsplit(url)
        amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        date_stamp = amz_date[:8]
        payload_hash = hashlib.sha256(body).hexdigest()
        headers = {
            "host": parsed.netloc,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type:
            headers["content-type"] = content_type
        if conditional:
            headers.update(conditional)
        canonical_headers = "".join(
            f"{name}:{value.strip()}\n" for name, value in sorted(headers.items())
        )
        signed_headers = ";".join(sorted(headers))
        canonical_request = "\n".join(
            (
                method,
                urllib.parse.quote(parsed.path or "/", safe="/-_.~"),
                parsed.query,
                canonical_headers,
                signed_headers,
                payload_hash,
            )
        )
        scope = f"{date_stamp}/{self.region}/{S3_SERVICE}/aws4_request"
        string_to_sign = "\n".join(
            (
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            )
        )
        signing_key = ("AWS4" + self.secret_key).encode("utf-8")
        for part in (date_stamp, self.region, S3_SERVICE, "aws4_request"):
            signing_key = hmac.new(
                signing_key, part.encode("utf-8"), hashlib.sha256
            ).digest()
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        headers["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return headers

    def _request(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        content_type: str = "",
        conditional: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = self._url(key)
        headers = self._headers(method, url, body, content_type, conditional)
        if self._http is None:
            self._http = httpx.Client(transport=self.transport, timeout=S3_TIMEOUT_S)
        return self._http.request(method, url, headers=headers, content=body)

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        if_match: str = "",
        if_none_match: str = "",
    ) -> None:
        conditional: dict[str, str] = {}
        if if_match:
            conditional["if-match"] = if_match
        if if_none_match:
            conditional["if-none-match"] = if_none_match
        response = self._request(
            "PUT", key, body=data, content_type=content_type, conditional=conditional
        )
        if response.status_code not in (200, 201, 204):
            raise S3ObjectError(response.status_code)

    def get(self, key: str) -> bytes:
        response = self._request("GET", key)
        if response.status_code != 200:
            raise S3ObjectError(response.status_code)
        return response.content

    def head(self, key: str) -> S3ObjectInfo:
        response = self._request("HEAD", key)
        if response.status_code != 200:
            raise S3ObjectError(response.status_code)
        size = response.headers.get("content-length", "")
        return S3ObjectInfo(
            size=int(size) if size.isdigit() else -1,
            etag=str(response.headers.get("etag") or ""),
        )

    def delete(self, key: str) -> None:
        response = self._request("DELETE", key)
        if response.status_code not in (200, 202, 204, 404):
            raise S3ObjectError(response.status_code)


def _s3_client(
    context: TenantContext | None,
    *,
    bucket: str = "",
    transport: httpx.BaseTransport | None = None,
) -> S3ObjectClient:
    ctx = context if isinstance(context, TenantContext) else None
    return S3ObjectClient(
        endpoint=str(config.get(S3_ENDPOINT_ENV, "", context=ctx) or "").strip(),
        bucket=(bucket or str(config.get(S3_BUCKET, "", context=ctx) or "").strip()),
        region=str(
            config.get(S3_REGION_ENV, DEFAULT_REGION, context=ctx) or DEFAULT_REGION
        ).strip(),
        access_key=str(config.get(S3_ACCESS_KEY_ENV, "", context=ctx) or "").strip(),
        secret_key=str(config.get(S3_SECRET_KEY_ENV, "", context=ctx) or "").strip(),
        transport=transport,
    )


def _document_key(tenant_id: str, scope_id: str, path: str) -> str:
    raw = f"{tenant_id}\0{scope_id}\0{path}".encode("utf-8")
    return f"documents/{hashlib.sha256(raw).hexdigest()}"


def _document_mirror_key(
    tenant_id: str, scope_id: str, path: str, version: int, digest: str
) -> str:
    return f"{_document_key(tenant_id, scope_id, path)}/v{version}/{digest}"


def _blob_key(key: str) -> str:
    digest = key.strip()
    if digest.startswith(BLOB_PREFIX):
        digest = digest[len(BLOB_PREFIX) :]
    if not DIGEST_PATTERN.fullmatch(digest):
        return ""
    return f"{BLOB_PREFIX}{digest}"


def _clean_path(path: str) -> str:
    stripped = path.strip().replace("\\", "/")
    parts = stripped.split("/")
    if (
        not stripped
        or stripped.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
        or "\0" in stripped
        or ":" in stripped
        or len(stripped) > 512
    ):
        return ""
    return stripped


def _document_meta(page: WikiPage, body: bytes) -> str:
    return json.dumps(
        {
            "id": page.id,
            "title": page.title,
            "sha256": hashlib.sha256(body).hexdigest(),
            "body": body.decode("utf-8"),
        },
        ensure_ascii=False,
    )


def _parse_meta(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_document(raw: Any) -> tuple[WikiPage | None, str]:
    meta = _parse_meta(raw)
    body = meta.get("body")
    digest = str(meta.get("sha256") or "")
    if (
        not isinstance(body, str)
        or not DIGEST_PATTERN.fullmatch(digest)
        or hashlib.sha256(body.encode("utf-8")).hexdigest() != digest
    ):
        return None, "state_corrupt"
    try:
        return _parse_wiki_text(body), ""
    except (BoundaryError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        return None, "state_corrupt"


class _EnterpriseObjectPort(_EnterprisePort):
    """Shared explicit S3 client injection for object-backed enterprise ports."""

    def __init__(
        self,
        context: Any = None,
        *,
        connection: EnterpriseConnection | None = None,
        session_factory: SessionFactory | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            context, connection=connection, session_factory=session_factory
        )
        self.transport = transport
        self._s3_client: S3ObjectClient | None = None

    def _client(self) -> S3ObjectClient:
        if self._s3_client is not None and self._s3_client.configured:
            return self._s3_client
        client = _s3_client(
            cast(TenantContext | None, self.context),
            bucket=self.connection.bucket,
            transport=self.transport,
        )
        if client.configured:
            self._s3_client = client
        return client

    def close(self) -> None:
        if self._s3_client is not None:
            self._s3_client.close()
            self._s3_client = None


class EnterpriseDocumentStore(_EnterpriseObjectPort):
    PORT = "DocumentStore"

    def put(
        self,
        page: WikiPage,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> PutResult:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(
            access, diagnostics, scope=page.scope, budget=budget, start=start
        ):
            return PutResult(False, SCOPE_INVALID, diagnostics.trace_id)
        path = _clean_path(page.path)
        if not path:
            self._error(diagnostics, budget, start, INVALID_REQUEST)
            return PutResult(False, INVALID_REQUEST, diagnostics.trace_id)
        rendered = render_wiki_page(page)
        body = rendered.encode("utf-8")
        if len(body) > MAX_OBJECT_BYTES or len(page.title) > MAX_PAGE_CHARS:
            self._exceeded(diagnostics, budget, start)
            return PutResult(False, ERROR_BUDGET_EXCEEDED, diagnostics.trace_id)
        client = self._client()
        if not client.configured:
            self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)
            return PutResult(False, CAPABILITY_UNSUPPORTED, diagnostics.trace_id)
        digest = hashlib.sha256(body).hexdigest()
        meta = _document_meta(page, body)
        mirror_key = _document_mirror_key(
            self.tenant_id, self.scope_id, path, page.version, digest
        )

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT version, content FROM gateway_documents "
                f"WHERE {self._scope_where()} AND path = %s FOR UPDATE",
                (*self._scope_params(), path),
            )
            current = int(rows[0]["version"]) if rows else 0
            if expected_version is not None and current != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            existing_meta = _parse_meta(rows[0]["content"]) if rows else {}
            duplicate = (
                bool(rows)
                and current == page.version
                and existing_meta.get("sha256") == digest
            )
            if not duplicate:
                updated = db.execute(
                    "INSERT INTO gateway_documents "
                    "(tenant_id, scope_id, path, content, version, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (tenant_id, scope_id, path) DO UPDATE SET "
                    "content = EXCLUDED.content, version = EXCLUDED.version, "
                    "updated_at = EXCLUDED.updated_at "
                    "WHERE gateway_documents.version = %s RETURNING version",
                    (*self._scope_params(), path, meta, page.version, _now(), current),
                )
                if not updated:
                    return self._error(diagnostics, budget, start, "version_conflict")
            return _ok(
                diagnostics,
                extra={
                    "path": path,
                    "version": page.version,
                    "duplicate": duplicate,
                    "mirror": not duplicate,
                },
            )

        result = self._run_sql(diagnostics, budget, start, operation)
        if not result.get("ok"):
            return PutResult(
                False,
                str(result.get("reason_code") or ""),
                diagnostics.trace_id,
            )
        if result.get("mirror"):
            try:
                client.put(
                    mirror_key,
                    body,
                    content_type="text/markdown",
                    if_none_match="*",
                )
            except (S3ObjectError, httpx.HTTPError):
                pass
        self._emit("storage.port.call", budget, start)
        return PutResult(True, "", diagnostics.trace_id, path)

    def get(
        self,
        page_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> WikiPage:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            raise DomainBoundaryError(
                "storage.scope",
                "scope_invalid: access denied",
                reason_code=SCOPE_INVALID,
                trace_id=diagnostics.trace_id,
                request_id=diagnostics.request_id,
            )
        client = self._client()
        if not client.configured:
            self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)
            raise DomainBoundaryError(
                "storage.object",
                "capability_unsupported: object store not configured",
                reason_code=CAPABILITY_UNSUPPORTED,
                trace_id=diagnostics.trace_id,
                request_id=diagnostics.request_id,
            )

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT path, content FROM gateway_documents "
                f"WHERE {self._scope_where()} "
                "AND (path = %s OR content::jsonb ->> 'id' = %s)",
                (*self._scope_params(), page_id, page_id),
            )
            if not rows:
                return self._error(diagnostics, budget, start, "not_found")
            page, reason = _load_document(rows[0]["content"])
            if page is None:
                return self._error(diagnostics, budget, start, reason)
            self._emit("storage.port.call", budget, start)
            return _ok(diagnostics, extra={"page": page})

        result = self._run_sql(diagnostics, budget, start, operation)
        if result.get("ok"):
            return cast(WikiPage, result["page"])
        reason = str(result.get("reason_code") or INVALID_REQUEST)
        if reason == "not_found":
            raise KeyError(page_id)
        raise DomainBoundaryError(
            "storage.object",
            f"{reason}: document object unavailable",
            reason_code=reason,
            trace_id=diagnostics.trace_id,
            request_id=diagnostics.request_id,
        )

    def list(
        self,
        scope: ScopeRef,
        *,
        cursor: str = "",
        limit: int = SEARCH_BATCH,
        access: AccessPolicy | None = None,
        diagnostics: Diagnostics | None = None,
    ) -> dict[str, JsonValue]:
        policy = access or port_access(
            cast(TenantContext | None, self.context), self.scope_id
        )
        diag = diagnostics or policy.diagnostics
        start = time.monotonic()
        budget = self._budget(diag)
        if not self._scope_ok(policy, diag, scope=scope, budget=budget, start=start):
            return self._error(diag, budget, start, SCOPE_INVALID)

        def transform(row: dict[str, Any]) -> dict[str, Any]:
            meta = _parse_meta(row.get("content"))
            return {
                "id": str(meta.get("id") or row["path"]),
                "path": row["path"],
                "title": str(meta.get("title") or row["path"]),
                "version": int(row["version"]),
            }

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            return self._query_page(
                db,
                "gateway_documents",
                "path",
                cursor=cursor,
                limit=limit,
                diagnostics=diag,
                budget=budget,
                start=start,
                transform=transform,
            )

        return self._run_sql(diag, budget, start, operation)

    def search(
        self,
        text: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        cursor: str = "",
        limit: int = SEARCH_BATCH,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        client = self._client()
        if not client.configured:
            return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT path, content, version FROM gateway_documents "
                f"WHERE {self._scope_where()} ORDER BY path LIMIT %s",
                (*self._scope_params(), budget.max_batch_size),
            )
            matches: list[dict[str, Any]] = []
            for row in rows[: budget.max_batch_size]:
                path = str(row["path"])
                page, reason = _load_document(row["content"])
                if page is None:
                    return self._error(diagnostics, budget, start, reason)
                if text in page.title or any(
                    text in claim.claim for claim in page.claims
                ):
                    matches.append(
                        {
                            "id": page.id,
                            "path": path,
                            "title": page.title,
                            "version": int(row["version"]),
                        }
                    )
            if cursor and (not cursor.isdigit() or len(cursor) > 18):
                raise ValueError("invalid cursor")
            offset = int(cursor) if cursor else 0
            size = min(limit or budget.default_batch_size, budget.max_batch_size)
            return self._page(
                matches[offset : offset + size],
                len(matches),
                cursor=cursor,
                limit=limit,
                diagnostics=diagnostics,
                budget=budget,
                start=start,
            )

        return self._run_sql(diagnostics, budget, start, operation)


class EnterpriseBlobStore(_EnterpriseObjectPort):
    PORT = "BlobStore"

    def put(
        self,
        blob: bytes,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        unsupported = self._require(Capability.SNAPSHOT, diagnostics, budget, start)
        if unsupported is not None:
            return unsupported
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        if len(blob) > MAX_OBJECT_BYTES:
            return self._exceeded(diagnostics, budget, start)
        client = self._client()
        if not client.configured:
            return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)
        digest = hashlib.sha256(blob).hexdigest()
        key = f"{BLOB_PREFIX}{digest}"
        bucket = self.connection.bucket or client.bucket

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT sha256, size_bytes FROM gateway_blobs "
                f"WHERE {self._scope_where()} AND key = %s FOR UPDATE",
                (*self._scope_params(), key),
            )
            duplicate = bool(rows)
            current_version = 1 if duplicate else 0
            if expected_version is not None and current_version != expected_version:
                return self._error(diagnostics, budget, start, "version_conflict")
            info: S3ObjectInfo | None = None
            try:
                info = client.head(key)
            except S3ObjectError as exc:
                if exc.status != 404:
                    return self._error(diagnostics, budget, start, INVALID_REQUEST)
            except httpx.HTTPError:
                return self._error(diagnostics, budget, start, INVALID_REQUEST)
            if duplicate and info is not None and info.size == len(blob):
                self._emit("storage.port.call", budget, start)
                return _ok(
                    diagnostics,
                    extra={
                        "digest": digest,
                        "key": key,
                        "size": len(blob),
                        "version": 1,
                        "duplicate": True,
                    },
                )
            try:
                if info is not None and info.etag:
                    client.put(
                        key,
                        blob,
                        content_type="application/octet-stream",
                        if_match=info.etag,
                    )
                else:
                    client.put(
                        key,
                        blob,
                        content_type="application/octet-stream",
                        if_none_match="*",
                    )
            except S3ObjectError as exc:
                reason = "version_conflict" if exc.status == 412 else INVALID_REQUEST
                return self._error(diagnostics, budget, start, reason)
            except httpx.HTTPError:
                return self._error(diagnostics, budget, start, INVALID_REQUEST)
            db.execute(
                "INSERT INTO gateway_blobs "
                "(tenant_id, scope_id, key, bucket, size_bytes, sha256, "
                "content_type, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, scope_id, key) DO UPDATE SET "
                "bucket = EXCLUDED.bucket, size_bytes = EXCLUDED.size_bytes, "
                "sha256 = EXCLUDED.sha256, content_type = EXCLUDED.content_type, "
                "updated_at = EXCLUDED.updated_at",
                (
                    *self._scope_params(),
                    key,
                    bucket,
                    len(blob),
                    digest,
                    "application/octet-stream",
                    _now(),
                ),
            )
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "digest": digest,
                    "key": key,
                    "size": len(blob),
                    "version": 1,
                    "duplicate": duplicate,
                },
            )

        return self._run_sql(diagnostics, budget, start, operation)

    def get(
        self,
        key: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> dict[str, JsonValue]:
        start = time.monotonic()
        budget = self._budget(diagnostics)
        if not self._scope_ok(access, diagnostics, budget=budget, start=start):
            return self._error(diagnostics, budget, start, SCOPE_INVALID)
        object_key = _blob_key(key)
        if not object_key:
            return self._error(diagnostics, budget, start, INVALID_REQUEST)
        client = self._client()
        if not client.configured:
            return self._error(diagnostics, budget, start, CAPABILITY_UNSUPPORTED)

        def operation(db: EnterpriseDb) -> dict[str, JsonValue]:
            rows = db.execute(
                f"SELECT key, bucket, size_bytes, sha256, content_type "
                f"FROM gateway_blobs WHERE {self._scope_where()} AND key = %s",
                (*self._scope_params(), object_key),
            )
            if not rows:
                return self._error(diagnostics, budget, start, "not_found")
            try:
                raw = client.get(object_key)
            except (S3ObjectError, httpx.HTTPError):
                return self._error(diagnostics, budget, start, INVALID_REQUEST)
            digest = hashlib.sha256(raw).hexdigest()
            if digest != rows[0]["sha256"] or len(raw) != int(rows[0]["size_bytes"]):
                return self._error(diagnostics, budget, start, INVALID_REQUEST)
            self._emit("storage.port.call", budget, start)
            return _ok(
                diagnostics,
                extra={
                    "blob": base64.b64encode(raw).decode("ascii"),
                    "encoding": "base64",
                    "size": len(raw),
                    "digest": digest,
                    "content_type": rows[0]["content_type"],
                },
            )

        return self._run_sql(diagnostics, budget, start, operation)
