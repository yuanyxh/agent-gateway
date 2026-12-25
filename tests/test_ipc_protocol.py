"""IPC envelope, framing and error payload tests."""

from __future__ import annotations

import json
import tempfile
import unittest

from agent_gateway.core.conventions import (
    ERROR_IPC_OVERLOADED,
    ERROR_IPC_PAYLOAD_TOO_LARGE,
    ERROR_IPC_TIMEOUT,
    is_registered_error,
)
from agent_gateway.core.principal import Principal, ScopeRef
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.ipc.errors import IpcError
from agent_gateway.services.ipc.protocol import (
    MAX_FRAME_BYTES,
    RpcRequest,
    decode_frame,
    encode_frame,
    parse_request,
)


class IpcProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.context = TenantContext("t1", "u1", self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_request_roundtrip_carries_tenant_and_deadline(self) -> None:
        principal = Principal.local("t1", "u1")
        scope = ScopeRef(principal.tenant_id, principal.active_scope_id, "u1")
        request = RpcRequest(
            request_id="r1",
            trace_id="rt_1",
            tenant=self.context,
            method="tool.recall",
            params={"arguments": {"keywords": ["k"]}},
            deadline_ms=30_000,
            principal=principal,
            scope=scope,
        )
        frame = request.to_frame()
        self.assertEqual(frame["tenant"]["principal"]["user_id"], "u1")
        self.assertEqual(frame["tenant"]["scope"]["scope_id"], scope.scope_id)
        raw = encode_frame(frame)
        parsed = parse_request(decode_frame(raw))
        self.assertEqual(parsed.request_id, "r1")
        self.assertEqual(parsed.trace_id, "rt_1")
        self.assertEqual(parsed.tenant, self.context)
        self.assertEqual(parsed.principal, principal)
        self.assertEqual(parsed.scope, scope)
        self.assertEqual(parsed.method, "tool.recall")
        self.assertEqual(parsed.params, {"arguments": {"keywords": ["k"]}})
        self.assertEqual(parsed.deadline_ms, 30_000)

    def test_missing_or_bad_tenant_is_rejected(self) -> None:
        base = {
            "type": "request",
            "request_id": "r1",
            "trace_id": "rt",
            "method": "health",
            "params": {},
        }
        with self.assertRaises(IpcError) as missing:
            parse_request(base)
        self.assertEqual(missing.exception.code, "tenant_invalid")
        bad = {
            **base,
            "tenant": {"tenant_id": "../x", "user_id": "u", "root": "/tmp"},
        }
        with self.assertRaises(IpcError) as invalid:
            parse_request(bad)
        self.assertEqual(invalid.exception.code, "tenant_invalid")
        envelope = {
            **base,
            "tenant": {
                "tenant_id": "t1",
                "user_id": "u1",
                "root": self._tmp.name,
            },
        }
        with self.assertRaises(IpcError) as no_identity:
            parse_request(envelope)
        self.assertEqual(no_identity.exception.code, "tenant_invalid")

    def test_oversized_frame_maps_to_payload_too_large(self) -> None:
        with self.assertRaises(IpcError) as encoded:
            encode_frame({"data": "x" * (MAX_FRAME_BYTES + 1)})
        self.assertEqual(encoded.exception.code, ERROR_IPC_PAYLOAD_TOO_LARGE)
        with self.assertRaises(IpcError) as decoded:
            decode_frame(b"x" * (MAX_FRAME_BYTES + 1))
        self.assertEqual(decoded.exception.code, ERROR_IPC_PAYLOAD_TOO_LARGE)

    def test_error_payload_roundtrip_and_registration(self) -> None:
        error = IpcError(
            ERROR_IPC_OVERLOADED,
            "busy",
            retry_after_ms=250,
            details={"queue": 256},
        )
        restored = IpcError.from_payload(json.loads(json.dumps(error.to_payload())))
        self.assertEqual(restored.code, ERROR_IPC_OVERLOADED)
        self.assertEqual(restored.retry_after_ms, 250)
        self.assertEqual(restored.details, {"queue": 256})
        for code in (
            "ipc_timeout",
            "ipc_cancelled",
            "ipc_payload_too_large",
            "overloaded",
            "worker_unavailable",
            "tenant_invalid",
            "ipc_protocol_error",
        ):
            self.assertTrue(is_registered_error(code), code)
        self.assertEqual(ERROR_IPC_TIMEOUT, "ipc_timeout")


if __name__ == "__main__":
    unittest.main()
