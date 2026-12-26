"""Tenant identity envelope, root validation and resolver extension points."""

from __future__ import annotations

import contextvars
import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from agent_gateway.core import paths
from agent_gateway.core.conventions import GATEWAY_HOME_ENV
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeRef,
    validate_tenant_id as _validate_principal_tenant_id,
)

LOCAL_TENANT_ID = "local"
TENANT_INVALID = "tenant_invalid"

_CURRENT_CONTEXT: contextvars.ContextVar[TenantContext | None] = contextvars.ContextVar(
    "agent_gateway_tenant_context", default=None
)


def current_tenant_context() -> TenantContext | None:
    """Return the tenant context bound to the current execution context, if any."""
    return _CURRENT_CONTEXT.get()


def require_tenant_context() -> TenantContext:
    context = current_tenant_context()
    if context is None:
        raise TenantError("tenant context is not bound")
    return context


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
    """Use the same strict tenant-id rule as Principal and scope ids."""
    try:
        return _validate_principal_tenant_id(tenant_id)
    except ScopeError as exc:
        raise _tenant_invalid(str(exc)) from exc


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
    canonical_left = os.path.realpath(left)
    canonical_right = os.path.realpath(right)
    try:
        common = os.path.commonpath([canonical_left, canonical_right])
    except ValueError:
        return False
    return common == canonical_left or common == canonical_right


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
    principal: Principal | None = None
    scope: ScopeRef | None = None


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

    def base_context(
        self, tenant_id: str | None = None, root: str | None = None
    ) -> TenantContext:
        local = self.local_context()
        if tenant_id not in (None, "", local.tenant_id):
            raise _tenant_invalid("unknown tenant for local resolver")
        if root not in (None, ""):
            requested_root = validate_tenant_root(root)
            if requested_root != local.root:
                raise _tenant_invalid("tenant root does not match local tenant")
        return TenantContext(local.tenant_id, local.user_id, local.root)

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

    def base_context(
        self, tenant_id: str | None = None, root: str | None = None
    ) -> TenantContext:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise _tenant_invalid("tenant_id is required")
        context = self._contexts.get(tenant_id.strip())
        if context is None:
            raise _tenant_invalid("unknown tenant")
        if root not in (None, ""):
            if validate_tenant_root(root) != context.root:
                raise _tenant_invalid("tenant root does not match tenant")
        return context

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


class MembershipResolver(StaticTenantResolver):
    """Tenant resolver allowing declared members within a tenant."""

    def _members(self, context: TenantContext) -> tuple[str, ...]:
        from agent_gateway.core import config as gateway_config

        raw = gateway_config.raw("server.auth.members", {}, context=context)
        if raw is None:
            return ()
        if isinstance(raw, str):
            return tuple(part.strip() for part in raw.split(",") if part.strip())
        if isinstance(raw, list):
            result: list[str] = []
            for part in raw:
                if not isinstance(part, str):
                    raise _tenant_invalid("server.auth.members entries must be strings")
                text = part.strip()
                if text:
                    result.append(text)
            return tuple(result)
        if isinstance(raw, dict):
            value = raw.get(context.tenant_id, raw.get("*", []))
            if value is None:
                return ()
            if isinstance(value, str):
                return tuple(part.strip() for part in value.split(",") if part.strip())
            if isinstance(value, list):
                result = []
                for part in value:
                    if not isinstance(part, str):
                        raise _tenant_invalid(
                            "server.auth.members entries must be strings"
                        )
                    text = part.strip()
                    if text:
                        result.append(text)
                return tuple(result)
            raise _tenant_invalid("server.auth.members entries must be strings")
        raise _tenant_invalid("server.auth.members must be a list, string or object")

    def _check_member(
        self,
        context: TenantContext,
        user_id: str,
        *,
        require_configured: bool = False,
    ) -> None:
        members = self._members(context)
        if not members:
            if require_configured:
                raise _tenant_invalid("tenant members are not configured")
            return
        if user_id not in members and "*" not in members:
            raise _tenant_invalid("user is not a member of tenant")

    def validate_principal(self, context: TenantContext, principal: Any) -> None:
        if principal.tenant_id != context.tenant_id:
            raise _tenant_invalid("principal tenant mismatch")
        user_id = str(getattr(principal, "user_id", "") or "").strip()
        if not user_id:
            raise _tenant_invalid("user_id is required")
        is_jwt = str(getattr(principal, "mode", "") or "") == "jwt"
        self._check_member(context, user_id, require_configured=is_jwt)

    def resolve(self, request: RequestContext) -> TenantContext:
        if not isinstance(request.tenant_id, str) or not request.tenant_id.strip():
            raise _tenant_invalid("tenant_id is required")
        context = self._contexts.get(request.tenant_id.strip())
        if context is None:
            raise _tenant_invalid("unknown tenant")
        user_id = request.user_id
        if not isinstance(user_id, str) or not user_id.strip():
            raise _tenant_invalid("user_id is required")
        user_id = user_id.strip()
        if request.root not in (None, ""):
            if validate_tenant_root(request.root) != context.root:
                raise _tenant_invalid("tenant root does not match tenant")
        self._check_member(context, user_id)
        principal = request.principal
        if principal is not None:
            if principal.tenant_id != context.tenant_id:
                raise _tenant_invalid("principal tenant mismatch")
            if principal.user_id != user_id:
                raise _tenant_invalid("principal user mismatch")
        scope = request.scope
        if scope is not None:
            if scope.tenant_id != context.tenant_id:
                raise _tenant_invalid("scope tenant mismatch")
            if (
                scope.scope_id not in principal.readable_scope_ids
                if principal
                else False
            ):
                raise _tenant_invalid("scope is not readable")
        return TenantContext(
            tenant_id=context.tenant_id, user_id=user_id, root=context.root
        )


def tenant_from_env() -> TenantContext:
    """Build the tenant context for a single-tenant worker process from env."""
    tenant_id = (os.environ.get("GATEWAY_TENANT_ID") or LOCAL_TENANT_ID).strip()
    if tenant_id == LOCAL_TENANT_ID:
        return TenantContext.default_local()
    root = (os.environ.get("GATEWAY_TENANT_ROOT") or "").strip()
    if not root:
        raise TenantError("GATEWAY_TENANT_ROOT is required for named tenants")
    user_id = (os.environ.get("GATEWAY_USER_ID") or "").strip()
    if not user_id:
        raise TenantError("GATEWAY_USER_ID is required for named tenants")
    return TenantContext(tenant_id=tenant_id, user_id=user_id, root=root)


def validate_tenant_table(contexts: Iterable[TenantContext]) -> list[TenantContext]:
    """Reject duplicate tenant ids and overlapping tenant roots."""
    selected = list(contexts)
    seen: dict[str, TenantContext] = {}
    for context in selected:
        if context.tenant_id in seen:
            raise _tenant_invalid("duplicate tenant_id")
        seen[context.tenant_id] = context
    for index, left in enumerate(selected):
        for right in selected[index + 1 :]:
            if _roots_overlap(left.root, right.root):
                raise _tenant_invalid("tenant roots must not overlap")
    return selected


def load_tenant_contexts_strict() -> list[TenantContext]:
    """Strict multi-tenant table used by every role at startup."""
    return validate_tenant_table(tenant_contexts_from_env())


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
