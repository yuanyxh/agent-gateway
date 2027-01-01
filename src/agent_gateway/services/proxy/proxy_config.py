"""Proxy configuration, provider routing, and shared HTTP session."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import aiohttp
from aiohttp import web
from agent_gateway.core.observability import Event
from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import (
    TenantContext,
    current_tenant_context,
)
from agent_gateway.services.proxy.proxy_provider import (
    aliases_of,
    missing_keys,
)


@dataclass(frozen=True)
class ProxyConfig:
    port: int
    providers_json: str
    providers: tuple[dict[str, Any], ...]
    classifier_adapters_json: str
    tool_output_dedup_enabled: bool
    output_filter_json: str
    response_note_enabled: bool
    strict_routing: bool
    classifier_model: str
    client_text: str
    context_warn_tokens: int
    context: TenantContext

    @classmethod
    def from_config(cls, context: TenantContext | None = None) -> ProxyConfig:
        if context is not None:
            ctx = context
        else:
            bound = current_tenant_context()
            ctx = bound if bound is not None else TenantContext.default_local()
        port = config.model_proxy_port(ctx)
        providers_json = config.proxy_providers_text(ctx)
        return cls(
            port=port,
            providers_json=providers_json,
            providers=tuple(_load_providers(providers_json)),
            classifier_adapters_json=config.proxy_classifier_adapters_text(ctx),
            tool_output_dedup_enabled=config.proxy_tool_output_dedup(ctx),
            output_filter_json=config.proxy_output_filter_text(ctx),
            response_note_enabled=config.proxy_response_annotation_enabled(ctx),
            strict_routing=config.proxy_strict_routing(ctx),
            classifier_model=config.proxy_classifier_model(ctx),
            client_text=config.proxy_client_text_text(ctx),
            context_warn_tokens=config.proxy_context_warn_tokens(ctx),
            context=ctx,
        )


def get_proxy_config(context: TenantContext | None = None) -> ProxyConfig:
    return ProxyConfig.from_config(context)


#: Compression encodings declared by the proxy when forwarding upstream.
#: Declare only what this process can decode; an undecodable encoding drops the
#: response and its real upstream status code.
UPSTREAM_ACCEPT_ENCODING = "gzip, deflate, br, zstd"

logger = setup_logging("token_proxy", json_format=True)

#: 代理在响应阶段写入、由网关日志中间件读取的错误详情。
GATEWAY_ERROR_KEY = web.RequestKey("gateway_error", dict)

#: Strong-reference pool for background tasks. asyncio's event loop holds only **weak
#: references** to create_task; under fire-and-forget usage a task may be garbage-collected
#: before it finishes, manifesting as randomly lost usage records (the official docs
#: explicitly require saving the reference). A completion callback releases it in time.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()

#: Process-wide upstream connection pool: a per-request ClientSession discards the TCP/TLS
#: connection, paying a full handshake before the first token on every request.
_SESSION: aiohttp.ClientSession | None = None


def _get_session() -> aiohttp.ClientSession:
    global _SESSION
    if _SESSION is None or _SESSION.closed:
        _SESSION = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=64, ttl_dns_cache=300)
        )
    return _SESSION


class _SharedSession:
    """Async context manager yielding the shared session, **closing nothing** on exit.

    It exists only so the forwarding body keeps its indentation — that line used to be
    `async with aiohttp.ClientSession() as session:`, building and tearing down a pool per
    request. Reading the global needs no lock: `_get_session` never awaits.
    """

    async def __aenter__(self) -> aiohttp.ClientSession:
        return _get_session()

    async def __aexit__(self, *_exc: object) -> bool:
        return False


async def _close_session(_app: web.Application) -> None:
    global _SESSION
    session, _SESSION = _SESSION, None
    if session is not None and not session.closed:
        await session.close()


def _load_providers(providers_json: str | None = None) -> list[dict[str, Any]]:
    if providers_json is None:
        providers_json = config.proxy_providers_text()
    if not providers_json:
        return []
    try:
        parsed = json.loads(providers_json)
    except json.JSONDecodeError:
        logger.warning(
            json.dumps({"msg": Event.PROVIDERS_JSON_INVALID, "error": "bad JSON"})
        )
        return []

    # A provider missing keys cannot be routed to the expected model. If it is not reported
    # at load time, it only manifests as "the request is silently forwarded to providers[0]"
    # — which looks like a routing logic error but is actually a broken config surface.
    out: list[dict[str, Any]] = []
    for p in parsed:
        if not isinstance(p, dict) or not p.get("url"):
            continue
        absent = missing_keys(p)
        if absent:
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.PROVIDER_CONFIG_MISSING,
                        "provider": p.get("name", ""),
                        "keys": absent,
                        "effect": "this provider may not route to the expected model",
                    }
                )
            )
        out.append(p)
    return out


def _match_provider(
    model: str, cfg: ProxyConfig | None = None
) -> tuple[dict[str, Any], str, str]:
    """Route by provider aliases, then body.model, then providers[0]."""
    cfg = cfg if cfg is not None else get_proxy_config()
    providers = list(cfg.providers)
    for p in providers:
        aliases = aliases_of(p)
        if model in aliases:
            return p, aliases[model], "alias_match"
    for p in providers:
        if model in p.get("models", []):
            return p, model, "model_match"
    if providers:
        default = providers[0]
        models = default.get("models") or ["unknown"]
        return default, models[0], "default_provider"
    raise ValueError("no proxy providers configured")


_logged_first_body: bool = False


#: Entry paths are normalized by `_upstream_path` before protocol detection in
#: `services/proxy/protocols` (adapters own their path prefixes and conversions).


def _upstream_path(request_path: str) -> str:
    """Client request path → upstream relative path (the part after provider.url).

    `/open/v1/messages` → `v1/messages`; `/v1/messages` → `v1/messages`;
    `/raw/v1/messages` → `v1/messages`. `/open` is the legacy compatibility entry (users
    who configured `ANTHROPIC_BASE_URL=.../open/v1`), `/v1` is the protocol-native entry,
    `/raw` is the transparent entry (no content rewrites); all three are normalized here
    and the subsequent logic faces only one form.
    """
    for entry in ("/open/", "/raw/"):
        if request_path.startswith(entry):
            return request_path[len(entry) :]
    return request_path.lstrip("/")


#: Anthropic API requires this header; clients of the other protocol do not send it.
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
