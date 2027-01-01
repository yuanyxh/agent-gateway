"""Local DocumentStore adapter over tenant-scoped wiki Markdown files."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED, new_trace_id
from agent_gateway.core.platform import PlatformLockBusy, file_lock
from agent_gateway.core.memory_domain import (
    AccessPolicy,
    Diagnostics,
    DomainBoundaryError,
    WikiPage,
)
from agent_gateway.core.principal import (
    Principal,
    ScopeFilter,
    ScopeRef,
    tenant_public_scope_id,
)
from agent_gateway.core.scope import bound_scope_id
from agent_gateway.core.tenant import LOCAL_TENANT_ID, current_tenant_context
from agent_gateway.core.types import BoundaryError, JsonValue
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event
from agent_gateway.services.storage.wiki import (
    MAX_PAGE_BYTES,
    MAX_PAGE_CHARS,
    ensure_wiki_dirs,
    parse_wiki_page,
    quarantine_corrupt_page,
    render_wiki_page,
    require_inside,
    wiki_root,
)

SEARCH_BATCH = 32
SCOPE_INVALID = "scope_invalid"
DOCUMENT_STORE_LOCK = ".document-store.lock"
PORT_EVENTS = (
    "storage.port.call",
    "storage.port.reject",
    "storage.port.budget_exceeded",
)


@dataclass(frozen=True)
class PutResult:
    ok: bool
    reason_code: str = ""
    trace_id: str = ""
    path: str = ""


class LocalDocumentStore:
    def __init__(self, context: Any = None) -> None:
        self.context = context
        self.root = wiki_root(context)
        ensure_wiki_dirs(self.root)

    def _budget(self, diagnostics: Diagnostics) -> Any:
        return calibrated_budget(
            "DocumentStore",
            trace_id=diagnostics.trace_id,
            request_id=diagnostics.request_id,
        )

    def _emit(
        self, kind: str, diagnostics: Diagnostics, elapsed_ms: int, reason: str = ""
    ) -> None:
        emit_port_event(
            kind, self._budget(diagnostics), elapsed_ms, reason_code=reason or None
        )

    def _emit_budget(self, diagnostics: Diagnostics, elapsed_ms: int = 0) -> None:
        for kind in PORT_EVENTS:
            self._emit(kind, diagnostics, elapsed_ms, ERROR_BUDGET_EXCEEDED)

    def _checked_root(self) -> Path:
        current = wiki_root(self.context)
        if current != self.root:
            raise BoundaryError("storage.scope", "scope_invalid: wiki root changed")
        return require_inside(self.root, current)

    def _check_path(self, path: Path) -> Path:
        return require_inside(self._checked_root(), path)

    def _scope_ok(self, scope: ScopeRef, access: AccessPolicy) -> bool:
        ctx = self.context if self.context is not None else current_tenant_context()
        expected_tenant = (
            getattr(ctx, "tenant_id", LOCAL_TENANT_ID)
            if ctx is not None
            else LOCAL_TENANT_ID
        )
        bound = bound_scope_id(self.context)
        return (
            scope.tenant_id == expected_tenant
            and access.principal.tenant_id == expected_tenant
            and access.scope_filter.tenant_id == expected_tenant
            and scope.scope_id in access.scope_filter.readable_scope_ids
            and (not bound or scope.scope_id == bound)
        )

    def _reject(self, diagnostics: Diagnostics, message: str) -> DomainBoundaryError:
        self._emit("storage.port.reject", diagnostics, 0, SCOPE_INVALID)
        return DomainBoundaryError(
            "storage.scope",
            f"{SCOPE_INVALID}: {message}",
            reason_code=SCOPE_INVALID,
            trace_id=diagnostics.trace_id,
            request_id=diagnostics.request_id,
        )

    def _pages(self) -> list[WikiPage]:
        root = self._checked_root()
        pages: list[WikiPage] = []
        for path in sorted(root.rglob("*.md")):
            if not path.is_file():
                continue
            self._check_path(path)
            try:
                pages.append(parse_wiki_page(path))
            except (
                BoundaryError,
                OSError,
                UnicodeDecodeError,
                ValueError,
                TypeError,
                KeyError,
            ):
                continue
        return pages

    def put(
        self,
        page: WikiPage,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
        expected_version: int | None = None,
    ) -> PutResult:
        start = time.monotonic()
        if not self._scope_ok(page.scope, access):
            self._emit("storage.port.reject", diagnostics, 0, SCOPE_INVALID)
            return PutResult(False, SCOPE_INVALID, diagnostics.trace_id)
        rendered = render_wiki_page(page)
        budget = self._budget(diagnostics)
        if (
            len(page.title) > MAX_PAGE_CHARS
            or len(rendered) > MAX_PAGE_CHARS
            or len(rendered) > budget.max_item_chars
            or len(rendered.encode("utf-8")) > MAX_PAGE_BYTES
        ):
            self._emit(
                "storage.port.budget_exceeded", diagnostics, 0, ERROR_BUDGET_EXCEEDED
            )
            return PutResult(False, ERROR_BUDGET_EXCEEDED, diagnostics.trace_id)
        try:
            target = self._check_path(self._checked_root() / page.path)
        except BoundaryError:
            self._emit("storage.port.reject", diagnostics, 0, SCOPE_INVALID)
            return PutResult(False, SCOPE_INVALID, diagnostics.trace_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with file_lock(
                self._checked_root() / DOCUMENT_STORE_LOCK,
                timeout=budget.timeout_seconds,
            ):
                current_version = 0
                if target.is_file():
                    try:
                        current_version = parse_wiki_page(target).version
                    except (
                        BoundaryError,
                        UnicodeDecodeError,
                        KeyError,
                        ValueError,
                        TypeError,
                    ):
                        quarantine_corrupt_page(target)
                if expected_version is not None and current_version != expected_version:
                    self._emit(
                        "storage.port.reject", diagnostics, 0, "version_conflict"
                    )
                    return PutResult(False, "version_conflict", diagnostics.trace_id)
                tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
                tmp.write_text(rendered, encoding="utf-8")
                os.replace(tmp, target)
        except PlatformLockBusy:
            self._emit("storage.port.reject", diagnostics, 0, "lock_busy")
            return PutResult(False, "lock_busy", diagnostics.trace_id)
        self._emit(
            "storage.port.call", diagnostics, int((time.monotonic() - start) * 1000)
        )
        return PutResult(True, "", "", str(target))

    def get(
        self,
        page_id: str,
        *,
        access: AccessPolicy,
        diagnostics: Diagnostics,
    ) -> WikiPage:
        for page in self._pages():
            if page.id != page_id:
                continue
            if not self._scope_ok(page.scope, access):
                raise self._reject(diagnostics, "page belongs to another scope")
            self._emit("storage.port.call", diagnostics, 0)
            return page
        for path in sorted(self._checked_root().rglob("*.md")):
            if not path.is_file():
                continue
            self._check_path(path)
            try:
                parse_wiki_page(path)
            except (
                BoundaryError,
                OSError,
                UnicodeDecodeError,
                ValueError,
                TypeError,
                KeyError,
            ):
                raise BoundaryError(
                    "storage.wiki.frontmatter", "corrupt page present"
                ) from None
        raise KeyError(page_id)

    def list(
        self,
        scope: ScopeRef,
        *,
        cursor: str = "",
        limit: int = SEARCH_BATCH,
        access: AccessPolicy | None = None,
        diagnostics: Diagnostics | None = None,
    ) -> dict[str, JsonValue]:
        access = access or self._context_access()
        diag = diagnostics or access.diagnostics
        budget = self._budget(diag)
        if access is None or not self._scope_ok(scope, access):
            raise self._reject(diag, "scope mismatch")
        if limit < 0 or limit > budget.max_batch_size:
            self._emit_budget(diag)
            return cast(
                dict[str, JsonValue],
                {
                    "reason_code": ERROR_BUDGET_EXCEEDED,
                    "trace_id": diag.trace_id,
                    "request_id": diag.request_id,
                    "total": 0,
                    "items": [],
                    "next_cursor": cursor,
                    "truncated": True,
                },
            )
        offset = int(cursor) if cursor.isdigit() else 0
        visible = [
            {"id": page.id, "path": page.path, "title": page.title}
            for page in self._pages()
            if page.scope.tenant_id == scope.tenant_id
            and page.scope.scope_id == scope.scope_id
        ]
        self._emit("storage.port.call", diag, 0)
        return cast(
            dict[str, JsonValue],
            {
                "total": len(visible),
                "items": visible[offset : offset + limit],
                "next_cursor": str(offset + limit)
                if len(visible) > offset + limit
                else "",
                "truncated": len(visible) > offset + limit,
            },
        )

    def _context_access(self) -> AccessPolicy:
        ctx = self.context if self.context is not None else current_tenant_context()
        tenant = getattr(ctx, "tenant_id", LOCAL_TENANT_ID) or LOCAL_TENANT_ID
        scope_id = bound_scope_id(self.context) or tenant_public_scope_id(tenant)
        diag = Diagnostics(
            trace_id=new_trace_id(),
            request_id="req-document",
            reason_code="",
            negotiation=(),
        )
        return AccessPolicy(
            principal=Principal(
                tenant_id=tenant, user_id="", readable_scope_ids=(scope_id,)
            ),
            scope_filter=ScopeFilter(tenant_id=tenant, readable_scope_ids=(scope_id,)),
            mode="personal",
            diagnostics=diag,
        )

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
        if limit < 0 or limit > budget.max_batch_size:
            self._emit_budget(diagnostics)
            return cast(
                dict[str, JsonValue],
                {
                    "reason_code": ERROR_BUDGET_EXCEEDED,
                    "trace_id": diagnostics.trace_id,
                    "request_id": diagnostics.request_id,
                    "total": 0,
                    "items": [],
                    "next_cursor": cursor,
                    "truncated": True,
                },
            )
        offset = int(cursor) if cursor.isdigit() else 0
        matches: list[dict[str, Any]] = []
        for page in self._pages():
            if not self._scope_ok(page.scope, access):
                raise self._reject(diagnostics, "page belongs to another scope")
            if text in page.title or any(text in claim.claim for claim in page.claims):
                matches.append({"id": page.id, "path": page.path, "title": page.title})
        self._emit(
            "storage.port.call", diagnostics, int((time.monotonic() - start) * 1000)
        )
        return cast(
            dict[str, JsonValue],
            {
                "total": len(matches),
                "items": matches[offset : offset + limit],
                "next_cursor": str(offset + limit)
                if len(matches) > offset + limit
                else "",
                "truncated": len(matches) > offset + limit,
            },
        )
