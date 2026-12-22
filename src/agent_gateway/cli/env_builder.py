"""Standalone launch environment derived from the shared config accessors.

The host injects only runtime variables; every config-surface value is resolved
by `core.config` with env -> YAML -> default priority. This module builds the
same values for standalone `minod --serve` child processes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_gateway.core import config, config_loader, paths
from agent_gateway.core.config import (
    embedder_idle_unload_configured,
    embedder_model_configured,
    proxy_client_accel_text,
    proxy_client_text_text,
    proxy_classifier_model,
    proxy_context_warn_tokens,
    proxy_output_filter_text,
    proxy_providers_text,
    proxy_response_annotation_enabled,
    proxy_tool_output_dedup,
    proxy_url,
)


def config_root() -> Path:
    return paths.gateway_home()


def mcp_enabled() -> bool:
    return config_loader.value("server.mcp.enabled", False) is True


def proxy_enabled() -> bool:
    return config_loader.value("server.proxy.enabled", False) is True


def _dumps(value: Any) -> str:
    rendered: str = __import__("json").dumps(value, ensure_ascii=False)
    return rendered


def mcp_environment(port: int) -> dict[str, str]:
    root = config_root()
    env = {
        "MCP_PORT": str(port),
        "MEMORY_SERVER_URL": f"http://127.0.0.1:{port}",
        "GATEWAY_HOME": str(root),
        "QDRANT_PATH": config.qdrant_path(),
        "FASTEMBED_CACHE_PATH": config.fastembed_cache_path(),
    }
    if embedder_model_configured():
        env["EMBEDDER_MODEL"] = config.embedder_model()
    if embedder_idle_unload_configured():
        env["EMBEDDER_IDLE_UNLOAD_SECONDS"] = str(config.embedder_idle_unload_seconds())
    synonyms = config.mcp_synonyms_text()
    if synonyms:
        env["MCP_SYNONYMS"] = synonyms
    defaults = config.mcp_tool_defaults_text()
    if defaults:
        env["MCP_TOOL_DEFAULTS"] = defaults
    return env


class _ProxyPayloads:
    @staticmethod
    def providers() -> list[dict[str, Any]]:
        text = proxy_providers_text()
        if not text:
            return []
        try:
            import json

            parsed = json.loads(text)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []

    @staticmethod
    def client_accel() -> dict[str, Any] | None:
        text = proxy_client_accel_text()
        if not text:
            return None
        import json

        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def client_text() -> dict[str, Any] | None:
        text = proxy_client_text_text()
        if not text:
            return None
        import json

        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def output_filter() -> dict[str, Any] | None:
        text = proxy_output_filter_text()
        if not text:
            return None
        import json

        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None


def proxy_environment(port: int) -> dict[str, str]:
    env = {"MODEL_PROXY_PORT": str(port), "GATEWAY_HOME": str(config_root())}
    providers = _ProxyPayloads.providers()
    if providers:
        env["MODEL_PROXY_PROVIDERS"] = proxy_providers_text()
    else:
        env["MODEL_PROXY_URL"] = proxy_url()
    accel = _ProxyPayloads.client_accel()
    if accel is not None:
        env["MODEL_PROXY_CLIENT_ACCEL"] = _dumps(accel)
    classifier = proxy_classifier_model()
    if classifier:
        env["MODEL_PROXY_CLASSIFIER_MODEL"] = classifier
    text = _ProxyPayloads.client_text()
    if text is not None:
        env["MODEL_PROXY_CLIENT_TEXT"] = _dumps(text)
    env["MODEL_PROXY_TOOL_OUTPUT_DEDUP"] = "1" if proxy_tool_output_dedup() else "0"
    output_filter = _ProxyPayloads.output_filter()
    if output_filter is not None:
        env["MODEL_PROXY_OUTPUT_FILTER"] = _dumps(output_filter)
    env["MODEL_PROXY_RESPONSE_NOTE"] = (
        "1" if proxy_response_annotation_enabled() else "0"
    )
    env["MODEL_PROXY_CONTEXT_WARN"] = str(proxy_context_warn_tokens())
    return env
