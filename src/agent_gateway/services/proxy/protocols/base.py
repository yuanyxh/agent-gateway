"""Protocol adapter interface, stream interfaces and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
import json
from typing import Any

from agent_gateway.services.proxy.protocols import ir


def sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def iter_sse_chunks(sse_data: bytes) -> Iterator[dict[str, Any]]:
    """Yield JSON objects from `data: ` SSE lines, stopping at [DONE]."""
    for line in sse_data.decode("utf-8", errors="replace").split("\n"):
        if not line.startswith("data: "):
            continue
        data_str = line[6:].strip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if isinstance(chunk, dict):
            yield chunk


def parse_sse_bytes(sse_data: bytes) -> list[dict[str, Any]]:
    return list(iter_sse_chunks(sse_data))


class StreamDecoder(ABC):
    """Decode one upstream stream chunk into protocol-neutral events."""

    @abstractmethod
    def feed(self, chunk: dict[str, Any]) -> list[ir.StreamEvent]:
        raise NotImplementedError


class StreamEncoder(ABC):
    """Encode protocol-neutral events into target-protocol SSE strings."""

    @abstractmethod
    def feed(self, event: ir.StreamEvent) -> list[str]:
        raise NotImplementedError

    @abstractmethod
    def finish(self) -> list[str]:
        raise NotImplementedError


class ProtocolAdapter(ABC):
    """Wire-format adapter: detection, request/response/stream translation, extraction."""

    name: str = ""
    path_prefixes: tuple[str, ...] = ()

    def detect_score(self, body: dict[str, Any]) -> int:
        """Heuristic score for request-body format detection (0 = no signal)."""
        return 0

    def convert_path(self, path: str, target_format: str) -> str:
        """Map a client entry path to the equivalent endpoint of another protocol."""
        return path

    @abstractmethod
    def request_to_ir(self, body: dict[str, Any]) -> ir.Request:
        raise NotImplementedError

    @abstractmethod
    def request_from_ir(self, request: ir.Request) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def response_to_ir(self, body: dict[str, Any]) -> ir.Response:
        raise NotImplementedError

    @abstractmethod
    def response_from_ir(self, response: ir.Response) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def new_stream_decoder(self) -> StreamDecoder:
        raise NotImplementedError

    @abstractmethod
    def new_stream_encoder(self) -> StreamEncoder:
        raise NotImplementedError

    @abstractmethod
    def usage_from_raw(self, raw: dict[str, Any]) -> ir.Usage:
        raise NotImplementedError

    @abstractmethod
    def usage_to_wire(self, usage: ir.Usage) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def extract_sse_usage(self, sse_data: bytes) -> dict[str, Any] | None:
        raise NotImplementedError

    @abstractmethod
    def extract_output(self, sse_data: bytes) -> str:
        raise NotImplementedError

    @abstractmethod
    def extract_sse_tool_names(self, sse_data: bytes) -> list[str]:
        raise NotImplementedError

    @abstractmethod
    def response_tool_names(self, body: dict[str, Any]) -> list[str]:
        raise NotImplementedError


_registry: dict[str, ProtocolAdapter] = {}
_order: list[str] = []


def register(adapter: ProtocolAdapter) -> None:
    if adapter.name in _registry:
        raise ValueError(f"protocol already registered: {adapter.name}")
    _registry[adapter.name] = adapter
    _order.append(adapter.name)


def get_protocol(name: str) -> ProtocolAdapter:
    adapter = _registry.get(name)
    if adapter is None:
        raise ValueError(f"unknown protocol: {name}")
    return adapter


def protocol_names() -> tuple[str, ...]:
    return tuple(_order)


def detect_format(body: dict[str, Any]) -> str:
    """Pick the client protocol format from the request body (first registered wins ties)."""
    best = _order[0]
    best_score = 0
    for name in _order:
        score = _registry[name].detect_score(body)
        if score > best_score:
            best, best_score = name, score
    return best


def format_from_path(path: str) -> str | None:
    """Determine the protocol format from the entry path, or None when indeterminate."""
    for name in _order:
        for prefix in _registry[name].path_prefixes:
            if path.startswith(prefix):
                return name
    return None


def provider_path(path: str, provider_format: str) -> str:
    """Map the client entry path onto the provider protocol's equivalent path."""
    source = format_from_path(path)
    if source is None or source == provider_format:
        return path
    return get_protocol(source).convert_path(path, provider_format)
