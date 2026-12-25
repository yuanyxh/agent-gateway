"""Tenant identity envelope, root validation and resolver extension points."""

from __future__ import annotations

import contextvars
import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from agent_gateway.core import paths
from agent_gateway.core.conventions import GATEWAY_HOME_ENV

LOCAL_TENANT_ID = "local"
TENANT_INVALID = "tenant_invalid"

_CURRENT_CONTEXT: contextvars.ContextVar[TenantContext | None] = contextvars.ContextVar(
    "agent_gateway_tenant_context", default=None
)


def current_tenant_context() -> TenantContext | None:
    """Return the tenant context bound to the current execution context, if any."""
    return _CURRENT_CONTEXT.get()


@contextmanager
def bind_tenant_context(context: TenantContext) -> Iterator[TenantContext]:
    """Bind `context` for code that reads tenant scope implicitly in the current task."""
    token = _CURRENT_CONTEXT.set(context)
    try:
        yield context
    finally:
        _CURRENT_CONTEXT.reset(token)


def resolve_context(context: TenantContext | None) -> TenantContext | None:
    """Prefer an explicit context; otherwise fall back to the bound context, if any."""
    return context if context is not None else _CURRENT_CONTEXT.get()


class TenantError(ValueError):
    """Rejected or missing tenant identity; carries the stable error code."""

    code = TENANT_INVALID
    error_code = TENANT_INVALID

    def __init__(self, message: str, *, code: str = TENANT_INVALID) -> None:
        self.code = code
        self.error_code = code
        super().__init__(message)


def _tenant_invalid(message: str) -> TenantError:
    return TenantError(message)


def validate_tenant_id(tenant_id: object) -> str:
    if not isinstance(tenant_id, str):
        raise _tenant_invalid("tenant_id must be a string")
    value = tenant_id.strip()
    if not value:
        raise _tenant_invalid("tenant_id must not be empty")
    if value in {".", ".."} or any(sep in value for sep in ("/", "\\", "\x00")):
        raise _tenant_invalid("tenant_id must not contain path separators")
    return value


def validate_tenant_root(root: object) -> str:
    """Return the normalized absolute tenant root; reject files, '..' and escapes."""
    if not isinstance(root, str) or not root.strip():
        raise _tenant_invalid("tenant root must not be empty")
    raw = root.strip()
    if "\x00" in raw:
        raise _tenant_invalid("tenant root contains NUL")
    expanded = os.path.expanduser(raw)
    parts = expanded.replace("\\", "/").split("/")
    if ".." in parts:
        raise _tenant_invalid("tenant root must not contain '..'")
    if not os.path.isabs(expanded):
        raise _tenant_invalid("tenant root must be an absolute path")
    normalized = os.path.abspath(os.path.normpath(expanded))
    if normalized == os.path.sep:
        raise _tenant_invalid("tenant root must not be the filesystem root")
    if os.path.isfile(normalized):
        raise _tenant_invalid("tenant root must be a directory")
    return normalized


def ensure_within_root(root: str, path: str) -> str:
    """Resolve `path` under `root` and reject any escape across the tenant boundary."""
    base = validate_tenant_root(root)
    candidate = path if os.path.isabs(path) else os.path.join(base, path)
    parts = candidate.replace("\\", "/").split("/")
    if ".." in parts:
        raise _tenant_invalid("path must not contain '..'")
    normalized = os.path.abspath(os.path.normpath(candidate))
    try:
        common = os.path.commonpath([base, normalized])
    except ValueError as exc:
        raise _tenant_invalid("path escapes tenant root") from exc
    if common != base:
        raise _tenant_invalid("path escapes tenant root")
    return normalized


def _roots_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    left_prefix = left.rstrip(os.path.sep) + os.path.sep
    right_prefix = right.rstrip(os.path.sep) + os.path.sep
    return left.startswith(right_prefix) or right.startswith(left_prefix)


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    user_id: str
    root: str

    def __post_init__(self) -> None:
        tenant_id = validate_tenant_id(self.tenant_id)
        if not isinstance(self.user_id, str):
            raise _tenant_invalid("user_id must be a string")
        root = validate_tenant_root(self.root)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "user_id", self.user_id.strip())
        object.__setattr__(self, "root", root)

    @classmethod
    def default_local(cls) -> TenantContext:
        """Resolve the local tenant from env/root at call time; import has no side effect."""
        raw_home = (os.environ.get(GATEWAY_HOME_ENV) or "").strip()
        root = raw_home or str(paths.gateway_home())
        user_id = os.environ.get("GATEWAY_USER_ID") or ""
        return cls(
            tenant_id=LOCAL_TENANT_ID,
            user_id=user_id,
            root=root,
        )

    def path(self, *parts: str) -> str:
        """Join tenant-relative parts and reject any escape outside this root."""
        candidate = os.path.join(self.root, *parts)
        return ensure_within_root(self.root, candidate)


@dataclass(frozen=True)
class RequestContext:
    """Transport-level request envelope consumed by tenant resolvers."""

    tenant_id: str | None = None
    user_id: str | None = None
    root: str | None = None
    request_id: str = ""
    trace_id: str = ""


@runtime_checkable
class TenantResolver(Protocol):
    def resolve(self, request: RequestContext) -> TenantContext: ...


class LocalTenantResolver:
    """Explicit composition-root resolver that maps only the local tenant."""

    def __init__(self, local: TenantContext | None = None) -> None:
        if local is not None and local.tenant_id != LOCAL_TENANT_ID:
            raise _tenant_invalid("local resolver requires the local tenant id")
        self._local = local

    def local_context(self) -> TenantContext:
        return self._local if self._local is not None else TenantContext.default_local()

    def resolve(self, request: RequestContext) -> TenantContext:
        local = self.local_context()
        if request.tenant_id not in (None, "", local.tenant_id):
            raise _tenant_invalid("unknown tenant for local resolver")
        if request.root not in (None, ""):
            requested_root = validate_tenant_root(request.root)
            if requested_root != local.root:
                raise _tenant_invalid("tenant root does not match local tenant")
        if request.user_id not in (None, "", local.user_id):
            raise _tenant_invalid("user_id does not match local tenant")
        return TenantContext(local.tenant_id, local.user_id, local.root)


class StaticTenantResolver:
    """Fixed tenant table for tests and externally provisioned deployments."""

    def __init__(
        self, contexts: Mapping[str, TenantContext] | Iterable[TenantContext]
    ) -> None:
        if isinstance(contexts, Mapping):
            items = list(contexts.items())
            resolved: dict[str, TenantContext] = {}
            for key, context in items:
                if key != context.tenant_id:
                    raise _tenant_invalid("tenant map key mismatch")
                resolved[key] = context
        else:
            resolved = {}
            for context in contexts:
                if context.tenant_id in resolved:
                    raise _tenant_invalid("duplicate tenant_id")
                resolved[context.tenant_id] = context
        if not resolved:
            raise _tenant_invalid("tenant table must not be empty")
        contexts_list = list(resolved.values())
        for index, left in enumerate(contexts_list):
            for right in contexts_list[index + 1 :]:
                if _roots_overlap(left.root, right.root):
                    raise _tenant_invalid("tenant roots must not overlap")
        self._contexts: dict[str, TenantContext] = resolved

    @property
    def contexts(self) -> tuple[TenantContext, ...]:
        return tuple(self._contexts.values())

    def resolve(self, request: RequestContext) -> TenantContext:
        tenant_id = request.tenant_id
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise _tenant_invalid("tenant_id is required")
        context = self._contexts.get(tenant_id.strip())
        if context is None:
            raise _tenant_invalid("unknown tenant")
        if request.root not in (None, ""):
            requested_root = validate_tenant_root(request.root)
            if requested_root != context.root:
                raise _tenant_invalid("tenant root does not match tenant")
        if request.user_id is not None and request.user_id.strip() != context.user_id:
            raise _tenant_invalid("user_id does not match tenant")
        return context


def tenant_from_env() -> TenantContext:
    """Build the tenant context for a single-tenant worker process from env."""
    tenant_id = (os.environ.get("GATEWAY_TENANT_ID") or LOCAL_TENANT_ID).strip()
    if tenant_id == LOCAL_TENANT_ID:
        return TenantContext.default_local()
    root = (os.environ.get("GATEWAY_TENANT_ROOT") or "").strip()
    if not root:
        raise TenantError("GATEWAY_TENANT_ROOT is required for named tenants")
    user_id = os.environ.get("GATEWAY_USER_ID") or tenant_id
    return TenantContext(tenant_id=tenant_id, user_id=user_id, root=root)


def tenant_contexts_from_env() -> list[TenantContext]:
    """Explicit tenant table from GATEWAY_TENANTS, or a single named tenant env."""
    import json

    raw = (os.environ.get("GATEWAY_TENANTS") or "").strip()
    if raw:
        data = json.loads(raw)
        if not isinstance(data, list):
            raise TenantError("GATEWAY_TENANTS must be a JSON array")
        contexts: list[TenantContext] = []
        for item in data:
            if not isinstance(item, dict):
                raise TenantError("tenant entry must be an object")
            contexts.append(
                TenantContext(
                    tenant_id=str(item.get("tenant_id") or item.get("tenantId") or ""),
                    user_id=str(item.get("user_id") or item.get("userId") or ""),
                    root=str(item.get("root") or ""),
                )
            )
        return contexts
    tenant_id = (os.environ.get("GATEWAY_TENANT_ID") or "").strip()
    if tenant_id and tenant_id != LOCAL_TENANT_ID:
        return [tenant_from_env()]
    return []
