"""Routes a message to a local card or a sibling gateway."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from agent_gateway.services.mesh.models import MeshErrorCode, MeshMessage, ServiceCard
from agent_gateway.services.mesh.registry import FileRegistry, RegistryError
from agent_gateway.services.mesh.transport import (
    Peer,
    TransportError,
    find_peer_by_origin,
    same_origin,
)


class LocalTransport(Protocol):
    inbox_root: Path

    def mailbox(self, card: ServiceCard) -> Path: ...

    def deliver(self, card: ServiceCard, message: MeshMessage) -> None: ...


class RemoteTransport(Protocol):
    peers: list[Peer]

    def peer_for_endpoint(self, endpoint: str) -> Peer | None: ...

    def find(self, service_id: str) -> tuple[Peer, ServiceCard] | None: ...

    def deliver(self, card: ServiceCard, message: MeshMessage) -> None: ...

    def list_peer(self, peer: Peer) -> list[ServiceCard]: ...


class Router:
    def __init__(
        self,
        registry: FileRegistry,
        local: LocalTransport,
        remote: RemoteTransport | None = None,
        gateway_id: str = "",
    ) -> None:
        self.registry = registry
        self.local = local
        self.remote = remote
        self.gateway_id = gateway_id or registry.gateway_id

    def _peers(self) -> list[Peer]:
        return list(getattr(self.remote, "peers", None) or [])

    def _http_peer(self, endpoint: str) -> Peer | None:
        if self.remote is not None and hasattr(self.remote, "peer_for_endpoint"):
            peer = self.remote.peer_for_endpoint(endpoint)
            if peer is not None:
                return peer
        return find_peer_by_origin(self._peers(), endpoint)

    def _directory_endpoint(self, endpoint: str) -> str | None:
        raw = str(endpoint or "")
        if not raw or "\x00" in raw:
            return None
        root = self.local.inbox_root.resolve()
        candidate = Path(raw)
        resolved = (
            candidate if candidate.is_absolute() else root / candidate
        ).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            return None
        if resolved == root:
            return None
        return str(resolved)

    def _validate_card(
        self, card: ServiceCard, mode: str
    ) -> tuple[bool, ServiceCard | None, str]:
        detail = ""
        updated = None
        if card.transport == "directory":
            endpoint = self._directory_endpoint(card.endpoint)
            if endpoint is None:
                detail = "directory endpoint outside mesh inbox"
            elif mode == "register":
                if card.owner_gateway and card.owner_gateway != self.gateway_id:
                    detail = "non-local directory card"
                else:
                    updated = card.model_copy(
                        update={
                            "endpoint": endpoint,
                            "owner_gateway": self.gateway_id,
                        }
                    )
            elif mode == "absorb":
                updated = card.model_copy(
                    update={"endpoint": endpoint, "owner_gateway": "remote"}
                )
            elif card.owner_gateway != self.gateway_id:
                detail = "non-local directory card"
            else:
                updated = card.model_copy(update={"endpoint": endpoint})
        elif card.transport == "http":
            peer = self._http_peer(card.endpoint)
            if peer is None:
                detail = "http endpoint origin is not a configured peer"
            elif mode in ("register", "absorb"):
                if card.owner_gateway and card.owner_gateway not in (
                    "",
                    self.gateway_id,
                    peer.name,
                ):
                    detail = "card owner does not match endpoint peer"
                else:
                    updated = card.model_copy(update={"owner_gateway": peer.name})
            elif card.owner_gateway and card.owner_gateway not in (
                self.gateway_id,
                peer.name,
            ):
                detail = "card owner does not match endpoint peer"
            else:
                updated = card
        else:
            detail = "unsupported transport"
        if updated is None:
            return False, None, detail or "invalid card"
        return True, updated, ""

    def _validate_remote_card(
        self, card: ServiceCard, peer: Peer | None = None
    ) -> tuple[bool, ServiceCard | None, str]:
        if card.transport == "http":
            matched = self._http_peer(card.endpoint)
            if matched is None or (
                peer is not None and not same_origin(card.endpoint, peer.base_url)
            ):
                return False, None, "remote http card origin not allowed"
            return True, card.model_copy(update={"owner_gateway": matched.name}), ""
        name = peer.name if peer is not None else card.owner_gateway
        matched = next((item for item in self._peers() if item.name == name), None)
        if matched is None:
            return False, None, "remote directory card has no configured peer"
        if peer is not None and card.owner_gateway and card.owner_gateway != peer.name:
            return False, None, "remote directory card owner mismatch"
        return True, card.model_copy(update={"owner_gateway": matched.name}), ""

    def register(self, card: ServiceCard) -> dict[str, Any]:
        ok, validated, detail = self._validate_card(card, "register")
        if not ok or validated is None:
            return {
                "ok": False,
                "error_code": MeshErrorCode.INVALID_CARD.value,
                "detail": detail,
            }
        try:
            stored = self.registry.register(validated)
        except RegistryError as exc:
            return {"ok": False, "error_code": exc.code.value, "detail": str(exc)}
        return {"ok": True, "card": stored.model_dump(mode="json")}

    def absorb(self, card: ServiceCard, ttl_cap: int = 300) -> bool:
        """Register a peer's sender card on first contact; only agent-like kinds."""
        if card.kind not in ("workspace", "agent"):
            return False
        if self.registry.get(card.id, include_expired=True) is not None:
            return False
        ok, validated, _detail = self._validate_card(card, "absorb")
        if not ok or validated is None:
            return False
        stored = validated.model_copy(
            update={"ttl_seconds": min(validated.ttl_seconds, ttl_cap)}
        )
        try:
            self.registry.register(stored)
        except RegistryError:
            return False
        return True

    def deregister(self, service_id: str) -> dict[str, Any]:
        removed = self.registry.deregister(service_id)
        if not removed:
            return {"ok": False, "error_code": MeshErrorCode.TARGET_UNKNOWN.value}
        return {"ok": True}

    def send(self, message: MeshMessage) -> dict[str, Any]:
        card = self.registry.get(message.recipient, include_expired=True)
        if card is not None:
            ok, validated, detail = self._validate_card(card, "stored")
            if not ok or validated is None:
                return {
                    "ok": False,
                    "error_code": MeshErrorCode.INVALID_CARD.value,
                    "detail": detail,
                }
            if validated.transport == "directory":
                is_start = (
                    message.kind == "control"
                    and message.payload.get("action") == "start"
                )
                if not validated.is_alive() and not is_start:
                    return {
                        "ok": False,
                        "error_code": MeshErrorCode.TARGET_OFFLINE.value,
                        "startable": validated.startable,
                    }
                if is_start and not validated.startable:
                    return {
                        "ok": False,
                        "error_code": MeshErrorCode.TARGET_OFFLINE.value,
                        "startable": False,
                    }
                try:
                    self.local.deliver(validated, message)
                except TransportError as exc:
                    return {
                        "ok": False,
                        "error_code": exc.code.value,
                        "detail": str(exc),
                        "startable": exc.startable,
                    }
                self.registry.touch(
                    message.recipient, status="starting" if is_start else "pending"
                )
                return {"ok": True, "message_id": message.id, "started": is_start}
            if self.remote is None:
                return {
                    "ok": False,
                    "error_code": MeshErrorCode.TARGET_UNKNOWN.value,
                }
            try:
                self.remote.deliver(validated, message)
            except TransportError as exc:
                return {
                    "ok": False,
                    "error_code": exc.code.value,
                    "detail": str(exc),
                    "startable": exc.startable,
                }
            return {"ok": True, "message_id": message.id, "forwarded": True}

        if self.remote is not None:
            found = self.remote.find(message.recipient)
            if found is not None:
                peer, remote_card = found
                ok, validated_remote, detail = self._validate_remote_card(
                    remote_card, peer
                )
                if not ok or validated_remote is None:
                    return {
                        "ok": False,
                        "error_code": MeshErrorCode.INVALID_CARD.value,
                        "detail": detail,
                    }
                try:
                    self.remote.deliver(validated_remote, message)
                except TransportError as exc:
                    return {
                        "ok": False,
                        "error_code": exc.code.value,
                        "detail": str(exc),
                        "startable": exc.startable,
                    }
                return {"ok": True, "message_id": message.id, "forwarded": True}

        return {"ok": False, "error_code": MeshErrorCode.TARGET_UNKNOWN.value}

    def probe(self, service_id: str) -> dict[str, Any]:
        card = self.registry.get(service_id, include_expired=True)
        if (
            card is not None
            and card.owner_gateway == self.gateway_id
            and card.transport == "directory"
        ):
            status = "ready" if card.is_alive() else "offline"
            return {"ok": card.is_alive(), "status": status, "local": True}
        if self.remote is not None:
            found = self.remote.find(service_id)
            if found is not None:
                alive = found[1].is_alive()
                return {
                    "ok": alive,
                    "status": "ready" if alive else "offline",
                    "local": False,
                }
        return {"ok": False, "status": "unknown", "local": False}

    def list(self, include_remote: bool = True) -> list[dict[str, Any]]:
        cards = [card.model_dump(mode="json") for card in self.registry.list()]
        if include_remote and self.remote is not None:
            seen = {card["id"] for card in cards}
            for peer in self.remote.peers:
                for card in self.remote.list_peer(peer):
                    if card.id not in seen:
                        seen.add(card.id)
                        cards.append(card.model_dump(mode="json"))
        return cards
