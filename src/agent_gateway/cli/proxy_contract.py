"""Token proxy route, protocol, provider and usage contract."""

from __future__ import annotations

from typing import Any

from agent_gateway.core import storage
from agent_gateway.core.config_schema import config_ref
from agent_gateway.core.observability import TABLE_FIELDS
from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DEFAULT_PROXY_PORT,
    ERROR_NAMESPACES,
    TRACE_ID_HEADER,
    TRACE_ID_PATTERN,
)
from agent_gateway.llm import client as llm_client
from agent_gateway.services.proxy import proxy_config, proxy_provider
from agent_gateway.services.proxy.protocols import get_protocol, protocol_names
from agent_gateway.services.proxy.proxy_routes_spec import PROXY_ROUTE_SPECS

__all__ = ["proxy_contract"]

_ROUTE_META: dict[str, dict[str, Any]] = {
    "/health": {
        "kind": "health",
        "methods": ["*"],
        "streaming": False,
        "sse": False,
        "response_fields": {"status": "ok"},
    },
    "/usage/summary": {
        "kind": "usage",
        "methods": ["GET"],
        "streaming": False,
        "sse": False,
        "request_query": {
            "days": {"type": "integer", "default": 7, "min": 1, "max": 90}
        },
        "response_fields": {
            "input_tokens": "integer",
            "output_tokens": "integer",
            "cache_read_tokens": "integer",
            "total_requests": "integer",
            "invalid_requests": "integer",
        },
    },
    "/usage/tools": {
        "kind": "usage",
        "methods": ["GET"],
        "streaming": False,
        "sse": False,
        "request_query": {
            "days": {"type": "integer", "default": 7, "min": 1, "max": 90}
        },
        "response_fields": {
            "days": "integer",
            "total_calls": "integer",
            "legacy_calls": "integer",
            "tools": "array<{name,calls,legacy_calls}>",
        },
    },
    "/usage/layers": {
        "kind": "usage",
        "methods": ["GET"],
        "streaming": False,
        "sse": False,
        "request_query": {
            "level": {"type": "string", "default": "core"},
            "limit": {"type": "integer", "default": 50, "min": 0},
            "offset": {"type": "integer", "default": 0, "min": 0},
        },
        "response_fields": {
            "core_item": [
                "id",
                "timestamp",
                "user_input",
                "output",
                "input_tokens",
                "output_tokens",
                "stop_reason",
                "latency_ms",
                "model",
            ],
            "process_item": [
                "id",
                "timestamp",
                "tool_name",
                "tool_names",
                "input_tokens",
                "output_tokens",
                "latency_ms",
                "parent_id",
            ],
            "other_item": [
                "id",
                "timestamp",
                "level",
                "input",
                "output",
                "input_tokens",
                "output_tokens",
                "stop_reason",
                "latency_ms",
                "tool_name",
                "tool_names",
            ],
        },
    },
    "/open/{path:.*}": {
        "kind": "proxy",
        "methods": ["*"],
        "streaming": True,
        "sse": True,
        "entry": "open",
        "rewrite": True,
    },
    "/raw/{path:.*}": {
        "kind": "proxy",
        "methods": ["*"],
        "streaming": True,
        "sse": True,
        "entry": "raw",
        "rewrite": False,
    },
    "/v1/{path:.*}": {
        "kind": "proxy",
        "methods": ["*"],
        "streaming": True,
        "sse": True,
        "entry": "v1",
        "rewrite": True,
    },
}


def _provider_path_map() -> dict[str, str]:
    """Derive client-path → provider-path entries from the adapters' convert_path."""
    mapping: dict[str, str] = {}
    sample_paths = (
        "v1/messages",
        "v1/chat/completions",
        "v1/completions",
        "v1/responses",
    )
    formats = protocol_names()
    for name in formats:
        adapter = get_protocol(name)
        for path in sample_paths:
            for target in formats:
                if target == name:
                    continue
                converted = adapter.convert_path(path, target)
                if converted != path:
                    mapping[f"{path}->{target}"] = converted
    return mapping


def proxy_contract() -> dict[str, Any]:
    routes = []
    for spec in PROXY_ROUTE_SPECS:
        meta = _ROUTE_META.get(spec["path"], {})
        method = spec["method"]
        methods = ["*"] if method == "*" else [method]
        route = {
            "path": spec["path"],
            "methods": methods,
            "handler": spec["handler"],
            "kind": meta.get("kind", "proxy"),
            "streaming": bool(meta.get("streaming")),
            "sse": bool(meta.get("sse")),
        }
        if meta.get("entry"):
            route["entry"] = meta["entry"]
            route["rewrite"] = meta["rewrite"]
        if meta.get("request_query"):
            route["request"] = {"query": meta["request_query"]}
        if meta.get("response_fields"):
            route["response"] = {"format": "json", "fields": meta["response_fields"]}
        if route["kind"] == "proxy":
            route["request"] = {
                "method": "client method forwarded",
                "path": "path normalized into upstream",
                "headers": "client headers forwarded except host/content-length/transfer-encoding/accept-encoding",
                "body": "anthropic|openai|responses JSON; /raw bypasses content rewrites",
            }
            route["response"] = {
                "format": "streaming pass-through or JSON",
                "streaming": "SSE when client requests stream",
                "sse": True,
                "header": TRACE_ID_HEADER,
            }
        routes.append(route)
    proxy_ns = sorted(ERROR_NAMESPACES["proxy"])
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "entry": {
            "module": "agent_gateway.services.proxy.token_proxy",
            "bootstrap": (
                'python -c "import sys; from agent_gateway.services.proxy.token_proxy '
                'import main; sys.exit(main())"'
            ),
            "bind_host": "127.0.0.1",
            "port_config_key": "server.proxy.port",
            "port_env": "MODEL_PROXY_PORT",
            "port_env_runtime": True,
            "module_default_port": DEFAULT_PROXY_PORT,
            "max_request_body_bytes": 64 * 1024 * 1024,
        },
        "routes": routes,
        "entry_paths": {
            "/v1": {"mode": "native", "rewrite": True},
            "/open": {"mode": "legacy_alias", "rewrite": True},
            "/raw": {"mode": "transparent_no_rewrite", "rewrite": False},
        },
        "path_normalization": {
            "strip_prefixes": ["/open/", "/raw/"],
            "leading_slash_removed": True,
            "anthropic_prefixes": list(get_protocol("anthropic").path_prefixes),
            "openai_prefixes": list(get_protocol("openai").path_prefixes),
            "responses_prefixes": list(get_protocol("responses").path_prefixes),
            "provider_path_map": _provider_path_map(),
        },
        "models_discovery": {
            "path": "/v1/models",
            "alias_path": "/open/v1/models",
            "methods": ["GET"],
            "schema_selection": {
                "anthropic-version header": "anthropic",
                "Authorization Bearer": "openai",
                "fallback": "anthropic",
            },
            "responses": {
                "anthropic": {
                    "fields": ["data", "has_more", "first_id", "last_id"],
                    "item_fields": ["type", "id", "display_name", "created_at"],
                },
                "openai": {
                    "fields": ["object", "data"],
                    "item_fields": ["id", "object", "created", "owned_by"],
                },
            },
        },
        "request": {
            "protocols": list(protocol_names()),
            "body": (
                "JSON object (anthropic messages, openai chat/completions "
                "or openai responses)"
            ),
            "streaming": {
                "requested_by": "body.stream",
                "response_content_type": "text/event-stream",
                "format": "SSE",
            },
            "non_streaming": {"content_type": "application/json"},
            "headers": {
                "forwarded": "all client headers except host, content-length, transfer-encoding, accept-encoding",
                "accept_encoding_injected": proxy_config.UPSTREAM_ACCEPT_ENCODING,
                "anthropic_version_default": proxy_config.DEFAULT_ANTHROPIC_VERSION,
                "provider_auth": {
                    "openai": "Authorization: Bearer <provider api_key>",
                    "responses": "Authorization: Bearer <provider api_key>",
                    "anthropic": "x-api-key: <provider api_key>",
                },
                "trace_header": TRACE_ID_HEADER,
            },
            "upstream_timeout": {
                "total": 300,
                "sock_connect": 10,
                "sock_read": 120,
            },
            "retry": {
                "status": 503,
                "max": llm_client.DEFAULT_RETRY_503_MAX,
                "delay_seconds": llm_client.DEFAULT_RETRY_503_DELAY,
            },
            "rewrites": {
                "enabled_prefixes": ["/v1/", "/open/"],
                "disabled_prefixes": ["/raw/"],
                "steps": [
                    "tool_output_dedup",
                    "output_filter",
                    "note_strip",
                    "protocol_conversion",
                ],
                "request_profiles": "proxy_request_profiles.PROFILES",
            },
        },
        "response": {
            "modes": {
                "json": "application/json pass-through or protocol conversion",
                "sse": "text/event-stream pass-through with optional note injection",
            },
            "headers": {
                "trace": {
                    "name": TRACE_ID_HEADER,
                    "pattern": TRACE_ID_PATTERN,
                    "always_set_by_middleware": True,
                },
            },
            "status_codes": [200, 400, 401, 402, 403, 404, 410, 429, 500, 502, 503],
            "errors": {
                "proxy_not_configured": {
                    "http_status": 503,
                    "legacy_body": {"error": "MODEL_PROXY_PROVIDERS not configured"},
                },
                "upstream_error": {
                    "http_status": 502,
                    "legacy_body": {"error": "upstream_error: <detail>"},
                },
                "model_not_routed": {
                    "http_status": 400,
                    "body": {
                        "error": {
                            "type": "invalid_request_error",
                            "code": "model_not_routed",
                            "message": "string",
                        }
                    },
                },
                "legacy_error_shape": {"error": "string"},
                "conventions_namespace": "proxy",
                "registered_codes": proxy_ns,
            },
            "logging": {
                "gateway_log_table": "gateway_log",
                "fields": list(TABLE_FIELDS["gateway_log"]),
                "slow_request_ms": 60_000,
            },
        },
        "provider_schema": {
            "config_contract": "config.json",
            "routing": {
                "alias": "body.model matches a provider alias -> that provider; upstream model becomes the alias target",
                "match": "body.model in provider.models -> that provider; upstream model keeps requested value",
                "fallback": "providers[0] with its models[0]",
                "strict": "server.proxy.strictRouting or internal strict header rejects models unmatched after policy override with 400 model_not_routed; local classifier short-circuit runs first",
            },
            "provider_fields": {
                proxy_provider.KEY_NAME: {"type": "string", "required": True},
                proxy_provider.KEY_URL: {"type": "string", "required": True},
                proxy_provider.KEY_API_FORMAT: {
                    "type": "string",
                    "enum": list(protocol_names()),
                    "default": "anthropic",
                },
                proxy_provider.KEY_API_KEY: {
                    "type": "string",
                    "required": False,
                },
                proxy_provider.KEY_ALIASES: {
                    "type": "object",
                    "additional_properties": "string",
                    "required": False,
                },
                proxy_provider.KEY_MODELS: {"type": "array<string>", "required": True},
            },
            "required_keys": list(proxy_provider.REQUIRED_KEYS),
            "yaml_shape": {
                "location": "server.proxy.providers",
                "field_style": "camelCase",
                "fields": ["name", "url", "apiFormat", "apiKey", "aliases", "models"],
            },
            "env_shape": {
                "env": "MODEL_PROXY_PROVIDERS",
                "serialization": "json",
                "field_style": "snake_case",
                "fields": ["name", "url", "api_format", "api_key", "aliases", "models"],
            },
            "config_keys": {
                path: config_ref(
                    path,
                    fields=(
                        "path",
                        "type",
                        "default",
                        "owner",
                        "env",
                        "env_serialization",
                        "yaml_fallback",
                    ),
                )
                for path in (
                    "server.proxy.providers",
                    "server.proxy.classifierModel",
                    "server.proxy.classifierAdapters",
                    "server.proxy.clientText",
                    "server.proxy.outputFilter",
                    "server.proxy.toolOutputDedup",
                    "server.proxy.responseAnnotationEnabled",
                    "server.proxy.strictRouting",
                    "server.proxy.contextWarnTokens",
                )
            },
            "config_file": "config.json",
            "classifier_adapters": {
                "env": "MODEL_PROXY_CLASSIFIER_ADAPTERS",
                "fields": [
                    "id",
                    "name",
                    "builtin",
                    "enabled",
                    "api_format",
                    "clients",
                    "request",
                    "extract",
                    "response",
                    "rewrite_instruction",
                ],
                "client_fields": ["name", "user_agent_contains", "header_present"],
                "request_fields": [
                    "bypass_rewrites",
                    "rewrite_prompt",
                    "local_only",
                    "disable_thinking",
                    "min_max_tokens",
                    "temperature",
                    "max_messages",
                    "allow_stream",
                    "allow_tools",
                ],
                "extract_fields": [
                    "message_role",
                    "text_block_type",
                    "transcript_start_tag",
                    "transcript_end_tag",
                    "skip_keys",
                ],
                "response_fields": [
                    "severity_tag",
                    "category_tag",
                    "thinking_tag",
                    "threshold",
                    "max_severity",
                    "category_pattern",
                    "pass_stop_reasons",
                    "refusal_stop_reason",
                    "default_block_category",
                ],
            },
            "client_text": {
                "env": "MODEL_PROXY_CLIENT_TEXT",
                "fields": [
                    "continuation_prefixes",
                    "summary_prefixes",
                    "injected_tags",
                ],
            },
            "output_filter": {
                "env": "MODEL_PROXY_OUTPUT_FILTER",
                "fields": [
                    "enabled",
                    "max_bytes",
                    "format_compress",
                    "fold_repeated_lines",
                    "bypass_tools",
                    "shell_tools",
                    "rules",
                ],
            },
        },
        "usage": {
            "tables": {
                "api_usage": storage.TOKEN_USAGE_DB,
                "tool_output": storage.TOOL_OUTPUT_DB,
            },
            "retention_days": {"api_usage": 90, "tool_output": 5, "gateway_log": 90},
            "layers_levels": ["core", "process", "other"],
            "status_codes": [200, 500],
        },
        "conventions": {
            "file": "conventions.json",
            "error_namespace": "proxy",
            "error_codes": proxy_ns,
            "trace_header": TRACE_ID_HEADER,
            "trace_id_pattern": TRACE_ID_PATTERN,
            "time_format": "UTC RFC3339 milliseconds",
            "domain_statuses_ref": "conventions.json domain_statuses",
        },
    }
