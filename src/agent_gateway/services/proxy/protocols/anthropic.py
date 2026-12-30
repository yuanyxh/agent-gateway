"""Anthropic Messages API protocol adapter."""

from __future__ import annotations

import json
from typing import Any

from agent_gateway.services.proxy.protocols import ir
from agent_gateway.services.proxy.protocols.base import (
    ProtocolAdapter,
    StreamDecoder,
    StreamEncoder,
    iter_sse_chunks,
    sse_event,
)
from agent_gateway.services.proxy.protocols.mapping import (
    DEFAULT_ANTHROPIC_MAX_TOKENS,
    FALLBACK_STOP_REASON,
    canonical_stop_reason,
    dict_or_empty,
    int_or_none,
    int_or_zero,
    number_or_none,
    tool_index,
    upstream_error,
)
from agent_gateway.services.proxy.proxy_normalize import system_to_text


def anthropic_usage_wire(usage: ir.Usage) -> dict[str, Any]:
    out: dict[str, Any] = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
    }
    if usage.cache_read_input_tokens:
        out["cache_read_input_tokens"] = usage.cache_read_input_tokens
    if usage.cache_creation_input_tokens:
        out["cache_creation_input_tokens"] = usage.cache_creation_input_tokens
    return out


def _thinking_to_ir(thinking: object) -> ir.ThinkingConfig | None:
    if not isinstance(thinking, dict):
        return None
    ttype = str(thinking.get("type") or "").strip().lower()
    if ttype == "disabled":
        return ir.ThinkingConfig(enabled=False)
    if ttype == "enabled":
        budget = thinking.get("budget_tokens")
        valid_budget = (
            isinstance(budget, int) and not isinstance(budget, bool) and budget > 0
        )
        return ir.ThinkingConfig(
            enabled=True,
            budget_tokens=budget if valid_budget else None,
        )
    return None


def _image_from_source(source: object) -> ir.ImagePart | None:
    src = dict_or_empty(source)
    stype = src.get("type")
    if stype == "base64":
        return ir.ImagePart(
            media_type=str(src.get("media_type") or ""),
            data=str(src.get("data") or ""),
        )
    if stype == "url":
        return ir.ImagePart(url=str(src.get("url") or ""))
    return None


def _tool_result_parts(content: object) -> tuple[ir.TextPart | ir.ImagePart, ...]:
    """Normalize Anthropic tool_result content to text/image parts.

    Blocks that have no cross-protocol equivalent (notably `tool_reference` from
    Claude Code's deferred tool loading) are degraded to descriptive text so the
    converted request stays valid for OpenAI-compatible routes.
    """
    if isinstance(content, str):
        return (ir.TextPart(content),) if content else ()
    if not isinstance(content, list):
        return (ir.TextPart(str(content)),) if content is not None else ()
    parts: list[ir.TextPart | ir.ImagePart] = []
    for block in content:
        if isinstance(block, str):
            parts.append(ir.TextPart(block))
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(ir.TextPart(str(block.get("text") or "")))
        elif btype == "image":
            image = _image_from_source(block.get("source"))
            if image is not None:
                parts.append(image)
        elif btype == "tool_reference":
            name = str(block.get("tool_name") or "")
            parts.append(
                ir.TextPart(f"[tool loaded: {name}]" if name else "[tool loaded]")
            )
        elif btype == "document":
            title = str(block.get("title") or "")
            source = dict_or_empty(block.get("source"))
            text = str(source.get("data") or "") if source.get("type") == "text" else ""
            label = f"[document: {title}]" if title else "[document]"
            parts.append(ir.TextPart(f"{label}\n{text}" if text else label))
        else:
            parts.append(ir.TextPart(f"[{btype or 'unknown'} block]"))
    return tuple(parts)


def _request_parts(content: object, role: str) -> list[ir.Part]:
    if isinstance(content, str):
        return [ir.TextPart(content)]
    if not isinstance(content, list):
        return []
    parts: list[ir.Part] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(ir.TextPart(str(block.get("text") or "")))
        elif btype == "image":
            image = _image_from_source(block.get("source"))
            if image is not None:
                parts.append(image)
        elif btype == "tool_use" and role == "assistant":
            parts.append(
                ir.ToolUsePart(
                    id=str(block.get("id") or ""),
                    name=str(block.get("name") or ""),
                    input=dict_or_empty(block.get("input")),
                )
            )
        elif btype == "tool_result":
            parts.append(
                ir.ToolResultPart(
                    tool_use_id=str(block.get("tool_use_id") or ""),
                    content=_tool_result_parts(block.get("content")),
                    is_error=block.get("is_error") is True,
                )
            )
        elif btype == "thinking":
            parts.append(
                ir.ThinkingPart(
                    text=str(block.get("thinking") or ""),
                    signature=str(block.get("signature") or ""),
                )
            )
    return parts


def _tool_choice_to_ir(choice: object) -> ir.ToolChoice | None:
    if not isinstance(choice, dict):
        return None
    ctype = str(choice.get("type") or "")
    if ctype == "auto":
        return ir.ToolChoice(mode="auto")
    if ctype == "any":
        return ir.ToolChoice(mode="required")
    if ctype == "none":
        return ir.ToolChoice(mode="none")
    if ctype == "tool":
        return ir.ToolChoice(mode="tool", name=str(choice.get("name") or ""))
    return None


def _tool_choice_from_ir(
    choice: ir.ToolChoice | None, disable_parallel: bool | None
) -> dict[str, Any] | None:
    if choice is None:
        if disable_parallel:
            return {"type": "auto", "disable_parallel_tool_use": True}
        return None
    if choice.mode == "tool":
        out: dict[str, Any] = {"type": "tool", "name": choice.name}
    elif choice.mode == "required":
        out = {"type": "any"}
    elif choice.mode == "none":
        out = {"type": "none"}
    else:
        out = {"type": "auto"}
    if disable_parallel:
        out["disable_parallel_tool_use"] = True
    return out


def _image_block(image: ir.ImagePart) -> dict[str, Any]:
    if image.data:
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image.media_type or "image/png",
                "data": image.data,
            },
        }
    return {"type": "image", "source": {"type": "url", "url": image.url}}


def _tool_result_block(part: ir.ToolResultPart) -> dict[str, Any]:
    has_image = any(isinstance(p, ir.ImagePart) for p in part.content)
    if has_image:
        blocks: list[dict[str, Any]] = []
        for content_part in part.content:
            if isinstance(content_part, ir.TextPart):
                blocks.append({"type": "text", "text": content_part.text})
            elif isinstance(content_part, ir.ImagePart):
                blocks.append(_image_block(content_part))
        content: object = blocks
    else:
        content = "\n".join(p.text for p in part.content if isinstance(p, ir.TextPart))
    out: dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": part.tool_use_id,
        "content": content,
    }
    if part.is_error:
        out["is_error"] = True
    return out


def _blocks_from_ir(message: ir.Message) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, ir.TextPart):
            blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ir.ImagePart):
            blocks.append(_image_block(part))
        elif isinstance(part, ir.ToolUsePart):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": part.id,
                    "name": part.name,
                    "input": part.input,
                }
            )
        elif isinstance(part, ir.ToolResultPart):
            blocks.append(_tool_result_block(part))
        elif isinstance(part, ir.ThinkingPart):
            blocks.append(
                {
                    "type": "thinking",
                    "thinking": part.text,
                    "signature": part.signature,
                }
            )
    return blocks


class _AnthropicStreamDecoder(StreamDecoder):
    def __init__(self) -> None:
        self._started = False
        self._errored = False

    def feed(self, chunk: dict[str, Any]) -> list[ir.StreamEvent]:
        events: list[ir.StreamEvent] = []
        if self._errored:
            return events
        etype = chunk.get("type")
        if etype == "error":
            self._errored = True
            raw_error = chunk.get("error")
            payload: object = raw_error if isinstance(raw_error, (dict, str)) else chunk
            error_type, error_message = upstream_error(payload)
            events.append(ir.StreamError(message=error_message, error_type=error_type))
            events.append(ir.StreamFinish(stop_reason="error", raw_stop_reason="error"))
        elif etype == "message_start":
            message = dict_or_empty(chunk.get("message"))
            if not self._started:
                self._started = True
                events.append(ir.StreamStart(str(message.get("model") or "")))
            usage = message.get("usage")
            if isinstance(usage, dict):
                events.append(
                    ir.StreamUsage(
                        raw={k: v for k, v in usage.items() if v is not None}
                    )
                )
        elif etype == "content_block_start":
            block = dict_or_empty(chunk.get("content_block"))
            if block.get("type") == "tool_use":
                index = chunk.get("index")
                events.append(
                    ir.ToolCallStart(
                        index=tool_index(index),
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                    )
                )
        elif etype == "content_block_delta":
            delta = dict_or_empty(chunk.get("delta"))
            dtype = delta.get("type")
            if dtype == "text_delta":
                events.append(ir.TextDelta(str(delta.get("text") or "")))
            elif dtype == "input_json_delta":
                index = chunk.get("index")
                events.append(
                    ir.ToolCallDelta(
                        index=tool_index(index),
                        partial_json=str(delta.get("partial_json") or ""),
                    )
                )
            elif dtype == "thinking_delta":
                events.append(ir.ThinkingDelta(str(delta.get("thinking") or "")))
        elif etype == "message_delta":
            delta = dict_or_empty(chunk.get("delta"))
            stop = delta.get("stop_reason")
            if isinstance(stop, str) and stop:
                events.append(
                    ir.StreamFinish(
                        stop_reason=canonical_stop_reason(stop),
                        raw_stop_reason=stop,
                    )
                )
            usage = chunk.get("usage")
            if isinstance(usage, dict):
                events.append(
                    ir.StreamUsage(
                        raw={k: v for k, v in usage.items() if v is not None}
                    )
                )
        return events


class _AnthropicStreamEncoder(StreamEncoder):
    def __init__(self) -> None:
        self._started = False
        self._blocks: list[int] = []
        self._text_block: int | None = None
        self._thinking_block: int | None = None
        self._tool_blocks: dict[int, int] = {}
        self._stop_reason: str | None = None
        self._usage = ir.Usage()
        self._has_usage = False
        self._errored = False

    def _start(self, model: str) -> list[str]:
        self._started = True
        return [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_proxy",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
        ]

    def _ensure_started(self, model: str = "") -> list[str]:
        return [] if self._started else self._start(model)

    def _new_block(self) -> int:
        index = len(self._blocks)
        self._blocks.append(index)
        return index

    def feed(self, event: ir.StreamEvent) -> list[str]:
        out: list[str] = []
        if self._errored:
            return out
        if isinstance(event, ir.StreamStart):
            out.extend(self._ensure_started(event.model))
        elif isinstance(event, ir.TextDelta):
            out.extend(self._ensure_started())
            if self._text_block is None:
                self._text_block = self._new_block()
                out.append(
                    sse_event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": self._text_block,
                            "content_block": {"type": "text", "text": ""},
                        },
                    )
                )
            out.append(
                sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": self._text_block,
                        "delta": {"type": "text_delta", "text": event.text},
                    },
                )
            )
        elif isinstance(event, ir.ThinkingDelta):
            out.extend(self._ensure_started())
            if self._thinking_block is None:
                self._thinking_block = self._new_block()
                out.append(
                    sse_event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": self._thinking_block,
                            "content_block": {"type": "thinking", "thinking": ""},
                        },
                    )
                )
            out.append(
                sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": self._thinking_block,
                        "delta": {
                            "type": "thinking_delta",
                            "thinking": event.text,
                        },
                    },
                )
            )
        elif isinstance(event, ir.ToolCallStart):
            out.extend(self._ensure_started())
            if event.index not in self._tool_blocks:
                block_index = self._new_block()
                self._tool_blocks[event.index] = block_index
                out.append(
                    sse_event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": block_index,
                            "content_block": {
                                "type": "tool_use",
                                "id": event.id,
                                "name": event.name,
                                "input": {},
                            },
                        },
                    )
                )
        elif isinstance(event, ir.ToolCallDelta):
            mapped = self._tool_blocks.get(event.index)
            if mapped is not None:
                out.append(
                    sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": mapped,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": event.partial_json,
                            },
                        },
                    )
                )
        elif isinstance(event, ir.StreamFinish):
            self._stop_reason = event.stop_reason
        elif isinstance(event, ir.StreamUsage):
            if event.canonical is not None:
                self._usage = event.canonical
                self._has_usage = True
        elif isinstance(event, ir.StreamError):
            self._errored = True
            out.append(
                sse_event(
                    "error",
                    {
                        "type": "error",
                        "error": {
                            "type": event.error_type,
                            "message": event.message,
                        },
                    },
                )
            )
        return out

    def finish(self) -> list[str]:
        if self._errored:
            return []
        out: list[str] = []
        out.extend(self._ensure_started())
        for block_index in self._blocks:
            out.append(
                sse_event(
                    "content_block_stop",
                    {"type": "content_block_stop", "index": block_index},
                )
            )
        usage = (
            anthropic_usage_wire(self._usage)
            if self._has_usage
            else {"input_tokens": 0, "output_tokens": 0}
        )
        out.append(
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {
                        "stop_reason": self._stop_reason or FALLBACK_STOP_REASON,
                        "stop_sequence": None,
                    },
                    "usage": usage,
                },
            )
        )
        out.append(sse_event("message_stop", {"type": "message_stop"}))
        return out


class AnthropicAdapter(ProtocolAdapter):
    name = "anthropic"
    path_prefixes = ("v1/messages",)

    def detect_score(self, body: dict[str, Any]) -> int:
        score = 0
        if "system" in body and isinstance(body.get("system"), list):
            score = max(score, 2)
        tools = body.get("tools")
        if (
            isinstance(tools, list)
            and tools
            and isinstance(tools[0], dict)
            and "input_schema" in tools[0]
        ):
            score = max(score, 1)
        return score

    def convert_path(self, path: str, target_format: str) -> str:
        if path == "v1/messages":
            if target_format == "openai":
                return "v1/chat/completions"
            if target_format == "responses":
                return "v1/responses"
        return path

    def request_to_ir(self, body: dict[str, Any]) -> ir.Request:
        messages: list[ir.Message] = []
        for raw in body.get("messages") or []:
            if not isinstance(raw, dict):
                continue
            role = raw.get("role")
            if role not in ("user", "assistant"):
                continue
            messages.append(
                ir.Message(
                    role="assistant" if role == "assistant" else "user",
                    parts=_request_parts(raw.get("content"), str(role)),
                )
            )
        tools: list[ir.Tool] = []
        for raw_tool in body.get("tools") or []:
            if not isinstance(raw_tool, dict):
                continue
            name = str(raw_tool.get("name") or "")
            if not name:
                continue
            schema = raw_tool.get("input_schema")
            tools.append(
                ir.Tool(
                    name=name,
                    description=str(raw_tool.get("description") or ""),
                    input_schema=(
                        schema
                        if isinstance(schema, dict)
                        else {"type": "object", "properties": {}}
                    ),
                )
            )
        choice_raw = body.get("tool_choice")
        disable_parallel: bool | None = None
        if isinstance(choice_raw, dict):
            raw_disable = choice_raw.get("disable_parallel_tool_use")
            if isinstance(raw_disable, bool):
                disable_parallel = raw_disable
        stop_raw = body.get("stop_sequences")
        stop: list[str] | None
        if isinstance(stop_raw, list):
            stop = [str(item) for item in stop_raw]
        elif isinstance(stop_raw, str):
            stop = [stop_raw]
        else:
            stop = None
        return ir.Request(
            model=str(body.get("model") or ""),
            stream=bool(body.get("stream", False)),
            system=system_to_text(body.get("system")),
            messages=messages,
            max_tokens=int_or_none(body.get("max_tokens")),
            temperature=number_or_none(body.get("temperature")),
            top_p=number_or_none(body.get("top_p")),
            stop=stop,
            tools=tools,
            tool_choice=_tool_choice_to_ir(choice_raw),
            disable_parallel_tool_use=disable_parallel,
            thinking=_thinking_to_ir(body.get("thinking")),
        )

    def request_from_ir(self, request: ir.Request) -> dict[str, Any]:
        max_tokens = int(request.max_tokens or DEFAULT_ANTHROPIC_MAX_TOKENS)
        out: dict[str, Any] = {
            "model": request.model,
            "stream": request.stream,
            "max_tokens": max_tokens,
        }
        if request.thinking is not None:
            if request.thinking.enabled:
                budget = request.thinking.budget_tokens
                if budget is None or budget <= 0:
                    budget = 2048
                ceiling = max(1, max_tokens - 1)
                if budget > ceiling:
                    budget = ceiling
                out["thinking"] = {"type": "enabled", "budget_tokens": budget}
            else:
                out["thinking"] = {"type": "disabled"}
        if request.temperature is not None:
            out["temperature"] = request.temperature
        if request.top_p is not None:
            out["top_p"] = request.top_p
        if request.stop is not None:
            out["stop_sequences"] = list(request.stop)
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            blocks = _blocks_from_ir(message)
            if blocks:
                messages.append({"role": message.role, "content": blocks})
        out["messages"] = messages
        if request.system.strip():
            out["system"] = [{"type": "text", "text": request.system.strip()}]
        if request.tools:
            out["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in request.tools
            ]
        choice = _tool_choice_from_ir(
            request.tool_choice, request.disable_parallel_tool_use
        )
        if choice is not None:
            out["tool_choice"] = choice
        return out

    def response_to_ir(self, body: dict[str, Any]) -> ir.Response:
        parts: list[ir.Part] = []
        for block in body.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(ir.TextPart(str(block.get("text") or "")))
            elif btype == "tool_use":
                parts.append(
                    ir.ToolUsePart(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        input=dict_or_empty(block.get("input")),
                    )
                )
            elif btype == "thinking":
                parts.append(
                    ir.ThinkingPart(
                        text=str(block.get("thinking") or ""),
                        signature=str(block.get("signature") or ""),
                    )
                )
        usage_raw = dict_or_empty(body.get("usage"))
        stop_sequence = body.get("stop_sequence")
        return ir.Response(
            id=str(body.get("id") or ""),
            model=str(body.get("model") or ""),
            parts=parts,
            stop_reason=canonical_stop_reason(body.get("stop_reason")),
            stop_sequence=stop_sequence if isinstance(stop_sequence, str) else None,
            usage=self.usage_from_raw(usage_raw),
        )

    def response_from_ir(self, response: ir.Response) -> dict[str, Any]:
        blocks: list[dict[str, Any]] = []
        for part in response.parts:
            if isinstance(part, ir.TextPart):
                if part.text:
                    blocks.append({"type": "text", "text": part.text})
            elif isinstance(part, ir.ToolUsePart):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": part.id,
                        "name": part.name,
                        "input": part.input,
                    }
                )
            elif isinstance(part, ir.ThinkingPart):
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": part.text,
                        "signature": part.signature,
                    }
                )
        return {
            "id": response.id or "msg_proxy",
            "type": "message",
            "role": "assistant",
            "model": response.model,
            "content": blocks,
            "stop_reason": canonical_stop_reason(response.stop_reason),
            "stop_sequence": response.stop_sequence,
            "usage": self.usage_to_wire(response.usage),
        }

    def new_stream_decoder(self) -> StreamDecoder:
        return _AnthropicStreamDecoder()

    def new_stream_encoder(self) -> StreamEncoder:
        return _AnthropicStreamEncoder()

    def usage_from_raw(self, raw: dict[str, Any]) -> ir.Usage:
        return ir.Usage(
            input_tokens=int_or_zero(raw.get("input_tokens")),
            output_tokens=int_or_zero(raw.get("output_tokens")),
            cache_read_input_tokens=int_or_zero(raw.get("cache_read_input_tokens")),
            cache_creation_input_tokens=int_or_zero(
                raw.get("cache_creation_input_tokens")
            ),
        )

    def usage_to_wire(self, usage: ir.Usage) -> dict[str, Any]:
        return anthropic_usage_wire(usage)

    def extract_sse_usage(self, sse_data: bytes) -> dict[str, Any] | None:
        merged: dict[str, Any] = {}
        model = ""
        stop_reason = ""
        for chunk in iter_sse_chunks(sse_data):
            if isinstance(chunk.get("model"), str):
                model = chunk["model"]
            else:
                message = chunk.get("message")
                if isinstance(message, dict) and isinstance(message.get("model"), str):
                    model = message["model"]
            sr = chunk.get("stop_reason")
            if not isinstance(sr, str):
                delta = chunk.get("delta")
                sr = delta.get("stop_reason") if isinstance(delta, dict) else None
            if isinstance(sr, str) and sr:
                stop_reason = sr
            usage = chunk.get("usage")
            if not isinstance(usage, dict):
                message = chunk.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                for key, value in usage.items():
                    if value is not None:
                        merged[key] = value
        if not merged:
            return None
        result: dict[str, Any] = {"usage": merged}
        if model:
            result["model"] = model
        if stop_reason:
            result["stop_reason"] = stop_reason
        return result

    def extract_output(self, sse_data: bytes) -> str:
        text = sse_data.decode("utf-8", errors="replace")
        lines = text.split("\n")
        output: list[str] = []
        if not any(line.startswith("data: ") for line in lines):
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                return ""
            if isinstance(body, dict):
                content = body.get("content", [])
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            block_text = block.get("text")
                            if isinstance(block_text, str):
                                output.append(block_text)
            full = "".join(output)
            return full[:2000] if full else ""
        for chunk in iter_sse_chunks(sse_data):
            delta = dict_or_empty(chunk.get("delta"))
            if isinstance(delta.get("text"), str):
                output.append(delta["text"])
            content = chunk.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        output.append(str(block.get("text") or ""))
        full = "".join(output)
        return full[:2000] if full else ""

    def extract_sse_tool_names(self, sse_data: bytes) -> list[str]:
        names: list[str] = []
        for chunk in iter_sse_chunks(sse_data):
            if chunk.get("type") != "content_block_start":
                continue
            block = chunk.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name", "")
                if name:
                    names.append(str(name))
        return names

    def response_tool_names(self, body: dict[str, Any]) -> list[str]:
        names: list[str] = []
        content = body.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name", "")
                    if name:
                        names.append(str(name))
        return names
