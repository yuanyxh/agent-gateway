"""Append a line at the end of the response: "what the proxy rewrote this turn".

The model name comes from message_start.message.model in the stream; the list of
rewrites is generated from the output_filter / skill_dedup stats on the request
side.

**Only appended to the final reply** (the last content block is text) — a tool
call turn ends with a tool_use block, and the reader of that line is the user;
inserting it into a tool call is both meaningless and may interfere with the
client's parsing of the tool block. The criterion is the block type, not
stop_reason: the latter only appears at message_delta, by which time the content
block has already stopped and there is no time to add another delta.

**Never appended to a structured reply**: a final text block that is one JSON
object belongs to a machine consumer (the `/goal` evaluator, a json_schema
request), whose strict parse fails on any trailing line.

The SSE injection point is a **deferred content_block_stop**: on receiving stop
it is buffered first, and only when the next event arrives is it known whether
it is the last — if so, a content_block_delta is inserted before it (reusing that
block's index), otherwise it is passed through as-is. No new block is created and
index increments need not be managed.

feed/finish both take and return bytes and internally use **incremental UTF-8
decoding**: SSE fragmentation can split a multi-byte character in half, and
per-fragment `decode()` would produce replacement characters and corrupt the
JSON.
"""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Callable
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.l10n import all_templates, compact_number, t
from agent_gateway.core.tenant import TenantContext

#: The line is built by joining these segments.
SEG_JOIN = " | "

#: Request-side stat name -> catalog key (the stats are internal identifiers; the text is not).
_PART_KEYS: dict[str, str] = {
    "outputFilter": "proxy.note.part.output_filter",
    "toolOutputDedup": "proxy.note.part.tool_output_dedup",
}


#: The gap between the appended line and the body
NOTE_SEPARATOR = "\n\n"


def _label(key: str, lang: str) -> str:
    catalog_key = _PART_KEYS.get(key)
    return t(catalog_key, lang=lang) if catalog_key else key


def context_tokens_of(usage: dict[str, Any]) -> int | None:
    """Total context this request carried, from the upstream's own usage numbers.

    `input_tokens` is only the uncached remainder — a long session reports a small input
    and a large cache_read, so summing all three is what actually approximates the context
    the model saw. Returns None when nothing is usable (no guess is better than a wrong one).
    """
    if not isinstance(usage, dict):
        return None
    total = (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
    )
    if total:
        return total
    prompt = usage.get("prompt_tokens") or 0
    return prompt or None


def _context_segment(
    context_tokens: int | None,
    lang: str,
    warn_tokens: int | None = None,
) -> str | None:
    if not context_tokens or context_tokens <= 0:
        return None
    resolved_warn = (
        config.proxy_context_warn_tokens() if warn_tokens is None else warn_tokens
    )
    seg = t("proxy.note.context", lang=lang, ctx=compact_number(context_tokens, lang))
    if resolved_warn > 0 and context_tokens >= resolved_warn:
        seg += t("proxy.note.context_hint", lang=lang)
    return seg


def cache_warning_lookup(
    context: TenantContext | None, model: str, lang: str = "zh-Hans"
) -> str | None:
    """Return the cache warning suffix when today's stable rate is at or below the threshold."""
    from agent_gateway.services.alert.cache_rate import cache_warning_text

    return cache_warning_text(context, model, lang)


def build_note(
    model: str,
    parts: list[str],
    lang: str,
    context_tokens: int | None = None,
    warn_tokens: int | None = None,
    *,
    cost: tuple[str, str] | None = None,
    cost_model: str = "",
    cache_warning: str = "",
) -> str | None:
    """Build the appended line; None when the model name is unavailable."""
    if not model:
        return None
    if cost is not None:
        cost_text, symbol = cost
        first = t(
            "proxy.note.cost",
            lang=lang,
            model=cost_model or model,
            cost=cost_text,
            symbol=symbol,
        )
    else:
        first = cost_model or model
    if cache_warning:
        first += cache_warning
    segs = [first]
    ctx = _context_segment(context_tokens, lang, warn_tokens)
    if ctx:
        segs.append(ctx)
    if not parts:
        segs.append(t("proxy.note.empty", lang=lang))
    else:
        labels = "/".join(_label(p, lang) for p in parts)
        segs.append(t("proxy.note.applied", lang=lang, parts=labels))
    return SEG_JOIN.join(segs)


#: The note's trailing segment, derived from every language's template so the strip side
#: cannot drift from the build side (even if the UI language changed mid-session).
NOTE_APPLIED_PREFIXES: tuple[str, ...] = tuple(
    tpl.split("{parts}")[0] for tpl in all_templates("proxy.note.applied").values()
)
NOTE_EMPTY_EXACT: frozenset[str] = frozenset(all_templates("proxy.note.empty").values())

_MODEL_SEG_RE = re.compile(r"[^\s|]+")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

_COST_FIELDS = {
    "model": r"[^|]+?",
    "cost": r"\d+\.\d{2}",
    "symbol": r"\S",
}


def _cost_segment_regex(template: str) -> re.Pattern[str]:
    parts: list[str] = []
    last = 0
    for match in _PLACEHOLDER_RE.finditer(template):
        parts.append(re.escape(template[last : match.start()]))
        field = match.group(1)
        parts.append(f"(?:{_COST_FIELDS.get(field, r'.+?')})")
        last = match.end()
    parts.append(re.escape(template[last:]))
    return re.compile("^" + "".join(parts) + "$")


NOTE_COST_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    _cost_segment_regex(tpl) for tpl in all_templates("proxy.note.cost").values()
)

NOTE_CACHE_WARNING_RE: re.Pattern[str] = re.compile(
    "(?:"
    + "|".join(
        re.escape(tpl).replace(r"\{threshold\}", r"[0-9]+(?:\.[0-9]+)?")
        for tpl in all_templates("proxy.note.cache_warning").values()
    )
    + ")$"
)


def _is_cost_segment(segment: str) -> bool:
    return any(pattern.fullmatch(segment) for pattern in NOTE_COST_PATTERNS)


def is_note_line(line: str) -> bool:
    """Whether a line has the shape of the appended note — used to strip the model's echoes of it."""
    segs = [s.strip() for s in line.split(SEG_JOIN)]
    if len(segs) < 2:
        return False
    first = NOTE_CACHE_WARNING_RE.sub("", segs[0]).strip()
    if not (_is_cost_segment(first) or _MODEL_SEG_RE.fullmatch(first)):
        return False
    body = segs[1:]
    if body and _is_cost_segment(body[-1]):
        body = body[:-1]
    if not body:
        return False
    tail = body[-1]
    return tail in NOTE_EMPTY_EXACT or tail.startswith(NOTE_APPLIED_PREFIXES)


def strip_notes_from_text(text: str) -> tuple[str, int]:
    """Drop note-shaped lines along with the blank line that preceded each. Returns (text, count)."""
    out: list[str] = []
    removed = 0
    for line in text.split("\n"):
        if is_note_line(line):
            removed += 1
            while out and not out[-1].strip():
                out.pop()
            continue
        out.append(line)
    return "\n".join(out), removed


def strip_notes_from_messages(messages: list[object]) -> int:
    """Strip note echoes from **assistant** messages (both API formats). Returns the count removed.

    Only assistant messages are touched: the note is only ever produced on the response side, so
    user text (where a Markdown table row contains " | ") is left alone.
    """
    removed = 0
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            new, count = strip_notes_from_text(content)
            if count:
                msg["content"] = new
                removed += count
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") not in (
                    "text",
                    "output_text",
                ):
                    continue
                new, count = strip_notes_from_text(block.get("text") or "")
                if count:
                    block["text"] = new
                    removed += count
    return removed


def strip_notes_from_request(body: dict[str, Any]) -> int:
    """Strip note echoes from the assistant history of a proxy request (messages or responses input)."""
    removed = 0
    messages = body.get("messages")
    if isinstance(messages, list):
        removed += strip_notes_from_messages(messages)
    items = body.get("input")
    if isinstance(items, list):
        removed += strip_notes_from_messages(items)
    return removed


def _data_of(event: str) -> dict[str, Any]:
    """Get the data JSON of an SSE event; returns {} when missing or unparseable."""
    for line in event.split("\n"):
        if line.startswith("data: "):
            try:
                parsed = json.loads(line[6:])
            except (json.JSONDecodeError, ValueError):
                return {}
            return parsed if isinstance(parsed, dict) else {}
    return {}


def is_structured_reply(text: str) -> bool:
    """A reply that is one JSON object belongs to a machine consumer, not a human: the
    `/goal` evaluator parses it strictly, so an appended line turns it into a parse error."""
    stripped = text.strip()
    if not stripped.startswith("{"):
        return False
    try:
        return isinstance(json.loads(stripped), dict)
    except (json.JSONDecodeError, ValueError):
        return False


class _NoteBuilder:
    """Build the note line for one response; shared by every protocol injector."""

    def __init__(
        self,
        parts: list[str],
        lang: str,
        warn_tokens: int | None = None,
        *,
        cost_lookup: Callable[[str, str], tuple[str, str] | None] | None = None,
        billing_provider: str = "",
        billing_model: str = "",
        note_model: str = "",
        cache_warning_lookup: Callable[[str], str | None] | None = None,
    ):
        self._parts = parts
        self._lang = lang
        self._warn_tokens = warn_tokens
        self._cost_lookup = cost_lookup
        self._billing_provider = billing_provider
        self._billing_model = billing_model
        self._note_model = note_model
        self._cache_warning_lookup = cache_warning_lookup

    def build(self, model: str, usage: Any) -> str | None:
        display_model = model or self._note_model or self._billing_model
        if not display_model:
            return None
        cost: tuple[str, str] | None = None
        cost_model = self._billing_model or display_model
        if self._cost_lookup is not None and cost_model:
            try:
                cost = self._cost_lookup(self._billing_provider, cost_model)
            except Exception:  # noqa: BLE001 - note cost must not break responses
                cost = None
        cache_warning = ""
        if self._cache_warning_lookup is not None:
            try:
                cache_warning = self._cache_warning_lookup(display_model) or ""
            except Exception:  # noqa: BLE001 - note warning must not break responses
                cache_warning = ""
        return build_note(
            display_model,
            self._parts,
            self._lang,
            context_tokens_of(usage) if isinstance(usage, dict) else None,
            self._warn_tokens,
            cost=cost,
            cost_model=self._note_model or cost_model,
            cache_warning=cache_warning,
        )


def _append_anthropic_note(resp: dict[str, Any], note: str) -> bool:
    content = resp.get("content")
    if not isinstance(content, list) or not content:
        return False
    last = content[-1]
    if not isinstance(last, dict) or last.get("type") != "text":
        return False
    text = last.get("text") or ""
    if is_structured_reply(text):
        return False
    last["text"] = text + NOTE_SEPARATOR + note
    return True


def _append_openai_note(resp: dict[str, Any], note: str) -> bool:
    choices = resp.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    changed = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        if choice.get("finish_reason") in ("tool_calls", "function_call"):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        if message.get("tool_calls") or message.get("function_call"):
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content:
            continue
        if is_structured_reply(content):
            continue
        message["content"] = content + NOTE_SEPARATOR + note
        changed = True
    return changed


def _append_responses_note(resp: dict[str, Any], note: str) -> bool:
    if str(resp.get("status") or "") in ("failed", "cancelled", "canceled"):
        return False
    output = resp.get("output")
    if not isinstance(output, list) or not output:
        return False
    last = output[-1]
    if not isinstance(last, dict) or last.get("type") != "message":
        return False
    content = last.get("content")
    if not isinstance(content, list):
        return False
    texts: list[str] = []
    target: dict[str, Any] | None = None
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in (
            "output_text",
            "text",
        ):
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        texts.append(text)
        if text:
            target = block
    combined = "".join(texts)
    if not combined or target is None or is_structured_reply(combined):
        return False
    target["text"] = str(target["text"]) + NOTE_SEPARATOR + note
    return True


class SSENoteInjector:
    """Feed anthropic SSE bytes segment by segment, inserting the appended line before the final text block closes."""

    def __init__(
        self,
        parts: list[str],
        lang: str,
        warn_tokens: int | None = None,
        *,
        cost_lookup: Callable[[str, str], tuple[str, str] | None] | None = None,
        billing_provider: str = "",
        billing_model: str = "",
        note_model: str = "",
        cache_warning_lookup: Callable[[str], str | None] | None = None,
    ):
        self._builder = _NoteBuilder(
            parts,
            lang,
            warn_tokens,
            cost_lookup=cost_lookup,
            billing_provider=billing_provider,
            billing_model=billing_model,
            note_model=note_model,
            cache_warning_lookup=cache_warning_lookup,
        )
        self._model = ""
        self._usage: dict[str, Any] = {}
        self._buf = ""
        self._block_type: dict[int | None, Any] = {}
        #: Text accumulated per block, kept only until the block is released, so the
        #: injector can tell a structured reply from prose before appending.
        self._text_by_index: dict[int | None, str] = {}
        self._pending_stop: tuple[int | None, str] | None = None
        # Hard stop at one note per response. The line answers "what did the proxy rewrite
        # this turn", so a second copy carries no information — and when the stream happens
        # to carry extra stop/delta cycles, an unbounded injector stacks the same line dozens
        # of times into the reply (observed: 86 identical lines in one message).
        self._injected = False
        self._errored = False
        #: How many `message_start` events this stream carried. A well-formed response has
        #: exactly one; more means another round's data leaked into the same stream (observed:
        #: two notes with different context sizes in one reply). Counted only to make that
        #: leak observable — the injection cap above already keeps it from showing twice.
        self.message_starts = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed(self, chunk: bytes) -> bytes:
        """Return the bytes that should be written to the client — may be shorter than the input (stop was buffered)."""
        self._buf += self._decoder.decode(chunk)
        out: list[str] = []
        while True:
            idx = self._buf.find("\n\n")
            if idx < 0:
                break
            event, self._buf = self._buf[: idx + 2], self._buf[idx + 2 :]
            out.append(self._handle(event))
        return "".join(out).encode()

    def finish(self) -> bytes:
        """End of stream: any residual stop must be the last block, so appending is safe."""
        if not self._buf and self._pending_stop is None:
            return b""
        out = self._release_pending(is_last=True) + self._buf
        self._buf = ""
        return out.encode()

    def _handle(self, event: str) -> str:
        data = _data_of(event)
        etype = data.get("type")
        index = data.get("index")
        if etype == "error" or event.lstrip().startswith("event: error"):
            self._errored = True
            return self._release_pending(is_last=False) + event
        if etype == "content_block_start":
            block = data.get("content_block")
            self._block_type[index] = (block or {}).get("type")
            self._text_by_index[index] = ""
            return self._release_pending(is_last=False) + event
        if etype == "content_block_stop":
            flushed = self._release_pending(is_last=False)
            self._pending_stop = (index, event)
            return flushed
        if etype == "content_block_delta":
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta":
                self._text_by_index[index] = self._text_by_index.get(index, "") + (
                    delta.get("text") or ""
                )
            return event
        if etype == "message_start":
            self.message_starts += 1
            message = data.get("message") or {}
            model = message.get("model") or ""
            if model:
                self._model = model
            self._merge_usage(message.get("usage"))
            self._merge_usage(data.get("usage"))
        elif etype in ("message_delta", "message_stop"):
            if etype == "message_delta":
                self._merge_usage(data.get("usage"))
            return self._release_pending(is_last=True) + event
        return event

    def _merge_usage(self, usage: Any) -> None:
        """Late usage (message_delta) supplies the context size for converted streams."""
        if not isinstance(usage, dict):
            return
        for key, value in usage.items():
            if value is None:
                continue
            existing = self._usage.get(key)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value == 0
                and isinstance(existing, (int, float))
                and existing > 0
            ):
                continue
            self._usage[key] = value

    def _build_note(self) -> str | None:
        return self._builder.build(self._model, self._usage)

    def _release_pending(self, is_last: bool) -> str:
        if self._pending_stop is None:
            return ""
        index, raw = self._pending_stop
        self._pending_stop = None
        if not is_last or self._errored:
            self._text_by_index.pop(index, None)
            return raw
        note = self._note_delta(index)
        self._text_by_index.pop(index, None)
        return note + raw

    def _note_delta(self, index: int | None) -> str:
        """Only append when a text block closes; tool_use and structured replies are left as-is."""
        if self._injected:
            return ""
        if self._block_type.get(index) != "text":
            return ""
        if is_structured_reply(self._text_by_index.get(index, "")):
            return ""
        note = self._build_note()
        if note is None:
            return ""
        self._injected = True
        payload = {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": NOTE_SEPARATOR + note},
        }
        body = json.dumps(payload, ensure_ascii=False)
        return f"event: content_block_delta\ndata: {body}\n\n"


class NoteBodyBuffer:
    """Non-streaming response: buffer the full body first, then parse and append."""

    def __init__(
        self,
        parts: list[str],
        lang: str,
        warn_tokens: int | None = None,
        *,
        cost_lookup: Callable[[str, str], tuple[str, str] | None] | None = None,
        billing_provider: str = "",
        billing_model: str = "",
        note_model: str = "",
        api_format: str = "anthropic",
        cache_warning_lookup: Callable[[str], str | None] | None = None,
    ):
        self._builder = _NoteBuilder(
            parts,
            lang,
            warn_tokens,
            cost_lookup=cost_lookup,
            billing_provider=billing_provider,
            billing_model=billing_model,
            note_model=note_model,
            cache_warning_lookup=cache_warning_lookup,
        )
        self._api_format = api_format
        self._raw = bytearray()

    def feed(self, chunk: bytes) -> bytes:
        self._raw.extend(chunk)
        return b""

    def finish(self) -> bytes:
        raw = bytes(self._raw)
        try:
            resp = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return raw
        if not isinstance(resp, dict):
            return raw
        note = self._builder.build(str(resp.get("model") or ""), resp.get("usage"))
        if note is None:
            return raw
        if self._api_format == "openai":
            changed = _append_openai_note(resp, note)
        elif self._api_format == "responses":
            changed = _append_responses_note(resp, note)
        else:
            changed = _append_anthropic_note(resp, note)
        if not changed:
            return raw
        return json.dumps(resp, ensure_ascii=False).encode()


def _merge_usage(target: dict[str, Any], usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for key, value in usage.items():
        if value is None:
            continue
        existing = target.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value == 0
            and isinstance(existing, (int, float))
            and existing > 0
        ):
            continue
        target[key] = value


def _sse_data_event(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class OpenAISSEInjector:
    """Append the note as a content delta chunk before the finish_reason chunk."""

    def __init__(
        self,
        parts: list[str],
        lang: str,
        warn_tokens: int | None = None,
        *,
        cost_lookup: Callable[[str, str], tuple[str, str] | None] | None = None,
        billing_provider: str = "",
        billing_model: str = "",
        note_model: str = "",
        cache_warning_lookup: Callable[[str], str | None] | None = None,
    ):
        self._builder = _NoteBuilder(
            parts,
            lang,
            warn_tokens,
            cost_lookup=cost_lookup,
            billing_provider=billing_provider,
            billing_model=billing_model,
            note_model=note_model,
            cache_warning_lookup=cache_warning_lookup,
        )
        self._buf = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._model = ""
        self._usage: dict[str, Any] = {}
        self._text: dict[int, str] = {}
        self._tools: set[int] = set()
        self._pending: tuple[dict[str, Any], str] | None = None
        self._meta: dict[str, Any] = {}
        self._injected = False

    def feed(self, chunk: bytes) -> bytes:
        self._buf += self._decoder.decode(chunk)
        out: list[str] = []
        while True:
            idx = self._buf.find("\n\n")
            if idx < 0:
                break
            event, self._buf = self._buf[: idx + 2], self._buf[idx + 2 :]
            out.append(self._handle(event))
        return "".join(out).encode()

    def finish(self) -> bytes:
        out = self._release_pending()
        if self._buf:
            out += self._buf
            self._buf = ""
        return out.encode()

    def _absorb(self, chunk: dict[str, Any]) -> None:
        model = chunk.get("model")
        if isinstance(model, str) and model:
            self._model = model
        _merge_usage(self._usage, chunk.get("usage"))
        for key in ("id", "object", "created", "model", "system_fingerprint"):
            if key in chunk and chunk[key] is not None:
                self._meta[key] = chunk[key]
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            raw_index = choice.get("index")
            index = (
                raw_index
                if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                else 0
            )
            delta = choice.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str) and content:
                    self._text[index] = self._text.get(index, "") + content
                if delta.get("tool_calls") or delta.get("function_call"):
                    self._tools.add(index)
            if choice.get("finish_reason") in ("tool_calls", "function_call"):
                self._tools.add(index)

    def _handle(self, event: str) -> str:
        data = _data_of(event)
        if data:
            self._absorb(data)
            choices = data.get("choices")
            has_finish = isinstance(choices, list) and any(
                isinstance(choice, dict)
                and isinstance(choice.get("finish_reason"), str)
                and bool(choice.get("finish_reason"))
                for choice in choices
            )
            if has_finish:
                flushed = self._release_pending()
                content_event, finish_chunk = self._split_finish(data)
                if content_event:
                    self._pending = (finish_chunk, _sse_data_event(finish_chunk))
                    return flushed + content_event
                self._pending = (data, event)
                return flushed
            return self._release_pending() + event
        if "[DONE]" in event:
            flushed = self._release_pending()
            if not flushed:
                flushed = self._note_event(None)
            return flushed + event
        return event

    @staticmethod
    def _split_finish(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        choices = data.get("choices")
        if not isinstance(choices, list):
            return "", data
        content_choices: list[dict[str, Any]] = []
        finish_choices: list[dict[str, Any]] = []
        has_content = False
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            index = choice.get("index", 0)
            delta = choice.get("delta")
            if isinstance(delta, dict) and any(
                delta.get(key)
                for key in (
                    "content",
                    "tool_calls",
                    "function_call",
                    "reasoning",
                    "reasoning_content",
                )
            ):
                has_content = True
                content_choices.append(
                    {"index": index, "delta": delta, "finish_reason": None}
                )
            finish_choices.append(
                {
                    "index": index,
                    "delta": {},
                    "finish_reason": choice.get("finish_reason"),
                }
            )
        if not has_content:
            return "", data
        content_chunk = {k: v for k, v in data.items() if k != "choices"}
        content_chunk["choices"] = content_choices
        finish_chunk = {k: v for k, v in data.items() if k != "choices"}
        finish_chunk["choices"] = finish_choices
        return _sse_data_event(content_chunk), finish_chunk

    def _release_pending(self) -> str:
        if self._pending is None:
            return ""
        chunk, raw = self._pending
        self._pending = None
        return self._note_event(chunk) + raw

    def _note_event(self, finish_chunk: dict[str, Any] | None) -> str:
        if self._injected:
            return ""
        meta = finish_chunk if finish_chunk is not None else self._meta
        if not meta:
            return ""
        eligible = [
            index
            for index, text in self._text.items()
            if index not in self._tools and text and not is_structured_reply(text)
        ]
        if finish_chunk is not None:
            choices = finish_chunk.get("choices")
            if isinstance(choices, list):
                eligible = [
                    index
                    for index in eligible
                    if any(
                        isinstance(choice, dict)
                        and choice.get("index", 0) == index
                        and str(choice.get("finish_reason") or "")
                        not in ("tool_calls", "function_call")
                        for choice in choices
                    )
                ]
        if not eligible:
            return ""
        note = self._builder.build(self._model, self._usage)
        if note is None:
            return ""

        def pick(key: str, default: Any) -> Any:
            value = meta.get(key)
            if value is None or value == "":
                value = self._meta.get(key)
            return default if value is None else value

        payload: dict[str, Any] = {
            "id": pick("id", "chatcmpl_proxy"),
            "object": pick("object", "chat.completion.chunk"),
            "created": pick("created", 0),
            "model": pick("model", self._model),
            "choices": [
                {
                    "index": index,
                    "delta": {"content": NOTE_SEPARATOR + note},
                    "finish_reason": None,
                    "logprobs": None,
                }
                for index in eligible
            ],
        }
        fingerprint = pick("system_fingerprint", None)
        if fingerprint is not None:
            payload["system_fingerprint"] = fingerprint
        self._injected = True
        return _sse_data_event(payload)


def _responses_event(event_type: str, payload: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class ResponsesSSEInjector:
    """Append the note as an output_text delta before the final text item closes."""

    def __init__(
        self,
        parts: list[str],
        lang: str,
        warn_tokens: int | None = None,
        *,
        cost_lookup: Callable[[str, str], tuple[str, str] | None] | None = None,
        billing_provider: str = "",
        billing_model: str = "",
        note_model: str = "",
        cache_warning_lookup: Callable[[str], str | None] | None = None,
    ):
        self._builder = _NoteBuilder(
            parts,
            lang,
            warn_tokens,
            cost_lookup=cost_lookup,
            billing_provider=billing_provider,
            billing_model=billing_model,
            note_model=note_model,
            cache_warning_lookup=cache_warning_lookup,
        )
        self._buf = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._model = ""
        self._usage: dict[str, Any] = {}
        self._buffer: list[tuple[str, dict[str, Any], str]] = []
        self._deltas: dict[str, str] = {}
        self._last_delta: tuple[str, int, int] | None = None
        self._injected = False

    def feed(self, chunk: bytes) -> bytes:
        self._buf += self._decoder.decode(chunk)
        out: list[str] = []
        while True:
            idx = self._buf.find("\n\n")
            if idx < 0:
                break
            event, self._buf = self._buf[: idx + 2], self._buf[idx + 2 :]
            out.append(self._handle(event))
        return "".join(out).encode()

    def finish(self) -> bytes:
        out = "".join(raw for _, _, raw in self._buffer) + self._buf
        self._buffer = []
        self._buf = ""
        return out.encode()

    def _absorb(self, data: dict[str, Any]) -> None:
        response = data.get("response")
        if isinstance(response, dict):
            model = response.get("model")
            if isinstance(model, str) and model:
                self._model = model
            _merge_usage(self._usage, response.get("usage"))
        model = data.get("model")
        if isinstance(model, str) and model:
            self._model = model
        _merge_usage(self._usage, data.get("usage"))
        if data.get("type") != "response.output_text.delta":
            return
        item_id = str(data.get("item_id") or "")
        raw_index = data.get("output_index")
        output_index = (
            raw_index
            if isinstance(raw_index, int) and not isinstance(raw_index, bool)
            else 0
        )
        raw_content_index = data.get("content_index")
        content_index = (
            raw_content_index
            if isinstance(raw_content_index, int)
            and not isinstance(raw_content_index, bool)
            else 0
        )
        delta = data.get("delta")
        if isinstance(delta, str) and delta:
            self._deltas[item_id] = self._deltas.get(item_id, "") + delta
            self._last_delta = (item_id, output_index, content_index)

    def _handle(self, event: str) -> str:
        data = _data_of(event)
        if not data:
            return event
        etype = str(data.get("type") or "")
        self._absorb(data)
        if self._buffer:
            if etype == "response.output_text.done":
                flushed = "".join(raw for _, _, raw in self._buffer)
                self._buffer = [(etype, data, event)]
                return flushed
            self._buffer.append((etype, data, event))
            if etype in (
                "response.completed",
                "response.incomplete",
                "response.failed",
            ):
                return self._release_buffer(etype, data)
            return ""
        if etype == "response.output_text.done":
            self._buffer = [(etype, data, event)]
            return ""
        if etype in ("response.completed", "response.incomplete", "response.failed"):
            return self._terminal_without_buffer(etype, data, event)
        return event

    @staticmethod
    def _as_index(value: Any, default: int = 0) -> int:
        return (
            value if isinstance(value, int) and not isinstance(value, bool) else default
        )

    @classmethod
    def _event_meta(
        cls, events: list[tuple[str, dict[str, Any], str]]
    ) -> tuple[str, int, int] | None:
        for etype, data, _ in reversed(events):
            if etype != "response.output_text.done":
                continue
            item_id = str(data.get("item_id") or "")
            if item_id:
                return (
                    item_id,
                    cls._as_index(data.get("output_index")),
                    cls._as_index(data.get("content_index")),
                )
        return None

    def _final_message(
        self, response: dict[str, Any], events: list[tuple[str, dict[str, Any], str]]
    ) -> tuple[str, int, int, str] | None:
        meta = self._event_meta(events)
        output = response.get("output")
        if isinstance(output, list) and output:
            for idx in range(len(output) - 1, -1, -1):
                item = output[idx]
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "function_call":
                    return None
                if item.get("type") != "message":
                    return None
                content = item.get("content")
                texts: list[str] = []
                content_index = 0
                if isinstance(content, list):
                    for block_index, block in enumerate(content):
                        if (
                            isinstance(block, dict)
                            and block.get("type") in ("output_text", "text")
                            and isinstance(block.get("text"), str)
                        ):
                            texts.append(block["text"])
                            if block["text"]:
                                content_index = block_index
                text = "".join(texts)
                if not text:
                    return None
                item_id = str(item.get("id") or "")
                if not item_id and meta is not None:
                    meta_item, meta_output, meta_content = meta
                    if meta_output == idx and meta_content == content_index:
                        item_id = meta_item
                return item_id, idx, content_index, text
        if meta is not None:
            meta_item, output_index, content_index = meta
            for etype, data, _ in reversed(events):
                if etype != "response.output_text.done":
                    continue
                text = data.get("text")
                if isinstance(text, str) and text:
                    return meta_item, output_index, content_index, text
        if self._last_delta is not None:
            item_id, output_index, content_index = self._last_delta
            text = self._deltas.get(item_id, "")
            if text:
                return item_id, output_index, content_index, text
        return None

    def _note_delta_event(
        self, item_id: str, output_index: int, content_index: int, note: str
    ) -> str:
        return _responses_event(
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "item_id": item_id,
                "output_index": output_index,
                "content_index": content_index,
                "delta": NOTE_SEPARATOR + note,
            },
        )

    def _patch_event(
        self,
        etype: str,
        data: dict[str, Any],
        item_id: str,
        output_index: int,
        content_index: int,
        note: str,
    ) -> bool:
        def _matches(data_item_id: Any, data_output_index: Any) -> bool:
            candidate = str(data_item_id or "")
            if item_id and candidate:
                return candidate == item_id
            return self._as_index(data_output_index, -1) == output_index

        def _content_matches() -> bool:
            if "content_index" not in data:
                return True
            return self._as_index(data.get("content_index"), -1) == content_index

        if etype == "response.output_text.done":
            if not _matches(data.get("item_id"), data.get("output_index")):
                return False
            if not _content_matches():
                return False
            text = data.get("text")
            if isinstance(text, str):
                data["text"] = text + NOTE_SEPARATOR + note
                return True
            return False
        if etype == "response.content_part.done":
            if not _matches(data.get("item_id"), data.get("output_index")):
                return False
            if not _content_matches():
                return False
            part = data.get("part")
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part["text"] = part["text"] + NOTE_SEPARATOR + note
                return True
            return False
        if etype == "response.output_item.done":
            item = data.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") == "message"
                and _matches(item.get("id"), data.get("output_index"))
            ):
                return _append_responses_item_note(item, note, content_index)
            return False
        if etype in ("response.completed", "response.incomplete"):
            response = data.get("response")
            if not isinstance(response, dict):
                return False
            output = response.get("output")
            if not isinstance(output, list):
                return False
            changed = False
            for idx, item in enumerate(output):
                if (
                    isinstance(item, dict)
                    and item.get("type") == "message"
                    and _matches(item.get("id"), idx)
                ):
                    if _append_responses_item_note(item, note, content_index):
                        changed = True
            return changed
        return False

    def _release_buffer(self, etype: str, data: dict[str, Any]) -> str:
        events = self._buffer
        self._buffer = []
        raw_all = "".join(raw for _, _, raw in events)
        if self._injected or etype == "response.failed":
            return raw_all
        response = data.get("response")
        info = self._final_message(
            response if isinstance(response, dict) else {}, events
        )
        if info is None:
            return raw_all
        item_id, output_index, content_index, text = info
        if is_structured_reply(text):
            return raw_all
        note = self._builder.build(self._model, self._usage)
        if note is None:
            return raw_all
        patched: list[str] = []
        for event_type, event_data, raw in events:
            if self._patch_event(
                event_type, event_data, item_id, output_index, content_index, note
            ):
                patched.append(_responses_event(event_type, event_data))
            else:
                patched.append(raw)
        self._injected = True
        return self._note_delta_event(
            item_id, output_index, content_index, note
        ) + "".join(patched)

    def _terminal_without_buffer(
        self, etype: str, data: dict[str, Any], raw: str
    ) -> str:
        if self._injected or etype == "response.failed":
            return raw
        response = data.get("response")
        info = self._final_message(response if isinstance(response, dict) else {}, [])
        if info is None:
            return raw
        item_id, output_index, content_index, text = info
        if is_structured_reply(text):
            return raw
        note = self._builder.build(self._model, self._usage)
        if note is None:
            return raw
        patched = (
            _responses_event(etype, data)
            if self._patch_event(
                etype, data, item_id, output_index, content_index, note
            )
            else raw
        )
        self._injected = True
        return (
            self._note_delta_event(item_id, output_index, content_index, note) + patched
        )


def _append_responses_item_note(
    item: dict[str, Any], note: str, content_index: int = 0
) -> bool:
    content = item.get("content")
    if not isinstance(content, list):
        return False
    block = content[content_index] if 0 <= content_index < len(content) else None
    if (
        isinstance(block, dict)
        and block.get("type") in ("output_text", "text")
        and isinstance(block.get("text"), str)
    ):
        text = block["text"]
        if text:
            block["text"] = text + NOTE_SEPARATOR + note
            return True
    return False


SSENoteSink = SSENoteInjector | OpenAISSEInjector | ResponsesSSEInjector


def create_sse_note_injector(
    api_format: str,
    parts: list[str],
    lang: str,
    warn_tokens: int | None = None,
    *,
    cost_lookup: Callable[[str, str], tuple[str, str] | None] | None = None,
    billing_provider: str = "",
    billing_model: str = "",
    note_model: str = "",
    cache_warning_lookup: Callable[[str], str | None] | None = None,
) -> SSENoteSink:
    if api_format == "openai":
        return OpenAISSEInjector(
            parts,
            lang,
            warn_tokens,
            cost_lookup=cost_lookup,
            billing_provider=billing_provider,
            billing_model=billing_model,
            note_model=note_model,
            cache_warning_lookup=cache_warning_lookup,
        )
    if api_format == "responses":
        return ResponsesSSEInjector(
            parts,
            lang,
            warn_tokens,
            cost_lookup=cost_lookup,
            billing_provider=billing_provider,
            billing_model=billing_model,
            note_model=note_model,
            cache_warning_lookup=cache_warning_lookup,
        )
    return SSENoteInjector(
        parts,
        lang,
        warn_tokens,
        cost_lookup=cost_lookup,
        billing_provider=billing_provider,
        billing_model=billing_model,
        note_model=note_model,
    )
