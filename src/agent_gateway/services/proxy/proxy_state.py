"""Per-request proxy state."""

from dataclasses import dataclass
import json
from typing import Any

from aiohttp import web
from agent_gateway.core import project_config as project_config_loader
from agent_gateway.core import project_registry
from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import ScopeError
from agent_gateway.services.proxy.proxy_protocol import (
    _detect_api_format,
    _inject_system_prompt,
)
from agent_gateway.services.proxy.proxy_provider import (
    api_format_of,
)
from agent_gateway.services.proxy.proxy_request_profiles import (
    RequestPolicy,
    apply_request_policy,
    resolve_request_policy,
)
from agent_gateway.services.proxy.proxy_config import (
    ProxyConfig,
    _api_format_from_path,
    _logged_first_body,
    _provider_path,
    _resolve_provider,
    _upstream_path,
    get_proxy_config,
    logger,
)
from agent_gateway.services.proxy.proxy_models import _handle_models
from agent_gateway.services.proxy.proxy_rewrite import _apply_rewrites, _forward

_server_logger = setup_logging("server")


def _request_profile(request: web.Request, context: Any) -> str:
    header_profile = str(request.headers.get("X-Gateway-Profile") or "").strip()
    if header_profile:
        return header_profile
    raw_root = str(
        request.headers.get("X-Gateway-Project-Root")
        or request.headers.get("X-Project-Root")
        or ""
    ).strip()
    if not raw_root:
        return ""
    entry = project_registry.resolve_project_path(context, raw_root)
    project = project_config_loader.load_project_config(entry.root, context)
    return project.llm_provider_profile


def _log_profile(request: web.Request, context: Any, profile: str, model: str) -> None:
    payload = {
        "ts": format_utc_timestamp(),
        "msg": str(Event.LLM_PROFILE_RESOLVED),
        "event": str(Event.LLM_PROFILE_RESOLVED),
        "profile": profile,
        "tenant_id": str(getattr(context, "tenant_id", "") or ""),
        "model": model,
    }
    _server_logger.info(json.dumps(payload, ensure_ascii=False))


@dataclass
class _ProxyState:
    """Everything the forwarding stages share; filled in by `_prepare_request`."""

    request: web.Request
    path: str
    api_format: str
    provider: dict[str, Any]
    provider_format: str
    request_body: dict[str, Any]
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

    @property
    def skip_rewrites(self) -> bool:
        """True when content rewrites are bypassed (`/raw/*` or a profile)."""
        return self.raw or bool(self.policy and self.policy.bypass_rewrites)


async def handle_proxy(request: web.Request) -> web.StreamResponse:
    """Forward the request to the upstream API, returning the response in a streaming manner."""
    cfg = get_proxy_config()
    if not cfg.upstream_url and not cfg.providers:
        return web.json_response(
            {"error": "MODEL_PROXY_URL / MODEL_PROXY_PROVIDERS not configured"},
            status=503,
        )

    raw = request.path.startswith("/raw/")
    path = _upstream_path(request.path)
    if request.method == "GET" and path == "v1/models":
        return await _handle_models(request)
    try:
        state = await _prepare_request(request, path, raw=raw, cfg=cfg)
    except ScopeError as exc:
        if getattr(exc, "code", "") == "project_path_denied":
            return web.json_response(
                {
                    "error": "project_path_denied",
                    "error_code": "project_path_denied",
                    "detail": str(exc),
                },
                status=403,
            )
        raise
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
    api_format = _api_format_from_path(path)
    if api_format is None:
        api_format = _detect_api_format(request_body)
    else:
        by_body = _detect_api_format(request_body)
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

    requested_model = request_body.get("model", "")
    policy = resolve_request_policy(request_body, request.headers, context=cfg.context)
    if policy is not None:
        apply_request_policy(policy, request_body, api_format)
    routing_model = request_body.get("model", "")
    requested_profile = _request_profile(request, cfg.context)
    provider, upstream_model = _resolve_provider(
        routing_model, cfg, profile=requested_profile
    )
    request_body["model"] = upstream_model
    profile_matched = bool(
        requested_profile
        and str(provider.get("profile") or "").strip() == requested_profile
    )
    if requested_profile:
        _log_profile(
            request,
            cfg.context,
            requested_profile if profile_matched else "",
            upstream_model,
        )
    if not cfg.providers:
        route_tier = provider.get("name") or "legacy"
        route_reason = "legacy_upstream"
    else:
        route_tier = provider.get("name") or "unknown"
        matched = any(routing_model in p.get("models", []) for p in cfg.providers)
        if profile_matched:
            route_reason = "profile_match"
        else:
            route_reason = "model_match" if matched else "default_provider"
        if not profile_matched and not matched:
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
    if requested_profile:
        route_detail += f" profile={requested_profile or '<empty>'}"
    if policy is not None and policy.model and policy.model != requested_model:
        route_detail += f" override={policy.model}"

    provider_format = api_format_of(provider)
    body_bytes = json.dumps(request_body).encode()

    # Build the upstream URL. The entry forms are already normalized in `path`; when the
    # provider's protocol differs, the endpoint path must follow the provider (a converted
    # body sent to the client protocol's path hits a non-existent endpoint upstream).
    # e.g. client anthropic "v1/messages" + openai provider → provider.url/v1/chat/completions
    upstream = f"{provider['url']}/{_provider_path(path, provider_format)}"
    if request.query_string:
        upstream += f"?{request.query_string}"

    # Rules: full block on every real user input when rewrites are allowed.
    rule_count = 0
    skip_rewrites = raw or bool(policy and policy.bypass_rewrites)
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
    )
