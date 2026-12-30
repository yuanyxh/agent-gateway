"""Request authentication: local loopback mode or JWT verification via JWKS."""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from urllib.parse import urlsplit

import httpx
import jwt

from agent_gateway.core import config as gateway_config
from agent_gateway.core.conventions import (
    ERROR_INVALID_TOKEN,
    ERROR_UNAUTHORIZED,
    format_utc_timestamp,
)
from agent_gateway.core.llm_contract import (
    INTERNAL_TOKEN_ENV,
    INTERNAL_TOKEN_HEADER,
)
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    parse_scope_ids,
    personal_scope_id,
)
from agent_gateway.core.tenant import TenantContext, TenantError

logger = logging.getLogger("server")
_AUTH_DENIED_COUNTS: dict[tuple[str, str], int] = {}
_CACHE_LOCK = threading.Lock()
_MAX_JWKS_BYTES = 1_048_576


def _emit(event: Event, **fields: object) -> None:
    payload: dict[str, object] = {
        "ts": format_utc_timestamp(),
        "role": "gateway-edge",
        "event": str(event),
        "msg": str(event),
    }
    payload.update(fields)
    logger.info(json.dumps(payload, ensure_ascii=False))


def _denied(reason: str, tenant_id: str = "") -> None:
    key = (tenant_id or "local", reason)
    with _CACHE_LOCK:
        _AUTH_DENIED_COUNTS[key] = _AUTH_DENIED_COUNTS.get(key, 0) + 1
    fields: dict[str, object] = {"reason": reason}
    if tenant_id:
        fields["tenant_id"] = tenant_id
    _emit(Event.AUTH_DENIED, **fields)


def auth_denied_counts(tenant_id: str | None = None) -> dict[str, int]:
    with _CACHE_LOCK:
        snapshot = dict(_AUTH_DENIED_COUNTS)
    if tenant_id is not None:
        return {
            reason: count
            for (owner, reason), count in snapshot.items()
            if owner == tenant_id
        }
    totals: dict[str, int] = {}
    for (_owner, reason), count in snapshot.items():
        totals[reason] = totals.get(reason, 0) + count
    return totals


def jwks_age_seconds(tenant_id: str | None = None) -> dict[str, float]:
    with _CACHE_LOCK:
        caches = list(_CACHES.values())
    ages: dict[str, float] = {}
    for cache in caches:
        if tenant_id is not None and cache.tenant_id != tenant_id:
            continue
        age = cache.age_seconds()
        if age is not None:
            ages[cache.source] = age
    return ages


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})
ALLOWED_JWT_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "ES256",
        "ES384",
        "ES512",
        "PS256",
        "PS384",
        "PS512",
    }
)


class AuthError(Exception):
    """Rejected request identity; carries a registry error code."""

    code = ERROR_INVALID_TOKEN
    error_code = ERROR_INVALID_TOKEN

    def __init__(self, message: str = "", *, code: str = ERROR_INVALID_TOKEN) -> None:
        self.code = code
        self.error_code = code
        super().__init__(message or code)


class AuthConfigError(AuthError):
    """Invalid or incomplete auth configuration."""

    code = ERROR_UNAUTHORIZED
    error_code = ERROR_UNAUTHORIZED

    def __init__(self, message: str, *, code: str = ERROR_UNAUTHORIZED) -> None:
        super().__init__(message, code=code)


@dataclass(frozen=True)
class AuthConfig:
    mode: str
    issuer: str = ""
    audience: str = ""
    jwks_url: str = ""
    jwks_file: str = ""
    algorithms: tuple[str, ...] = ("RS256", "ES256")
    clock_skew_seconds: int = 30
    tenant_claim: str = "tenant_id"
    user_claim: str = "sub"
    scope_claim: str = "scope_ids"
    agent_claim: str = "agent_id"
    jwks_ttl_seconds: float = 300.0
    jwks_max_stale_seconds: float = 900.0
    jwks_min_refresh_seconds: float = 60.0
    jwks_fetch_timeout_seconds: float = 3.0


def load_auth_config(context: TenantContext) -> AuthConfig:
    raw_mode = gateway_config.raw("server.auth.mode", None, context=context)
    if raw_mode is None or raw_mode == "":
        if context.tenant_id != "local":
            raise AuthConfigError(
                "server.auth.mode is required for named tenants",
                code=ERROR_UNAUTHORIZED,
            )
        raw_mode = "local"
    mode = str(raw_mode).strip().lower()
    if mode not in ("local", "jwt"):
        raise AuthConfigError(
            "server.auth.mode must be local or jwt", code=ERROR_UNAUTHORIZED
        )
    if mode == "local" and context.tenant_id != "local":
        raise AuthConfigError(
            "local auth mode is only allowed for the local tenant",
            code=ERROR_UNAUTHORIZED,
        )
    config = AuthConfig(
        mode=mode,
        issuer=gateway_config.jwt_issuer(context),
        audience=gateway_config.jwt_audience(context),
        jwks_url=gateway_config.jwt_jwks_url(context),
        jwks_file=gateway_config.jwt_jwks_file(context),
        algorithms=gateway_config.jwt_algorithms(context),
        clock_skew_seconds=gateway_config.jwt_clock_skew_seconds(context),
        tenant_claim=gateway_config.jwt_tenant_claim(context),
        user_claim=gateway_config.jwt_user_claim(context),
        scope_claim=gateway_config.jwt_scope_claim(context),
        agent_claim=gateway_config.jwt_agent_claim(context),
        jwks_ttl_seconds=gateway_config.jwt_jwks_ttl_seconds(context),
        jwks_max_stale_seconds=gateway_config.jwt_jwks_max_stale_seconds(context),
        jwks_min_refresh_seconds=gateway_config.jwt_jwks_min_refresh_seconds(context),
        jwks_fetch_timeout_seconds=gateway_config.jwt_jwks_fetch_timeout_seconds(
            context
        ),
    )
    if mode == "jwt":
        _validate_jwt_config(config, context)
    return config


def _validate_jwt_config(config: AuthConfig, context: TenantContext) -> None:
    if not config.issuer:
        raise AuthConfigError(
            "server.auth.jwt.issuer is required", code=ERROR_UNAUTHORIZED
        )
    if not config.audience:
        raise AuthConfigError(
            "server.auth.jwt.audience is required", code=ERROR_UNAUTHORIZED
        )
    if not config.jwks_url and not config.jwks_file:
        raise AuthConfigError(
            "server.auth.jwt.jwksUrl or jwksFile is required",
            code=ERROR_UNAUTHORIZED,
        )
    if config.jwks_file:
        import os

        raw_path = Path(config.jwks_file).expanduser()
        if not raw_path.is_absolute():
            raw_path = Path(context.root) / raw_path
        root_real = os.path.realpath(context.root)
        file_real = os.path.realpath(raw_path)
        try:
            inside = os.path.commonpath([root_real, file_real]) == root_real
        except ValueError:
            inside = False
        if not inside or file_real == root_real:
            raise AuthConfigError(
                "server.auth.jwt.jwksFile must stay inside the tenant root",
                code=ERROR_UNAUTHORIZED,
            )
    if config.jwks_url:
        parsed_url = urlsplit(config.jwks_url)
        scheme = parsed_url.scheme.lower()
        hostname = (parsed_url.hostname or "").lower()
        loopback = hostname in ("127.0.0.1", "::1", "localhost")
        if scheme != "https" and not (scheme == "http" and loopback):
            raise AuthConfigError(
                "server.auth.jwt.jwksUrl must use https (http only for loopback)",
                code=ERROR_UNAUTHORIZED,
            )
    if not config.algorithms:
        raise AuthConfigError(
            "server.auth.jwt.algorithms must not be empty", code=ERROR_UNAUTHORIZED
        )
    unsupported = [
        item for item in config.algorithms if item not in ALLOWED_JWT_ALGORITHMS
    ]
    if unsupported:
        raise AuthConfigError(
            f"unsupported jwt algorithm: {unsupported[0]}", code=ERROR_UNAUTHORIZED
        )
    if not config.tenant_claim or not config.user_claim or not config.scope_claim:
        raise AuthConfigError(
            "jwt claim names must not be empty", code=ERROR_UNAUTHORIZED
        )


def _header(handler: Any, name: str) -> str:
    headers = getattr(handler, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        value = headers.get(name, "")
        return str(value or "").strip()
    scope = handler if isinstance(handler, Mapping) else getattr(handler, "scope", None)
    if isinstance(scope, Mapping):
        raw = scope.get("headers") or []
        if isinstance(raw, Mapping):
            for key, value in raw.items():
                if str(key).lower() == name:
                    return str(value).strip()
            return ""
        for pair in raw:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            key = (
                pair[0].decode("latin-1")
                if isinstance(pair[0], bytes)
                else str(pair[0])
            )
            if key.lower() == name:
                value = pair[1]
                text = (
                    value.decode("latin-1") if isinstance(value, bytes) else str(value)
                )
                return text.strip()
    return ""


def _client_host(handler: Any) -> str:
    scope = handler if isinstance(handler, Mapping) else getattr(handler, "scope", None)
    if isinstance(scope, Mapping):
        client = scope.get("client")
        if isinstance(client, (list, tuple)) and client:
            return str(client[0] or "")
    remote = getattr(handler, "remote", None)
    if remote:
        return str(remote)
    client_obj = getattr(handler, "client", None)
    host = getattr(client_obj, "host", "")
    return str(host or "")


def is_loopback_handler(handler: Any) -> bool:
    return _client_host(handler) in LOOPBACK_HOSTS


def internal_token_authorized(handler: Any) -> bool:
    """True only when the runtime secret matches the host-injected token."""
    expected = (os.environ.get(INTERNAL_TOKEN_ENV) or "").strip()
    if not expected:
        return False
    provided = _header(handler, INTERNAL_TOKEN_HEADER.lower())
    return bool(provided) and hmac.compare_digest(provided, expected)


def _bearer_token(handler: Any) -> str:
    header = _header(handler, "authorization")
    if not header:
        return ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _unverified_claims(token: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return {}
    return payload if isinstance(payload, dict) else {}


_NON_TENANT_CLAIMS = frozenset(
    {
        "iss",
        "sub",
        "aud",
        "exp",
        "iat",
        "nbf",
        "jti",
        "scope",
        "scope_ids",
        "writable_scope_ids",
        "active_scope_id",
        "agent_id",
        "actor_id",
        "run_id",
        "roles",
    }
)


def _tenant_hints(token: str) -> list[str]:
    payload = _unverified_claims(token)
    hints: list[str] = []

    def add(value: object) -> None:
        if len(hints) >= 32:
            return
        if isinstance(value, str):
            text = value.strip()
            if text and text not in hints:
                hints.append(text)

    for key in ("tenant_id", "tenant", "org", "organization"):
        add(payload.get(key))
    for key, value in payload.items():
        if "tenant" in key.lower():
            add(value)
    for key, value in payload.items():
        if key in _NON_TENANT_CLAIMS:
            continue
        add(value)
    return hints


def missing_token_error(tenant_id: str = "") -> AuthError:
    _denied("missing_token", tenant_id)
    return AuthError("missing bearer token", code=ERROR_UNAUTHORIZED)


class JwksCache:
    """Cached JWKS keys with TTL, stale fallback and rate-limited refresh."""

    def __init__(
        self,
        *,
        jwks_url: str = "",
        jwks_file: str = "",
        ttl_seconds: float = 300.0,
        max_stale_seconds: float = 900.0,
        fetch_timeout: float = 3.0,
        min_refresh_interval: float = 60.0,
        fetcher: Callable[[str], dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
        tenant_id: str = "",
    ) -> None:
        self.tenant_id = tenant_id
        self.jwks_url = jwks_url
        self.jwks_file = jwks_file
        self.ttl_seconds = ttl_seconds
        self.max_stale_seconds = max_stale_seconds
        self.fetch_timeout = fetch_timeout
        self.min_refresh_interval = min_refresh_interval
        self._fetcher = fetcher
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded_at: float | None = None
        self._last_attempt: float | None = None
        self._last_force_attempt: float | None = None
        self._last_failure_attempt: float | None = None
        self._key_seen_at: dict[str, float] = {}

    @property
    def source(self) -> str:
        return "file" if self.jwks_file else "url"

    def age_seconds(self) -> float | None:
        with self._lock:
            if self._loaded_at is None:
                return None
            return max(0.0, self._clock() - self._loaded_at)

    def _fetch(self) -> dict[str, Any]:
        if self.jwks_file:
            path = Path(self.jwks_file).expanduser()
            if path.stat().st_size > _MAX_JWKS_BYTES:
                raise ValueError("jwks file too large")
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("jwks file must be an object")
            return data
        if self._fetcher is not None:
            data = self._fetcher(self.jwks_url)
            if not isinstance(data, dict):
                raise ValueError("jwks response must be an object")
            return data
        response = httpx.get(
            self.jwks_url, timeout=self.fetch_timeout, follow_redirects=False
        )
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > _MAX_JWKS_BYTES:
            raise ValueError("jwks response too large")
        if len(response.content) > _MAX_JWKS_BYTES:
            raise ValueError("jwks response too large")
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("jwks response must be an object")
        return data

    def _parse(self, data: dict[str, Any]) -> dict[str, jwt.PyJWK]:
        key_set = jwt.PyJWKSet.from_dict(data)
        keys: dict[str, jwt.PyJWK] = {}
        for key in key_set.keys:
            kid = str(getattr(key, "key_id", "") or "")
            if kid:
                keys[kid] = key
        if not keys and len(key_set.keys) == 1:
            keys[""] = key_set.keys[0]
        if not keys:
            raise jwt.PyJWKSetError("jwks contains no usable keys")
        return keys

    def _stale_keys(self, age: float | None, now: float) -> dict[str, jwt.PyJWK] | None:
        if not self._keys or age is None or age > self.max_stale_seconds:
            return None
        _emit(
            Event.JWKS_STALE,
            source=self.source,
            age_seconds=round(age, 3),
        )
        return self._keys

    def _refresh_locked(self, *, force: bool, now: float) -> dict[str, jwt.PyJWK]:
        age = now - self._loaded_at if self._loaded_at is not None else None
        fresh = age is not None and age <= self.ttl_seconds
        if fresh and not force:
            return self._keys
        if force:
            last_force = max(
                (
                    stamp
                    for stamp in (self._last_force_attempt, self._last_attempt)
                    if stamp is not None
                ),
                default=None,
            )
            if last_force is not None and now - last_force < self.min_refresh_interval:
                return self._keys
            self._last_force_attempt = now
        elif (
            self._last_failure_attempt is not None
            and now - self._last_failure_attempt < self.min_refresh_interval
        ):
            stale = self._stale_keys(age, now)
            if stale is not None:
                return stale
            raise AuthError("jwks refresh throttled")
        self._last_attempt = now
        try:
            parsed = self._parse(self._fetch())
        except Exception as exc:  # noqa: BLE001 - auth failures map to invalid_token
            self._last_failure_attempt = now
            _emit(
                Event.JWKS_FETCH_FAILED,
                source=self.source,
                error=type(exc).__name__,
            )
            stale = self._stale_keys(age, now)
            if stale is not None:
                return stale
            raise AuthError("jwks unavailable") from exc
        seen = {kid: now for kid in parsed}
        if force and self._keys and age is not None and age <= self.max_stale_seconds:
            for kid, old_key in self._keys.items():
                seen_at = self._key_seen_at.get(kid, now)
                if kid not in parsed and now - seen_at <= self.max_stale_seconds:
                    parsed[kid] = old_key
                    seen[kid] = seen_at
        self._keys = parsed
        self._key_seen_at = seen
        self._loaded_at = now
        self._last_failure_attempt = None
        _emit(
            Event.JWKS_REFRESH,
            source=self.source,
            key_count=len(self._keys),
            forced=force,
        )
        return self._keys

    def get_key(self, kid: str) -> jwt.PyJWK:
        now = self._clock()
        with self._lock:
            keys = self._refresh_locked(force=False, now=now)
            if kid and kid in keys:
                return keys[kid]
            if not kid and "" in keys:
                return keys[""]
            generated = self._refresh_locked(force=True, now=now)
            if kid and kid in generated:
                return generated[kid]
            if not kid and "" in generated:
                return generated[""]
        raise AuthError("unknown signing key")


_CACHES: dict[tuple[Any, ...], JwksCache] = {}


def clear_jwks_caches() -> None:
    with _CACHE_LOCK:
        _CACHES.clear()


def reset_denied_counts() -> None:
    with _CACHE_LOCK:
        _AUTH_DENIED_COUNTS.clear()


def jwks_cache_for(config: AuthConfig, context: TenantContext) -> JwksCache:
    file_path = config.jwks_file
    if file_path and not Path(file_path).expanduser().is_absolute():
        file_path = str(Path(context.root) / file_path)
    key = (
        context.tenant_id,
        config.issuer,
        config.jwks_url,
        file_path,
        config.algorithms,
        config.jwks_ttl_seconds,
        config.jwks_max_stale_seconds,
        config.jwks_min_refresh_seconds,
        config.jwks_fetch_timeout_seconds,
    )
    with _CACHE_LOCK:
        cache = _CACHES.get(key)
        if cache is None:
            cache = JwksCache(
                jwks_url=config.jwks_url,
                jwks_file=file_path,
                ttl_seconds=config.jwks_ttl_seconds,
                max_stale_seconds=config.jwks_max_stale_seconds,
                min_refresh_interval=config.jwks_min_refresh_seconds,
                fetch_timeout=config.jwks_fetch_timeout_seconds,
                tenant_id=context.tenant_id,
            )
            _CACHES[key] = cache
        return cache


def verify_token(
    token: str, config: AuthConfig, *, context: TenantContext
) -> dict[str, Any]:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise AuthError("malformed token header") from exc
    algorithm = str(header.get("alg") or "")
    if algorithm not in config.algorithms:
        raise AuthError("unsupported token algorithm")
    kid = str(header.get("kid") or "")
    key = jwks_cache_for(config, context).get_key(kid)
    try:
        claims = jwt.decode(
            token,
            key=key.key,
            algorithms=list(config.algorithms),
            audience=config.audience,
            issuer=config.issuer,
            leeway=config.clock_skew_seconds,
            options={"require": ["exp"]},
        )
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise AuthError("token verification failed") from exc
    if not isinstance(claims, dict):
        raise AuthError("token payload must be an object")
    return claims


def _claim_text(claims: Mapping[str, Any], name: str) -> str:
    value = claims.get(name)
    return value.strip() if isinstance(value, str) else ""


def _claim_roles(claims: Mapping[str, Any], name: str = "roles") -> tuple[str, ...]:
    value = claims.get(name)
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split() if part.strip())
    if isinstance(value, list):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()


def _principal_from_claims(
    claims: Mapping[str, Any], config: AuthConfig, context: TenantContext
) -> Principal:
    tenant = _claim_text(claims, config.tenant_claim)
    user = _claim_text(claims, config.user_claim)
    if not tenant or not user:
        raise AuthError("missing required identity claims")
    if tenant != context.tenant_id:
        raise AuthError("tenant claim does not match resolved tenant")
    raw_scope = claims.get(config.scope_claim)
    try:
        scopes = parse_scope_ids(raw_scope)
    except ScopeError as exc:
        _emit(
            Event.SCOPE_INVALID,
            tenant_id=context.tenant_id,
            reason="claim_scope_invalid",
        )
        raise AuthError("invalid scope claim") from exc
    if not scopes:
        _emit(
            Event.SCOPE_INVALID,
            tenant_id=context.tenant_id,
            reason="missing_scope_claim",
        )
        raise AuthError("missing scope claim")
    active = _claim_text(claims, "active_scope_id")
    if active and active not in scopes:
        _emit(
            Event.SCOPE_INVALID,
            tenant_id=context.tenant_id,
            reason="active_scope_unreadable",
        )
        raise AuthError("active scope is not readable")
    if not active:
        personal = personal_scope_id(tenant, user)
        active = personal if personal in scopes else scopes[0]
    has_writable = "writable_scope_ids" in claims
    raw_writable = claims.get("writable_scope_ids")
    try:
        writable_scopes = parse_scope_ids(raw_writable) if has_writable else ()
    except ScopeError as exc:
        _emit(
            Event.SCOPE_INVALID,
            tenant_id=context.tenant_id,
            reason="claim_writable_scope_invalid",
        )
        raise AuthError("invalid writable scope claim") from exc
    personal = personal_scope_id(tenant, user)
    if not has_writable:
        if personal not in scopes:
            _emit(
                Event.SCOPE_INVALID,
                tenant_id=context.tenant_id,
                reason="missing_writable_scope",
            )
            raise AuthError("default writable scope is not readable")
        writable_scopes = (personal,)
    try:
        return Principal(
            tenant_id=tenant,
            user_id=user,
            agent_id=_claim_text(claims, config.agent_claim),
            actor_id=_claim_text(claims, "actor_id"),
            run_id=_claim_text(claims, "run_id"),
            roles=_claim_roles(claims),
            readable_scope_ids=scopes,
            writable_scope_ids=writable_scopes,
            active_scope_id=active,
            issuer=_claim_text(claims, "iss"),
            token_id=_claim_text(claims, "jti"),
            mode="jwt",
        )
    except ScopeError as exc:
        _emit(
            Event.SCOPE_INVALID,
            tenant_id=context.tenant_id,
            reason="principal_scope_invalid",
        )
        raise AuthError("invalid principal claims") from exc


def _resolve_context(
    token: str,
    headers: Any,
    context_loader: Callable[[str | None], TenantContext],
) -> TenantContext:
    hints: list[str | None] = []
    header_hint = _header(headers, "x-tenant-id")
    token_hints = _tenant_hints(token) if token else []
    if header_hint:
        if token_hints and header_hint not in token_hints:
            _denied("tenant_mismatch", header_hint)
            _emit(Event.INVALID_TOKEN, reason="tenant_mismatch")
            raise AuthError(
                "tenant header does not match token", code=ERROR_UNAUTHORIZED
            )
        if header_hint not in hints:
            hints.append(header_hint)
    for candidate in token_hints:
        if candidate not in hints:
            hints.append(candidate)
    if not hints:
        hints.append(None)
    last_error: Exception | None = None
    for hint in hints:
        try:
            return context_loader(hint)
        except (TenantError, ScopeError) as exc:
            last_error = exc
    if token:
        _denied("context_not_found", header_hint or "")
        _emit(Event.INVALID_TOKEN, reason="context_not_found")
        raise AuthError("unknown tenant", code=ERROR_INVALID_TOKEN) from last_error
    _denied("context_not_found", header_hint or "")
    if isinstance(last_error, TenantError):
        raise last_error
    raise AuthError("unknown tenant", code=ERROR_UNAUTHORIZED) from last_error


def authenticate_request_with_context(
    handler: Any,
    context_loader: Callable[[str | None], TenantContext],
) -> tuple[TenantContext, Principal]:
    token = _bearer_token(handler)
    context = _resolve_context(token, handler, context_loader)
    try:
        config = load_auth_config(context)
    except AuthConfigError:
        _denied("config_error", context.tenant_id)
        raise
    if config.mode == "local":
        if _header(handler, "authorization"):
            _denied("unexpected_authorization", context.tenant_id)
            raise AuthError(
                "authorization header is not accepted in local mode",
                code=ERROR_UNAUTHORIZED,
            )
        if not is_loopback_handler(handler):
            _denied("local_non_loopback", context.tenant_id)
            raise AuthError("local mode requires loopback", code=ERROR_UNAUTHORIZED)
        agent_id = _header(handler, "x-agent-id")
        if agent_id:
            from agent_gateway.core.conventions import format_utc_timestamp

            logger.warning(
                json.dumps(
                    {
                        "ts": format_utc_timestamp(),
                        "msg": "agent_id_unverified",
                        "event": "agent_id_unverified",
                        "tenant_id": context.tenant_id,
                        "agent_id": agent_id,
                    },
                    ensure_ascii=False,
                )
            )
        principal = Principal.local(
            context.tenant_id, context.user_id, agent_id=agent_id
        )
        _emit(
            Event.SCOPE_RESOLVED,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            agent_id=principal.agent_id,
            scope_id=principal.active_scope_id,
            scope_count=len(principal.readable_scope_ids),
        )
        subject = TenantContext(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            root=context.root,
        )
        return subject, principal
    if not token:
        _denied("missing_token", context.tenant_id)
        raise AuthError("missing bearer token", code=ERROR_UNAUTHORIZED)
    try:
        claims = verify_token(token, config, context=context)
    except AuthError as exc:
        _denied("invalid_token", context.tenant_id)
        _emit(Event.INVALID_TOKEN, tenant_id=context.tenant_id, reason=exc.code)
        raise
    try:
        principal = _principal_from_claims(claims, config, context)
    except AuthError as exc:
        _denied("invalid_token", context.tenant_id)
        _emit(Event.INVALID_TOKEN, tenant_id=context.tenant_id, reason=exc.code)
        raise
    _emit(
        Event.SCOPE_RESOLVED,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        agent_id=principal.agent_id,
        scope_id=principal.active_scope_id,
        scope_count=len(principal.readable_scope_ids),
    )
    subject = TenantContext(
        tenant_id=principal.tenant_id, user_id=principal.user_id, root=context.root
    )
    return subject, principal


def authenticate_request(
    handler: Any,
    context_loader: Callable[[str | None], TenantContext],
) -> Principal:
    return authenticate_request_with_context(handler, context_loader)[1]
