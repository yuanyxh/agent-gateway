"""Standalone launch environment derived from the shared config accessors.

The host injects only runtime variables; every config-surface value is resolved
by `core.config` with env -> YAML -> default priority. This module builds the
same values for standalone `minod --serve` child processes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_gateway.core import config, paths
from agent_gateway.core.tenant import TenantContext
from agent_gateway.core.config import (
    embedder_idle_unload_configured,
    embedder_model_configured,
    proxy_classifier_adapters_text,
    proxy_client_text_text,
    proxy_classifier_model,
    proxy_context_warn_tokens,
    proxy_output_filter_text,
    proxy_providers_text,
    proxy_response_annotation_enabled,
    proxy_strict_routing,
    proxy_tool_output_dedup,
)


def _require_tenant_user(context: TenantContext | None) -> None:
    if context is None or context.tenant_id == "local":
        return
    if not context.user_id.strip():
        from agent_gateway.core.tenant import TenantError

        raise TenantError("GATEWAY_USER_ID is required for named tenants")


def config_root(context: TenantContext | None = None) -> Path:
    return Path(context.root) if context is not None else paths.gateway_home()


def mcp_enabled(context: TenantContext | None = None) -> bool:
    return config.yaml_value("server.mcp.enabled", False, context=context) is True


def proxy_enabled(context: TenantContext | None = None) -> bool:
    return config.yaml_value("server.proxy.enabled", False, context=context) is True


def _dumps(value: Any) -> str:
    rendered: str = __import__("json").dumps(value, ensure_ascii=False)
    return rendered


def mcp_environment(port: int, context: TenantContext | None = None) -> dict[str, str]:
    _require_tenant_user(context)
    root = config_root(context)
    env = {
        "MCP_PORT": str(port),
        "MEMORY_SERVER_URL": f"http://127.0.0.1:{port}",
        "MODEL_PROXY_PORT": str(config.model_proxy_port(context)),
        "GATEWAY_HOME": str(root),
        "QDRANT_PATH": config.qdrant_path(context),
        "FASTEMBED_CACHE_PATH": config.fastembed_cache_path(context),
    }
    if embedder_model_configured(context):
        env["EMBEDDER_MODEL"] = config.embedder_model(context)
    if embedder_idle_unload_configured(context):
        env["EMBEDDER_IDLE_UNLOAD_SECONDS"] = str(
            config.embedder_idle_unload_seconds(context)
        )
    synonyms = config.mcp_synonyms_text(context)
    if synonyms:
        env["MCP_SYNONYMS"] = synonyms
    defaults = config.mcp_tool_defaults_text(context)
    if defaults:
        env["MCP_TOOL_DEFAULTS"] = defaults
    if context is not None:
        env["GATEWAY_TENANT_ID"] = context.tenant_id
        env["GATEWAY_TENANT_ROOT"] = context.root
        env["GATEWAY_USER_ID"] = context.user_id
    return env


class _ProxyPayloads:
    @staticmethod
    def providers(context: TenantContext | None = None) -> list[dict[str, Any]]:
        text = proxy_providers_text(context)
        if not text:
            return []
        try:
            import json

            parsed = json.loads(text)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []

    @staticmethod
    def classifier_adapters(
        context: TenantContext | None = None,
    ) -> list[dict[str, Any]] | None:
        text = proxy_classifier_adapters_text(context)
        if not text:
            return None
        import json

        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None

    @staticmethod
    def client_text(
        context: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        text = proxy_client_text_text(context)
        if not text:
            return None
        import json

        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def output_filter(
        context: TenantContext | None = None,
    ) -> dict[str, Any] | None:
        text = proxy_output_filter_text(context)
        if not text:
            return None
        import json

        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None


def worker_environment(context: TenantContext | None = None) -> dict[str, str]:
    _require_tenant_user(context)
    root = config_root(context)
    env = {
        "MODEL_PROXY_PORT": str(config.model_proxy_port(context)),
        "GATEWAY_HOME": str(root),
        "QDRANT_PATH": config.qdrant_path(context),
        "FASTEMBED_CACHE_PATH": config.fastembed_cache_path(context),
    }
    if context is not None:
        env["GATEWAY_TENANT_ID"] = context.tenant_id
        env["GATEWAY_TENANT_ROOT"] = context.root
        env["GATEWAY_USER_ID"] = context.user_id
    if embedder_model_configured(context):
        env["EMBEDDER_MODEL"] = config.embedder_model(context)
    if embedder_idle_unload_configured(context):
        env["EMBEDDER_IDLE_UNLOAD_SECONDS"] = str(
            config.embedder_idle_unload_seconds(context)
        )
    synonyms = config.mcp_synonyms_text(context)
    if synonyms:
        env["MCP_SYNONYMS"] = synonyms
    defaults = config.mcp_tool_defaults_text(context)
    if defaults:
        env["MCP_TOOL_DEFAULTS"] = defaults
    return env


def proxy_environment(
    port: int, context: TenantContext | None = None
) -> dict[str, str]:
    _require_tenant_user(context)
    env = {
        "MODEL_PROXY_PORT": str(port),
        "GATEWAY_HOME": str(config_root(context)),
    }
    if context is not None:
        env["GATEWAY_TENANT_ID"] = context.tenant_id
        env["GATEWAY_TENANT_ROOT"] = context.root
        env["GATEWAY_USER_ID"] = context.user_id
    providers = _ProxyPayloads.providers(context)
    if providers:
        env["MODEL_PROXY_PROVIDERS"] = proxy_providers_text(context)
    adapters = _ProxyPayloads.classifier_adapters(context)
    if adapters is not None:
        env["MODEL_PROXY_CLASSIFIER_ADAPTERS"] = _dumps(adapters)
    classifier = proxy_classifier_model(context)
    if classifier:
        env["MODEL_PROXY_CLASSIFIER_MODEL"] = classifier
    text = _ProxyPayloads.client_text(context)
    if text is not None:
        env["MODEL_PROXY_CLIENT_TEXT"] = _dumps(text)
    env["MODEL_PROXY_TOOL_OUTPUT_DEDUP"] = (
        "1" if proxy_tool_output_dedup(context) else "0"
    )
    output_filter = _ProxyPayloads.output_filter(context)
    if output_filter is not None:
        env["MODEL_PROXY_OUTPUT_FILTER"] = _dumps(output_filter)
    env["MODEL_PROXY_RESPONSE_NOTE"] = (
        "1" if proxy_response_annotation_enabled(context) else "0"
    )
    env["MODEL_PROXY_STRICT_ROUTING"] = "1" if proxy_strict_routing(context) else "0"
    env["MODEL_PROXY_CONTEXT_WARN"] = str(proxy_context_warn_tokens(context))
    return env
