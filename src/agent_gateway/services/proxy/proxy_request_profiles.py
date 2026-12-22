"""Per-request policy profiles: model override and content-rewrite bypass.

A profile matches a request shape (and optional client fingerprint) and returns
a `RequestPolicy` applied before provider routing. New kinds of special requests
only need a new entry in `PROFILES`; core stages consume `RequestPolicy` alone.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.services.proxy import proxy_config
from agent_gateway.services.proxy.proxy_client import (
    HeaderSource,
    _header,
    matches_accel_client,
)

logger = setup_logging("token_proxy", json_format=True)


@dataclass(frozen=True)
class RequestPolicy:
    """Actions a matched profile applies to one request."""

    name: str
    bypass_rewrites: bool = False
    model: str | None = None
    disable_thinking: bool = False


@dataclass(frozen=True)
class RequestProfile:
    """Matcher plus the policy returned when it matches."""

    matches: Callable[[dict[str, Any], HeaderSource], bool]
    policy: RequestPolicy | Callable[[], RequestPolicy]


def resolve_request_policy(
    body: dict[str, Any], headers: HeaderSource
) -> RequestPolicy | None:
    """Return the first matching profile policy, or None for default handling."""
    for profile in PROFILES:
        if profile.matches(body, headers):
            policy = profile.policy
            return policy() if callable(policy) else policy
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
        logger.debug(
            json.dumps(
                {
                    "msg": "profile_model_override",
                    "profile": policy.name,
                    "from": original,
                    "to": policy.model,
                }
            )
        )
    if policy.disable_thinking:
        _disable_thinking(body, api_format)
        changed = True
    return changed


def _disable_thinking(body: dict[str, Any], api_format: str) -> None:
    if api_format == "anthropic":
        body["thinking"] = {"type": "disabled"}
        for key in ("reasoning_effort", "output_config"):
            body.pop(key, None)
    else:
        body.pop("reasoning_effort", None)


def _is_claude_classifier_shape(body: dict[str, Any]) -> bool:
    """Non-stream, no tools, at most two messages (with optional assistant prefill)."""
    if body.get("stream"):
        return False
    if body.get("tools"):
        return False
    return len(body.get("messages") or []) <= 2


def _match_claude_classifier(body: dict[str, Any], headers: HeaderSource) -> bool:
    client = matches_accel_client(headers, proxy_config.CLIENT_ACCEL)
    if not client:
        logger.info(
            json.dumps(
                {
                    "msg": "classifier_client_not_allowed",
                    "user_agent": _header(headers, "user-agent")[:80],
                }
            )
        )
        return False
    messages = body.get("messages") or []
    if not _is_claude_classifier_shape(body):
        logger.debug(
            json.dumps(
                {
                    "msg": "classifier_check_skip",
                    "client": client,
                    "model": body.get("model", ""),
                    "stream": body.get("stream"),
                    "tools": len(body.get("tools") or []),
                    "messages": len(messages),
                }
            )
        )
        return False
    logger.debug(
        json.dumps(
            {
                "msg": "classifier_thinking_disabled",
                "client": client,
                "model": body.get("model", ""),
                "messages": len(messages),
            }
        )
    )
    return True


def _claude_classifier_policy() -> RequestPolicy:
    return RequestPolicy(
        name="claude-classifier",
        bypass_rewrites=True,
        model=proxy_config.CLASSIFIER_MODEL or None,
        disable_thinking=True,
    )


#: Registry of special request profiles; order decides precedence.
PROFILES: tuple[RequestProfile, ...] = (
    RequestProfile(
        matches=_match_claude_classifier,
        policy=_claude_classifier_policy,
    ),
)
