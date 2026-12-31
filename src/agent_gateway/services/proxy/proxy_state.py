"""Per-request proxy state."""

from dataclasses import dataclass, field
import json
import time
from typing import Any

from aiohttp import web
from agent_gateway.core.observability import Event
from agent_gateway.core import conventions, llm_contract
from agent_gateway.services.proxy.protocols import (
    detect_format,
    format_from_path,
    provider_path,
)
from agent_gateway.services.proxy.proxy_rule_injection import _inject_system_prompt
from agent_gateway.services.proxy.proxy_provider import (
    api_format_of,
)
from agent_gateway.services.proxy.proxy_request_profiles import (
    RequestPolicy,
    apply_request_policy,
    resolve_request_policy,
)
from agent_gateway.services.proxy.proxy_config import (
    GATEWAY_ERROR_KEY,
    ProxyConfig,
    _logged_first_body,
    _match_provider,
    _upstream_path,
    get_proxy_config,
    logger,
)
from agent_gateway.services.proxy.proxy_local_classifier import (
    handle_local_classifier,
)
from agent_gateway.services.proxy.proxy_models import _handle_models
from agent_gateway.services.proxy.proxy_rewrite import _apply_rewrites, _forward


@dataclass
class _ProxyState:
    """Everything the forwarding stages share; filled in by `_prepare_request`."""

    request: web.Request
    path: str
    api_format: str
    provider: dict[str, Any]
    provider_format: str
    request_body: dict[str, Any]
    requested_model: str
    body_bytes: bytes
    record_request_body: dict[str, Any]
    note_parts: list[str]
    upstream: str
    #: Transparent entry (`/raw/*`): skip every content rewrite, recording still applies.
    raw: bool
    #: 实际命中的 provider 与选择原因，写入 api_usage 供追溯路由。
    route_tier: str
    route_reason: str
    route_detail: str
    #: 命中的请求策略；None 表示默认处理。
    proxy_config: ProxyConfig
    policy: RequestPolicy | None = None
    #: Model actually sent upstream after alias/classifier resolution (billing key).
    upstream_model: str = ""
    #: Model used for provider matching after request-policy overrides.
    routing_model: str = ""
    #: Note prefix: the originally requested model when it matched, else upstream_model.
    note_model: str = ""
    request_started_at: float = field(default_factory=time.time)

    @property
    def skip_rewrites(self) -> bool:
        """True when content rewrites are bypassed."""
        return (
            self.raw
            or self.api_format == "responses"
            or bool(self.policy and self.policy.bypass_rewrites)
        )


async def handle_proxy(request: web.Request) -> web.StreamResponse:
    """Forward the request to the upstream API, returning the response in a streaming manner."""
    cfg = get_proxy_config()
    if not cfg.providers:
        return web.json_response(
            {"error": "MODEL_PROXY_PROVIDERS not configured"},
            status=503,
        )

    raw = request.path.startswith("/raw/")
    path = _upstream_path(request.path)
    if request.method == "GET" and path == "v1/models":
        return await _handle_models(request)
    started = time.time()
    state = await _prepare_request(request, path, raw=raw, cfg=cfg)
    state.request_started_at = started
    local_response = handle_local_classifier(state)
    if local_response is not None:
        return local_response
    strict = cfg.strict_routing or (
        request.headers.get(llm_contract.INTERNAL_ROUTE_HEADER, "")
        == llm_contract.INTERNAL_ROUTE_STRICT
    )
    if strict and state.route_reason == "default_provider":
        message = (
            f"Model '{state.routing_model}' is not matched by any configured "
            "model proxy provider"
        )
        request[GATEWAY_ERROR_KEY] = {
            "error_type": "ModelNotRouted",
            "error_message": message,
        }
        return web.json_response(
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": conventions.ERROR_MODEL_NOT_ROUTED,
                    "message": message,
                }
            },
            status=400,
        )
    _apply_rewrites(state)
    return await _forward(state)


async def _prepare_request(
    request: web.Request,
    path: str,
    *,
    raw: bool = False,
    cfg: ProxyConfig | None = None,
) -> _ProxyState:
    cfg = cfg if cfg is not None else get_proxy_config()
    """Read the body, resolve the protocol/provider, inject rules, and capture the record copy."""
    # Read the request body
    body_bytes = await request.read()
    request_body: dict[str, Any] = {}
    try:
        request_body = json.loads(body_bytes) if body_bytes else {}
    except json.JSONDecodeError:
        pass

    # Client API format: **entry path takes priority** (protocol declaration); only when the
    # path does not indicate the protocol does it fall back to the request-body heuristic.
    # When the two disagree, log format_mismatch and **do not silently trust either** — the
    # disagreement itself is a signal (the client used a non-standard path, or the heuristic
    # misjudged), and silence would make the wrong conversion unattributable.
    api_format = format_from_path(path)
    if api_format is None:
        api_format = detect_format(request_body)
    else:
        by_body = detect_format(request_body)
        if by_body != api_format:
            logger.warning(
                json.dumps(
                    {
                        "msg": Event.FORMAT_MISMATCH,
                        "path": request.path,
                        "by_path": api_format,
                        "by_body": by_body,
                        "effect": "use the path criterion",
                    }
                )
            )

    requested_model = str(request_body.get("model") or "")
    policy = resolve_request_policy(
        request_body, request.headers, context=cfg.context, api_format=api_format
    )
    if policy is not None:
        apply_request_policy(policy, request_body, api_format)
    routing_model = str(request_body.get("model") or "")
    provider, upstream_model, route_reason = _match_provider(routing_model, cfg)
    request_body["model"] = upstream_model
    route_tier = str(provider.get("name") or "").strip() or "unknown"
    if route_reason == "default_provider":
        logger.warning(
            json.dumps(
                {
                    "msg": Event.ROUTE_FALLBACK,
                    "requested": requested_model,
                    "provider": route_tier,
                    "upstream_model": upstream_model,
                }
            )
        )
    route_detail = f"requested={requested_model or '<empty>'}"
    if route_reason == "alias_match":
        route_detail += f" upstream={upstream_model}"
    if policy is not None and policy.model and policy.model != requested_model:
        route_detail += f" override={policy.model}"

    provider_format = api_format_of(provider)
    body_bytes = json.dumps(request_body).encode()

    # Build the upstream URL. The entry forms are already normalized in `path`; when the
    # provider's protocol differs, the endpoint path must follow the provider (a converted
    # body sent to the client protocol's path hits a non-existent endpoint upstream).
    # e.g. client anthropic "v1/messages" + openai provider → provider.url/v1/chat/completions
    upstream = f"{provider['url']}/{provider_path(path, provider_format)}"
    if request.query_string:
        upstream += f"?{request.query_string}"

    # Rules: full block on every real user input when rewrites are allowed.
    rule_count = 0
    skip_rewrites = (
        raw or api_format == "responses" or bool(policy and policy.bypass_rewrites)
    )
    if not skip_rewrites:
        injected, rule_count = _inject_system_prompt(request_body, cfg.context)
        if injected is not None:
            body_bytes = injected

    # First-request log: output the full body after injection, to verify the system prompt takes effect
    global _logged_first_body
    if not _logged_first_body:
        _logged_first_body = True
        try:
            parsed = json.loads(body_bytes)
            # Output only the system field, the injected rule count, and model, to avoid flooding
            log_body = {
                "model": parsed.get("model", ""),
                "rule_count": rule_count,
                "system": (
                    parsed.get("system")
                    if api_format == "anthropic"
                    else parsed.get("messages", [{}])[0]
                ),
            }
            logger.info(
                json.dumps(
                    {
                        "msg": Event.FIRST_REQUEST_BODY,
                        "api_format": api_format,
                        "body_debug": log_body,
                    }
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                json.dumps({"msg": Event.FIRST_BODY_LOG_FAILED, "error": str(e)})
            )

    # Record the original (post-injection) request body before conversion, for record_usage
    # context extraction (the structure is the client format)
    record_request_body = json.loads(body_bytes) if body_bytes else {}

    # The list of rewrites triggered this turn, for the response-side "applied: …" append
    note_parts: list[str] = []
    return _ProxyState(
        request=request,
        path=path,
        api_format=api_format,
        provider=provider,
        provider_format=provider_format,
        request_body=request_body,
        requested_model=requested_model,
        body_bytes=body_bytes,
        record_request_body=record_request_body,
        note_parts=note_parts,
        upstream=upstream,
        raw=raw,
        route_tier=route_tier,
        route_reason=route_reason,
        route_detail=route_detail,
        policy=policy,
        proxy_config=cfg,
        upstream_model=upstream_model,
        routing_model=routing_model,
        note_model=(
            requested_model
            if requested_model
            and routing_model == requested_model
            and route_reason != "default_provider"
            else upstream_model
        ),
    )
