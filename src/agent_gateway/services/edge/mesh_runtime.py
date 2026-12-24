"""Per-tenant mesh runtime: lazily builds registry, transport and router."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.mesh import settings as mesh_settings
from agent_gateway.services.mesh import state as mesh_state
from agent_gateway.services.mesh.registry import FileRegistry
from agent_gateway.services.mesh.router import Router
from agent_gateway.services.mesh.transport import DirectoryTransport, HTTPTransport


@dataclass
class _Entry:
    router: Router
    settings: mesh_settings.MeshSettings


class MeshRuntime:
    """Caches one mesh router per tenant root; never shared across tenants."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], _Entry] = {}

    def _key(self, context: TenantContext) -> tuple[str, str]:
        return context.tenant_id, context.root

    def entry(self, context: TenantContext) -> _Entry | None:
        key = self._key(context)
        if key in self._entries:
            return self._entries[key]
        resolved = mesh_settings.load(True, context)
        if resolved is None:
            return None
        registry = FileRegistry(resolved.data_dir, resolved.gateway_id)
        remote = HTTPTransport(resolved.peers) if resolved.peers else None
        router = Router(
            registry,
            DirectoryTransport(resolved.data_dir / "inbox"),
            remote=remote,
            gateway_id=resolved.gateway_id,
        )
        entry = _Entry(router=router, settings=resolved)
        self._entries[key] = entry
        return entry

    def router(self, context: TenantContext) -> Router | None:
        entry = self.entry(context)
        return entry.router if entry is not None else None

    def settings(self, context: TenantContext) -> mesh_settings.MeshSettings | None:
        entry = self.entry(context)
        return entry.settings if entry is not None else None

    @contextmanager
    def bind(self, context: TenantContext) -> Iterator[Router | None]:
        entry = self.entry(context)
        router = entry.router if entry is not None else None
        with mesh_state.bind_router(router):
            yield router

    def close(self) -> None:
        self._entries.clear()

    def status(self, context: TenantContext) -> dict[str, Any]:
        entry = self.entry(context)
        if entry is None:
            return {"enabled": False}
        return {
            "enabled": True,
            "gateway_id": entry.settings.gateway_id,
            "data_dir": str(entry.settings.data_dir),
        }
