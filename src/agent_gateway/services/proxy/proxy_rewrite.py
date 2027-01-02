"""Request body rewriting, tool-output filtering, and upstream forwarding."""

from __future__ import annotations

from agent_gateway.core.observability import Event
import asyncio
import codecs
import json
import time
from typing import Any, Callable, TypedDict
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from agent_gateway.core import llm_contract, trace_context
from agent_gateway.llm import client as llm_client
from aiohttp import web
from agent_gateway.core import config
from agent_gateway.core.config import ui_language
from agent_gateway.services.proxy.proxy_output_filter import (
    filter_tool_outputs,
)
from agent_gateway.services.proxy.protocols import (
    StreamConverter,
    convert_request,
    convert_response,
    create_stream_converter,
    extract_output_from_sse,
    extract_tool_names_from_sse,
    extract_usage_from_sse,
)
from agent_gateway.services.proxy.proxy_provider import (
    api_key_of,
)
from agent_gateway.services.proxy.proxy_response_note import (
    NoteBodyBuffer,
    SSENoteSink,
    cache_warning_lookup,
    create_sse_note_injector,
    strip_notes_from_request,
)
from agent_gateway.services.proxy.proxy_tool_output_dedup import dedup_tool_results
from agent_gateway.services.proxy.usage_extract import (
    compute_session_key,
    extract_response_tool_names,
    extract_tool_outputs,
)
from agent_gateway.services.proxy.usage_record import record_usage


from typing import TYPE_CHECKING

from agent_gateway.services.proxy.proxy_config import (
    DEFAULT_ANTHROPIC_VERSION,
    GATEWAY_ERROR_KEY,
    UPSTREAM_ACCEPT_ENCODING,
    _BACKGROUND_TASKS,
    _SharedSession,
    logger,
)

if TYPE_CHECKING:
    from agent_gateway.services.proxy.proxy_state import _ProxyState


def _safe_upstream(url: str) -> str:
    """去掉 query，避免把凭据写进 gateway_log。"""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _body_error_message(body: bytes) -> str:
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return str(error) if error else ""


def _note_cost_lookup(context: Any) -> Any:
    """Return a per-response lookup for the provider model's cost accumulated today."""

    def lookup(provider: str, model: str) -> tuple[str, str] | None:
        from agent_gateway.services.usage.cost import model_day_cost

        try:
            return model_day_cost(context, provider, model)
        except Exception as exc:  # noqa: BLE001 - note cost must not break forwarding
            logger.warning(
                json.dumps({"msg": "note_cost_lookup_failed", "error": str(exc)})
            )
            return None

    return lookup


class _NoteSinkOptions(TypedDict):
    lang: str
    warn_tokens: int
    cost_lookup: Callable[[str, str], tuple[str, str] | None] | None
    billing_provider: str
    billing_model: str
    note_model: str
    cache_warning_lookup: Callable[[str], str | None] | None


def _note_enabled(state: _ProxyState) -> bool:
    if not state.proxy_config.response_note_enabled or state.raw:
        return False
    policy = state.policy
    if policy is not None and (
        policy.classifier_adapter is not None or policy.bypass_rewrites
    ):
        return False
    return True


def _convert_sse_line(line: str, converter: StreamConverter) -> list[str]:
    line = line.strip()
    if not line.startswith("data: "):
        return []
    data_str = line[6:].strip()
    if data_str == "[DONE]":
        return []
    try:
        chunk = json.loads(data_str)
    except json.JSONDecodeError:
        return []
    return converter.feed(chunk)


def _note_sink_kwargs(state: _ProxyState) -> _NoteSinkOptions:
    cfg = state.proxy_config
    billing_model = getattr(state, "upstream_model", "") or str(
        state.request_body.get("model", "")
    )
    lang = ui_language(context=cfg.context)
    return {
        "lang": lang,
        "warn_tokens": cfg.context_warn_tokens,
        "cost_lookup": _note_cost_lookup(cfg.context),
        "billing_provider": getattr(state, "route_tier", "") or "",
        "billing_model": billing_model,
        "note_model": getattr(state, "note_model", "") or billing_model,
        "cache_warning_lookup": (
            lambda model: (
                cache_warning_lookup(cfg.context, model, lang)
                if config.proxy_cache_alert_enabled(cfg.context)
                else None
            )
        ),
    }


def _apply_rewrites(state: _ProxyState) -> None:
    """Client-format rewrites before forwarding; the record copy stays untouched."""
    cfg = state.proxy_config
    # Byte-identical tool_result dedup: from the second copy onward replace with a short
    # note. Must be after record — the record layer must keep the original.
    if cfg.tool_output_dedup_enabled and not state.skip_rewrites:
        deduped = dedup_tool_results(
            state.request_body,
            state.api_format,
            ui_language(context=cfg.context),
        )
        if deduped:
            state.note_parts.append("toolOutputDedup")
            state.body_bytes = json.dumps(state.request_body).encode()
            logger.info(
                json.dumps(
                    {
                        "msg": Event.TOOL_OUTPUT_DEDUP,
                        "replaced": deduped,
                        "api_format": state.api_format,
                    }
                )
            )

    # Tool-output slimming: over-long head/tail trim + lossless JSON minify.
    filtered = (
        {}
        if state.skip_rewrites
        else filter_tool_outputs(
            state.request_body,
            state.api_format,
            cfg.output_filter_json,
            ui_language(context=cfg.context),
        )
    )
    if filtered:
        if filtered.get("saved_bytes"):
            state.note_parts.append("outputFilter")
            state.body_bytes = json.dumps(state.request_body).encode()
        logger.info(
            json.dumps(
                {"msg": Event.OUTPUT_FILTER, "api_format": state.api_format, **filtered}
            )
        )

    # Strip note lines the model echoed back from earlier turns.
    if _note_enabled(state):
        stripped = strip_notes_from_request(state.request_body)
        if stripped:
            state.body_bytes = json.dumps(state.request_body).encode()
            logger.info(
                json.dumps(
                    {
                        "msg": Event.NOTE_STRIP,
                        "removed": stripped,
                        "api_format": state.api_format,
                    }
                )
            )

    # Request protocol conversion through the protocol adapter layer.
    if state.api_format != state.provider_format:
        state.request_body = json.loads(state.body_bytes)
        state.request_body = convert_request(
            state.request_body, state.api_format, state.provider_format
        )
        state.body_bytes = json.dumps(state.request_body).encode()
        logger.info(
            json.dumps(
                {
                    "msg": Event.REQUEST_CONVERTED,
                    "direction": f"{state.api_format}_to_{state.provider_format}",
                    "provider": state.provider.get("name", ""),
                }
            )
        )

    if (
        state.provider_format == "responses"
        and not state.skip_rewrites
        and not state.request_body.get("prompt_cache_key")
    ):
        state.request_body["prompt_cache_key"] = compute_session_key(
            state.record_request_body, context=cfg.context
        )
        state.body_bytes = json.dumps(state.request_body).encode()


#: 402 means the provider account is out of balance, not a transient failure.
#: Alert at most once per provider per window so a retry storm stays one line.
_BALANCE_ALERT_WINDOW_S = 60.0
#: Upstream error bodies can be pages long; the alert only needs the first line.
_BALANCE_BODY_CHARS = 200
_balance_alerts: dict[str, float] = {}
_UPSTREAM_500_WINDOW_S = 60.0
_UPSTREAM_500_THRESHOLD = 5
_UPSTREAM_500_COOLDOWN_S = 30.0
_UPSTREAM_500_RETRY_MAX = 2
_UPSTREAM_500_BACKOFF_S = (0.5, 1.5)
_upstream_500_state: dict[str, dict[str, Any]] = {}
_upstream_500_alerts: dict[str, float] = {}


def _upstream_500_circuit_open(provider: str) -> bool:
    entry = _upstream_500_state.get(provider)
    if entry is None:
        return False
    now = time.monotonic()
    if entry["open_until"] > now or entry["probing"]:
        return True
    if entry["open_until"]:
        entry["probing"] = True
    return False


def _alert_upstream_500_circuit(provider: str, state: _ProxyState, reason: str) -> None:
    entry = _upstream_500_state.get(provider) or {}
    stamp = float(entry.get("open_until") or 0.0)
    if stamp and _upstream_500_alerts.get(provider) == stamp:
        return
    _upstream_500_alerts[provider] = stamp
    logger.error(
        json.dumps(
            {
                "msg": reason,
                "provider": provider,
                "cooldown_s": _UPSTREAM_500_COOLDOWN_S,
                "error": "upstream 500 circuit open",
                "error_type": "UpstreamCircuitOpen",
                "latency_ms": 0,
                "path": state.request.path,
                "stage": "connect",
            }
        )
    )


def _record_upstream_500(provider: str, state: _ProxyState) -> None:
    now = time.monotonic()
    entry = _upstream_500_state.get(provider)
    if entry is None or now - entry["window_start"] > _UPSTREAM_500_WINDOW_S:
        entry = {
            "window_start": now,
            "failures": 0,
            "open_until": 0.0,
            "probing": False,
        }
        _upstream_500_state[provider] = entry
    if entry["probing"]:
        entry["probing"] = False
        entry["open_until"] = now + _UPSTREAM_500_COOLDOWN_S
        entry["failures"] = 0
        _alert_upstream_500_circuit(provider, state, "upstream_500_probe_failed")
        return
    entry["failures"] += 1
    if entry["failures"] >= _UPSTREAM_500_THRESHOLD:
        entry["open_until"] = now + _UPSTREAM_500_COOLDOWN_S
        entry["failures"] = 0
        _alert_upstream_500_circuit(provider, state, "upstream_500_circuit_open")


def _record_upstream_500_success(provider: str) -> None:
    entry = _upstream_500_state.get(provider)
    if entry is not None:
        entry["failures"] = 0
        entry["open_until"] = 0.0
        entry["probing"] = False


def _note_balance_exhausted(state: _ProxyState, status: int, body: bytes) -> None:
    """Record a provider balance outage; ordinary HTTP errors are ignored."""
    if status != 402:
        return
    provider = str(state.provider.get("name") or "unknown")
    now = time.monotonic()
    last = _balance_alerts.get(provider)
    if last is not None and now - last < _BALANCE_ALERT_WINDOW_S:
        return
    _balance_alerts[provider] = now
    message = _body_error_message(body)
    logger.error(
        json.dumps(
            {
                "msg": Event.UPSTREAM_BALANCE_EXHAUSTED,
                "provider": provider,
                "upstream": _safe_upstream(state.upstream),
                "error_message": message[:_BALANCE_BODY_CHARS],
                "truncated": len(message) > _BALANCE_BODY_CHARS,
            }
        )
    )


def _reasoning_tools_unsupported(body: bytes) -> bool:
    text = body.decode("utf-8", errors="replace").lower()
    if (
        "function tools" in text
        and "reasoning" in text
        and ("not supported" in text or "not allowed" in text)
    ):
        return True
    return (
        "reasoning_effort" in text
        and "tools" in text
        and (
            "not supported" in text
            or "unsupported" in text
            or "not allowed" in text
            or "cannot be used" in text
        )
    )


async def _forward(state: _ProxyState) -> web.StreamResponse:
    """Send the prepared request upstream, stream the response back, and record usage."""
    # Forward headers (pass through, but replace the auth key by provider)
    #
    # accept-encoding is the exception: do not pass through the client's value;
    # declare this process's own decodable whitelist instead. Skip and then set it
    # explicitly, or both keys remain in the dict and both headers get sent.
    headers = {}
    skip_headers = {
        "host",
        "content-length",
        "transfer-encoding",
        "accept-encoding",
        "x-trace-id",
        "x-gateway-profile",
        "x-gateway-project-root",
        "x-project-root",
        "x-scope-id",
        "x-tenant-id",
        "x-user-id",
        llm_contract.INTERNAL_TOKEN_HEADER.lower(),
        llm_contract.INTERNAL_ROUTE_HEADER.lower(),
    }
    for k, v in state.request.headers.items():
        if k.lower() not in skip_headers:
            headers[k] = v
    headers["Accept-Encoding"] = UPSTREAM_ACCEPT_ENCODING
    # OpenAI-protocol clients do not send anthropic-version; the converted request still
    # needs it, otherwise an anthropic provider rejects the call.
    if state.provider_format == "anthropic" and not any(
        k.lower() == "anthropic-version" for k in headers
    ):
        headers["anthropic-version"] = DEFAULT_ANTHROPIC_VERSION
    api_key = api_key_of(state.provider)
    if api_key:
        headers.pop("x-api-key", None)
        headers.pop("authorization", None)
        if state.provider_format in ("openai", "responses"):
            headers["Authorization"] = f"Bearer {api_key}"
        else:
            headers["x-api-key"] = api_key

    start_time = time.monotonic()

    # 503 transient retry: some upstreams return 503 ("temporarily unavailable")
    # for agent safety-classification calls. Policy values come from llm_client
    # (single authority), shared with LLM calls to avoid drift.
    retry_max = llm_client.DEFAULT_RETRY_503_MAX
    retry_delay = llm_client.DEFAULT_RETRY_503_DELAY
    transient_retries = 0
    response_retry_used = False
    reasoning_retry_used = False
    http_500_retries = 0
    prepared = False
    idempotent = state.request.method in ("GET", "HEAD", "OPTIONS") or bool(
        state.policy is not None and state.policy.response_retry
    )
    provider_name = str(state.provider.get("name") or "unknown")
    if _upstream_500_circuit_open(provider_name):
        _alert_upstream_500_circuit(
            provider_name, state, "upstream_500_circuit_short_circuit"
        )
        logger.info(
            json.dumps(
                {
                    "msg": Event.PROXY_REQUEST,
                    "method": state.request.method,
                    "path": state.request.path,
                    "status": 502,
                    "latency_ms": 0,
                    "model": state.request_body.get("model", ""),
                    "requested_model": state.requested_model,
                }
            )
        )
        state.request[GATEWAY_ERROR_KEY] = {
            "error_type": "UpstreamCircuitOpen",
            "error_message": "upstream 500 circuit open",
            "upstream": _safe_upstream(state.upstream),
        }
        return web.json_response({"error": "upstream_error: circuit_open"}, status=502)
    for _attempt in range(retry_max + 2 + _UPSTREAM_500_RETRY_MAX):
        # Diagnostic (temporary): record the stage where the exception occurs, to locate the
        # first scene of a stream interruption. Must be assigned inside try, at the first
        # statement of the loop body, so the outer proxy_error can always read it.
        diag_stage = "connect"
        try:
            # Not merged: combining would reindent the 365-line response block below.
            # The two forms are equivalent: _SharedSession closes nothing on exit.
            async with _SharedSession() as session:  # noqa: SIM117
                async with session.request(
                    method=state.request.method,
                    url=state.upstream,
                    headers=headers,
                    data=state.body_bytes,
                    timeout=aiohttp.ClientTimeout(
                        total=300,
                        sock_connect=10,
                        sock_read=120,
                    ),
                ) as upstream_resp:
                    latency_ms = int((time.monotonic() - start_time) * 1000)

                    reasoning_body: dict[str, Any] | None = None
                    if state.provider_format == "openai":
                        effort = state.request_body.get("reasoning_effort")
                        if effort != "none":
                            reasoning_body = {"reasoning_effort": "none"}
                    elif state.provider_format == "responses":
                        reasoning = state.request_body.get("reasoning")
                        if isinstance(reasoning, dict):
                            effort = str(reasoning.get("effort") or "").lower()
                            if effort not in ("", "none"):
                                reasoning_body = {"reasoning": {"effort": "none"}}
                        elif reasoning is None:
                            reasoning_body = {"reasoning": {"effort": "none"}}
                    if (
                        upstream_resp.status == 400
                        and not reasoning_retry_used
                        and state.request_body.get("tools")
                        and reasoning_body is not None
                    ):
                        error_body = await upstream_resp.read()
                        if _reasoning_tools_unsupported(error_body):
                            reasoning_retry_used = True
                            patched = dict(state.request_body)
                            patched.update(reasoning_body)
                            state.request_body = patched
                            state.body_bytes = json.dumps(patched).encode()
                            logger.warning(
                                json.dumps(
                                    {
                                        "msg": Event.PROXY_RETRY,
                                        "reason": "reasoning_effort_tools",
                                        "attempt": 1,
                                        "latency_ms": latency_ms,
                                        "path": state.request.path,
                                        "model": state.request_body.get("model", ""),
                                    }
                                )
                            )
                            continue

                    if upstream_resp.status == 500:
                        if http_500_retries == 0:
                            _record_upstream_500(provider_name, state)
                        if (
                            http_500_retries < _UPSTREAM_500_RETRY_MAX
                            and idempotent
                            and not prepared
                            and not _upstream_500_circuit_open(provider_name)
                        ):
                            delay = _UPSTREAM_500_BACKOFF_S[
                                min(http_500_retries, len(_UPSTREAM_500_BACKOFF_S) - 1)
                            ]
                            http_500_retries += 1
                            logger.warning(
                                json.dumps(
                                    {
                                        "msg": Event.PROXY_RETRY,
                                        "reason": "upstream_http_500",
                                        "path": state.request.path,
                                        "attempt": http_500_retries,
                                        "latency_ms": latency_ms,
                                        "model": state.request_body.get("model", ""),
                                    }
                                )
                            )
                            await asyncio.sleep(delay)
                            continue

                    if upstream_resp.status < 500:
                        _record_upstream_500_success(provider_name)

                    # Upstream transient 503: abandon this connection, wait and retry
                    if upstream_resp.status == 503 and transient_retries < retry_max:
                        transient_retries += 1
                        logger.warning(
                            json.dumps(
                                {
                                    "msg": Event.PROXY_RETRY,
                                    "path": state.request.path,
                                    "attempt": transient_retries,
                                    "latency_ms": latency_ms,
                                    "model": state.request_body.get("model", ""),
                                }
                            )
                        )
                        await asyncio.sleep(retry_delay)
                        continue

                    is_sse = "text/event-stream" in upstream_resp.headers.get(
                        "content-type", ""
                    )
                    convert_resp = state.provider_format != state.api_format
                    guard = (
                        state.policy.response_guard
                        if state.policy is not None
                        else None
                    )
                    retry_guard = (
                        state.policy.response_retry
                        if state.policy is not None
                        else None
                    )
                    defer_prepare = (
                        not is_sse
                        and upstream_resp.status < 400
                        and (guard is not None or retry_guard is not None)
                    )

                    # Stream the forward response
                    #
                    # content-encoding and content-length must be removed **together**; they
                    # are a pair: the aiohttp client auto-decompresses by default, so the
                    # forwarded body is no longer the bytes the upstream declared. Removing
                    # only content-encoding without content-length is equivalent to lying to
                    # the client with the pre-compression length — either truncating by the
                    # old length or a protocol error.
                    #
                    # Model-name injection additionally lengthens the response body, a second
                    # source of the same problem: if the upstream carries content-length,
                    # copying it truncates by the old length and eats the entire injected tail.
                    #
                    # After removal, aiohttp re-frames it (HTTP/1.1 uses chunked).
                    forward_headers = {
                        k: v
                        for k, v in upstream_resp.headers.items()
                        if k.lower()
                        not in {
                            "transfer-encoding",
                            "content-encoding",
                            "content-length",
                        }
                    }
                    response = web.StreamResponse(
                        status=upstream_resp.status, headers=forward_headers
                    )
                    # Headers freeze at prepare(), so the trace id must land here.
                    trace_id = trace_context.current()
                    if trace_id:
                        response.headers["X-Trace-Id"] = trace_id
                    diag_stage = "prepare"
                    if not defer_prepare:
                        await response.prepare(state.request)
                        prepared = True
                    diag_stage = "stream"

                    # Collect SSE chunks to extract usage
                    collected_body = bytearray()
                    # Exception info on stream interruption, for record_usage to record
                    stream_error = ""
                    # Diagnostic (temporary): the time of the last data received from the
                    # upstream. Used to distinguish "the client gave up while the upstream
                    # stalled" from "the connection was directly reset" — the former has a
                    # large since_last_chunk_ms, the latter near 0.
                    last_chunk_at = time.monotonic()

                    # Convert responses whenever the provider protocol differs
                    # from the client's, in either direction.
                    converter = None
                    # Raw upstream response kept for usage accounting after conversion.
                    upstream_usage_body: dict[str, Any] | None = None
                    if convert_resp and is_sse and upstream_resp.status < 400:
                        converter = create_stream_converter(
                            state.provider_format, state.api_format
                        )
                    stream_note_sink: SSENoteSink | None = None
                    if (
                        converter is not None
                        and _note_enabled(state)
                        and upstream_resp.status < 400
                    ):
                        stream_note_sink = create_sse_note_injector(
                            state.api_format,
                            state.note_parts,
                            **_note_sink_kwargs(state),
                        )

                    try:
                        if converter is not None:
                            # Streaming conversion: buffer openai SSE line by line → anthropic SSE events
                            line_buffer = ""
                            decoder = codecs.getincrementaldecoder("utf-8")(
                                errors="replace"
                            )
                            async for chunk in upstream_resp.content.iter_any():
                                last_chunk_at = time.monotonic()
                                line_buffer += decoder.decode(chunk)
                                lines = line_buffer.split("\n")
                                line_buffer = lines.pop()
                                parts: list[str] = []
                                for line in lines:
                                    parts.extend(_convert_sse_line(line, converter))
                                if parts:
                                    raw = "".join(parts).encode()
                                    # collected_body collects the un-injected raw stream:
                                    # the extraction yardstick for usage / output preview
                                    # is not affected by injected content
                                    collected_body.extend(raw)
                                    out = (
                                        stream_note_sink.feed(raw)
                                        if stream_note_sink is not None
                                        else raw
                                    )
                                    if out:
                                        await response.write(out)
                            line_buffer += decoder.decode(b"", final=True)
                            if line_buffer.strip():
                                tail_parts = _convert_sse_line(line_buffer, converter)
                                if tail_parts:
                                    raw = "".join(tail_parts).encode()
                                    collected_body.extend(raw)
                                    out = (
                                        stream_note_sink.feed(raw)
                                        if stream_note_sink is not None
                                        else raw
                                    )
                                    if out:
                                        await response.write(out)
                            # A converted stream that reported an upstream error or ended
                            # without content/usage must not be wrapped up as an empty success.
                            if not stream_error and converter.error is not None:
                                stream_error = (
                                    f"upstream_stream_error: {converter.error.message}"
                                )
                                logger.warning(
                                    json.dumps(
                                        {
                                            "msg": Event.PROXY_ERROR,
                                            "path": state.request.path,
                                            "error": converter.error.message,
                                            "error_type": "UpstreamStreamError",
                                            "stage": "convert",
                                            "latency_ms": int(
                                                (time.monotonic() - start_time) * 1000
                                            ),
                                        }
                                    )
                                )
                                state.request[GATEWAY_ERROR_KEY] = {
                                    "error_type": "UpstreamStreamError",
                                    "error_message": converter.error.message,
                                    "upstream": _safe_upstream(state.upstream),
                                }
                            elif not stream_error and not converter.has_output:
                                stream_error = "upstream_empty_stream"
                                logger.warning(
                                    json.dumps(
                                        {
                                            "msg": Event.PROXY_ERROR,
                                            "path": state.request.path,
                                            "error": "upstream stream ended without content or usage",
                                            "error_type": "UpstreamEmptyStream",
                                            "stage": "convert",
                                            "latency_ms": int(
                                                (time.monotonic() - start_time) * 1000
                                            ),
                                        }
                                    )
                                )
                                state.request[GATEWAY_ERROR_KEY] = {
                                    "error_type": "UpstreamEmptyStream",
                                    "error_message": "upstream stream ended without content or usage",
                                    "upstream": _safe_upstream(state.upstream),
                                }
                                fail = "".join(
                                    converter.fail(
                                        "upstream returned an empty response stream"
                                    )
                                ).encode()
                                if fail:
                                    collected_body.extend(fail)
                                    out = (
                                        stream_note_sink.feed(fail)
                                        if stream_note_sink is not None
                                        else fail
                                    )
                                    if out:
                                        await response.write(out)
                            # Wrap up: content_block_stop / message_delta / message_stop
                            if not stream_error:
                                tail = converter.finish()
                                if tail:
                                    raw = "".join(tail).encode()
                                    collected_body.extend(raw)
                                    out = (
                                        stream_note_sink.feed(raw)
                                        if stream_note_sink is not None
                                        else raw
                                    )
                                    if out:
                                        await response.write(out)
                            if stream_note_sink is not None:
                                sink_tail = stream_note_sink.finish()
                                if sink_tail:
                                    await response.write(sink_tail)
                        elif convert_resp and not is_sse:
                            # Non-streaming conversion: collect the full JSON body first, then convert as a whole
                            raw_body = bytearray()
                            async for chunk in upstream_resp.content.iter_any():
                                last_chunk_at = time.monotonic()
                                raw_body.extend(chunk)
                            if upstream_resp.status >= 400:
                                state.request[GATEWAY_ERROR_KEY] = {
                                    "error_type": f"UpstreamHTTP{upstream_resp.status}",
                                    "error_message": _body_error_message(
                                        bytes(raw_body)
                                    ),
                                    "upstream": _safe_upstream(state.upstream),
                                }
                            if upstream_resp.status >= 400:
                                payload = bytes(raw_body)
                            else:
                                try:
                                    resp_json = json.loads(bytes(raw_body))
                                    if isinstance(resp_json, dict):
                                        upstream_usage_body = resp_json
                                    converted = convert_response(
                                        resp_json,
                                        state.provider_format,
                                        state.api_format,
                                    )
                                    payload = json.dumps(converted).encode()
                                except Exception as e:  # noqa: BLE001
                                    stream_error = f"convert_error: {e}"
                                    payload = bytes(raw_body)
                            if (
                                upstream_resp.status < 400
                                and not stream_error
                                and retry_guard is not None
                                and not response_retry_used
                                and retry_guard(payload)
                            ):
                                response_retry_used = True
                                continue
                            if upstream_resp.status < 400 and guard is not None:
                                payload = guard(payload)
                            out_payload = payload
                            if (
                                _note_enabled(state)
                                and upstream_resp.status < 400
                                and not stream_error
                            ):
                                body_sink = NoteBodyBuffer(
                                    state.note_parts,
                                    api_format=state.api_format,
                                    **_note_sink_kwargs(state),
                                )
                                body_sink.feed(payload)
                                out_payload = body_sink.finish()
                            if defer_prepare:
                                diag_stage = "prepare"
                                await response.prepare(state.request)
                                prepared = True
                                diag_stage = "stream"
                            await response.write(out_payload)
                            collected_body.extend(payload)
                        else:
                            # Pass-through (same format). The response-side append is only
                            # enabled when there really is a rewrite to report; otherwise it
                            # stays a pure pass-through — no parsing means zero overhead and
                            # no new failure path.
                            note_sink: SSENoteSink | NoteBodyBuffer | None = None
                            if _note_enabled(state) and upstream_resp.status < 400:
                                kwargs = _note_sink_kwargs(state)
                                if is_sse:
                                    note_sink = create_sse_note_injector(
                                        state.api_format,
                                        state.note_parts,
                                        **kwargs,
                                    )
                                else:
                                    note_sink = NoteBodyBuffer(
                                        state.note_parts,
                                        api_format=state.api_format,
                                        **kwargs,
                                    )
                            if (
                                (guard is not None or retry_guard is not None)
                                and not is_sse
                                and upstream_resp.status < 400
                            ):
                                raw_body = bytearray()
                                async for chunk in upstream_resp.content.iter_any():
                                    last_chunk_at = time.monotonic()
                                    raw_body.extend(chunk)
                                payload = bytes(raw_body)
                                if (
                                    retry_guard is not None
                                    and not response_retry_used
                                    and retry_guard(payload)
                                ):
                                    response_retry_used = True
                                    continue
                                if guard is not None:
                                    payload = guard(payload)
                                out_payload = payload
                                if note_sink is not None:
                                    note_sink.feed(payload)
                                    out_payload = note_sink.finish()
                                collected_body.extend(payload)
                                if defer_prepare:
                                    diag_stage = "prepare"
                                    await response.prepare(state.request)
                                    prepared = True
                                    diag_stage = "stream"
                                await response.write(out_payload)
                            else:
                                async for chunk in upstream_resp.content.iter_any():
                                    last_chunk_at = time.monotonic()
                                    # 留体用于用量解析与错误定位（含非流式 200）。
                                    collected_body.extend(chunk)
                                    if note_sink is not None:
                                        out = note_sink.feed(chunk)
                                        if out:
                                            await response.write(out)
                                    else:
                                        await response.write(chunk)
                                if note_sink is not None:
                                    sink_tail = note_sink.finish()
                                    if sink_tail:
                                        await response.write(sink_tail)
                                    message_starts = getattr(
                                        note_sink, "message_starts", 0
                                    )
                                    if message_starts > 1:
                                        logger.warning(
                                            json.dumps(
                                                {
                                                    "msg": Event.STREAM_MULTIPLE_MESSAGE_START,
                                                    "count": message_starts,
                                                    "model": state.request_body.get(
                                                        "model", ""
                                                    ),
                                                    "path": state.request.path,
                                                }
                                            )
                                        )

                    except (
                        ConnectionResetError,
                        BrokenPipeError,
                        RuntimeError,
                        asyncio.CancelledError,
                    ) as e:
                        # The client has disconnected or the transport is closed; stop forwarding
                        stream_error = f"{type(e).__name__}: {e}"
                        if defer_prepare and not response.prepared:
                            try:
                                diag_stage = "prepare"
                                await response.prepare(state.request)
                                prepared = True
                            except (asyncio.CancelledError, Exception) as prep_error:
                                stream_error = (
                                    f"{stream_error}; prepare: "
                                    f"{type(prep_error).__name__}"
                                )
                        # Diagnostic (temporary): this is the real first scene of the stream
                        # interruption, but previously it was only stored in stream_error and
                        # never logged; if a subsequent write_eof throws again, the outer
                        # proxy_error would record the **second** exception and the first scene
                        # would be lost forever. error_type itself carries direction: Client*
                        # family → writing to the client failed;
                        # ClientPayloadError/ServerDisconnectedError → reading the upstream failed.
                        logger.warning(
                            json.dumps(
                                {
                                    "msg": Event.STREAM_INTERRUPTED,
                                    "stage": diag_stage,
                                    "error_type": type(e).__name__,
                                    "error": str(e),
                                    "received": len(collected_body),
                                    # absolute time: for comparison with the client's debug logs
                                    "ts": int(time.time()),
                                    # total request duration (compare API_TIMEOUT_MS=300000)
                                    "elapsed_ms": int(
                                        (time.monotonic() - start_time) * 1000
                                    ),
                                    # interval since the last data received from the upstream
                                    "since_last_chunk_ms": int(
                                        (time.monotonic() - last_chunk_at) * 1000
                                    ),
                                }
                            )
                        )

                    # Diagnostic (temporary): write_eof is outside the inner try; when the
                    # connection is already broken it throws **again**
                    # (ClientConnectionResetError), bubbling to the outer proxy_error and
                    # overwriting the first scene; it also skips the subsequent record_usage,
                    # leaving the interruption untraced on the database side too. Swallow it
                    # here and log separately, so the first scene is preserved and
                    # record_usage runs.
                    try:
                        await response.write_eof()
                    except Exception as e:  # noqa: BLE001
                        logger.warning(
                            json.dumps(
                                {
                                    "msg": Event.WRITE_EOF_FAILED,
                                    "error_type": type(e).__name__,
                                    "error": str(e),
                                    "stream_error": stream_error,
                                    "received": len(collected_body),
                                }
                            )
                        )
                    diag_stage = "done"

                    # Extract usage / output preview / tool name
                    sse_bytes = bytes(collected_body) if collected_body else b""
                    _note_balance_exhausted(state, upstream_resp.status, sse_bytes)
                    if (
                        upstream_resp.status >= 400
                        and GATEWAY_ERROR_KEY not in state.request
                    ):
                        state.request[GATEWAY_ERROR_KEY] = {
                            "error_type": f"UpstreamHTTP{upstream_resp.status}",
                            "error_message": _body_error_message(sse_bytes)
                            or stream_error,
                            "upstream": _safe_upstream(state.upstream),
                        }
                    usage_data: dict[str, Any] | None
                    if converter is not None:
                        # Record the raw upstream usage (provider field semantics) so
                        # cache token fields are not lost in protocol conversion.
                        usage_data = converter.record_body()
                        out_format = state.api_format
                    elif convert_resp and not is_sse:
                        usage_data = upstream_usage_body
                        out_format = state.api_format
                    else:
                        if is_sse and sse_bytes:
                            usage_data = extract_usage_from_sse(
                                sse_bytes, api_format=state.api_format
                            )
                        elif sse_bytes:
                            # 同协议非流式响应也要记用量，直接从 JSON 体取。
                            try:
                                parsed = json.loads(
                                    sse_bytes.decode("utf-8", errors="replace")
                                )
                            except (json.JSONDecodeError, UnicodeDecodeError):
                                parsed = None
                            usage_data = parsed if isinstance(parsed, dict) else None
                        else:
                            usage_data = None
                        out_format = state.api_format

                    if usage_data:
                        # Supplement model: some APIs' SSE responses lack a model field
                        if not usage_data.get("model"):
                            usage_data["model"] = state.request_body.get(
                                "model", "unknown"
                            )
                        output_preview = (
                            extract_output_from_sse(sse_bytes, api_format=out_format)
                            if sse_bytes
                            else ""
                        )
                        tool_names: list[str] = []
                        if sse_bytes:
                            if is_sse:
                                tool_names = extract_tool_names_from_sse(
                                    sse_bytes, api_format=out_format
                                )
                            else:
                                # Non-streaming conversion: collected_body is the converted
                                # JSON body, so parse it with the client's format.
                                try:
                                    parsed_body = json.loads(
                                        sse_bytes.decode("utf-8", errors="replace")
                                    )
                                except (json.JSONDecodeError, UnicodeDecodeError):
                                    parsed_body = None
                                if isinstance(parsed_body, dict):
                                    tool_names = extract_response_tool_names(
                                        parsed_body, api_format=out_format
                                    )
                        # Extract error info (stream-interruption exception first, then the upstream error body)
                        error_message = stream_error
                        if not error_message and upstream_resp.status >= 400:
                            error_message = _body_error_message(sse_bytes)
                        # Tool outputs (the latest round of tool_result) are persisted
                        # together with usage. The two tables belong to different DB files, and
                        # only here can the api_usage auto-increment id be obtained; writing
                        # them separately would leave api_usage_id always NULL, breaking the
                        # cost-attribution chain. The coverage is exactly the same as api_usage
                        # (neither table records when usage resolution fails or the status is
                        # non-200), so a JOIN has no orphan rows — this is deliberate
                        # alignment, not an omission.
                        tool_outputs = extract_tool_outputs(
                            state.record_request_body, api_format=state.api_format
                        )
                        task = asyncio.create_task(
                            record_usage(
                                state.record_request_body,
                                usage_data,
                                upstream_resp.status,
                                latency_ms,
                                output_preview,
                                error_message,
                                tool_names_override=tool_names,
                                api_format=state.api_format,
                                tool_outputs=tool_outputs,
                                route_tier=state.route_tier,
                                route_reason=state.route_reason,
                                route_detail=state.route_detail,
                                requested_model=state.requested_model,
                                upstream_model=state.upstream_model,
                                request_started_at=state.request_started_at,
                                context=state.proxy_config.context,
                            )
                        )
                        _BACKGROUND_TASKS.add(task)
                        task.add_done_callback(_BACKGROUND_TASKS.discard)

                    logger.info(
                        json.dumps(
                            {
                                "msg": Event.PROXY_REQUEST,
                                "method": state.request.method,
                                "path": state.request.path,
                                "status": upstream_resp.status,
                                "latency_ms": latency_ms,
                                "model": state.request_body.get("model", ""),
                                "requested_model": state.requested_model,
                            }
                        )
                    )

                    # Record >=400 error response bodies for upstream failure diagnosis.
                    if upstream_resp.status >= 400 and sse_bytes:
                        logger.warning(
                            json.dumps(
                                {
                                    "msg": Event.PROXY_HTTP_ERROR_BODY,
                                    "model": state.request_body.get("model", ""),
                                    "status": upstream_resp.status,
                                    "latency_ms": latency_ms,
                                    "body": sse_bytes.decode("utf-8", errors="replace")[
                                        :500
                                    ],
                                }
                            )
                        )

                    return response

        except (TimeoutError, aiohttp.ClientError) as e:
            latency_ms = int((time.monotonic() - start_time) * 1000)
            # Connect-stage failures never reached the upstream and wrote nothing to the
            # client, so replaying is safe; from "prepare" on a retry would double the response.
            if (
                transient_retries < retry_max
                and diag_stage == "connect"
                and isinstance(e, (aiohttp.ClientConnectionError, asyncio.TimeoutError))
            ):
                transient_retries += 1
                logger.warning(
                    json.dumps(
                        {
                            "msg": Event.PROXY_RETRY,
                            "reason": "connection",
                            "path": state.request.path,
                            "attempt": transient_retries,
                            "error_type": type(e).__name__,
                            "latency_ms": latency_ms,
                        }
                    )
                )
                await asyncio.sleep(retry_delay)
                continue
            logger.error(
                json.dumps(
                    {
                        "msg": Event.PROXY_ERROR,
                        "path": state.request.path,
                        "error": str(e),
                        # Diagnostic (temporary): exception type + stage. Previously only
                        # str(e) was logged, but "Cannot write to closing transport" is thrown
                        # in all three of prepare / writing to the client / write_eof, and the
                        # message alone cannot tell which one it was.
                        "error_type": type(e).__name__,
                        "stage": diag_stage,
                        "latency_ms": latency_ms,
                    }
                )
            )
            state.request[GATEWAY_ERROR_KEY] = {
                "error_type": type(e).__name__,
                "error_message": str(e),
                "upstream": _safe_upstream(state.upstream),
            }
            return web.json_response(
                {"error": f"upstream_error: {e}"},
                status=502,
            )
    raise RuntimeError("unreachable")


#: The value of `created` in the OpenAI-compatible schema (the epoch of 2026-01-01T00:00:00Z).
#: Use a fixed constant rather than the current time: the `created` of the same model list
#: must be stable across responses, otherwise clients caching by that field would
#: continually invalidate.
