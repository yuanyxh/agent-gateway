"""Protocol-neutral intermediate representation for proxy conversion.

Adapters translate their wire format to this IR and render the IR back to their
wire format; cross-protocol conversion is source→IR→target, so adding a new
protocol only requires one adapter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["user", "assistant", "system"]


@dataclass(frozen=True)
class TextPart:
    text: str


@dataclass(frozen=True)
class ImagePart:
    media_type: str = ""
    data: str = ""
    url: str = ""


@dataclass(frozen=True)
class ToolUsePart:
    id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResultPart:
    tool_use_id: str
    content: tuple[TextPart | ImagePart, ...] = ()
    is_error: bool = False


@dataclass(frozen=True)
class ThinkingPart:
    text: str
    signature: str = ""


Part = TextPart | ImagePart | ToolUsePart | ToolResultPart | ThinkingPart


@dataclass
class Message:
    role: Role
    parts: list[Part] = field(default_factory=list)


def _empty_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {}}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=_empty_schema)


@dataclass(frozen=True)
class ToolChoice:
    mode: Literal["auto", "required", "none", "tool"]
    name: str = ""


@dataclass(frozen=True)
class ThinkingConfig:
    enabled: bool
    budget_tokens: int | None = None


@dataclass
class Request:
    model: str
    stream: bool
    system: str = ""
    messages: list[Message] = field(default_factory=list)
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop: list[str] | None = None
    tools: list[Tool] = field(default_factory=list)
    tool_choice: ToolChoice | None = None
    disable_parallel_tool_use: bool | None = None
    thinking: ThinkingConfig | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class Response:
    id: str
    model: str
    parts: list[Part] = field(default_factory=list)
    stop_reason: str = "end_turn"
    stop_sequence: str | None = None
    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True)
class StreamStart:
    model: str = ""


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ThinkingDelta:
    text: str


@dataclass(frozen=True)
class ToolCallStart:
    index: int
    id: str
    name: str


@dataclass(frozen=True)
class ToolCallDelta:
    index: int
    partial_json: str


@dataclass(frozen=True)
class StreamFinish:
    stop_reason: str
    raw_stop_reason: str | None = None


@dataclass(frozen=True)
class StreamUsage:
    raw: dict[str, Any]
    canonical: Usage | None = None


@dataclass(frozen=True)
class StreamError:
    message: str
    error_type: str = "api_error"


StreamEvent = (
    StreamStart
    | TextDelta
    | ThinkingDelta
    | ToolCallStart
    | ToolCallDelta
    | StreamFinish
    | StreamUsage
    | StreamError
)
