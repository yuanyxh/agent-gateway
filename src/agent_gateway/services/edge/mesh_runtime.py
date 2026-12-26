"""Per-tenant mesh runtime: lazily builds registry, transport and router."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from agent_gateway.core import config as gateway_config
from agent_gateway.core.auth import AuthConfigError
from agent_gateway.core.conventions import ERROR_INVALID_REQUEST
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
    fingerprint: tuple[Any, ...] = ()

    @property
    def remote(self) -> Any:
        return getattr(self.router, "remote", None)


def _settings_fingerprint(settings: mesh_settings.MeshSettings) -> tuple[Any, ...]:
    return (
        settings.gateway_id,
        str(settings.data_dir),
        settings.token,
        tuple((peer.name, peer.base_url, peer.token) for peer in settings.peers),
    )


class MeshRuntime:
    """Caches one mesh router per tenant root; never shared across tenants."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._lock = threading.RLock()

    def _key(self, context: TenantContext) -> tuple[str, str]:
        return context.tenant_id, context.root

    def entry(self, context: TenantContext) -> _Entry | None:
        key = self._key(context)
        with self._lock:
            cached = self._entries.get(key)
            resolved = mesh_settings.load(True, context)
            fingerprint = (
                _settings_fingerprint(resolved) if resolved is not None else ()
            )
            if cached is not None and cached.fingerprint == fingerprint:
                return cached
            if resolved is None:
                self._entries.pop(key, None)
                if cached is not None:
                    close = getattr(cached.remote, "close", None)
                    if close is not None:
                        close()
                return None
            if cached is not None:
                close = getattr(cached.remote, "close", None)
                if close is not None:
                    close()
            for other_key, other in self._entries.items():
                if (
                    other_key != key
                    and other.settings.gateway_id == resolved.gateway_id
                ):
                    raise AuthConfigError(
                        f"duplicate mesh gatewayId: {resolved.gateway_id}",
                        code=ERROR_INVALID_REQUEST,
                    )
            registry = FileRegistry(resolved.data_dir, resolved.gateway_id)
            remote = (
                HTTPTransport(
                    resolved.peers,
                    tenant_id=context.tenant_id,
                    issuer=gateway_config.jwt_issuer(context),
                )
                if resolved.peers
                else None
            )
            router = Router(
                registry,
                DirectoryTransport(resolved.data_dir / "inbox"),
                remote=remote,
                gateway_id=resolved.gateway_id,
            )
            entry = _Entry(router=router, settings=resolved, fingerprint=fingerprint)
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
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            remote = getattr(entry.router, "remote", None)
            close = getattr(remote, "close", None)
            if close is not None:
                close()

    def status(self, context: TenantContext) -> dict[str, Any]:
        entry = self.entry(context)
        if entry is None:
            return {"enabled": False}
        return {
            "enabled": True,
            "gateway_id": entry.settings.gateway_id,
            "data_dir": str(entry.settings.data_dir),
        }
