"""aiohttp route registrations for the token proxy."""

from __future__ import annotations

PROXY_ROUTE_SPECS: tuple[dict[str, str], ...] = (
    {"path": "/health", "method": "*", "handler": "handle_health"},
    {"path": "/usage/summary", "method": "GET", "handler": "handle_usage_summary"},
    {"path": "/usage/tools", "method": "GET", "handler": "handle_usage_tools"},
    {"path": "/usage/layers", "method": "GET", "handler": "handle_usage_layers"},
    {"path": "/open/{path:.*}", "method": "*", "handler": "handle_proxy"},
    {"path": "/raw/{path:.*}", "method": "*", "handler": "handle_proxy"},
    {"path": "/v1/{path:.*}", "method": "*", "handler": "handle_proxy"},
)
