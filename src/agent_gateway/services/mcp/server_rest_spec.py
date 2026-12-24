"""Compatibility re-export of REST route specs."""

from agent_gateway.services.rest.spec import (
    MCP_HEALTH_ROUTE,
    MCP_TRANSPORT_PATHS,
    SERVER_REST_ROUTE_SPECS,
    RestRouteSpec,
)

__all__ = [
    "MCP_HEALTH_ROUTE",
    "MCP_TRANSPORT_PATHS",
    "SERVER_REST_ROUTE_SPECS",
    "RestRouteSpec",
]
