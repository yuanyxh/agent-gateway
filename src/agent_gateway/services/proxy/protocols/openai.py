"""OpenAI Chat Completions protocol adapter."""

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
    FALLBACK_FINISH_REASON,
    FINISH_REASON_MAP,
    budget_effort,
    dict_or_empty,
    effort_budget,
    finish_to_stop,
    int_or_none,
    int_or_zero,
    number_or_none,
    stop_to_finish,
    tool_index,
    upstream_error,
)


def openai_usage_wire(usage: ir.Usage) -> dict[str, Any]:
    prompt = (
        usage.input_tokens
        + usage.cache_read_input_tokens
        + usage.cache_creation_input_tokens
    )
    out: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": usage.output_tokens,
        "total_tokens": prompt + usage.output_tokens,
    }
    if usage.cache_read_input_tokens:
        out["prompt_tokens_details"] = {"cached_tokens": usage.cache_read_input_tokens}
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


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _user_parts(content: object) -> list[ir.Part]:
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
        elif btype == "image_url":
            image_raw = block.get("image_url")
            url = (
                str(image_raw.get("url") or "")
                if isinstance(image_raw, dict)
                else str(image_raw or "")
            )
            image = _image_from_url(url)
            if image is not None:
                parts.append(image)
    return parts


def _tool_content_parts(content: object) -> tuple[ir.TextPart | ir.ImagePart, ...]:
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
        elif btype == "image_url":
            image_raw = block.get("image_url")
            url = (
                str(image_raw.get("url") or "")
                if isinstance(image_raw, dict)
                else str(image_raw or "")
            )
            image = _image_from_url(url)
            if image is not None:
                parts.append(image)
        elif btype == "refusal":
            parts.append(ir.TextPart(str(block.get("refusal") or "")))
        else:
            parts.append(ir.TextPart(f"[{btype or 'unknown'} content]"))
    return tuple(parts)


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


def _assistant_parts(message: dict[str, Any]) -> list[ir.Part]:
    parts: list[ir.Part] = []
    content = message.get("content")
    if isinstance(content, str) and content:
        parts.append(ir.TextPart(content))
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(ir.TextPart(str(block.get("text") or "")))
    for tc in message.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = dict_or_empty(tc.get("function"))
        parts.append(
            ir.ToolUsePart(
                id=str(tc.get("id") or ""),
                name=str(fn.get("name") or ""),
                input=_parse_arguments(fn.get("arguments")),
            )
        )
    legacy = message.get("function_call")
    if isinstance(legacy, dict):
        parts.append(
            ir.ToolUsePart(
                id="",
                name=str(legacy.get("name") or ""),
                input=_parse_arguments(legacy.get("arguments")),
            )
        )
    return parts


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
        fn = choice.get("function")
        name = fn.get("name") if isinstance(fn, dict) else choice.get("name")
        if isinstance(name, str) and name:
            return ir.ToolChoice(mode="tool", name=name)
    return None


def _thinking_from_openai(
    body: dict[str, Any], max_tokens: int
) -> ir.ThinkingConfig | None:
    raw = body.get("thinking")
    thinking = dict(raw) if isinstance(raw, dict) else None
    effort_raw = body.get("reasoning_effort")
    effort = effort_raw.strip().lower() if isinstance(effort_raw, str) else ""
    if thinking is None:
        if not effort:
            return None
        if effort == "none":
            return ir.ThinkingConfig(enabled=False)
        thinking = {"type": "enabled"}
    ttype = str(thinking.get("type") or "").strip().lower()
    if ttype == "disabled" or effort == "none":
        return ir.ThinkingConfig(enabled=False)
    if ttype == "enabled" or effort:
        budget = thinking.get("budget_tokens")
        if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
            budget = effort_budget(effort) if effort else 2048
        ceiling = max(1, max_tokens - 1)
        if budget > ceiling:
            budget = ceiling
        return ir.ThinkingConfig(enabled=True, budget_tokens=budget)
    return None


class _OpenAIStreamDecoder(StreamDecoder):
    def __init__(self) -> None:
        self._started = False
        self._model = ""
        self._tools: dict[int, dict[str, Any]] = {}
        self._errored = False

    def _feed_tool_call(
        self,
        events: list[ir.StreamEvent],
        idx: int,
        call_id: str,
        name: str,
        arguments: str,
    ) -> None:
        state = self._tools.setdefault(
            idx, {"id": "", "name": "", "started": False, "buffered": ""}
        )
        if call_id:
            state["id"] = call_id
        if name:
            state["name"] = name
        if arguments:
            state["buffered"] = str(state["buffered"]) + arguments
        if not state["started"] and state["name"]:
            state["started"] = True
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
        elif state["started"] and state["buffered"]:
            events.append(
                ir.ToolCallDelta(index=idx, partial_json=str(state["buffered"]))
            )
            state["buffered"] = ""

    def _flush_pending(self, events: list[ir.StreamEvent]) -> None:
        for idx in sorted(self._tools):
            state = self._tools[idx]
            if state["started"]:
                continue
            state["started"] = True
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

    def feed(self, chunk: dict[str, Any]) -> list[ir.StreamEvent]:
        events: list[ir.StreamEvent] = []
        if self._errored:
            return events
        if isinstance(chunk.get("error"), dict) and not chunk.get("choices"):
            self._errored = True
            error_type, message = upstream_error(chunk.get("error"))
            events.append(ir.StreamError(message=message, error_type=error_type))
            events.append(ir.StreamFinish(stop_reason="error", raw_stop_reason="error"))
            return events
        model_raw = chunk.get("model")
        model = model_raw if isinstance(model_raw, str) else ""
        if not self._started:
            self._started = True
            self._model = model
            events.append(ir.StreamStart(model))
        elif model and model != self._model:
            self._model = model
            events.append(ir.StreamStart(model))
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            events.append(
                ir.StreamUsage(raw={k: v for k, v in usage.items() if v is not None})
            )
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = dict_or_empty(choice.get("delta"))
            text = delta.get("content")
            if isinstance(text, str) and text:
                events.append(ir.TextDelta(text))
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = dict_or_empty(tc.get("function"))
                args = fn.get("arguments")
                self._feed_tool_call(
                    events,
                    tool_index(tc.get("index", 0)),
                    str(tc.get("id") or ""),
                    str(fn.get("name") or ""),
                    args if isinstance(args, str) else "",
                )
            legacy = delta.get("function_call")
            if isinstance(legacy, dict):
                legacy_args = legacy.get("arguments")
                self._feed_tool_call(
                    events,
                    0,
                    "call_legacy",
                    str(legacy.get("name") or ""),
                    legacy_args if isinstance(legacy_args, str) else "",
                )
            finish = choice.get("finish_reason")
            if isinstance(finish, str) and finish:
                self._flush_pending(events)
                events.append(ir.StreamFinish(stop_reason=finish_to_stop(finish)))
        return events


class _OpenAIStreamEncoder(StreamEncoder):
    def __init__(self) -> None:
        self.created = int(time.time())
        self.model = ""
        self.sent_role = False
        self.finish_reason: str | None = None
        self.usage = ir.Usage()
        self.has_usage = False
        self.tool_index: dict[int, int] = {}
        self.next_tool = 0
        self.errored = False

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None) -> str:
        payload = {
            "id": "chatcmpl_proxy",
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _ensure_role(self) -> list[str]:
        if self.sent_role:
            return []
        self.sent_role = True
        return [self._chunk({"role": "assistant"}, None)]

    def feed(self, event: ir.StreamEvent) -> list[str]:
        out: list[str] = []
        if self.errored:
            return out
        if isinstance(event, ir.StreamStart):
            self.model = event.model
            out.extend(self._ensure_role())
        elif isinstance(event, ir.TextDelta):
            out.extend(self._ensure_role())
            out.append(self._chunk({"content": event.text}, None))
        elif isinstance(event, ir.ToolCallStart):
            out.extend(self._ensure_role())
            idx = self.tool_index.get(event.index)
            if idx is None:
                idx = self.next_tool
                self.next_tool += 1
                self.tool_index[event.index] = idx
                out.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": event.id,
                                    "type": "function",
                                    "function": {
                                        "name": event.name,
                                        "arguments": "",
                                    },
                                }
                            ]
                        },
                        None,
                    )
                )
        elif isinstance(event, ir.ToolCallDelta):
            mapped = self.tool_index.get(event.index)
            if mapped is not None:
                out.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": mapped,
                                    "function": {"arguments": event.partial_json},
                                }
                            ]
                        },
                        None,
                    )
                )
        elif isinstance(event, ir.StreamFinish):
            self.finish_reason = stop_to_finish(event.stop_reason)
        elif isinstance(event, ir.StreamUsage):
            if event.canonical is not None:
                self.usage = event.canonical
                self.has_usage = True
        elif isinstance(event, ir.StreamError):
            self.errored = True
            out.append(
                "data: "
                + json.dumps(
                    {
                        "error": {
                            "message": event.message,
                            "type": event.error_type,
                        }
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        return out

    def finish(self) -> list[str]:
        if self.errored:
            return []
        out: list[str] = []
        out.extend(self._ensure_role())
        out.append(self._chunk({}, self.finish_reason or FALLBACK_FINISH_REASON))
        if self.has_usage:
            out.append(
                "data: "
                + json.dumps(
                    {
                        "id": "chatcmpl_proxy",
                        "object": "chat.completion.chunk",
                        "created": self.created,
                        "model": self.model,
                        "choices": [],
                        "usage": openai_usage_wire(self.usage),
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        out.append("data: [DONE]\n\n")
        return out


class OpenAIAdapter(ProtocolAdapter):
    name = "openai"
    path_prefixes = ("v1/chat/completions", "v1/completions")

    def detect_score(self, body: dict[str, Any]) -> int:
        score = 0
        messages = body.get("messages")
        if (
            isinstance(messages, list)
            and messages
            and isinstance(messages[0], dict)
            and messages[0].get("role") == "system"
        ):
            score = max(score, 2)
        tools = body.get("tools")
        if (
            isinstance(tools, list)
            and tools
            and isinstance(tools[0], dict)
            and tools[0].get("type") == "function"
        ):
            score = max(score, 1)
        return score

    def convert_path(self, path: str, target_format: str) -> str:
        if path in ("v1/chat/completions", "v1/completions"):
            if target_format == "anthropic":
                return "v1/messages"
            if target_format == "responses":
                return "v1/responses"
        return path

    def request_to_ir(self, body: dict[str, Any]) -> ir.Request:
        system_parts: list[str] = []
        messages: list[ir.Message] = []
        for raw in body.get("messages") or []:
            if not isinstance(raw, dict):
                continue
            role = raw.get("role")
            if role in ("system", "developer"):
                system_parts.append(_content_text(raw.get("content")))
            elif role == "user":
                messages.append(
                    ir.Message(role="user", parts=_user_parts(raw.get("content")))
                )
            elif role == "assistant":
                messages.append(
                    ir.Message(role="assistant", parts=_assistant_parts(raw))
                )
            elif role == "tool":
                result_part = ir.ToolResultPart(
                    tool_use_id=str(raw.get("tool_call_id") or ""),
                    content=_tool_content_parts(raw.get("content")),
                )
                if (
                    messages
                    and messages[-1].role == "user"
                    and messages[-1].parts
                    and all(
                        isinstance(p, ir.ToolResultPart) for p in messages[-1].parts
                    )
                ):
                    messages[-1].parts.append(result_part)
                else:
                    messages.append(ir.Message(role="user", parts=[result_part]))
        tools: list[ir.Tool] = []
        for raw_tool in body.get("tools") or []:
            if not isinstance(raw_tool, dict):
                continue
            if raw_tool.get("type") != "function":
                continue
            fn = raw_tool.get("function")
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "")
            if not name:
                continue
            params = fn.get("parameters")
            tools.append(
                ir.Tool(
                    name=name,
                    description=str(fn.get("description") or ""),
                    input_schema=(
                        params
                        if isinstance(params, dict)
                        else {"type": "object", "properties": {}}
                    ),
                )
            )
        stop_raw = body.get("stop")
        if isinstance(stop_raw, list):
            stop: list[str] | None = [str(item) for item in stop_raw]
        elif isinstance(stop_raw, str):
            stop = [stop_raw]
        else:
            stop = None
        max_tokens = int_or_none(body.get("max_completion_tokens"))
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
            thinking=_thinking_from_openai(body, effective_max),
        )

    def request_from_ir(self, request: ir.Request) -> dict[str, Any]:
        out: dict[str, Any] = {
            "model": request.model,
            "stream": request.stream,
        }
        if request.stream:
            out["stream_options"] = {"include_usage": True}
        if request.max_tokens is not None:
            out["max_completion_tokens"] = int(request.max_tokens)
        if request.temperature is not None:
            out["temperature"] = request.temperature
        if request.top_p is not None:
            out["top_p"] = request.top_p
        if request.stop is not None:
            out["stop"] = list(request.stop)
        messages: list[dict[str, Any]] = []
        if request.system.strip():
            messages.append({"role": "system", "content": request.system})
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
                    messages.append({"role": "system", "content": text})
                continue
            if message.role == "user":
                pending: list[ir.Part] = []

                def flush() -> None:
                    if pending:
                        content = _openai_user_content(pending)
                        if content is not None:
                            messages.append({"role": "user", "content": content})
                        pending.clear()

                for part in message.parts:
                    if isinstance(part, ir.ToolResultPart):
                        flush()
                        if part.tool_use_id in emitted_results:
                            continue
                        emitted_results.add(part.tool_use_id)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": part.tool_use_id,
                                "content": _openai_tool_content(part.content),
                            }
                        )
                    elif isinstance(part, (ir.TextPart, ir.ImagePart)):
                        pending.append(part)
                flush()
            else:
                for part in message.parts:
                    if isinstance(part, ir.TextPart):
                        if part.text:
                            messages.append({"role": "assistant", "content": part.text})
                    elif isinstance(part, ir.ToolUsePart):
                        messages.append(
                            {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": part.id,
                                        "type": "function",
                                        "function": {
                                            "name": part.name,
                                            "arguments": json.dumps(
                                                part.input, ensure_ascii=False
                                            ),
                                        },
                                    }
                                ],
                            }
                        )
                        result = results.get(part.id)
                        if result is not None and part.id not in emitted_results:
                            emitted_results.add(part.id)
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": part.id,
                                    "content": _openai_tool_content(result.content),
                                }
                            )
        out["messages"] = messages
        if request.tools:
            out["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in request.tools
            ]
        if request.tool_choice is not None:
            mode = request.tool_choice.mode
            if mode == "tool":
                out["tool_choice"] = {
                    "type": "function",
                    "function": {"name": request.tool_choice.name},
                }
            elif mode in ("auto", "required", "none"):
                out["tool_choice"] = mode
        if request.disable_parallel_tool_use:
            out["parallel_tool_calls"] = False
        if request.thinking is not None:
            out["reasoning_effort"] = (
                budget_effort(request.thinking.budget_tokens)
                if request.thinking.enabled
                else "none"
            )
        return out

    def response_to_ir(self, body: dict[str, Any]) -> ir.Response:
        choices = body.get("choices")
        first = (
            choices[0]
            if isinstance(choices, list) and choices and isinstance(choices[0], dict)
            else {}
        )
        message = dict_or_empty(first.get("message"))
        parts: list[ir.Part] = []
        content = message.get("content")
        if isinstance(content, str) and content:
            parts.append(ir.TextPart(content))
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(ir.TextPart(str(block.get("text") or "")))
        has_text = any(isinstance(part, ir.TextPart) and part.text for part in parts)
        refusal = message.get("refusal")
        if isinstance(refusal, str) and refusal and not has_text:
            parts.append(ir.TextPart(refusal))
        for tc in message.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = dict_or_empty(tc.get("function"))
            parts.append(
                ir.ToolUsePart(
                    id=str(tc.get("id") or ""),
                    name=str(fn.get("name") or ""),
                    input=_parse_arguments(fn.get("arguments")),
                )
            )
        legacy = message.get("function_call")
        if isinstance(legacy, dict):
            parts.append(
                ir.ToolUsePart(
                    id="call_legacy",
                    name=str(legacy.get("name") or ""),
                    input=_parse_arguments(legacy.get("arguments")),
                )
            )
        return ir.Response(
            id=str(body.get("id") or ""),
            model=str(body.get("model") or ""),
            parts=parts,
            stop_reason=finish_to_stop(first.get("finish_reason")),
            stop_sequence=None,
            usage=self.usage_from_raw(dict_or_empty(body.get("usage"))),
        )

    def response_from_ir(self, response: ir.Response) -> dict[str, Any]:
        texts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for part in response.parts:
            if isinstance(part, ir.TextPart):
                texts.append(part.text)
            elif isinstance(part, ir.ToolUsePart):
                tool_calls.append(
                    {
                        "id": part.id,
                        "type": "function",
                        "function": {
                            "name": part.name,
                            "arguments": json.dumps(part.input, ensure_ascii=False),
                        },
                    }
                )
        message: dict[str, Any] = {"role": "assistant", "content": "".join(texts)}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {
            "id": response.id or "chatcmpl_proxy",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": response.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": stop_to_finish(response.stop_reason),
                }
            ],
            "usage": self.usage_to_wire(response.usage),
        }

    def new_stream_decoder(self) -> StreamDecoder:
        return _OpenAIStreamDecoder()

    def new_stream_encoder(self) -> StreamEncoder:
        return _OpenAIStreamEncoder()

    def usage_from_raw(self, raw: dict[str, Any]) -> ir.Usage:
        prompt = int_or_zero(raw.get("prompt_tokens"))
        completion = int_or_zero(raw.get("completion_tokens"))
        details = dict_or_empty(raw.get("prompt_tokens_details"))
        cached = int_or_zero(details.get("cached_tokens"))
        if not cached:
            cached = int_or_zero(raw.get("prompt_cache_hit_tokens"))
        creation = int_or_zero(details.get("cache_creation_tokens"))
        return ir.Usage(
            input_tokens=max(prompt - cached, 0),
            output_tokens=completion,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=creation,
        )

    def usage_to_wire(self, usage: ir.Usage) -> dict[str, Any]:
        return openai_usage_wire(usage)

    def extract_sse_usage(self, sse_data: bytes) -> dict[str, Any] | None:
        merged: dict[str, Any] = {}
        model = ""
        stop_reason = ""
        for chunk in iter_sse_chunks(sse_data):
            if isinstance(chunk.get("model"), str):
                model = chunk["model"]
            choices = chunk.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                fr = choices[0].get("finish_reason")
                if isinstance(fr, str) and fr:
                    stop_reason = FINISH_REASON_MAP.get(fr, fr)
            usage = chunk.get("usage")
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
        if "prompt_tokens" in merged:
            merged["input_tokens"] = merged["prompt_tokens"]
        if "completion_tokens" in merged:
            merged["output_tokens"] = merged["completion_tokens"]
        details = merged.get("prompt_tokens_details")
        if isinstance(details, dict) and "cached_tokens" in details:
            merged["cache_read_input_tokens"] = details["cached_tokens"]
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
                choices = body.get("choices", [])
                if isinstance(choices, list) and choices:
                    first = choices[0]
                    message = first.get("message") if isinstance(first, dict) else None
                    content = (
                        message.get("content") if isinstance(message, dict) else None
                    )
                    if isinstance(content, str):
                        output.append(content)
            full = "".join(output)
            return full[:2000] if full else ""
        for chunk in iter_sse_chunks(sse_data):
            choices = chunk.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                delta = dict_or_empty(choices[0].get("delta"))
                content = delta.get("content")
                if isinstance(content, str):
                    output.append(content)
        full = "".join(output)
        return full[:2000] if full else ""

    def extract_sse_tool_names(self, sse_data: bytes) -> list[str]:
        names: list[str] = []
        seen: set[int] = set()
        for chunk in iter_sse_chunks(sse_data):
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = dict_or_empty(choice.get("delta"))
                for call in delta.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    raw_idx = call.get("index")
                    idx = tool_index(raw_idx) if raw_idx is not None else None
                    if idx is not None and idx in seen:
                        continue
                    name = str(dict_or_empty(call.get("function")).get("name") or "")
                    if not name:
                        continue
                    if idx is not None:
                        seen.add(idx)
                    names.append(name)
        return names

    def response_tool_names(self, body: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for choice in body.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            message = dict_or_empty(choice.get("message"))
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = dict_or_empty(call.get("function"))
                name = fn.get("name", "")
                if name:
                    names.append(str(name))
        return names


def _openai_user_content(parts: list[ir.Part]) -> str | list[dict[str, Any]] | None:
    texts = [part.text for part in parts if isinstance(part, ir.TextPart)]
    images = [part for part in parts if isinstance(part, ir.ImagePart)]
    if not images:
        return "".join(texts) if texts else None
    content: list[dict[str, Any]] = [{"type": "text", "text": text} for text in texts]
    content.extend(
        {"type": "image_url", "image_url": {"url": _image_url(image)}}
        for image in images
    )
    return content


def _openai_tool_content(
    parts: tuple[ir.TextPart | ir.ImagePart, ...],
) -> str | list[dict[str, Any]]:
    texts = [part.text for part in parts if isinstance(part, ir.TextPart)]
    images = [part for part in parts if isinstance(part, ir.ImagePart)]
    if not images:
        return "\n".join(texts)
    content: list[dict[str, Any]] = [{"type": "text", "text": text} for text in texts]
    content.extend(
        {"type": "image_url", "image_url": {"url": _image_url(image)}}
        for image in images
    )
    return content
