"""Memory and retrieval REST route paths and methods for the MCP server."""

from __future__ import annotations

from typing import TypedDict


class RestRouteSpec(TypedDict):
    path: str
    methods: tuple[str, ...]


SERVER_REST_ROUTE_SPECS: tuple[RestRouteSpec, ...] = (
    {"path": "/api/memory/add_knowledge", "methods": ("POST",)},
    {"path": "/api/memories/recent", "methods": ("GET",)},
    {"path": "/api/memories/processed", "methods": ("POST",)},
    {"path": "/api/memories/status", "methods": ("POST",)},
    {"path": "/api/memories/archive", "methods": ("GET", "POST")},
    {"path": "/api/memories/promote", "methods": ("POST",)},
    {"path": "/api/memory/network/promote", "methods": ("POST",)},
    {"path": "/api/memory/schedules", "methods": ("GET",)},
    {"path": "/api/memory/anchor-summaries", "methods": ("GET",)},
    {"path": "/api/memory/snapshot/export", "methods": ("POST",)},
    {"path": "/api/memory/snapshot/restore", "methods": ("POST",)},
    {"path": "/api/consolidation/run", "methods": ("POST",)},
    {"path": "/api/retrieval/stats", "methods": ("GET",)},
    {"path": "/api/retrieval/rebuild", "methods": ("POST",)},
    {"path": "/api/retrieval/rebuild/status", "methods": ("GET",)},
    {"path": "/api/retrieval/diagnose", "methods": ("POST",)},
    {"path": "/api/retrieval/calibrate", "methods": ("POST",)},
    {"path": "/api/storage/health", "methods": ("GET",)},
    {"path": "/api/storage/capabilities", "methods": ("GET",)},
    {"path": "/api/storage/migrate", "methods": ("POST",)},
    {"path": "/api/storage/backup", "methods": ("POST",)},
    {"path": "/api/storage/restore", "methods": ("POST",)},
)

MCP_HEALTH_ROUTE: RestRouteSpec = {"path": "/health", "methods": ("GET",)}
MCP_TRANSPORT_PATHS: tuple[str, ...] = ("/", "/mcp")
