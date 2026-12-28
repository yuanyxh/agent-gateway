"""Declarative safety-classifier request profiles and response guards."""

from __future__ import annotations

import json
from typing import Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.classifier.adapters import (
    ClassifierAdapter,
    load_adapters,
)
from agent_gateway.services.classifier.verdict import (
    adjust_classifier_request,
    guard_classifier_response,
    should_retry_classifier_response,
)
from agent_gateway.services.proxy import proxy_config
from agent_gateway.services.proxy.proxy_client import HeaderSource
from agent_gateway.services.proxy.proxy_request_profiles import (
    RequestPolicy,
    RequestProfile,
)

logger = setup_logging("token_proxy", json_format=True)


def _header(headers: HeaderSource, name: str) -> str:
    """Case-insensitive request header lookup."""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is not None:
        return str(value)
    try:
        for key in headers.keys():
            if isinstance(key, str) and key.lower() == name.lower():
                return str(headers[key])
    except Exception:
        pass
    return ""


def matches_adapter_client(
    headers: HeaderSource, adapter: ClassifierAdapter
) -> str | None:
    """Return the matched client name, or None when no client matches."""
    if not adapter.enabled:
        return None
    ua = _header(headers, "user-agent").lower()
    for matcher in adapter.clients:
        if not matcher.user_agent_contains and not matcher.header_present:
            continue
        if matcher.user_agent_contains and not any(
            value in ua for value in matcher.user_agent_contains
        ):
            continue
        if matcher.header_present and not all(
            _header(headers, header) for header in matcher.header_present
        ):
            continue
        return matcher.name or "unnamed"
    return None


def is_adapter_request_shape(body: dict[str, Any], adapter: ClassifierAdapter) -> bool:
    """Check the configured stream/tools/message-count request shape."""
    request = adapter.request
    if body.get("stream") and not request.allow_stream:
        return False
    if body.get("tools") and not request.allow_tools:
        return False
    messages = body.get("messages")
    return isinstance(messages, list) and len(messages) <= request.max_messages


def _match_adapter(
    body: dict[str, Any], headers: HeaderSource, adapter: ClassifierAdapter
) -> bool:
    if not adapter.enabled:
        return False
    client = matches_adapter_client(headers, adapter)
    if not client:
        if adapter.clients:
            logger.info(
                json.dumps(
                    {
                        "msg": Event.CLASSIFIER_CLIENT_NOT_ALLOWED,
                        "adapter": adapter.id,
                        "user_agent": _header(headers, "user-agent")[:80],
                    }
                )
            )
        return False
    messages = body.get("messages")
    if not is_adapter_request_shape(body, adapter):
        logger.info(
            json.dumps(
                {
                    "msg": Event.CLASSIFIER_CHECK_SKIP,
                    "adapter": adapter.id,
                    "client": client,
                    "model": body.get("model", ""),
                    "stream": body.get("stream"),
                    "tools": len(body.get("tools") or []),
                    "messages": len(messages) if isinstance(messages, list) else 0,
                }
            )
        )
        return False
    if adapter.request.disable_thinking:
        logger.info(
            json.dumps(
                {
                    "msg": Event.CLASSIFIER_THINKING_DISABLED,
                    "adapter": adapter.id,
                    "client": client,
                    "model": body.get("model", ""),
                    "messages": len(messages) if isinstance(messages, list) else 0,
                }
            )
        )
    return True


def _adapter_policy(
    adapter: ClassifierAdapter, context: TenantContext | None = None
) -> RequestPolicy:
    cfg = proxy_config.get_proxy_config(context)
    min_max_tokens = adapter.request.min_max_tokens

    def _adjust(body: dict[str, Any], api_format: str) -> None:
        adjust_classifier_request(
            body, api_format, min_max_tokens, temperature=adapter.request.temperature
        )

    def _guard(payload: bytes) -> bytes:
        return guard_classifier_response(payload, adapter)

    def _retry(payload: bytes) -> bool:
        return should_retry_classifier_response(payload, adapter)

    return RequestPolicy(
        name=adapter.id,
        bypass_rewrites=adapter.request.bypass_rewrites,
        model=cfg.classifier_model or None,
        disable_thinking=adapter.request.disable_thinking,
        adjust_body=_adjust,
        response_guard=_guard,
        response_retry=_retry,
        classifier_adapter=adapter,
    )


def load_classifier_profiles(
    context: TenantContext | None = None,
) -> tuple[RequestProfile, ...]:
    """Build request profiles for every enabled configured adapter."""
    cfg = proxy_config.get_proxy_config(context)
    adapters = load_adapters(cfg.classifier_adapters_json)
    profiles: list[RequestProfile] = []
    for adapter in adapters:
        if not adapter.enabled:
            continue

        def _matches(
            body: dict[str, Any],
            headers: HeaderSource,
            bound: ClassifierAdapter = adapter,
        ) -> bool:
            return _match_adapter(body, headers, bound)

        def _policy(
            ctx: TenantContext | None, bound: ClassifierAdapter = adapter
        ) -> RequestPolicy:
            return _adapter_policy(bound, ctx)

        profiles.append(
            RequestProfile(
                matches=_matches,
                policy=_policy,
                api_format=adapter.api_format,
            )
        )
    return tuple(profiles)
