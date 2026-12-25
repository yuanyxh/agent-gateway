"""Mesh settings read from the gateway YAML."""

from __future__ import annotations

import hashlib
import socket
from dataclasses import dataclass, field
from pathlib import Path

from agent_gateway.core import config, paths, storage
from agent_gateway.core.tenant import (
    LOCAL_TENANT_ID,
    TenantContext,
    current_tenant_context,
)
from agent_gateway.services.mesh.transport import Peer


@dataclass
class MeshSettings:
    enabled: bool
    gateway_id: str
    data_dir: Path
    token: str = ""
    peers: list[Peer] = field(default_factory=list)
    heartbeat_ttl: int = 120


def _as_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    return bool(value)


def _peers(raw: object) -> list[Peer]:
    if not isinstance(raw, list):
        return []
    peers = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        base_url = str(item.get("baseUrl") or "")
        if not name or not base_url:
            continue
        peers.append(
            Peer(name=name, base_url=base_url, token=str(item.get("token") or ""))
        )
    return peers


def load(
    mcp_enabled: bool, context: TenantContext | None = None
) -> MeshSettings | None:
    """Return settings when the mesh should run; `None` disables every route."""
    if not mcp_enabled:
        return None
    resolved = context if context is not None else current_tenant_context()

    def _raw(path: str, default: object) -> object:
        if context is not None:
            return config.raw(path, default, context=context)  # type: ignore[arg-type]
        return config.raw(path, default)  # type: ignore[arg-type]

    if not _as_bool(_raw("server.mesh.enabled", None), True):
        return None
    gateway_id = str(_raw("server.mesh.gatewayId", "") or "")
    if not gateway_id:
        host = socket.gethostname().split(".")[0] or "local"
        if resolved is not None and resolved.tenant_id != LOCAL_TENANT_ID:
            digest = hashlib.sha1(resolved.tenant_id.encode("utf-8")).hexdigest()[:8]
            gateway_id = f"gw-{digest}-{host}"
        else:
            gateway_id = f"gw-{host}"
    raw_dir = str(_raw("server.mesh.dataDir", "") or "").strip()
    if raw_dir:
        data_dir = Path(raw_dir).expanduser()
    elif resolved is not None:
        data_dir = Path(resolved.root) / storage.MESH_DIR
    else:
        data_dir = paths.gateway_home() / storage.MESH_DIR
    token = str(_raw("server.mesh.token", "") or "")
    raw_ttl = _raw("server.mesh.heartbeatTtlSeconds", 120) or 120
    if not isinstance(raw_ttl, (int, float, str)):
        raise TypeError(f"unsupported heartbeatTtlSeconds: {type(raw_ttl).__name__}")
    ttl = int(raw_ttl)
    peers = _peers(_raw("server.mesh.peers", None))
    return MeshSettings(
        enabled=True,
        gateway_id=gateway_id,
        data_dir=data_dir,
        token=token,
        peers=peers,
        heartbeat_ttl=ttl,
    )
