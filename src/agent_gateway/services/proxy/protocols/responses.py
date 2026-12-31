"""OpenAI Responses protocol adapter (/v1/responses)."""

from __future__ import annotations

import json
import time
from typing import Any

from agent_gateway.services.proxy.protocols import ir
from agent_gateway.services.proxy.protocols.base import (
    ProtocolAdapter,
    StreamDecoder,
    StreamEncoder,
    iter_sse_chunks,
)
from agent_gateway.services.proxy.protocols.mapping import (
    DEFAULT_ANTHROPIC_MAX_TOKENS,
    FALLBACK_STOP_REASON,
    budget_effort,
    dict_or_empty,
    effort_budget,
    int_or_none,
    int_or_zero,
    number_or_none,
    tool_index,
    upstream_error,
)

_TEXT_TYPES = ("input_text", "output_text", "text")


def responses_usage_wire(usage: ir.Usage) -> dict[str, Any]:
    prompt = (
        usage.input_tokens
        + usage.cache_read_input_tokens
        + usage.cache_creation_input_tokens
    )
    out: dict[str, Any] = {
        "input_tokens": prompt,
        "output_tokens": usage.output_tokens,
        "total_tokens": prompt + usage.output_tokens,
    }
    if usage.cache_read_input_tokens:
        out["input_tokens_details"] = {"cached_tokens": usage.cache_read_input_tokens}
    return out


def _image_from_url(url: str) -> ir.ImagePart | None:
    if not url:
        return None
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header[5:].split(";", 1)[0] if header.startswith("data:") else ""
        return ir.ImagePart(media_type=media_type, data=data)
    return ir.ImagePart(url=url)


def _image_url(image: ir.ImagePart) -> str:
    if image.data:
        return f"data:{image.media_type or 'image/png'};base64,{image.data}"
    return image.url


def _parse_arguments(arguments: object) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str) or not arguments.strip():
        return {}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _content_parts(content: object) -> list[ir.Part]:
    if isinstance(content, str):
        return [ir.TextPart(content)] if content else []
    if not isinstance(content, list):
        return []
    parts: list[ir.Part] = []
    for block in content:
        if isinstance(block, str):
            parts.append(ir.TextPart(block))
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in _TEXT_TYPES:
            parts.append(ir.TextPart(str(block.get("text") or "")))
        elif btype == "input_image":
            raw_url = block.get("image_url")
            url = (
                str(raw_url.get("url") or "")
                if isinstance(raw_url, dict)
                else str(raw_url or "")
            )
            image = _image_from_url(url)
            if image is not None:
                parts.append(image)
        elif btype == "image_url":
            raw_url = block.get("image_url")
            url = (
                str(raw_url.get("url") or "")
                if isinstance(raw_url, dict)
                else str(raw_url or "")
            )
            image = _image_from_url(url)
            if image is not None:
                parts.append(image)
        elif btype == "refusal":
            parts.append(ir.TextPart(str(block.get("refusal") or "")))
        elif btype:
            parts.append(ir.TextPart(f"[{btype} content]"))
    return parts


def _tool_output_parts(output: object) -> tuple[ir.TextPart | ir.ImagePart, ...]:
    if isinstance(output, str):
        return (ir.TextPart(output),) if output else ()
    parts = [
        part
        for part in _content_parts(output)
        if isinstance(part, (ir.TextPart, ir.ImagePart))
    ]
    return tuple(parts)


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and str(block.get("type") or "") in _TEXT_TYPES
        )
    return ""


def _thinking_from_responses(
    body: dict[str, Any], max_tokens: int
) -> ir.ThinkingConfig | None:
    reasoning = body.get("reasoning")
    effort = ""
    if isinstance(reasoning, dict):
        raw_effort = reasoning.get("effort")
        if isinstance(raw_effort, str):
            effort = raw_effort.strip().lower()
    if not effort:
        raw_effort = body.get("reasoning_effort")
        if isinstance(raw_effort, str):
            effort = raw_effort.strip().lower()
    if not effort:
        return None
    if effort in ("none", "disabled"):
        return ir.ThinkingConfig(enabled=False)
    budget = effort_budget(effort)
    ceiling = max(1, max_tokens - 1)
    return ir.ThinkingConfig(enabled=True, budget_tokens=min(budget, ceiling))


def _tool_choice_to_ir(choice: object) -> ir.ToolChoice | None:
    if isinstance(choice, str):
        if choice == "auto":
            return ir.ToolChoice(mode="auto")
        if choice == "required":
            return ir.ToolChoice(mode="required")
        if choice == "none":
            return ir.ToolChoice(mode="none")
        return None
    if isinstance(choice, dict):
        if choice.get("type") == "function":
            name = choice.get("name")
            if isinstance(name, str) and name:
                return ir.ToolChoice(mode="tool", name=name)
        fn = choice.get("function")
        if isinstance(fn, dict):
            name = fn.get("name")
            if isinstance(name, str) and name:
                return ir.ToolChoice(mode="tool", name=name)
    return None


def _stop_reason_from_response(body: dict[str, Any]) -> str:
    status = str(body.get("status") or "")
    if status in ("failed", "cancelled"):
        return "error"
    if status == "incomplete":
        details = dict_or_empty(body.get("incomplete_details"))
        reason = str(details.get("reason") or "")
        if reason == "max_output_tokens":
            return "max_tokens"
        if reason == "content_filter":
            return "content_filter"
        return FALLBACK_STOP_REASON
    output = body.get("output")
    if isinstance(output, list):
        for item in output:
            if isinstance(item, dict) and item.get("type") == "function_call":
                return "tool_use"
    return "end_turn"


def _response_usage_raw(body: dict[str, Any]) -> dict[str, Any] | None:
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    return {key: value for key, value in usage.items() if value is not None}


def _response_output_text(body: dict[str, Any]) -> str:
    chunks: list[str] = []
    output = body.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for block in item.get("content") or []:
                if (
                    isinstance(block, dict)
                    and block.get("type") in ("output_text", "text")
                    and isinstance(block.get("text"), str)
                ):
                    chunks.append(block["text"])
    full = "".join(chunks)
    return full[:2000] if full else ""


def _response_tool_entries(body: dict[str, Any]) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    output = body.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "function_call":
                continue
            name = str(item.get("name") or "")
            key = str(item.get("call_id") or item.get("id") or name)
            if name and key not in seen:
                seen.add(key)
                entries.append((key, name))
    return entries


def _response_tool_names_from_output(body: dict[str, Any]) -> list[str]:
    return [name for _, name in _response_tool_entries(body)]


def _sse_event(event_type: str, data: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _iter_responses_chunks(sse_data: bytes) -> list[dict[str, Any]]:
    text = sse_data.decode("utf-8", errors="replace")
    if not any(line.startswith("data: ") for line in text.split("\n")):
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            return []
        if isinstance(body, dict):
            return [{"type": "response.completed", "response": body}]
        return []
    return list(iter_sse_chunks(sse_data))


class _ResponsesStreamDecoder(StreamDecoder):
    def __init__(self) -> None:
        self._started = False
        self._model = ""
        self._finished = False
        self._tools: dict[int, dict[str, Any]] = {}
        self._item_index: dict[str, int] = {}
        self._text_seen: set[str] = set()
        self._args_seen: set[int] = set()
        self._emitted_text = False
        self._emitted_thinking = False
        self._emitted_tool = False

    def _ensure_started(self, events: list[ir.StreamEvent], model: str) -> None:
        if self._started:
            return
        self._started = True
        self._model = model
        events.append(ir.StreamStart(model))

    def _index_from(self, chunk: dict[str, Any], item_id: str) -> int:
        if item_id and item_id in self._item_index:
            return self._item_index[item_id]
        raw = chunk.get("output_index")
        if raw is None:
            return 0
        return tool_index(raw)

    def _feed_tool(
        self, events: list[ir.StreamEvent], idx: int, call_id: str, name: str, args: str
    ) -> None:
        state = self._tools.setdefault(
            idx,
            {
                "id": "",
                "name": "",
                "started": False,
                "buffered": "",
                "total": "",
            },
        )
        if call_id:
            state["id"] = call_id
        if name:
            state["name"] = name
        if args:
            state["buffered"] = str(state["buffered"]) + args
            state["total"] = str(state.get("total") or "") + args
            self._args_seen.add(idx)
        if not state["started"] and state["name"]:
            state["started"] = True
            self._emitted_tool = True
            events.append(
                ir.ToolCallStart(
                    index=idx, id=str(state["id"]), name=str(state["name"])
                )
            )
        if state["started"] and state["buffered"]:
            events.append(
                ir.ToolCallDelta(index=idx, partial_json=str(state["buffered"]))
            )
            state["buffered"] = ""

    def _flush_tools(self, events: list[ir.StreamEvent]) -> None:
        for idx in sorted(self._tools):
            state = self._tools[idx]
            if not state["started"]:
                state["started"] = True
                self._emitted_tool = True
                events.append(
                    ir.ToolCallStart(
                        index=idx, id=str(state["id"]), name=str(state["name"])
                    )
                )
                if state["buffered"]:
                    events.append(
                        ir.ToolCallDelta(index=idx, partial_json=str(state["buffered"]))
                    )
                    state["buffered"] = ""

    def _handle_response(
        self, events: list[ir.StreamEvent], response: dict[str, Any], final: bool
    ) -> None:
        error = response.get("error")
        failed = str(response.get("status") or "") in ("failed", "cancelled")
        is_error_final = final and (failed or (isinstance(error, dict) and error))
        output = response.get("output")
        has_output = isinstance(output, list) and bool(output)
        model = response.get("model")
        if isinstance(model, str) and model and (not is_error_final or has_output):
            if not self._started:
                self._ensure_started(events, model)
            elif model != self._model:
                self._model = model
                events.append(ir.StreamStart(model))
        usage_raw = _response_usage_raw(response)
        if final and usage_raw:
            events.append(ir.StreamUsage(raw=usage_raw))
        if not final:
            return
        self._apply_final_output(events, response)
        self._flush_tools(events)
        if not self._finished:
            self._finished = True
            if is_error_final:
                error_type, message = upstream_error(error)
                events.append(ir.StreamError(message=message, error_type=error_type))
            stop_reason = (
                "error" if is_error_final else _stop_reason_from_response(response)
            )
            events.append(ir.StreamFinish(stop_reason=stop_reason))

    def _apply_final_output(
        self, events: list[ir.StreamEvent], response: dict[str, Any]
    ) -> None:
        output = response.get("output")
        if not isinstance(output, list):
            return
        for pos, item in enumerate(output):
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "message" and not self._emitted_text:
                texts = [
                    block["text"]
                    for block in item.get("content") or []
                    if isinstance(block, dict)
                    and isinstance(block.get("text"), str)
                    and block["text"]
                ]
                if texts:
                    self._emitted_text = True
                    events.append(ir.TextDelta("".join(texts)))
            elif itype == "reasoning" and not self._emitted_thinking:
                texts = [
                    block["text"]
                    for block in (item.get("summary") or [])
                    + (item.get("content") or [])
                    if isinstance(block, dict)
                    and isinstance(block.get("text"), str)
                    and block["text"]
                ]
                if texts:
                    self._emitted_thinking = True
                    events.append(ir.ThinkingDelta("".join(texts)))
            elif itype == "function_call":
                idx = pos
                tool_state = self._tools.get(idx)
                arguments = item.get("arguments")
                args = arguments if isinstance(arguments, str) else ""
                call_id = str(item.get("call_id") or item.get("id") or "")
                name = str(item.get("name") or "")
                if tool_state is None or not tool_state.get("started"):
                    if name or args:
                        self._feed_tool(events, idx, call_id, name, args)
                else:
                    total = str(tool_state.get("total") or "")
                    if args.startswith(total) and len(args) > len(total):
                        self._feed_tool(events, idx, call_id, name, args[len(total) :])

    def feed(self, chunk: dict[str, Any]) -> list[ir.StreamEvent]:
        events: list[ir.StreamEvent] = []
        if self._finished:
            return events
        ctype = str(chunk.get("type") or "")
        response = chunk.get("response")
        if ctype == "error" or (not ctype and isinstance(chunk.get("error"), dict)):
            if not self._finished:
                self._finished = True
                payload = chunk.get("error")
                if not isinstance(payload, (dict, str)):
                    payload = chunk
                error_type, message = upstream_error(payload)
                events.append(ir.StreamError(message=message, error_type=error_type))
                events.append(
                    ir.StreamFinish(stop_reason="error", raw_stop_reason="error")
                )
            return events
        if isinstance(response, dict):
            final = ctype in (
                "response.completed",
                "response.incomplete",
                "response.failed",
            )
            self._handle_response(events, response, final)
            if ctype == "response.failed" or final:
                return events
            if not self._started:
                model = response.get("model")
                self._ensure_started(events, model if isinstance(model, str) else "")
        elif not self._started:
            model = chunk.get("model")
            self._ensure_started(events, model if isinstance(model, str) else "")
        if ctype == "response.output_item.added":
            item = dict_or_empty(chunk.get("item"))
            item_id = str(item.get("id") or "")
            raw_index = chunk.get("output_index")
            idx = tool_index(raw_index) if raw_index is not None else 0
            if item_id:
                self._item_index[item_id] = idx
            if item.get("type") == "function_call":
                self._feed_tool(
                    events,
                    idx,
                    str(item.get("call_id") or item_id),
                    str(item.get("name") or ""),
                    "",
                )
        elif ctype in (
            "response.output_text.delta",
            "response.refusal.delta",
        ):
            delta = chunk.get("delta")
            item_id = str(chunk.get("item_id") or "")
            if isinstance(delta, str) and delta:
                if item_id:
                    self._text_seen.add(item_id)
                self._emitted_text = True
                events.append(ir.TextDelta(delta))
        elif ctype in (
            "response.reasoning_summary_text.delta",
            "response.reasoning_text.delta",
        ):
            delta = chunk.get("delta")
            if isinstance(delta, str) and delta:
                self._emitted_thinking = True
                events.append(ir.ThinkingDelta(delta))
        elif ctype == "response.function_call_arguments.delta":
            delta = chunk.get("delta")
            item_id = str(chunk.get("item_id") or "")
            idx = self._index_from(chunk, item_id)
            state = self._tools.get(idx, {"id": item_id, "name": ""})
            call_id = str(state.get("id") or item_id)
            name = str(state.get("name") or "")
            if isinstance(delta, str) and delta:
                self._feed_tool(events, idx, call_id, name, delta)
        elif ctype == "response.output_item.done":
            item = dict_or_empty(chunk.get("item"))
            item_id = str(item.get("id") or "")
            raw_index = chunk.get("output_index")
            idx = tool_index(raw_index) if raw_index is not None else 0
            if item_id:
                self._item_index[item_id] = idx
            if item.get("type") == "function_call":
                arguments = item.get("arguments")
                args = arguments if isinstance(arguments, str) else ""
                tool_state = self._tools.get(idx)
                total = str(tool_state.get("total") or "") if tool_state else ""
                if idx not in self._args_seen and args:
                    self._feed_tool(
                        events,
                        idx,
                        str(item.get("call_id") or item_id),
                        str(item.get("name") or ""),
                        args,
                    )
                elif args.startswith(total) and len(args) > len(total):
                    self._feed_tool(
                        events,
                        idx,
                        str(item.get("call_id") or item_id),
                        str(item.get("name") or ""),
                        args[len(total) :],
                    )
            elif item.get("type") == "message" and item_id not in self._text_seen:
                texts = [
                    block["text"]
                    for block in item.get("content") or []
                    if isinstance(block, dict)
                    and isinstance(block.get("text"), str)
                    and block["text"]
                ]
                if texts:
                    self._emitted_text = True
                    events.append(ir.TextDelta("".join(texts)))
        return events


class _ResponsesStreamEncoder(StreamEncoder):
    def __init__(self) -> None:
        self.created = int(time.time())
        self.model = ""
        self._started = False
        self._seq = 0
        self._output: list[dict[str, Any]] = []
        self._message: dict[str, Any] | None = None
        self._reasoning: dict[str, Any] | None = None
        self._tools: dict[int, dict[str, Any]] = {}
        self._stop_reason = FALLBACK_STOP_REASON
        self._usage = ir.Usage()
        self._has_usage = False
        self._errored = False

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def _next_index(self) -> int:
        return len(self._output)

    def _ensure_started(self) -> list[str]:
        if self._started:
            return []
        self._started = True
        response = {
            "id": "resp_proxy",
            "object": "response",
            "created_at": self.created,
            "status": "in_progress",
            "model": self.model,
            "output": [],
        }
        return [
            _sse_event(
                "response.created",
                {"type": "response.created", "response": response},
            )
        ]

    def _message_item(self) -> tuple[dict[str, Any], int]:
        if self._message is None:
            idx = self._next_index()
            self._message = {
                "id": self._next_id("msg"),
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
                "output_index": idx,
                "text": "",
                "added": False,
            }
            self._output.append(self._message)
        return self._message, int(self._message["output_index"])

    def _reasoning_item(self) -> tuple[dict[str, Any], int]:
        if self._reasoning is None:
            idx = self._next_index()
            self._reasoning = {
                "id": self._next_id("rs"),
                "type": "reasoning",
                "summary": [],
                "output_index": idx,
                "text": "",
                "added": False,
            }
            self._output.append(self._reasoning)
        return self._reasoning, int(self._reasoning["output_index"])

    def feed(self, event: ir.StreamEvent) -> list[str]:
        out: list[str] = []
        if self._errored:
            return out
        if isinstance(event, ir.StreamStart):
            self.model = event.model or self.model
            out.extend(self._ensure_started())
        elif isinstance(event, ir.TextDelta):
            out.extend(self._ensure_started())
            item, idx = self._message_item()
            item_id = str(item["id"])
            if not item["added"]:
                item["added"] = True
                out.append(
                    _sse_event(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": idx,
                            "item": {
                                "id": item_id,
                                "type": "message",
                                "role": "assistant",
                                "status": "in_progress",
                                "content": [],
                            },
                        },
                    )
                )
                out.append(
                    _sse_event(
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "item_id": item_id,
                            "output_index": idx,
                            "content_index": 0,
                            "part": {
                                "type": "output_text",
                                "text": "",
                                "annotations": [],
                            },
                        },
                    )
                )
            item["text"] = str(item["text"]) + event.text
            out.append(
                _sse_event(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": item_id,
                        "output_index": idx,
                        "content_index": 0,
                        "delta": event.text,
                    },
                )
            )
        elif isinstance(event, ir.ThinkingDelta):
            out.extend(self._ensure_started())
            item, idx = self._reasoning_item()
            item_id = str(item["id"])
            if not item["added"]:
                item["added"] = True
                out.append(
                    _sse_event(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": idx,
                            "item": {
                                "id": item_id,
                                "type": "reasoning",
                                "summary": [],
                            },
                        },
                    )
                )
                out.append(
                    _sse_event(
                        "response.reasoning_summary_part.added",
                        {
                            "type": "response.reasoning_summary_part.added",
                            "item_id": item_id,
                            "output_index": idx,
                            "summary_index": 0,
                            "part": {"type": "summary_text", "text": ""},
                        },
                    )
                )
            item["text"] = str(item["text"]) + event.text
            out.append(
                _sse_event(
                    "response.reasoning_summary_text.delta",
                    {
                        "type": "response.reasoning_summary_text.delta",
                        "item_id": item_id,
                        "output_index": idx,
                        "summary_index": 0,
                        "delta": event.text,
                    },
                )
            )
        elif isinstance(event, ir.ToolCallStart):
            out.extend(self._ensure_started())
            if event.index not in self._tools:
                idx = self._next_index()
                item = {
                    "id": self._next_id("fc"),
                    "type": "function_call",
                    "call_id": event.id,
                    "name": event.name,
                    "arguments": "",
                    "status": "in_progress",
                    "output_index": idx,
                }
                self._tools[event.index] = item
                self._output.append(item)
                out.append(
                    _sse_event(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": idx,
                            "item": {
                                "id": item["id"],
                                "type": "function_call",
                                "call_id": event.id,
                                "name": event.name,
                                "arguments": "",
                                "status": "in_progress",
                            },
                        },
                    )
                )
        elif isinstance(event, ir.ToolCallDelta):
            tool_item = self._tools.get(event.index)
            if tool_item is not None:
                tool_item["arguments"] = (
                    str(tool_item["arguments"]) + event.partial_json
                )
                out.append(
                    _sse_event(
                        "response.function_call_arguments.delta",
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": tool_item["id"],
                            "output_index": tool_item["output_index"],
                            "delta": event.partial_json,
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
                _sse_event(
                    "error",
                    {
                        "type": "error",
                        "code": event.error_type,
                        "message": event.message,
                        "param": None,
                    },
                )
            )
        return out

    def _final_response(self) -> dict[str, Any]:
        status = "completed"
        incomplete: dict[str, Any] | None = None
        if self._stop_reason == "error":
            status = "failed"
        elif self._stop_reason == "max_tokens":
            status = "incomplete"
            incomplete = {"reason": "max_output_tokens"}
        elif self._stop_reason == "content_filter":
            status = "incomplete"
            incomplete = {"reason": "content_filter"}
        output: list[dict[str, Any]] = []
        for item in self._output:
            itype = item["type"]
            if itype == "message":
                output.append(
                    {
                        "id": item["id"],
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": item["text"],
                                "annotations": [],
                            }
                        ],
                    }
                )
            elif itype == "reasoning":
                output.append(
                    {
                        "id": item["id"],
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": item["text"]}],
                    }
                )
            elif itype == "function_call":
                output.append(
                    {
                        "id": item["id"],
                        "type": "function_call",
                        "call_id": item["call_id"],
                        "name": item["name"],
                        "arguments": item["arguments"],
                        "status": "completed",
                    }
                )
        response: dict[str, Any] = {
            "id": "resp_proxy",
            "object": "response",
            "created_at": self.created,
            "status": status,
            "model": self.model,
            "output": output,
            "usage": responses_usage_wire(self._usage),
        }
        if incomplete is not None:
            response["incomplete_details"] = incomplete
        return response

    def finish(self) -> list[str]:
        if self._errored:
            return []
        out: list[str] = []
        out.extend(self._ensure_started())
        for item in self._output:
            itype = item["type"]
            idx = item["output_index"]
            if itype == "message":
                out.append(
                    _sse_event(
                        "response.output_text.done",
                        {
                            "type": "response.output_text.done",
                            "item_id": item["id"],
                            "output_index": idx,
                            "content_index": 0,
                            "text": item["text"],
                        },
                    )
                )
                out.append(
                    _sse_event(
                        "response.content_part.done",
                        {
                            "type": "response.content_part.done",
                            "item_id": item["id"],
                            "output_index": idx,
                            "content_index": 0,
                            "part": {
                                "type": "output_text",
                                "text": item["text"],
                                "annotations": [],
                            },
                        },
                    )
                )
                final_item = {
                    "id": item["id"],
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": item["text"],
                            "annotations": [],
                        }
                    ],
                }
            elif itype == "reasoning":
                out.append(
                    _sse_event(
                        "response.reasoning_summary_text.done",
                        {
                            "type": "response.reasoning_summary_text.done",
                            "item_id": item["id"],
                            "output_index": idx,
                            "summary_index": 0,
                            "text": item["text"],
                        },
                    )
                )
                final_item = {
                    "id": item["id"],
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": item["text"]}],
                }
            else:
                out.append(
                    _sse_event(
                        "response.function_call_arguments.done",
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": item["id"],
                            "output_index": idx,
                            "arguments": item["arguments"],
                        },
                    )
                )
                final_item = {
                    "id": item["id"],
                    "type": "function_call",
                    "call_id": item["call_id"],
                    "name": item["name"],
                    "arguments": item["arguments"],
                    "status": "completed",
                }
            out.append(
                _sse_event(
                    "response.output_item.done",
                    {
                        "type": "response.output_item.done",
                        "output_index": idx,
                        "item": final_item,
                    },
                )
            )
        final = self._final_response()
        event_type = {
            "incomplete": "response.incomplete",
            "failed": "response.failed",
        }.get(str(final["status"]), "response.completed")
        out.append(_sse_event(event_type, {"type": event_type, "response": final}))
        return out


class ResponsesAdapter(ProtocolAdapter):
    name = "responses"
    path_prefixes = ("v1/responses",)

    def detect_score(self, body: dict[str, Any]) -> int:
        if "messages" in body:
            return 0
        score = 0
        if "input" in body:
            score = 2
        elif "max_output_tokens" in body or "instructions" in body:
            score = 1
        return score

    def convert_path(self, path: str, target_format: str) -> str:
        if path == "v1/responses":
            if target_format == "anthropic":
                return "v1/messages"
            if target_format == "openai":
                return "v1/chat/completions"
        return path

    def request_to_ir(self, body: dict[str, Any]) -> ir.Request:
        system_parts: list[str] = []
        instructions = body.get("instructions")
        if isinstance(instructions, str) and instructions:
            system_parts.append(instructions)
        messages: list[ir.Message] = []
        raw_input = body.get("input")
        items: list[object]
        if isinstance(raw_input, str):
            items = [{"role": "user", "content": raw_input}]
        elif isinstance(raw_input, list):
            items = list(raw_input)
        else:
            items = []
        for item in items:
            if isinstance(item, str):
                messages.append(ir.Message(role="user", parts=[ir.TextPart(item)]))
                continue
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype == "function_call":
                part = ir.ToolUsePart(
                    id=str(item.get("call_id") or item.get("id") or ""),
                    name=str(item.get("name") or ""),
                    input=_parse_arguments(item.get("arguments")),
                )
                if messages and messages[-1].role == "assistant":
                    messages[-1].parts.append(part)
                else:
                    messages.append(ir.Message(role="assistant", parts=[part]))
                continue
            if itype == "function_call_output":
                result = ir.ToolResultPart(
                    tool_use_id=str(item.get("call_id") or ""),
                    content=_tool_output_parts(item.get("output")),
                )
                if (
                    messages
                    and messages[-1].role == "user"
                    and messages[-1].parts
                    and all(
                        isinstance(p, ir.ToolResultPart) for p in messages[-1].parts
                    )
                ):
                    messages[-1].parts.append(result)
                else:
                    messages.append(ir.Message(role="user", parts=[result]))
                continue
            if itype == "reasoning":
                continue
            role = str(item.get("role") or "user")
            content = item.get("content")
            if role in ("system", "developer"):
                system_parts.append(_content_text(content))
            elif role == "assistant":
                parts = _content_parts(content)
                if messages and messages[-1].role == "assistant":
                    messages[-1].parts.extend(parts)
                elif parts:
                    messages.append(ir.Message(role="assistant", parts=parts))
            elif role == "user":
                parts = _content_parts(content)
                messages.append(ir.Message(role="user", parts=parts))
        tools: list[ir.Tool] = []
        for raw_tool in body.get("tools") or []:
            if not isinstance(raw_tool, dict):
                continue
            if raw_tool.get("type") != "function":
                continue
            fn = raw_tool.get("function")
            source = fn if isinstance(fn, dict) else raw_tool
            name = str(source.get("name") or "")
            if not name:
                continue
            params = source.get("parameters")
            tools.append(
                ir.Tool(
                    name=name,
                    description=str(source.get("description") or ""),
                    input_schema=(
                        params
                        if isinstance(params, dict)
                        else {"type": "object", "properties": {}}
                    ),
                )
            )
        stop_raw = body.get("stop")
        stop: list[str] | None
        if isinstance(stop_raw, list):
            stop = [str(item) for item in stop_raw]
        elif isinstance(stop_raw, str):
            stop = [stop_raw]
        else:
            stop = None
        max_tokens = int_or_none(body.get("max_output_tokens"))
        if max_tokens is None:
            max_tokens = int_or_none(body.get("max_tokens"))
        effective_max = max_tokens or DEFAULT_ANTHROPIC_MAX_TOKENS
        disable_parallel: bool | None = None
        if body.get("parallel_tool_calls") is False:
            disable_parallel = True
        return ir.Request(
            model=str(body.get("model") or ""),
            stream=bool(body.get("stream", False)),
            system="\n".join(system_parts).strip(),
            messages=messages,
            max_tokens=max_tokens,
            temperature=number_or_none(body.get("temperature")),
            top_p=number_or_none(body.get("top_p")),
            stop=stop,
            tools=tools,
            tool_choice=_tool_choice_to_ir(body.get("tool_choice")),
            disable_parallel_tool_use=disable_parallel,
            thinking=_thinking_from_responses(body, effective_max),
        )

    def request_from_ir(self, request: ir.Request) -> dict[str, Any]:
        out: dict[str, Any] = {
            "model": request.model,
            "input": [],
            "store": False,
        }
        if request.stream:
            out["stream"] = True
        if request.system.strip():
            out["instructions"] = request.system
        if request.max_tokens is not None:
            out["max_output_tokens"] = int(request.max_tokens)
        if request.temperature is not None:
            out["temperature"] = request.temperature
        if request.top_p is not None:
            out["top_p"] = request.top_p
        items: list[dict[str, Any]] = []
        call_seq = 0
        results: dict[str, ir.ToolResultPart] = {}
        for message in request.messages:
            for part in message.parts:
                if isinstance(part, ir.ToolResultPart):
                    results.setdefault(part.tool_use_id, part)
        emitted_results: set[str] = set()
        for message in request.messages:
            if message.role == "system":
                text = "".join(
                    part.text for part in message.parts if isinstance(part, ir.TextPart)
                )
                if text.strip():
                    items.append(
                        {
                            "role": "developer",
                            "content": [{"type": "input_text", "text": text}],
                        }
                    )
                continue
            if message.role == "user":
                pending: list[dict[str, Any]] = []

                def flush() -> None:
                    if pending:
                        items.append({"role": "user", "content": list(pending)})
                        pending.clear()

                for part in message.parts:
                    if isinstance(part, ir.ToolResultPart):
                        flush()
                        if part.tool_use_id in emitted_results:
                            continue
                        emitted_results.add(part.tool_use_id)
                        items.append(
                            {
                                "type": "function_call_output",
                                "call_id": part.tool_use_id,
                                "output": _responses_tool_output(part.content),
                            }
                        )
                    elif isinstance(part, ir.TextPart):
                        if part.text:
                            pending.append({"type": "input_text", "text": part.text})
                    elif isinstance(part, ir.ImagePart):
                        pending.append(
                            {
                                "type": "input_image",
                                "image_url": _image_url(part),
                            }
                        )
                flush()
            else:
                for part in message.parts:
                    if isinstance(part, ir.TextPart):
                        if part.text:
                            items.append(
                                {
                                    "role": "assistant",
                                    "content": [
                                        {"type": "output_text", "text": part.text}
                                    ],
                                }
                            )
                    elif isinstance(part, ir.ToolUsePart):
                        call_seq += 1
                        call_id = part.id or f"call_{call_seq}"
                        items.append(
                            {
                                "type": "function_call",
                                "call_id": call_id,
                                "name": part.name,
                                "arguments": json.dumps(part.input, ensure_ascii=False),
                            }
                        )
                        result = results.get(call_id)
                        if result is not None and call_id not in emitted_results:
                            emitted_results.add(call_id)
                            items.append(
                                {
                                    "type": "function_call_output",
                                    "call_id": call_id,
                                    "output": _responses_tool_output(result.content),
                                }
                            )
        out["input"] = items
        if request.tools:
            out["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                }
                for tool in request.tools
            ]
        if request.tool_choice is not None:
            mode = request.tool_choice.mode
            if mode == "tool":
                out["tool_choice"] = {
                    "type": "function",
                    "name": request.tool_choice.name,
                }
            elif mode in ("auto", "required", "none"):
                out["tool_choice"] = mode
        if request.disable_parallel_tool_use:
            out["parallel_tool_calls"] = False
        if request.thinking is not None:
            reasoning: dict[str, Any] = {
                "effort": (
                    budget_effort(request.thinking.budget_tokens)
                    if request.thinking.enabled
                    else "none"
                )
            }
            if request.thinking.enabled:
                reasoning["summary"] = "auto"
            out["reasoning"] = reasoning
        return out

    def response_to_ir(self, body: dict[str, Any]) -> ir.Response:
        parts: list[ir.Part] = []
        output = body.get("output")
        if isinstance(output, list):
            for item in output:
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "")
                if itype == "message":
                    for block in item.get("content") or []:
                        if not isinstance(block, dict):
                            continue
                        btype = str(block.get("type") or "")
                        if btype in ("output_text", "text"):
                            text = str(block.get("text") or "")
                            if text:
                                parts.append(ir.TextPart(text))
                        elif btype == "refusal":
                            refusal = str(block.get("refusal") or "")
                            if refusal:
                                parts.append(ir.TextPart(refusal))
                elif itype == "function_call":
                    parts.append(
                        ir.ToolUsePart(
                            id=str(item.get("call_id") or item.get("id") or ""),
                            name=str(item.get("name") or ""),
                            input=_parse_arguments(item.get("arguments")),
                        )
                    )
                elif itype == "reasoning":
                    texts: list[str] = []
                    for block in item.get("summary") or []:
                        if isinstance(block, dict) and isinstance(
                            block.get("text"), str
                        ):
                            texts.append(block["text"])
                    for block in item.get("content") or []:
                        if isinstance(block, dict) and isinstance(
                            block.get("text"), str
                        ):
                            texts.append(block["text"])
                    reasoning_text = "".join(texts)
                    if reasoning_text:
                        parts.append(ir.ThinkingPart(text=reasoning_text))
        return ir.Response(
            id=str(body.get("id") or ""),
            model=str(body.get("model") or ""),
            parts=parts,
            stop_reason=_stop_reason_from_response(body),
            stop_sequence=None,
            usage=self.usage_from_raw(dict_or_empty(body.get("usage"))),
        )

    def response_from_ir(self, response: ir.Response) -> dict[str, Any]:
        output: list[dict[str, Any]] = []
        texts: list[str] = []
        tool_seq = 0
        reasoning_parts: list[str] = []
        for part in response.parts:
            if isinstance(part, ir.ThinkingPart):
                reasoning_parts.append(part.text)
            elif isinstance(part, ir.TextPart):
                texts.append(part.text)
            elif isinstance(part, ir.ToolUsePart):
                tool_seq += 1
                output.append(
                    {
                        "id": f"fc_{tool_seq}",
                        "type": "function_call",
                        "call_id": part.id or f"call_{tool_seq}",
                        "name": part.name,
                        "arguments": json.dumps(part.input, ensure_ascii=False),
                        "status": "completed",
                    }
                )
        ordered: list[dict[str, Any]] = []
        seq = 0
        for text in reasoning_parts:
            seq += 1
            ordered.append(
                {
                    "id": f"rs_{seq}",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": text}],
                }
            )
        if texts:
            text = "".join(texts)
            ordered.append(
                {
                    "id": "msg_proxy",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": text,
                            "annotations": [],
                        }
                    ],
                }
            )
        ordered.extend(output)
        status = "completed"
        incomplete: dict[str, Any] | None = None
        if response.stop_reason == "error":
            status = "failed"
        elif response.stop_reason == "max_tokens":
            status = "incomplete"
            incomplete = {"reason": "max_output_tokens"}
        elif response.stop_reason == "content_filter":
            status = "incomplete"
            incomplete = {"reason": "content_filter"}
        result: dict[str, Any] = {
            "id": response.id or "resp_proxy",
            "object": "response",
            "created_at": int(time.time()),
            "status": status,
            "model": response.model,
            "output": ordered,
            "usage": self.usage_to_wire(response.usage),
        }
        if incomplete is not None:
            result["incomplete_details"] = incomplete
        return result

    def new_stream_decoder(self) -> StreamDecoder:
        return _ResponsesStreamDecoder()

    def new_stream_encoder(self) -> StreamEncoder:
        return _ResponsesStreamEncoder()

    def usage_from_raw(self, raw: dict[str, Any]) -> ir.Usage:
        prompt = int_or_zero(raw.get("input_tokens"))
        completion = int_or_zero(raw.get("output_tokens"))
        details = dict_or_empty(raw.get("input_tokens_details"))
        cached = int_or_zero(details.get("cached_tokens"))
        return ir.Usage(
            input_tokens=max(prompt - cached, 0),
            output_tokens=completion,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=0,
        )

    def usage_to_wire(self, usage: ir.Usage) -> dict[str, Any]:
        return responses_usage_wire(usage)

    def extract_sse_usage(self, sse_data: bytes) -> dict[str, Any] | None:
        merged: dict[str, Any] = {}
        model = ""
        stop_reason = ""
        for chunk in _iter_responses_chunks(sse_data):
            response = chunk.get("response")
            if isinstance(response, dict):
                if isinstance(response.get("model"), str):
                    model = response["model"]
                usage = _response_usage_raw(response)
                if usage:
                    merged.update(usage)
                stop = _stop_reason_from_response(response)
                if stop:
                    stop_reason = stop
            elif chunk.get("type") == "response.created":
                continue
        if not merged:
            return None
        result: dict[str, Any] = {"usage": merged}
        if model:
            result["model"] = model
        if stop_reason:
            result["stop_reason"] = stop_reason
        details = merged.get("input_tokens_details")
        if isinstance(details, dict) and "cached_tokens" in details:
            merged["cache_read_input_tokens"] = details["cached_tokens"]
        return result

    def extract_output(self, sse_data: bytes) -> str:
        text = sse_data.decode("utf-8", errors="replace")
        lines = text.split("\n")
        if not any(line.startswith("data: ") for line in lines):
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                return ""
            if isinstance(body, dict):
                return _response_output_text(body)
        chunks: list[str] = []
        for chunk in iter_sse_chunks(sse_data):
            if chunk.get("type") == "response.output_text.delta":
                delta = chunk.get("delta")
                if isinstance(delta, str):
                    chunks.append(delta)
        full = "".join(chunks)
        return full[:2000] if full else ""

    def extract_sse_tool_names(self, sse_data: bytes) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for chunk in _iter_responses_chunks(sse_data):
            response = chunk.get("response")
            if isinstance(response, dict):
                for key, name in _response_tool_entries(response):
                    if key not in seen:
                        seen.add(key)
                        names.append(name)
                continue
            ctype = chunk.get("type")
            if ctype == "response.output_item.added":
                item = dict_or_empty(chunk.get("item"))
                if item.get("type") == "function_call":
                    name = str(item.get("name") or "")
                    key = str(item.get("call_id") or item.get("id") or name)
                    if name and key not in seen:
                        seen.add(key)
                        names.append(name)
        return names

    def response_tool_names(self, body: dict[str, Any]) -> list[str]:
        return _response_tool_names_from_output(body)


def _responses_tool_output(
    parts: tuple[ir.TextPart | ir.ImagePart, ...],
) -> str | list[dict[str, Any]]:
    texts = [part.text for part in parts if isinstance(part, ir.TextPart)]
    images = [part for part in parts if isinstance(part, ir.ImagePart)]
    if not images:
        return "\n".join(texts)
    content: list[dict[str, Any]] = [
        {"type": "input_text", "text": text} for text in texts
    ]
    content.extend(
        {"type": "input_image", "image_url": _image_url(image)} for image in images
    )
    return content
