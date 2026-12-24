"""Tenant-scoped mesh router lookup for MCP tools."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from agent_gateway.services.mesh.router import Router

_router: Router | None = None
_BOUND: ContextVar[tuple[bool, Router | None]] = ContextVar(
    "agent_gateway_mesh_router", default=(False, None)
)


def set_router(router: Router | None) -> None:
    global _router
    _router = router


def get_router() -> Router | None:
    bound, router = _BOUND.get()
    if bound:
        return router
    return _router


@contextmanager
def bind_router(router: Router | None) -> Iterator[None]:
    token = _BOUND.set((True, router))
    try:
        yield
    finally:
        _BOUND.reset(token)
