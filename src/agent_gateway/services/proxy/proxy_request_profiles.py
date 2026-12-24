"""Per-request policy profiles: model override, rewrite bypass, response guards."""

from __future__ import annotations

from agent_gateway.core.observability import Event
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.proxy.proxy_client import HeaderSource

logger = setup_logging("token_proxy", json_format=True)

_BodyAdjuster = Callable[[dict[str, Any], str], None]
_ResponseGuard = Callable[[bytes], bytes]
_ResponseRetry = Callable[[bytes], bool]


@dataclass(frozen=True)
class RequestPolicy:
    """Actions a matched profile applies to one request."""

    name: str
    bypass_rewrites: bool = False
    model: str | None = None
    disable_thinking: bool = False
    adjust_body: _BodyAdjuster | None = None
    response_guard: _ResponseGuard | None = None
    response_retry: _ResponseRetry | None = None


@dataclass(frozen=True)
class RequestProfile:
    """Matcher plus the policy returned when it matches."""

    matches: Callable[[dict[str, Any], HeaderSource], bool]
    policy: RequestPolicy | Callable[[TenantContext | None], RequestPolicy]


def _active_profiles() -> tuple[RequestProfile, ...]:
    if PROFILES is not None:
        return PROFILES
    from agent_gateway.services.proxy.proxy_claude_classifier import (
        CLAUDE_CLASSIFIER_PROFILE,
    )

    return (CLAUDE_CLASSIFIER_PROFILE,)


def resolve_request_policy(
    body: dict[str, Any],
    headers: HeaderSource,
    *,
    context: TenantContext | None = None,
) -> RequestPolicy | None:
    """Return the first matching profile policy, or None for default handling."""
    for profile in _active_profiles():
        if profile.matches(body, headers):
            policy = profile.policy
            return policy(context) if callable(policy) else policy
    return None


def apply_request_policy(
    policy: RequestPolicy, body: dict[str, Any], api_format: str
) -> bool:
    """Apply body-level policy actions; returns True when the body changed."""
    changed = False
    if policy.model and body.get("model") != policy.model:
        original = body.get("model", "")
        body["model"] = policy.model
        changed = True
        logger.info(
            json.dumps(
                {
                    "msg": Event.PROFILE_MODEL_OVERRIDE,
                    "profile": policy.name,
                    "from": original,
                    "to": policy.model,
                }
            )
        )
    if policy.disable_thinking:
        _disable_thinking(body, api_format)
        changed = True
    if policy.adjust_body is not None:
        policy.adjust_body(body, api_format)
        changed = True
    return changed


def _disable_thinking(body: dict[str, Any], api_format: str) -> None:
    if api_format == "anthropic":
        body["thinking"] = {"type": "disabled"}
        for key in ("reasoning_effort", "output_config"):
            body.pop(key, None)
    else:
        body.pop("reasoning_effort", None)


PROFILES: tuple[RequestProfile, ...] | None = None
