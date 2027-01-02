"""Short-circuit and compact-prompt handling for safety-classifier requests."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from aiohttp import web

from agent_gateway.core import trace_context
from agent_gateway.core.identity import current_identity
from agent_gateway.services.storage.enterprise_sqlite import store_connection as dbconn
from agent_gateway.core.observability import Event
from agent_gateway.core.scope import current_principal, current_scope_ref
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.classifier.engine import get_engine
from agent_gateway.services.classifier.models import (
    LOCAL_CLASSIFIER_MODEL,
    LOCAL_CLASSIFIER_ROUTE_REASON,
    Decision,
    LocalEvaluation,
)
from agent_gateway.services.classifier.request_action import transcript_tail
from agent_gateway.services.classifier.rewrite import rewrite_classifier_request
from agent_gateway.services.proxy.proxy_config import GATEWAY_ERROR_KEY, logger
from agent_gateway.services.proxy.usage_constants import db_path
from agent_gateway.services.proxy.usage_db import ensure_usage_db
from agent_gateway.services.proxy.usage_extract import (
    compute_session_key,
    extract_request_context,
)

if TYPE_CHECKING:
    from agent_gateway.services.classifier.adapters import ClassifierAdapter
    from agent_gateway.services.proxy.proxy_state import _ProxyState


def _decision_reason(evaluation: LocalEvaluation) -> str:
    if evaluation.error:
        return evaluation.error
    for matched in evaluation.matched_rules:
        if matched.rule_id == evaluation.rule_id:
            return matched.reason
    return "no policy rule matched"


def _verdict_text(evaluation: LocalEvaluation, adapter: ClassifierAdapter) -> str:
    config = adapter.response
    severity = evaluation.severity if evaluation.severity is not None else 100
    text = f"<{config.severity_tag}>{severity}</{config.severity_tag}>"
    if evaluation.decision == Decision.BLOCK:
        category = evaluation.category.strip() or config.default_block_category
        text += f"<{config.category_tag}>{category}</{config.category_tag}>"
    return text


def _trace_id() -> str:
    return trace_context.current() or ""


def _local_only_evaluation(
    evaluation: LocalEvaluation, adapter: ClassifierAdapter
) -> LocalEvaluation:
    """Resolve every non-allow local decision to a conservative block."""
    if evaluation.decision is Decision.ALLOW:
        return evaluation
    category = evaluation.category.strip() or adapter.response.default_block_category
    if (
        evaluation.decision is Decision.BLOCK
        and evaluation.severity == 100
        and evaluation.category == category
    ):
        return evaluation
    return replace(
        evaluation,
        decision=Decision.BLOCK,
        severity=100,
        category=category,
    )


def _log_decided(evaluation: LocalEvaluation, adapter: ClassifierAdapter) -> None:
    facts = evaluation.facts
    fields: dict[str, Any] = {
        **current_identity(),
        "msg": Event.CLASSIFIER_LOCAL_DECIDED,
        "adapter": adapter.id,
        "decision": evaluation.decision.value,
        "layer": evaluation.layer,
        "rule_id": evaluation.rule_id,
        "classification": facts.classification if facts is not None else "",
        "risk": facts.risk if facts is not None else "",
        "policy_version": evaluation.policy_version,
        "duration_ms": evaluation.duration_ms,
        "invocation_count": len(facts.invocations) if facts is not None else 0,
        "parse_status": (
            facts.parse_status.value if facts is not None else "unavailable"
        ),
        "category": evaluation.category,
        "trace_id": _trace_id(),
    }
    logger.info(json.dumps(fields))


def _log_escalated(evaluation: LocalEvaluation, adapter: ClassifierAdapter) -> None:
    logger.info(
        json.dumps(
            {
                **current_identity(),
                "msg": Event.CLASSIFIER_LOCAL_ESCALATED,
                "adapter": adapter.id,
                "reason": _decision_reason(evaluation),
                "policy_version": evaluation.policy_version,
                "rule_id": evaluation.rule_id,
                "layer": evaluation.layer,
                "trace_id": _trace_id(),
            }
        )
    )


def _record_local_usage(
    state: _ProxyState,
    evaluation: LocalEvaluation,
    latency_ms: int,
    adapter: ClassifierAdapter,
) -> None:
    context = state.proxy_config.context
    ctx = context if context is not None else TenantContext.default_local()
    ensure_usage_db(ctx)
    req_ctx = extract_request_context(state.record_request_body, context=ctx)
    trace_id = trace_context.current() or None
    principal = current_principal()
    scope_ref = current_scope_ref()
    scope_id = scope_ref.scope_id if scope_ref is not None else ""
    agent_id = principal.agent_id if principal is not None else ""
    route_detail = (
        f"adapter={adapter.id} layer={evaluation.layer} rule={evaluation.rule_id} "
        f"decision={evaluation.decision.value} policy={evaluation.policy_version}"
    )
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    session_key = compute_session_key(state.record_request_body, context=ctx)
    try:
        with dbconn(db_path(ctx)) as conn:
            conn.execute(
                "INSERT INTO api_usage "
                "(timestamp, request_type, context_summary, input_preview, "
                "actual_user_input, input_message_count, has_tool_result, output_preview, "
                "output_type, stop_reason, response_valid, model, requested_model, "
                "upstream_model, input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens, latency_ms, api_format, request_level, tool_name, "
                "tool_names, parent_id, route_tier, route_reason, route_detail, "
                "error_message, trace_id, tenant_id, user_id, scope_id, agent_id, "
                "session_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now,
                    req_ctx["request_type"],
                    "",
                    "",
                    "",
                    req_ctx["input_message_count"],
                    0,
                    "",
                    "text",
                    "end_turn",
                    1,
                    LOCAL_CLASSIFIER_MODEL,
                    state.requested_model,
                    LOCAL_CLASSIFIER_MODEL,
                    0,
                    0,
                    0,
                    0,
                    latency_ms,
                    state.api_format,
                    "core",
                    "",
                    None,
                    None,
                    "local",
                    LOCAL_CLASSIFIER_ROUTE_REASON,
                    route_detail,
                    "",
                    trace_id,
                    ctx.tenant_id,
                    ctx.user_id,
                    scope_id,
                    agent_id,
                    session_key,
                ),
            )
        try:
            from agent_gateway.services.usage.cost import invalidate_usage_cost_cache

            invalidate_usage_cost_cache()
        except Exception:  # noqa: BLE001 - cache invalidation must not break recording
            pass
    except Exception as exc:  # noqa: BLE001 - recording failure must not break the proxy
        logger.error(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_LOCAL_ERROR,
                    "adapter": adapter.id,
                    "error": "usage_record_failed",
                    "reason": type(exc).__name__,
                    "fallback": "continue",
                    "trace_id": _trace_id(),
                }
            )
        )


def _local_response(
    state: _ProxyState,
    evaluation: LocalEvaluation,
    adapter: ClassifierAdapter,
) -> web.Response:
    text = _verdict_text(evaluation, adapter)
    model = str(
        state.request_body.get("model")
        or state.requested_model
        or LOCAL_CLASSIFIER_MODEL
    )
    if adapter.api_format == "openai":
        payload: dict[str, Any] = {
            "id": f"chatcmpl-local_{secrets.token_hex(8)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }
        return web.json_response(payload, status=200)
    payload = {
        "id": f"msg_local_{secrets.token_hex(8)}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    return web.json_response(payload, status=200)


def _rewrite_if_possible(
    state: _ProxyState,
    evaluation: LocalEvaluation,
    adapter: ClassifierAdapter,
) -> None:
    if state.raw or evaluation.action is None or not adapter.request.rewrite_prompt:
        return
    engine = get_engine()
    config = engine.rewrite_config()
    if config is None:
        return
    lines = transcript_tail(
        state.request_body, config.max_transcript_lines + 8, adapter.extract
    )
    result = rewrite_classifier_request(
        state.request_body,
        evaluation.action,
        lines,
        config,
        api_format=adapter.api_format,
        instruction=adapter.rewrite_instruction,
        temperature=adapter.request.temperature,
    )
    if result.action_truncated:
        logger.warning(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_LOCAL_ERROR,
                    "adapter": adapter.id,
                    "error": "rewrite_action_truncated",
                    "reason": "action_over_budget",
                    "fallback": "upstream_original",
                    "trace_id": _trace_id(),
                }
            )
        )
        return
    state.request_body = result.body
    state.body_bytes = json.dumps(state.request_body).encode()
    logger.info(
        json.dumps(
            {
                **current_identity(),
                "msg": Event.CLASSIFIER_LOCAL_REWRITE,
                "adapter": adapter.id,
                "policy_version": evaluation.policy_version,
                "original_chars": result.original_chars,
                "rewritten_chars": result.rewritten_chars,
                "transcript_lines": result.transcript_lines,
                "truncated": result.truncated,
                "trace_id": _trace_id(),
            }
        )
    )


def handle_local_classifier(state: _ProxyState) -> web.Response | None:
    """Evaluate a matched classifier request locally; return a response to short-circuit."""
    if state.raw:
        return None
    if state.policy is None or state.policy.classifier_adapter is None:
        return None
    adapter = state.policy.classifier_adapter
    if state.api_format != adapter.api_format:
        return None
    if state.request_body.get("stream") is True:
        return None
    started = time.monotonic()
    try:
        engine = get_engine()
        evaluation = engine.evaluate_request(state.request_body, adapter.extract)
        if adapter.request.local_only:
            evaluation = _local_only_evaluation(evaluation, adapter)
        _log_decided(evaluation, adapter)
        if evaluation.decision in (Decision.ALLOW, Decision.BLOCK):
            latency_ms = int((time.monotonic() - started) * 1000)
            _record_local_usage(state, evaluation, latency_ms, adapter)
            logger.info(
                json.dumps(
                    {
                        **current_identity(),
                        "msg": Event.CLASSIFIER_LOCAL_SHORT_CIRCUIT,
                        "adapter": adapter.id,
                        "decision": evaluation.decision.value,
                        "severity": evaluation.severity,
                        "rule_id": evaluation.rule_id,
                        "policy_version": evaluation.policy_version,
                        "latency_ms": latency_ms,
                        "category": evaluation.category,
                        "trace_id": _trace_id(),
                    }
                )
            )
            state.request[GATEWAY_ERROR_KEY] = {"upstream": LOCAL_CLASSIFIER_MODEL}
            return _local_response(state, evaluation, adapter)
        _log_escalated(evaluation, adapter)
        _rewrite_if_possible(state, evaluation, adapter)
        return None
    except Exception as exc:  # noqa: BLE001 - any local failure falls back upstream
        logger.warning(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_LOCAL_ERROR,
                    "adapter": adapter.id,
                    "error": "local_engine_failed",
                    "reason": type(exc).__name__,
                    "fallback": "block" if adapter.request.local_only else "upstream",
                    "trace_id": _trace_id(),
                }
            )
        )
        if not adapter.request.local_only:
            return None
        latency_ms = int((time.monotonic() - started) * 1000)
        evaluation = LocalEvaluation(
            decision=Decision.BLOCK,
            severity=100,
            category=adapter.response.default_block_category,
            rule_id="local-error",
            matched_rules=(),
            layer="local",
            policy_version="",
            action=None,
            facts=None,
            duration_ms=float(latency_ms),
            error=type(exc).__name__,
        )
        _log_decided(evaluation, adapter)
        _record_local_usage(state, evaluation, latency_ms, adapter)
        logger.info(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_LOCAL_SHORT_CIRCUIT,
                    "adapter": adapter.id,
                    "decision": evaluation.decision.value,
                    "severity": evaluation.severity,
                    "rule_id": evaluation.rule_id,
                    "policy_version": evaluation.policy_version,
                    "latency_ms": latency_ms,
                    "category": evaluation.category,
                    "trace_id": _trace_id(),
                }
            )
        )
        state.request[GATEWAY_ERROR_KEY] = {"upstream": LOCAL_CLASSIFIER_MODEL}
        return _local_response(state, evaluation, adapter)
