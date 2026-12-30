"""Tests for mesh service cards and messages."""

import sys
import unittest

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pydantic import ValidationError  # noqa: E402

from agent_gateway.core.types import JsonValue  # noqa: E402

from agent_gateway.services.mesh.models import (  # noqa: E402
    DEFAULT_TTL_SECONDS,
    MAX_PAYLOAD_BYTES,
    MeshMessage,
    ServiceCard,
    parse_mesh_message,
    parse_service_card,
    service_id_from,
)

SLASH_TMP = "/" + "tmp"


def make_card(**overrides: Any) -> ServiceCard:
    fields: dict[str, Any] = {
        "id": "ws-1",
        "name": "utility",
        "kind": "workspace",
        "endpoint": f"{SLASH_TMP}/mesh/inbox/ws-1",
    }
    fields.update(overrides)
    return ServiceCard.model_validate(fields)


class ServiceCardTests(unittest.TestCase):
    def test_roundtrip_preserves_fields(self) -> None:
        card = make_card(status="pending", start_command="claude", startable=True)
        restored = ServiceCard.model_validate_json(card.model_dump_json())
        self.assertEqual(restored, card)

    def test_defaults(self) -> None:
        card = make_card()
        self.assertEqual(card.schema_version, "utility.mesh/service-card/v1")
        self.assertEqual(card.transport, "directory")
        self.assertEqual(card.ttl_seconds, DEFAULT_TTL_SECONDS)
        self.assertFalse(card.startable)

    def test_rejects_unknown_kind(self) -> None:
        with self.assertRaises(ValidationError):
            make_card(kind="robot")

    def test_rejects_empty_identifier(self) -> None:
        with self.assertRaises(ValidationError):
            make_card(id="  ")

    def test_rejects_empty_endpoint(self) -> None:
        with self.assertRaises(ValidationError):
            make_card(endpoint="")

    def test_is_alive_until_ttl(self) -> None:
        now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
        card = make_card(heartbeat_at=now)
        self.assertTrue(card.is_alive(now + timedelta(seconds=119)))
        self.assertFalse(card.is_alive(now + timedelta(seconds=121)))

    def test_is_alive_accepts_naive_timestamp(self) -> None:
        card = make_card(heartbeat_at=datetime(2026, 11, 25, 12, 0))
        now = datetime(2026, 11, 25, 12, 1, tzinfo=timezone.utc)
        self.assertTrue(card.is_alive(now))


class MeshMessageTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        message = MeshMessage(
            sender="ws-1",
            recipient="ws-2",
            kind="task",
            payload={"text": "改一下解析器"},
        )
        restored = MeshMessage.model_validate_json(message.model_dump_json())
        self.assertEqual(restored.sender, "ws-1")
        self.assertEqual(restored.kind, "task")

    def test_rejects_unknown_kind(self) -> None:
        with self.assertRaises(ValidationError):
            MeshMessage.model_validate(
                {"sender": "a", "recipient": "b", "kind": "broadcast"}
            )

    def test_rejects_oversized_payload(self) -> None:
        big = "x" * (MAX_PAYLOAD_BYTES + 1)
        with self.assertRaises(ValidationError):
            MeshMessage(sender="a", recipient="b", payload={"text": big})

    def test_accepts_payload_at_limit(self) -> None:
        text = "x" * (MAX_PAYLOAD_BYTES - 20)
        message = MeshMessage(sender="a", recipient="b", payload={"text": text})
        self.assertTrue(message.id)


class MeshParsingHelpersTest(unittest.TestCase):
    def test_wrapped_card_and_message_require_object_when_key_present(self) -> None:
        card: dict[str, JsonValue] = {
            "id": "ws-1",
            "name": "utility",
            "kind": "workspace",
            "endpoint": f"{SLASH_TMP}/ws-1",
        }
        self.assertEqual(parse_service_card({"card": card}).id, "ws-1")
        self.assertEqual(parse_service_card(card).id, "ws-1")
        with self.assertRaises(ValidationError):
            parse_service_card({"card": None})
        message: dict[str, JsonValue] = {
            "sender": "a",
            "recipient": "b",
            "kind": "task",
        }
        self.assertEqual(parse_mesh_message({"message": message}).sender, "a")
        self.assertEqual(parse_mesh_message(message).sender, "a")
        with self.assertRaises(ValidationError):
            parse_mesh_message({"message": None})

    def test_service_id_from_matches_truthy_stringification(self) -> None:
        self.assertEqual(service_id_from({"service_id": "abc"}), "abc")
        self.assertEqual(service_id_from({"service_id": 12}), "12")
        self.assertEqual(service_id_from({"service_id": 0}), "")
        self.assertEqual(service_id_from({"service_id": ""}), "")
        self.assertEqual(service_id_from({}), "")


if __name__ == "__main__":
    unittest.main()
