"""Single source for LLM failure taxonomy, retry policy and prompt folding."""

from __future__ import annotations

import re
from enum import StrEnum


class FailureKind(StrEnum):
    """Protocol-agnostic failure taxonomy shared by logs, errors and callers."""

    UNCONFIGURED = "unconfigured"
    TIMEOUT_READ = "timeout_read"
    TIMEOUT_CONNECT = "timeout_connect"
    TIMEOUT_WRITE = "timeout_write"
    TIMEOUT_POOL = "timeout_pool"
    CONNECTION = "connection"
    PROTOCOL = "protocol"
    HTTP_AUTH = "http_auth"
    HTTP_QUOTA = "http_quota"
    HTTP_RATE_LIMIT = "http_rate_limit"
    HTTP_CLIENT = "http_client"
    HTTP_SERVER = "http_server"
    INVALID_RESPONSE = "invalid_response"
    NO_CHOICES = "no_choices"
    NO_CONTENT = "no_content"
    EMPTY = "empty"
    TRUNCATED = "truncated"
    UNKNOWN = "unknown"


LLM_FAILURE_KINDS: tuple[str, ...] = tuple(kind.value for kind in FailureKind)

RETRYABLE_KINDS: tuple[str, ...] = (
    FailureKind.TIMEOUT_READ.value,
    FailureKind.TIMEOUT_CONNECT.value,
    FailureKind.TIMEOUT_WRITE.value,
    FailureKind.TIMEOUT_POOL.value,
    FailureKind.CONNECTION.value,
    FailureKind.PROTOCOL.value,
    FailureKind.HTTP_RATE_LIMIT.value,
    FailureKind.HTTP_SERVER.value,
)
RETRYABLE_KINDS_SET: frozenset[str] = frozenset(RETRYABLE_KINDS)

SWIFT_LLM_FAILURE_KINDS: tuple[str, ...] = (
    "unconfigured",
    "timeout_read",
    "timeout_connect",
    "timeout_write",
    "timeout_pool",
    "connection",
    "protocol",
    "cancelled",
    "http_auth",
    "http_quota",
    "http_rate_limit",
    "http_client",
    "http_server",
    "invalid_response",
    "empty",
    "invalid_url",
    "encode_failed",
    "unknown",
)

MAX_RETRY_ATTEMPTS = 2
DEFAULT_RETRY_DELAY = 0.5
DEFAULT_RETRY_503_MAX = 2
DEFAULT_RETRY_503_DELAY = DEFAULT_RETRY_DELAY

HTTP_STATUS_AUTH: tuple[int, ...] = (401, 403)
HTTP_STATUS_QUOTA: tuple[int, ...] = (402,)
HTTP_STATUS_RATE_LIMIT: tuple[int, ...] = (429,)
HTTP_STATUS_SERVER_MIN = 500
HTTP_STATUS_SERVER_MAX = 599
HTTP_STATUS_DEFAULT_KIND = FailureKind.HTTP_CLIENT.value

SYSTEM_PROMPTS_DELIMITER = "---system_prompts"
CONTENT_DELIMITER = "---content"
SYSTEM_PROMPT_FOLD_FORMAT = (
    f"{SYSTEM_PROMPTS_DELIMITER}\n{{system}}\n{SYSTEM_PROMPTS_DELIMITER}\n\n"
    f"{CONTENT_DELIMITER}\n{{content}}\n{CONTENT_DELIMITER}"
)
_FOLD_PLACEHOLDER_RE = re.compile(r"\{(system|content)\}")

#: Internal LLM calls go through the local token proxy. The token authenticates
#: trusted child processes for named-tenant deployments; the route header asks
#: the proxy to reject an unmatched model instead of silently using providers[0].
INTERNAL_TOKEN_ENV = "GATEWAY_INTERNAL_TOKEN"
INTERNAL_TOKEN_HEADER = "X-Gateway-Internal-Token"
INTERNAL_ROUTE_HEADER = "X-Gateway-Internal-Route"
INTERNAL_ROUTE_STRICT = "strict"


def failure_kind_for_status(status: int) -> FailureKind:
    if status in HTTP_STATUS_AUTH:
        return FailureKind.HTTP_AUTH
    if status in HTTP_STATUS_QUOTA:
        return FailureKind.HTTP_QUOTA
    if status in HTTP_STATUS_RATE_LIMIT:
        return FailureKind.HTTP_RATE_LIMIT
    if HTTP_STATUS_SERVER_MIN <= status <= HTTP_STATUS_SERVER_MAX:
        return FailureKind.HTTP_SERVER
    return FailureKind(HTTP_STATUS_DEFAULT_KIND)


def fold_system_prompt(system_text: str, content: str) -> str:
    values = {"system": system_text, "content": content}
    return _FOLD_PLACEHOLDER_RE.sub(
        lambda match: values[match.group(1)], SYSTEM_PROMPT_FOLD_FORMAT
    )
