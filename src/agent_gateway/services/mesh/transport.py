"""Transports deliver a message to the service's endpoint."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from agent_gateway.services.mesh.models import MeshErrorCode, MeshMessage, ServiceCard


class TransportError(Exception):
    def __init__(
        self,
        code: MeshErrorCode,
        detail: str = "",
        startable: bool | None = None,
    ):
        super().__init__(detail or code.value)
        self.code = code
        self.startable = startable


class Transport(Protocol):
    def deliver(self, card: ServiceCard, message: MeshMessage) -> None: ...

    def probe(self, card: ServiceCard, timeout: float = 1.5) -> bool: ...


def origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not hostname:
        return None
    if parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, hostname, port


def same_origin(left: str, right: str) -> bool:
    left_origin = origin_of(left)
    return left_origin is not None and left_origin == origin_of(right)


def find_peer_by_origin(peers: list["Peer"], endpoint: str) -> "Peer | None":
    endpoint_origin = origin_of(endpoint)
    if endpoint_origin is None:
        return None
    for peer in peers:
        if origin_of(peer.base_url) == endpoint_origin:
            return peer
    return None


class DirectoryTransport:
    """Writes one JSON file per message into the card's inbox directory."""

    def __init__(self, inbox_root: Path):
        self.inbox_root = Path(inbox_root)

    def mailbox(self, card: ServiceCard) -> Path:
        raw = str(card.endpoint or "")
        if not raw or "\x00" in raw:
            raise TransportError(
                MeshErrorCode.INVALID_CARD, "invalid directory endpoint"
            )
        root = self.inbox_root.resolve()
        box = Path(raw)
        candidate = box if box.is_absolute() else root / box
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise TransportError(
                MeshErrorCode.INVALID_CARD, "endpoint outside mesh inbox"
            ) from exc
        if resolved == root:
            raise TransportError(
                MeshErrorCode.INVALID_CARD, "endpoint must name a subdirectory"
            )
        return resolved

    def deliver(self, card: ServiceCard, message: MeshMessage) -> None:
        box = self.mailbox(card)
        try:
            box.mkdir(parents=True, exist_ok=True)
            stamp = int(message.sent_at.timestamp() * 1000)
            target = box / f"{stamp}-{message.id}.json"
            self._write(target, message)
        except OSError as exc:
            raise TransportError(MeshErrorCode.DELIVERY_FAILED, str(exc)) from exc

    def _write(self, target: Path, message: MeshMessage) -> None:
        handle = tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=f".{target.stem}-", suffix=".tmp", delete=False
        )
        try:
            with handle:
                handle.write(message.model_dump_json(indent=2).encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(handle.name, target)
        except BaseException:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise

    def probe(self, card: ServiceCard, timeout: float = 1.5) -> bool:
        try:
            return self.mailbox(card).is_dir()
        except TransportError:
            return False


class Peer(BaseModel):
    name: str
    base_url: str
    token: str = ""


class HTTPTransport:
    """Forwards to a sibling gateway; every remote call carries a Bearer token."""

    def __init__(
        self,
        peers: list[Peer],
        timeout: float = 3.0,
        client: httpx.Client | None = None,
        *,
        tenant_id: str = "",
        issuer: str = "",
    ):
        self.peers = peers
        self.timeout = timeout
        self._client = client or httpx.Client(timeout=timeout)
        self.tenant_id = tenant_id
        self.issuer = issuer

    def _tenant_headers(self) -> dict[str, str]:
        tenant_id = self.tenant_id
        issuer = self.issuer
        if not tenant_id:
            from agent_gateway.core import config as gateway_config
            from agent_gateway.core.tenant import current_tenant_context

            context = current_tenant_context()
            if context is not None:
                tenant_id = context.tenant_id
                issuer = issuer or gateway_config.jwt_issuer(context)
        headers: dict[str, str] = {}
        if tenant_id:
            headers["x-tenant-id"] = tenant_id
        if issuer:
            headers["x-issuer"] = issuer
        return headers

    def _headers(self, token: str) -> dict[str, str]:
        headers = self._tenant_headers()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def close(self) -> None:
        self._client.close()

    def peer_for_endpoint(self, endpoint: str) -> Peer | None:
        return find_peer_by_origin(self.peers, endpoint)

    def _peer_for(self, card: ServiceCard) -> Peer | None:
        matched = self.peer_for_endpoint(card.endpoint)
        if card.transport == "http":
            if matched is None:
                return None
            if card.owner_gateway:
                named = next(
                    (peer for peer in self.peers if peer.name == card.owner_gateway),
                    None,
                )
                if named is not None:
                    return (
                        named
                        if origin_of(named.base_url) == origin_of(matched.base_url)
                        else None
                    )
            return matched
        for peer in self.peers:
            if peer.name == card.owner_gateway:
                return peer
        return matched

    def _base_for(self, card: ServiceCard) -> tuple[str, str]:
        peer = self._peer_for(card)
        if peer is None:
            raise TransportError(
                MeshErrorCode.PEER_UNREACHABLE,
                card.owner_gateway or card.endpoint,
            )
        return peer.base_url, peer.token

    def deliver(self, card: ServiceCard, message: MeshMessage) -> None:
        base, token = self._base_for(card)
        headers = self._headers(token)
        body = {"message": message.model_dump(mode="json")}
        try:
            response = self._client.post(
                f"{base.rstrip('/')}/mesh/send", json=body, headers=headers
            )
        except httpx.HTTPError as exc:
            raise TransportError(MeshErrorCode.PEER_UNREACHABLE, str(exc)) from exc
        if response.is_success:
            return
        code = MeshErrorCode.PEER_UNREACHABLE
        startable = None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            raw = payload.get("error_code")
            if raw in {item.value for item in MeshErrorCode}:
                code = MeshErrorCode(raw)
            if isinstance(payload.get("startable"), bool):
                startable = payload["startable"]
        raise TransportError(code, response.text[:200], startable=startable)

    def probe(self, card: ServiceCard, timeout: float = 1.5) -> bool:
        try:
            base, token = self._base_for(card)
        except TransportError:
            return False
        headers = self._headers(token)
        try:
            response = self._client.get(
                f"{base.rstrip('/')}/mesh/health", headers=headers, timeout=timeout
            )
            return response.is_success
        except httpx.HTTPError:
            return False

    def list_peer(self, peer: Peer) -> list[ServiceCard]:
        headers = self._headers(peer.token)
        try:
            response = self._client.get(
                f"{peer.base_url.rstrip('/')}/mesh/services",
                params={"remote": "0"},
                headers=headers,
                timeout=min(2.0, self.timeout),
            )
        except httpx.HTTPError:
            return []
        if not response.is_success:
            return []
        try:
            payload = response.json()
        except ValueError:
            return []
        items = payload.get("services", []) if isinstance(payload, dict) else []
        cards = []
        for item in items:
            try:
                cards.append(ServiceCard.model_validate(item))
            except ValueError:
                continue
        return cards

    def find(
        self, service_id: str, total_timeout: float = 2.0
    ) -> tuple[Peer, ServiceCard] | None:
        for peer in self.peers:
            headers = self._headers(peer.token)
            try:
                response = self._client.get(
                    f"{peer.base_url.rstrip('/')}/mesh/services/{service_id}",
                    headers=headers,
                    timeout=min(total_timeout, self.timeout),
                )
            except httpx.HTTPError:
                continue
            if response.status_code == 404 or not response.is_success:
                continue
            try:
                payload = response.json()
                if isinstance(payload, dict) and "card" in payload:
                    payload = payload["card"]
                return peer, ServiceCard.model_validate(payload)
            except ValueError:
                continue
        return None
