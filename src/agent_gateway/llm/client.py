"""The single LLM exit point on the Python side.

Before the migration, three call sites each wrote their own "read config ->
assemble body/headers -> POST -> extract content -> swallow exceptions":
`summary_llm._llm_chat` (sync httpx), `server._check_contradiction` (async
httpx), `proxy_usage.UsageFieldResolver._ask_model` (async aiohttp). The
differences were all incidental; the cost was: changing auth/timeout/thinking
injection required touching three places, and missing one silently degraded;
failure log names differed across sites, preventing unified observability; and
response-body parsing was written once per site too (`content[0].text` vs
`choices[0].message.content`).

This module unifies **config parsing, request construction, auth headers,
protocol differences, timeout defaults, thinking injection, response
extraction, error logging, and the 503 retry policy**; it does **not** unify
the calling style -- summarize is a synchronous call chain (`chat`), while
server/proxy are in asyncio (`achat`). Forcing everything synchronous would
deadlock the event loop, and forcing everything async would require changing
summarize's entire call chain; neither yields any benefit.

The sole source of config is `config.py` (env is injected by Swift); this
module does not read env directly and holds no defaults.
Scope is LLM-only: `summary_llm._HTTP` (the local memory service's generic
httpx client) is not in this list and stays as-is.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from agent_gateway.core import config as gateway_config
from agent_gateway.core import llm_contract
from agent_gateway.core.config import (
    ai_api_key,
    llm_timeout,
    summary_api_url,
    summary_model,
)
from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.llm_contract import FailureKind as FailureKind
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.types import JsonValue, require_object

# Dedicated log file (~/.cache/agent-gateway/llm_client.log): the single cross-process
# observability surface for LLM failures, distinguishing call sites by `label`.
# `json_format=True` because this module outputs only JSON structures.
logger = setup_logging("llm_client", json_format=True)
_server_logger = setup_logging("server")

#: Protocol identifiers. Consistent with `proxy_provider`'s values (that is the authority for the provider config surface).
API_OPENAI = "openai"
API_ANTHROPIC = "anthropic"

#: Anthropic protocol version header (single source: shared by the classifier and any anthropic target)
ANTHROPIC_VERSION = "2023-06-01"

#: Default timeout (seconds) comes from config `llm.timeout` via `llm_timeout()`
#: on every call; `DEFAULT_SYNC_TIMEOUT` is the import-time snapshot kept for
#: contract export and summarize constants. Callers that pass `timeout=` own
#: the bound explicitly (e.g. a caller-specific short deadline).
DEFAULT_SYNC_TIMEOUT = 120.0
#: Connect phase is bounded separately so a short read cap does not make
#: connect+read total roughly twice the configured value.
DEFAULT_CONNECT_TIMEOUT = 2.0
DEFAULT_RETRY_DELAY = llm_contract.DEFAULT_RETRY_DELAY
MAX_RETRY_ATTEMPTS = llm_contract.MAX_RETRY_ATTEMPTS

#: Token proxy 503 retry -- **single authority** consumed by proxy_rewrite.py.
#: `retry_max` is the retry count (total attempts = retry_max + 1); tests may
#: override both attributes. LLM calls use `RetryPolicy` below.
DEFAULT_RETRY_503_MAX = llm_contract.DEFAULT_RETRY_503_MAX
DEFAULT_RETRY_503_DELAY = llm_contract.DEFAULT_RETRY_503_DELAY

RETRYABLE_FAILURE_KINDS: frozenset[str] = llm_contract.RETRYABLE_KINDS_SET


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded transient retry. `max_attempts` is clamped to 1..2 by design."""

    max_attempts: int = 1
    base_delay: float = DEFAULT_RETRY_DELAY

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "max_attempts",
            max(1, min(int(self.max_attempts), MAX_RETRY_ATTEMPTS)),
        )
        object.__setattr__(self, "base_delay", max(0.0, float(self.base_delay)))

    def delay_after(self, attempt: int) -> float:
        return float(self.base_delay) * (2.0 ** max(0, attempt - 1))


SINGLE_ATTEMPT = RetryPolicy()
BACKGROUND_RETRY = RetryPolicy(max_attempts=MAX_RETRY_ATTEMPTS)


def is_retryable_kind(kind: str) -> bool:
    return kind in RETRYABLE_FAILURE_KINDS


def failure_kind_for_status(status: int) -> FailureKind:
    return llm_contract.failure_kind_for_status(status)


def failure_kind_for_exception(exc: BaseException) -> FailureKind:
    if isinstance(exc, httpx.ConnectTimeout):
        return FailureKind.TIMEOUT_CONNECT
    if isinstance(exc, httpx.ReadTimeout):
        return FailureKind.TIMEOUT_READ
    if isinstance(exc, httpx.WriteTimeout):
        return FailureKind.TIMEOUT_WRITE
    if isinstance(exc, httpx.PoolTimeout):
        return FailureKind.TIMEOUT_POOL
    if isinstance(exc, httpx.RemoteProtocolError):
        return FailureKind.PROTOCOL
    if isinstance(exc, httpx.TransportError):
        return FailureKind.CONNECTION
    return FailureKind.UNKNOWN


class LLMClientError(RuntimeError):
    """Typed call failure. `kind` is the branch surface; consumers must not match `str(exc)`."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = FailureKind.UNKNOWN,
        finish_reason: str | None = None,
        status: int | None = None,
        content: str | None = None,
        retryable: bool | None = None,
    ):
        super().__init__(message)
        self.kind = str(kind)
        self.finish_reason = finish_reason
        self.status = status
        # Truncated output still carries usable leading fields.
        self.content = content
        self.retryable = (
            is_retryable_kind(self.kind) if retryable is None else retryable
        )

    @property
    def is_retryable(self) -> bool:
        return self.retryable


@dataclass(frozen=True)
class _Failure:
    kind: FailureKind
    message: str
    status: int | None = None
    detail: str = ""
    finish_reason: str | None = None
    content: str | None = None

    @property
    def retryable(self) -> bool:
        return is_retryable_kind(self.kind)


@dataclass(frozen=True)
class LLMCallResult:
    """Text plus failure kind using the legacy content extraction semantics."""

    text: str | None
    kind: FailureKind | None = None


@dataclass(frozen=True)
class LLMTarget:
    """The target of one LLM call (endpoint/model/key/protocol).

    The reason the target can be specified explicitly: the classifier hits
    **a particular provider from the providers table**, not the main model in
    the `config.yaml ai` section. When no target is specified,
    `default_target()` (the main model) is used.
    """

    endpoint: str
    model: str
    api_key: str = ""
    api_format: str = API_OPENAI

    @property
    def ready(self) -> bool:
        """Endpoint and model both present = request can be issued.

        **An empty api_key is legal**: a provider config with an empty `apiKey`
        means "pass through the client key", and this target must still be able
        to issue a request (without an auth header). Folding it into the
        can-issue-check would directly break classification for every
        "passthrough key" provider.
        """
        return bool(self.endpoint and self.model)

    @property
    def configured(self) -> bool:
        """Full criterion for the main-model path (including key).

        The main model is a call the proxy issues itself, with no client key to
        pass through; a missing key is necessarily a 401, so callers use this to
        skip early the "construct a prompt only to fail" path.
        """
        return self.ready and bool(self.api_key)


def _legacy_target(context: Any = None) -> LLMTarget:
    base = summary_api_url(context).strip()
    return LLMTarget(
        endpoint=f"{base.rstrip('/')}/chat/completions" if base else "",
        model=summary_model(context),
        api_key=ai_api_key(context),
        api_format=API_OPENAI,
    )


def _profile_field(entry: Mapping[str, Any], *names: str) -> str:
    for name in names:
        value = entry.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _profile_endpoint(base_url: str, api_format: str) -> str:
    base = base_url.strip().rstrip("/")
    if not base:
        return ""
    if base.endswith(("/chat/completions", "/messages")):
        return base
    if api_format == API_ANTHROPIC:
        return base + ("/messages" if base.endswith("/v1") else "/v1/messages")
    return base + "/chat/completions"


def _log_profile_resolved(profile: str, context: Any, model: str) -> None:
    tenant_id = str(getattr(context, "tenant_id", "") or "")
    payload = {
        "ts": format_utc_timestamp(),
        "msg": str(Event.LLM_PROFILE_RESOLVED),
        "event": str(Event.LLM_PROFILE_RESOLVED),
        "profile": profile,
        "tenant_id": tenant_id,
        "model": model,
    }
    _server_logger.info(json.dumps(payload, ensure_ascii=False))


def resolve_llm_target(
    context: Any = None,
    profile: str | None = None,
    project: Any | None = None,
) -> LLMTarget:
    """Resolve the LLM target from an explicit profile, project default or legacy `llm.*`."""
    if context is None:
        from agent_gateway.core.tenant import current_tenant_context

        context = current_tenant_context()
    legacy = _legacy_target(context)
    project_profile = str(getattr(project, "llm_provider_profile", "") or "").strip()
    selected = (
        str(profile or "").strip()
        or project_profile
        or gateway_config.llm_default_profile(context)
    )
    if not selected:
        return legacy
    profiles = gateway_config.llm_profiles(context)
    raw_entry = profiles.get(selected)
    entry: Mapping[str, Any] = raw_entry if isinstance(raw_entry, Mapping) else {}
    base_url = _profile_field(entry, "baseURL", "baseUrl", "url") or legacy.endpoint
    if base_url == legacy.endpoint and base_url:
        if base_url.endswith("/chat/completions"):
            base_url = base_url[: -len("/chat/completions")]
    api_format = (
        _profile_field(entry, "apiFormat", "api_format") or API_OPENAI
    ).lower()
    if api_format not in (API_OPENAI, API_ANTHROPIC):
        api_format = API_OPENAI
    model = _profile_field(entry, "model") or legacy.model
    key_env = _profile_field(entry, "apiKeyEnv", "api_key_env")
    api_key = os.environ.get(key_env, "") if key_env else ""
    if not api_key:
        api_key = _profile_field(entry, "apiKey", "api_key")
    if not api_key and base_url.rstrip("/") == _legacy_target(
        context
    ).endpoint.removesuffix("/chat/completions").rstrip("/"):
        api_key = legacy.api_key
    endpoint = _profile_endpoint(base_url, api_format)
    _log_profile_resolved(selected, context, model)
    return LLMTarget(
        endpoint=endpoint,
        model=model,
        api_key=api_key,
        api_format=api_format,
    )


def _resolve_call_target(profile: str | None, project: Any | None) -> LLMTarget:
    if profile or project is not None:
        return resolve_llm_target(None, profile, project)
    return default_target()


def default_target(context: Any = None) -> LLMTarget:
    """Resolve the default LLM target via `resolve_llm_target(context, None)`."""
    return resolve_llm_target(context, None)


def is_configured(target: LLMTarget | None = None) -> bool:
    """Whether the target can be used for a main-model call (including the key criterion)."""
    return (target or default_target()).configured


def model_identity() -> str:
    """Configured main-model name used to key cached anchor summaries."""
    target = default_target()
    if not target.configured:
        return ""
    return str(target.model or "").strip()


# ---------------------------------------------------------------------------
# Request construction
# ---------------------------------------------------------------------------


def _headers(target: LLMTarget) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    if target.api_format == API_ANTHROPIC:
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if target.api_key:
            headers["x-api-key"] = target.api_key
    elif target.api_key:
        headers["authorization"] = f"Bearer {target.api_key}"
    return headers


SYSTEM_PROMPTS_DELIMITER = llm_contract.SYSTEM_PROMPTS_DELIMITER
CONTENT_DELIMITER = llm_contract.CONTENT_DELIMITER


def compose_user_prompt(content: str, *, system: str | None = None) -> str:
    """Fold a system prompt into a single user message for models that ignore system roles."""
    system_text = (system or "").strip()
    if not system_text:
        return content
    return llm_contract.fold_system_prompt(system_text, content)


def _body(
    prompt: str,
    target: LLMTarget,
    *,
    system: str | None,
    temperature: float | None,
    max_tokens: int | None,
    disable_thinking: bool,
    extra_body: Mapping[str, JsonValue] | None,
) -> dict[str, JsonValue]:
    messages: list[JsonValue] = [
        {"role": "user", "content": compose_user_prompt(prompt, system=system)}
    ]

    body: dict[str, JsonValue] = {"model": target.model, "messages": messages}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens:
        body["max_tokens"] = max_tokens

    if disable_thinking:
        # Both forms are sent so any OpenAI-compatible endpoint matches one.
        body["thinking"] = {"type": "disabled"}
        if target.api_format != API_ANTHROPIC:
            body["reasoning_effort"] = "none"
        body.pop("output_config", None)

    if extra_body:
        # Caller-supplied provider extensions go here; the caller accepts the
        # provider binding rather than relying on a protocol fact.
        body.update(extra_body)
    return body


def _extract_text_result(
    data: Mapping[str, JsonValue], api_format: str
) -> tuple[str | None, FailureKind | None]:
    """Extract text and, when extraction fails, the classified failure kind."""
    if api_format == API_ANTHROPIC:
        block = _first_object(data.get("content"))
        if block is None:
            return "", None
        text = block.get("text")
        return (text if isinstance(text, str) else ""), None
    choice = _first_object(data.get("choices"))
    if choice is None:
        return None, FailureKind.NO_CHOICES
    message = choice.get("message")
    if not isinstance(message, dict):
        return None, FailureKind.NO_CONTENT
    content = message.get("content")
    if not isinstance(content, str):
        return None, FailureKind.NO_CONTENT
    return content, None


def _extract_text(data: Mapping[str, JsonValue], api_format: str) -> str | None:
    """Extract text following each protocol's path (anthropic missing content -> "")."""
    text, _kind = _extract_text_result(data, api_format)
    return text


def _first_object(value: JsonValue | None) -> dict[str, JsonValue] | None:
    if not isinstance(value, list) or not value:
        return None
    first = value[0]
    return first if isinstance(first, dict) else None


def _extract_required(data: Mapping[str, JsonValue], api_format: str) -> str:
    """Strict extraction for callers that need truncation/empty failures as exceptions."""
    if api_format == API_ANTHROPIC:
        block = _first_object(data.get("content"))
        content = block.get("text") if block is not None else None
        finish_value = data.get("stop_reason")
    else:
        choice = _first_object(data.get("choices"))
        if choice is None:
            raise LLMClientError("response has no choices", kind=FailureKind.NO_CHOICES)
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        finish_value = choice.get("finish_reason")
    finish = finish_value if isinstance(finish_value, str) else None
    if not isinstance(content, str):
        raise LLMClientError(
            "response content is not text", kind=FailureKind.NO_CONTENT
        )
    if not content.strip():
        raise LLMClientError(
            f"empty content (finish_reason={finish})",
            kind=FailureKind.EMPTY,
            finish_reason=finish,
        )
    if finish in ("length", "max_tokens"):
        raise LLMClientError(
            "truncated content (finish_reason=length)",
            kind=FailureKind.TRUNCATED,
            finish_reason=finish,
            content=content,
        )
    return content


def _resolve_timeout(timeout: float | None) -> float:
    if timeout is not None and timeout > 0:
        return float(timeout)
    configured = llm_timeout()
    return configured if configured > 0 else DEFAULT_SYNC_TIMEOUT


def _httpx_timeout(read_seconds: float) -> httpx.Timeout:
    connect = min(read_seconds, DEFAULT_CONNECT_TIMEOUT)
    return httpx.Timeout(
        connect=connect, read=read_seconds, write=read_seconds, pool=connect
    )


def _emit_log(
    event: str | Event, *, level: int = logging.INFO, **fields: object
) -> None:
    payload: dict[str, object] = {
        "timestamp": format_utc_timestamp(),
        "msg": event,
    }
    for key, value in fields.items():
        if value is not None:
            payload[key] = value
    logger.log(level, json.dumps(payload, ensure_ascii=False))


def _as_failure_kind(kind: str) -> FailureKind:
    try:
        return FailureKind(kind)
    except ValueError:
        return FailureKind.UNKNOWN


def _failure_from_exception(exc: BaseException) -> _Failure:
    return _Failure(
        kind=failure_kind_for_exception(exc),
        message=f"{type(exc).__name__}: {exc}",
    )


def _failure_from_client_error(exc: LLMClientError) -> _Failure:
    return _Failure(
        kind=_as_failure_kind(exc.kind),
        message=str(exc),
        status=exc.status,
        finish_reason=exc.finish_reason,
        content=exc.content,
    )


def _parse_response_payload(resp: httpx.Response) -> Mapping[str, JsonValue]:
    try:
        return require_object(resp.json(), "llm.response")
    except LLMClientError:
        raise
    except Exception as e:
        raise LLMClientError(
            f"{type(e).__name__}: {e}", kind=FailureKind.INVALID_RESPONSE
        ) from e


def _interpret_response(
    resp: httpx.Response, tgt: LLMTarget, *, raise_on_error: bool
) -> tuple[str | None, _Failure | None]:
    if resp.status_code >= 400:
        detail = str(getattr(resp, "text", ""))[:500]
        return None, _Failure(
            kind=failure_kind_for_status(resp.status_code),
            message=f"HTTP {resp.status_code}",
            status=resp.status_code,
            detail=detail,
        )
    try:
        data = _parse_response_payload(resp)
    except LLMClientError as exc:
        return None, _failure_from_client_error(exc)
    if raise_on_error:
        try:
            return _extract_required(data, tgt.api_format), None
        except LLMClientError as exc:
            return None, _failure_from_client_error(exc)
    text, kind = _extract_text_result(data, tgt.api_format)
    if kind is not None:
        message = (
            "response has no choices"
            if kind == FailureKind.NO_CHOICES
            else "response content is not text"
        )
        return None, _Failure(kind=kind, message=message)
    return text, None


def _raise_failure(failure: _Failure) -> None:
    message = failure.message
    if failure.status is not None and failure.detail:
        message = f"HTTP {failure.status}: {failure.detail}"
    raise LLMClientError(
        message,
        kind=failure.kind,
        status=failure.status,
        finish_reason=failure.finish_reason,
        content=failure.content,
    )


def _log_attempt_failure(
    label: str,
    failure: _Failure,
    *,
    attempt: int,
    attempts: int,
    started: float,
    event: str,
    delay_ms: int | None = None,
) -> None:
    _emit_log(
        event,
        level=logging.WARNING,
        label=label,
        kind=failure.kind.value,
        status=failure.status,
        error=failure.message,
        attempt=attempt,
        attempts=attempts,
        duration_ms=int((time.monotonic() - started) * 1000),
        delay_ms=delay_ms,
        retryable=failure.retryable,
    )


def _advance_attempt(
    label: str,
    failure: _Failure | None,
    attempt: int,
    policy: RetryPolicy,
    started: float,
) -> tuple[str, float]:
    if failure is None:
        _emit_log(
            Event.LLM_CALL_OK,
            label=label,
            attempt=attempt,
            attempts=policy.max_attempts,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return "ok", 0.0
    if attempt < policy.max_attempts and failure.retryable:
        delay = policy.delay_after(attempt)
        _log_attempt_failure(
            label,
            failure,
            attempt=attempt,
            attempts=policy.max_attempts,
            started=started,
            event=Event.LLM_CALL_RETRY,
            delay_ms=int(delay * 1000),
        )
        return "retry", delay
    _log_attempt_failure(
        label,
        failure,
        attempt=attempt,
        attempts=policy.max_attempts,
        started=started,
        event=Event.LLM_CALL_FAILED,
    )
    return "fail", 0.0


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------

#: Shared client for the synchronous path (connection reuse; the async side creates one per call -- see the `achat` docstring)
_SYNC_CLIENT = httpx.Client()


def _run_sync_chat(
    prompt: str,
    *,
    system: str | None,
    temperature: float | None,
    max_tokens: int | None,
    timeout: float | None,
    disable_thinking: bool,
    extra_body: Mapping[str, JsonValue] | None,
    target: LLMTarget | None,
    profile: str | None = None,
    project: Any | None = None,
    label: str,
    retry: RetryPolicy | None,
    strict: bool,
) -> tuple[str | None, _Failure | None]:
    policy = retry or SINGLE_ATTEMPT
    tgt = target or _resolve_call_target(profile, project)
    if not tgt.ready:
        _emit_log(
            Event.LLM_NOT_CONFIGURED,
            label=label,
            kind=FailureKind.UNCONFIGURED.value,
        )
        return None, _Failure(
            kind=FailureKind.UNCONFIGURED,
            message="LLM target is not configured",
        )
    body = _body(
        prompt,
        tgt,
        system=system,
        temperature=temperature,
        max_tokens=max_tokens,
        disable_thinking=disable_thinking,
        extra_body=extra_body,
    )
    http_timeout = _httpx_timeout(_resolve_timeout(timeout))
    started = time.monotonic()
    for attempt in range(1, policy.max_attempts + 1):
        try:
            resp = _SYNC_CLIENT.post(
                tgt.endpoint,
                json=body,
                headers=_headers(tgt),
                timeout=http_timeout,
            )
        except Exception as exc:
            text: str | None = None
            failure: _Failure | None = _failure_from_exception(exc)
        else:
            text, failure = _interpret_response(resp, tgt, raise_on_error=strict)
        status, delay = _advance_attempt(label, failure, attempt, policy, started)
        if status == "ok":
            return text, None
        if status == "retry":
            if delay > 0:
                time.sleep(delay)
            continue
        return None, failure
    return None, None


def chat(
    prompt: str,
    *,
    system: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    disable_thinking: bool = False,
    extra_body: Mapping[str, JsonValue] | None = None,
    target: LLMTarget | None = None,
    profile: str | None = None,
    project: Any | None = None,
    label: str = "llm_chat",
    retry: RetryPolicy | None = None,
    raise_on_error: bool = False,
) -> str | None:
    """Synchronous LLM call (httpx).

    Default: returns None on failure/unconfigured; does not raise. Transient
    failures retry only when the caller passes a `RetryPolicy` (background
    tasks use `BACKGROUND_RETRY`, capped at 2 attempts). `raise_on_error=True`
    raises `LLMClientError` with a classified `kind`.
    """
    text, failure = _run_sync_chat(
        prompt,
        system=system,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
        disable_thinking=disable_thinking,
        extra_body=extra_body,
        target=target,
        profile=profile,
        project=project,
        label=label,
        retry=retry,
        strict=raise_on_error,
    )
    if failure is None:
        return text
    if raise_on_error:
        _raise_failure(failure)
    return None


def chat_result(
    prompt: str,
    *,
    system: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    disable_thinking: bool = False,
    extra_body: Mapping[str, JsonValue] | None = None,
    target: LLMTarget | None = None,
    profile: str | None = None,
    project: Any | None = None,
    label: str = "llm_chat",
    retry: RetryPolicy | None = None,
) -> LLMCallResult:
    """Synchronous call with legacy content extraction plus failure kind."""
    text, failure = _run_sync_chat(
        prompt,
        system=system,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
        disable_thinking=disable_thinking,
        extra_body=extra_body,
        target=target,
        profile=profile,
        project=project,
        label=label,
        retry=retry,
        strict=False,
    )
    return LLMCallResult(
        text=text,
        kind=None if failure is None else failure.kind,
    )


async def _async_attempt(
    body: Mapping[str, JsonValue],
    tgt: LLMTarget,
    http_timeout: httpx.Timeout,
) -> tuple[str | None, _Failure | None]:
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                tgt.endpoint,
                json=body,
                headers=_headers(tgt),
                timeout=http_timeout,
            )
    except Exception as exc:
        return None, _failure_from_exception(exc)
    return _interpret_response(resp, tgt, raise_on_error=False)


async def achat(
    prompt: str,
    *,
    system: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    disable_thinking: bool = False,
    extra_body: Mapping[str, JsonValue] | None = None,
    target: LLMTarget | None = None,
    profile: str | None = None,
    project: Any | None = None,
    label: str = "llm_achat",
    retry: RetryPolicy | None = None,
) -> str | None:
    """Asynchronous LLM call (httpx.AsyncClient, created per call).

    Created per call because an `AsyncClient` connection pool binds to the
    event loop of first use, and this module is imported by multiple processes.
    """
    policy = retry or SINGLE_ATTEMPT
    tgt = target or _resolve_call_target(profile, project)
    if not tgt.ready:
        _emit_log(
            Event.LLM_NOT_CONFIGURED,
            label=label,
            kind=FailureKind.UNCONFIGURED.value,
        )
        return None

    body = _body(
        prompt,
        tgt,
        system=system,
        temperature=temperature,
        max_tokens=max_tokens,
        disable_thinking=disable_thinking,
        extra_body=extra_body,
    )
    http_timeout = _httpx_timeout(_resolve_timeout(timeout))
    started = time.monotonic()
    for attempt in range(1, policy.max_attempts + 1):
        text, failure = await _async_attempt(body, tgt, http_timeout)
        status, delay = _advance_attempt(label, failure, attempt, policy, started)
        if status == "ok":
            return text
        if status == "retry":
            if delay > 0:
                await asyncio.sleep(delay)
            continue
        return None
    return None


# ---------------------------------------------------------------------------
# JSON parsing (migrated from summary_llm, logic preserved verbatim)
# ---------------------------------------------------------------------------


def _prefer_first_nonempty(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    """Duplicate keys: keep the first non-empty value — models occasionally emit a repeated
    key with an empty filler, and last-wins silently discards the real one."""
    out: dict[str, JsonValue] = {}
    for k, v in pairs:
        if k not in out or (not out[k] and v):
            out[k] = v
    return out


def parse_json(raw: str | None) -> dict[str, JsonValue] | None:
    """Extract a JSON object from LLM output. Best-effort: fenced blocks / chatter /
    trailing commas / unescaped quotes / truncated tail."""
    return parse_json_partial(raw)[0]


def parse_json_partial(raw: str | None) -> tuple[dict[str, JsonValue] | None, bool]:
    """Like `parse_json`, but also reports whether the value was **recovered from a
    truncated payload**. Callers that cannot accept a half-written field must check
    the flag (a cut-off `card` body is not a card)."""
    if not raw:
        return None, False
    text = _extract_json_text(raw)
    parsed = _loads_llm_json(text)
    if parsed is not None:
        return parsed, False
    closed = _close_truncated(text)
    if closed:
        parsed = _loads_llm_json(closed)
        if parsed is not None:
            return parsed, True
    # Last resort: flat `"key": value` pairs. Covers output cut inside a value
    # where appending closers cannot produce valid JSON.
    fields = _flat_fields(raw)
    return (fields, True) if fields else (None, False)


def _extract_json_text(raw: str) -> str:
    raw = raw.strip()
    m = re.search(r"```json\s*\n(.+?)\n\s*```", raw, re.DOTALL)
    if not m:
        m = re.search(r"```\s*\n(.+?)\n\s*```", raw, re.DOTALL)
    if not m:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
    text = m.group(1) if m and m.lastindex else (m.group(0) if m else raw)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        text = text[start : end + 1]
    return text


def _loads_llm_json(text: str) -> dict[str, JsonValue] | None:
    fixed = re.sub(r",\s*([}\]])", r"\1", text)
    # When the LLM copies source text it may bring literal ASCII double quotes
    # into a string value unescaped -> escape and retry
    candidates = (text, fixed, _escape_inline_quotes(fixed))
    for cand in candidates:
        try:
            value = json.loads(
                cand, strict=False, object_pairs_hook=_prefer_first_nonempty
            )
        except json.decoder.JSONDecodeError:
            continue
        return value if isinstance(value, dict) else None
    return None


def _close_truncated(text: str) -> str | None:
    """Close an output cut mid-flight: terminate the open string, drop a dangling
    `key:` / comma, then append the missing brackets."""
    start = text.find("{")
    if start < 0:
        return None
    s = text[start:].rstrip()
    stack: list[str] = []
    in_str = esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
    if in_str:
        if esc:
            s += "\\"
        s += '"'
    s = s.rstrip()
    while s and s[-1] in ":,":
        s = s[:-1].rstrip()
    for ch in reversed(stack):
        s += "}" if ch == "{" else "]"
    return s


_FIELD_RE = re.compile(
    r'"([A-Za-z_][\w-]*)"\s*:\s*("(?:[^"\\]|\\.)*"?|true|false|null|-?\d+(?:\.\d+)?)',
    re.DOTALL,
)


def _flat_fields(raw: str) -> dict[str, JsonValue]:
    """Extract top-level scalar fields from a broken payload, keeping the first
    occurrence. Values cut mid-string are returned as-is (no closing quote)."""
    out: dict[str, JsonValue] = {}
    for key, token in _FIELD_RE.findall(raw):
        if token.startswith('"'):
            inner = token[1:-1] if token.endswith('"') and len(token) > 1 else token[1:]
            try:
                value = json.loads('"' + inner + '"')
            except json.decoder.JSONDecodeError:
                value = inner
        elif token == "true":
            value = True
        elif token == "false":
            value = False
        elif token == "null":
            value = None
        else:
            value = float(token) if "." in token else int(token)
        out.setdefault(key, value)
    return out


def _escape_inline_quotes(s: str) -> str:
    """Escape unescaped bare quotes inside string values as \\" (key-ending/value-ending quotes are unaffected)."""
    out: list[str] = []
    in_str = False
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if in_str:
            if c == "\\":
                out.append(c)
                if i + 1 < n:
                    out.append(s[i + 1])
                    i += 2
                    continue
            elif c == '"':
                j = i + 1
                while j < n and s[j] in " \t":
                    j += 1
                if j < n and s[j] in ",}]:":
                    in_str = False
                    out.append(c)
                else:
                    out.append('\\"')
            else:
                out.append(c)
        else:
            if c == '"':
                in_str = True
            out.append(c)
        i += 1
    return "".join(out)
