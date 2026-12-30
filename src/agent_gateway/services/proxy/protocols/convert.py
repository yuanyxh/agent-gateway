"""Cross-protocol conversion orchestration over the protocol adapter registry."""

from __future__ import annotations

from typing import Any

from agent_gateway.services.proxy.protocols import ir
from agent_gateway.services.proxy.protocols.base import get_protocol
from agent_gateway.services.proxy.protocols.mapping import FALLBACK_STOP_REASON


def convert_request(
    body: dict[str, Any], source_format: str, target_format: str
) -> dict[str, Any]:
    """Convert a request body between protocols through the canonical IR."""
    if source_format == target_format:
        return body
    source = get_protocol(source_format)
    target = get_protocol(target_format)
    return target.request_from_ir(source.request_to_ir(body))


def convert_response(
    body: dict[str, Any], source_format: str, target_format: str
) -> dict[str, Any]:
    """Convert a non-streaming response body between protocols."""
    if source_format == target_format:
        return body
    source = get_protocol(source_format)
    target = get_protocol(target_format)
    return target.response_from_ir(source.response_to_ir(body))


class StreamConverter:
    """Connect an upstream protocol decoder to a client protocol encoder."""

    def __init__(self, source_format: str, target_format: str) -> None:
        self._source = get_protocol(source_format)
        self._decoder = self._source.new_stream_decoder()
        self._encoder = get_protocol(target_format).new_stream_encoder()
        self.model = ""
        self.stop_reason: str | None = None
        self.raw_stop_reason: str | None = None
        self._raw_usage: dict[str, Any] = {}
        self.error: ir.StreamError | None = None
        self.emitted_content = False

    def _merge_usage(self, usage: dict[str, Any]) -> None:
        for key, value in usage.items():
            if value is None:
                continue
            existing = self._raw_usage.get(key)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value == 0
                and isinstance(existing, (int, float))
                and existing > 0
            ):
                continue
            self._raw_usage[key] = value

    def feed(self, chunk: dict[str, Any]) -> list[str]:
        out: list[str] = []
        for event in self._decoder.feed(chunk):
            if isinstance(event, ir.StreamStart):
                if event.model:
                    self.model = event.model
            elif isinstance(event, ir.StreamFinish):
                self.stop_reason = event.stop_reason
                self.raw_stop_reason = (
                    event.raw_stop_reason
                    if event.raw_stop_reason is not None
                    else event.stop_reason
                )
            elif isinstance(event, ir.StreamUsage):
                self._merge_usage(event.raw)
                event = ir.StreamUsage(
                    raw=dict(self._raw_usage),
                    canonical=self._source.usage_from_raw(self._raw_usage),
                )
            elif isinstance(event, ir.StreamError):
                self.error = event
            elif isinstance(event, (ir.TextDelta, ir.ThinkingDelta)):
                if event.text:
                    self.emitted_content = True
            elif isinstance(event, (ir.ToolCallStart, ir.ToolCallDelta)):
                self.emitted_content = True
            out.extend(self._encoder.feed(event))
        return out

    @property
    def has_output(self) -> bool:
        """Whether the upstream stream delivered any assistant content."""
        return self.emitted_content

    def fail(self, message: str, error_type: str = "api_error") -> list[str]:
        """Emit an error event for a stream that ended without usable output."""
        event = ir.StreamError(message=message, error_type=error_type)
        self.error = event
        return self._encoder.feed(event)

    def finish(self) -> list[str]:
        return self._encoder.finish()

    def record_body(self) -> dict[str, Any] | None:
        """Raw upstream usage kept for cost accounting (provider field semantics)."""
        if not self._raw_usage:
            return None
        return {
            "model": self.model,
            "stop_reason": (
                self.raw_stop_reason or self.stop_reason or FALLBACK_STOP_REASON
            ),
            "usage": dict(self._raw_usage),
        }


def create_stream_converter(source_format: str, target_format: str) -> StreamConverter:
    return StreamConverter(source_format, target_format)
