"""Principal, scope reference and scope filter identity types."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from agent_gateway.core.types import JsonValue

SCOPE_MODE_PERSONAL: Literal["personal"] = "personal"
SCOPE_MODE_AUTHORIZED: Literal["authorized"] = "authorized"
SCOPE_MODE_GLOBAL: Literal["global"] = "global"
SCOPE_MODES: tuple[str, ...] = (
    SCOPE_MODE_PERSONAL,
    SCOPE_MODE_AUTHORIZED,
    SCOPE_MODE_GLOBAL,
)
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$")
_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_SCOPE_ID_CHARS = 192


class ScopeError(ValueError):
    """Rejected or missing scope identity; carries a stable error code."""

    code = "scope_invalid"
    error_code = "scope_invalid"

    def __init__(self, message: str, *, code: str = "scope_invalid") -> None:
        self.code = code
        self.error_code = code
        super().__init__(message)


def validate_scope_id(value: object) -> str:
    """Validate a scope id: no path separators, no NUL, bounded length."""
    if not isinstance(value, str):
        raise ScopeError("scope_id must be a string")
    text = value.strip()
    if not text:
        raise ScopeError("scope_id must not be empty")
    if len(text) > _MAX_SCOPE_ID_CHARS:
        raise ScopeError("scope_id is too long")
    if not _SCOPE_ID_RE.fullmatch(text):
        raise ScopeError("scope_id contains invalid characters")
    return text


def parse_scope_ids(value: object) -> tuple[str, ...]:
    """Parse a JWT scope claim: list of ids or a whitespace/comma separated string."""
    if value is None:
        return ()
    if isinstance(value, str):
        raw_items = [part for part in re.split(r"[\s,]+", value.strip()) if part]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raise ScopeError("scope claim must be a list or string")
    out: list[str] = []
    for item in raw_items:
        scope = validate_scope_id(item)
        if scope not in out:
            out.append(scope)
    return tuple(out)


def validate_tenant_id(value: object) -> str:
    if not isinstance(value, str):
        raise ScopeError("tenant_id must be a string")
    text = value.strip()
    if not text or not _TENANT_ID_RE.fullmatch(text):
        raise ScopeError("tenant_id contains invalid characters or path separators")
    return text


def _slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip()).strip("._-")
    return cleaned[:64]


def _tenant_token(tenant_id: str) -> str:
    tenant = validate_tenant_id(tenant_id)
    if _TENANT_ID_RE.fullmatch(tenant):
        return tenant
    slug = _slug(tenant) or "tenant"
    digest = hashlib.sha1(tenant.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


def _scope_belongs_to_tenant(scope_id: str, tenant_id: str) -> bool:
    tenant = validate_tenant_id(tenant_id)
    if scope_id.startswith("tenant:"):
        return scope_id == tenant_scope_id(tenant)
    if scope_id.startswith("tenant_public:"):
        return scope_id == tenant_public_scope_id(tenant)
    if scope_id.startswith("personal:"):
        rest = scope_id[len("personal:") :]
        token = _tenant_token(tenant)
        if rest.startswith(f"{token}:"):
            return True
        return tenant == "local" and ":" not in rest
    return True


def tenant_scope_id(tenant_id: str) -> str:
    return validate_scope_id(f"tenant:{_tenant_token(tenant_id)}")


def tenant_public_scope_id(tenant_id: str) -> str:
    return validate_scope_id(f"tenant_public:{_tenant_token(tenant_id)}")


def personal_scope_id(tenant_id: str, user_id: str) -> str:
    tenant = validate_tenant_id(tenant_id)
    token = _tenant_token(tenant)
    raw_user = str(user_id or "").strip()
    slug = _slug(raw_user)
    if not slug:
        digest = hashlib.sha1(f"{tenant}\x00{raw_user}".encode("utf-8")).hexdigest()[
            :12
        ]
        return validate_scope_id(f"personal:anon-{digest}")
    if slug == raw_user:
        candidate = (
            f"personal:{tenant}:{slug}" if tenant != "local" else f"personal:{slug}"
        )
    else:
        digest = hashlib.sha1(raw_user.encode("utf-8")).hexdigest()[:8]
        candidate = f"personal:{token}:{slug}-{digest}"
    return validate_scope_id(candidate)


@dataclass(frozen=True)
class Principal:
    """Verified caller identity. Scope grants come from trusted claims."""

    tenant_id: str
    user_id: str
    agent_id: str = ""
    actor_id: str = ""
    run_id: str = ""
    roles: tuple[str, ...] = ()
    readable_scope_ids: tuple[str, ...] = ()
    writable_scope_ids: tuple[str, ...] | None = None
    active_scope_id: str = ""
    issuer: str = ""
    token_id: str = ""
    mode: Literal["local", "jwt"] = "local"

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", validate_tenant_id(self.tenant_id))
        if not isinstance(self.user_id, str):
            raise ScopeError("user_id must be a string")
        user_id = self.user_id.strip()
        if self.mode == "jwt" and not user_id:
            raise ScopeError("user_id is required for jwt principals")
        object.__setattr__(self, "user_id", user_id)
        scopes: list[str] = []
        for item in self.readable_scope_ids:
            scope = validate_scope_id(item)
            if not _scope_belongs_to_tenant(scope, self.tenant_id):
                raise ScopeError("scope does not belong to tenant")
            if scope not in scopes:
                scopes.append(scope)
        if not scopes:
            raise ScopeError("principal requires readable scopes")
        object.__setattr__(self, "readable_scope_ids", tuple(scopes))
        writable: list[str] = []
        if self.writable_scope_ids is None:
            if self.mode == "local":
                raw_writable: tuple[str, ...] = tuple(scopes)
            else:
                personal = personal_scope_id(self.tenant_id, user_id)
                if personal not in scopes:
                    raise ScopeError("default writable scope is not readable")
                raw_writable = (personal,)
        else:
            raw_writable = tuple(self.writable_scope_ids)
        for item in raw_writable:
            scope = validate_scope_id(item)
            if not _scope_belongs_to_tenant(scope, self.tenant_id):
                raise ScopeError("scope does not belong to tenant")
            if scope not in scopes:
                raise ScopeError("writable scope must be readable")
            if scope not in writable:
                writable.append(scope)
        object.__setattr__(self, "writable_scope_ids", tuple(writable))
        if self.active_scope_id:
            active = validate_scope_id(self.active_scope_id)
            if active not in scopes:
                raise ScopeError("active scope must be readable")
            object.__setattr__(self, "active_scope_id", active)
        else:
            object.__setattr__(self, "active_scope_id", scopes[0])
        roles: list[str] = []
        for role in self.roles:
            text = str(role).strip()
            if text and text not in roles:
                roles.append(text)
        object.__setattr__(self, "roles", tuple(roles))

    @classmethod
    def local(cls, tenant_id: str, user_id: str, *, agent_id: str = "") -> Principal:
        scopes: list[str] = [tenant_scope_id(tenant_id)]
        if tenant_id != "local":
            scopes.append(tenant_public_scope_id(tenant_id))
        scopes.append(personal_scope_id(tenant_id, user_id))
        return cls(
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            readable_scope_ids=tuple(scopes),
            writable_scope_ids=tuple(scopes),
            active_scope_id=scopes[-1],
            mode="local",
        )

    @property
    def personal_scope(self) -> str:
        return personal_scope_id(self.tenant_id, self.user_id)

    @property
    def public_scope(self) -> str:
        return tenant_public_scope_id(self.tenant_id)

    def has_scope(self, scope_id: str) -> bool:
        return scope_id in self.readable_scope_ids

    def can_write(self, scope_id: str) -> bool:
        return scope_id in (self.writable_scope_ids or ())


@dataclass(frozen=True)
class ScopeRef:
    tenant_id: str
    scope_id: str
    user_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", validate_tenant_id(self.tenant_id))
        scope = validate_scope_id(self.scope_id)
        if not _scope_belongs_to_tenant(scope, self.tenant_id):
            raise ScopeError("scope does not belong to tenant")
        object.__setattr__(self, "scope_id", scope)
        if not isinstance(self.user_id, str):
            raise ScopeError("user_id must be a string")
        object.__setattr__(self, "user_id", self.user_id.strip())

    @classmethod
    def personal(cls, tenant_id: str, user_id: str) -> ScopeRef:
        return cls(
            tenant_id=tenant_id,
            scope_id=personal_scope_id(tenant_id, user_id),
            user_id=user_id,
        )


def _unique_scopes(values: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    for value in values:
        scope = validate_scope_id(value)
        if scope not in out:
            out.append(scope)
    return tuple(out)


@dataclass(frozen=True)
class ScopeFilter:
    """Readable and writable scope sets plus active scope for one request."""

    tenant_id: str
    readable_scope_ids: tuple[str, ...]
    active_scope_id: str = ""
    mode: Literal["personal", "authorized", "global"] = "personal"
    writable_scope_ids: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", validate_tenant_id(self.tenant_id))
        if self.mode not in SCOPE_MODES:
            raise ScopeError(f"unknown scope mode: {self.mode!r}")
        scopes = _unique_scopes(self.readable_scope_ids)
        if not scopes:
            raise ScopeError("scope filter requires at least one readable scope")
        for scope in scopes:
            if not _scope_belongs_to_tenant(scope, self.tenant_id):
                raise ScopeError("scope does not belong to tenant")
        object.__setattr__(self, "readable_scope_ids", scopes)
        if self.writable_scope_ids is None:
            writable = scopes
        else:
            writable = _unique_scopes(self.writable_scope_ids)
        for scope in writable:
            if scope not in scopes:
                raise ScopeError("writable scope must be readable")
        object.__setattr__(self, "writable_scope_ids", writable)
        if self.active_scope_id:
            active = validate_scope_id(self.active_scope_id)
            if active not in scopes:
                raise ScopeError("active scope must be readable")
            object.__setattr__(self, "active_scope_id", active)
        else:
            object.__setattr__(self, "active_scope_id", scopes[0])

    def contains(self, scope_id: str | None) -> bool:
        if not scope_id:
            return False
        return scope_id in self.readable_scope_ids

    def can_read(self, scope_id: str | None) -> bool:
        return self.contains(scope_id)

    def can_write(self, scope_id: str | None) -> bool:
        if not scope_id:
            return False
        return scope_id in (self.writable_scope_ids or ())

    @property
    def scope_ids(self) -> tuple[str, ...]:
        return self.readable_scope_ids

    def to_qdrant_filter(self, field_name: str = "scope_id") -> dict[str, JsonValue]:
        return {
            "must": [
                {
                    "key": field_name,
                    "match": {"any": list(self.readable_scope_ids)},
                }
            ]
        }
