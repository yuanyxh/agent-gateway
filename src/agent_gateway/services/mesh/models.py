"""Service cards and messages exchanged through the agent mesh."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator

from agent_gateway.core.types import JsonValue
from agent_gateway.core.conventions import (
    ERROR_DELIVERY_FAILED,
    ERROR_INVALID_CARD,
    ERROR_INVALID_MESSAGE,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_PEER_UNREACHABLE,
    ERROR_REGISTRY_FULL,
    ERROR_TARGET_OFFLINE,
    ERROR_TARGET_UNKNOWN,
    ERROR_UNAUTHORIZED,
)

SCHEMA_VERSION = "utility.mesh/service-card/v1"
MAX_PAYLOAD_BYTES = 65_536
DEFAULT_TTL_SECONDS = 120

ServiceKind = Literal["workspace", "agent", "gateway", "custom"]
TransportKind = Literal["directory", "http"]
ServiceStatus = Literal["offline", "starting", "ready", "pending", "busy", "blocked"]
SERVICE_STATUSES = frozenset(
    ("offline", "starting", "ready", "pending", "busy", "blocked")
)
MessageKind = Literal["notify", "task", "reply", "control"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MeshErrorCode(StrEnum):
    INVALID_CARD = ERROR_INVALID_CARD
    INVALID_MESSAGE = ERROR_INVALID_MESSAGE
    PAYLOAD_TOO_LARGE = ERROR_PAYLOAD_TOO_LARGE
    TARGET_UNKNOWN = ERROR_TARGET_UNKNOWN
    TARGET_OFFLINE = ERROR_TARGET_OFFLINE
    PEER_UNREACHABLE = ERROR_PEER_UNREACHABLE
    DELIVERY_FAILED = ERROR_DELIVERY_FAILED
    REGISTRY_FULL = ERROR_REGISTRY_FULL
    UNAUTHORIZED = ERROR_UNAUTHORIZED


class ServiceCard(BaseModel):
    """A registered service; a workspace is one card."""

    schema_version: str = SCHEMA_VERSION
    id: str
    name: str
    kind: ServiceKind = "agent"
    owner_gateway: str = ""
    transport: TransportKind = "directory"
    endpoint: str
    capabilities: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: ServiceStatus = "ready"
    start_command: str | None = None
    startable: bool = False
    heartbeat_at: datetime = Field(default_factory=_now)
    ttl_seconds: int = DEFAULT_TTL_SECONDS

    @field_validator("id", "name", "endpoint")
    @classmethod
    def _require_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    def is_alive(self, now: datetime | None = None) -> bool:
        moment = now or _now()
        heartbeat = self.heartbeat_at
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return (moment - heartbeat).total_seconds() <= self.ttl_seconds


class MeshMessage(BaseModel):
    """One delivery; the payload cap keeps inbox files small."""

    id: str = Field(default_factory=lambda: uuid4().hex)
    sender: str
    recipient: str
    kind: MessageKind = "notify"
    payload: dict[str, Any] = Field(default_factory=dict)
    reply_to: str | None = None
    sent_at: datetime = Field(default_factory=_now)

    @field_validator("payload")
    @classmethod
    def _fit_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        size = len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
        if size > MAX_PAYLOAD_BYTES:
            raise ValueError(f"payload exceeds {MAX_PAYLOAD_BYTES} bytes")
        return value


def parse_service_card(payload: Mapping[str, JsonValue]) -> ServiceCard:
    """Validate the registration body, accepting either `{card: ...}` or a flat card."""
    source: object = payload.get("card", payload)
    return ServiceCard.model_validate(source)


def parse_mesh_message(payload: Mapping[str, JsonValue]) -> MeshMessage:
    """Validate the send body, accepting either `{message: ...}` or a flat message."""
    source: object = payload.get("message", payload)
    return MeshMessage.model_validate(source)


def optional_sender_card(payload: Mapping[str, JsonValue]) -> ServiceCard | None:
    sender = payload.get("sender_card")
    if not isinstance(sender, dict):
        return None
    try:
        return ServiceCard.model_validate(sender)
    except ValueError:
        return None


def service_id_from(payload: Mapping[str, JsonValue]) -> str:
    value = payload.get("service_id")
    return str(value) if value else ""


def heartbeat_status_from(payload: Mapping[str, JsonValue]) -> str | None:
    value = payload.get("status")
    if value is None:
        return None
    if isinstance(value, str) and value in SERVICE_STATUSES:
        return value
    raise ValueError("bad status")
