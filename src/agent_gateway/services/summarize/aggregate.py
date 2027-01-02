"""Batch aggregation of memory facts."""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.llm_contract import FailureKind
from agent_gateway.llm import client as llm_client
from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.services.summarize.summary_llm import (
    _llm_chat,
    _parse_json_any,
    write_error_log,
)

from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize.memory import _build_facts_text_v2
from agent_gateway.services.summarize.textutil import budget_text


logger = _log_setup("summarize")

_MAX_BATCH_ROUNDS = 5
_TIMEOUT_KINDS = frozenset(
    kind.value
    for kind in (
        FailureKind.TIMEOUT_READ,
        FailureKind.TIMEOUT_CONNECT,
        FailureKind.TIMEOUT_WRITE,
        FailureKind.TIMEOUT_POOL,
    )
)


@dataclass(frozen=True)
class _LlmTimeout:
    """Failure marker carrying the classified LLM timeout kind."""

    kind: str


def _aggregate_round(
    facts_text: str, label: str
) -> tuple[list[dict[str, Any]] | None, str | _LlmTimeout | None]:
    """Single aggregate round: classify memory facts by topic / merge and dedupe within groups / assess retain, returns (groups, raw).

    label is used in logs to distinguish "batching" from "recursive merge round". When the
    LLM output is invalid (still failing after 1 retry), returns (None, raw); the caller
    decides whether to abort (first round) or keep the current result and continue (recursive round).
    """
    prompt = prompt_loader.prompt(
        "aggregate",
        label=label,
        facts_text=facts_text,
    )
    parsed: Any = None
    raw: str | _LlmTimeout | None = None
    for attempt in range(
        2
    ):  # retry once on failure (the LLM occasionally outputs incomplete/non-JSON)
        result = llm_client.chat_result(
            prompt,
            temperature=sum_constants.aggregate_llm_temperature(),
            timeout=sum_constants.aggregate_llm_timeout(),
            max_tokens=16384,
            disable_thinking=True,
        )
        raw = result.text
        if raw is None and result.kind in _TIMEOUT_KINDS:
            return None, _LlmTimeout(str(result.kind))
        parsed = _parse_json_any(raw) if raw else None
        if parsed:
            break
        logger.warning(
            f"aggregate{label} attempt {attempt + 1} invalid"
            + (", retrying" if attempt == 0 else ", giving up")
        )
    if not parsed:
        return None, raw
    groups: list[dict[str, Any]] = parsed.get("groups", []) or []
    return groups, raw


def _groups_to_facts(groups: list[dict[str, Any]]) -> str:
    """Convert aggregated groups back to fact text for the recursive merge round to aggregate again."""
    return "\n".join(
        f"- [{','.join(g.get('tags', []) or [])}] "
        f"{g.get('topic', '')}：{g.get('facts', '')}"
        for g in groups
    )


def _filter_retain(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only groups with long-term sedimentation value (retain=true); treat missing as false (better none than a bad one)."""
    retained: list[dict[str, Any]] = []
    for g in groups:
        if g.get("retain") not in (True, "true", "True"):
            logger.info(
                f"aggregate discarded group with no sedimentation value: {g.get('topic', '')!r}"
            )
            continue
        if not str(g.get("facts", "")).strip():
            continue
        retained.append(g)
    return retained


def _aggregate_batch(
    batch: list[dict[str, Any]], label: str, max_rounds: int = _MAX_BATCH_ROUNDS
) -> tuple[list[dict[str, Any]] | None, str | _LlmTimeout | None]:
    """Aggregate a batch, prioritizing smallest/deepest failing segments within max_rounds."""
    # Heap key: segment size, descending depth, insertion order.
    pending: list[tuple[int, int, int, list[dict[str, Any]]]] = [
        (len(batch), 0, 0, batch)
    ]
    seq = 0
    groups: list[dict[str, Any]] = []
    last_raw: str | _LlmTimeout | None = None
    rounds = 0
    while pending:
        if rounds >= max_rounds:
            if groups:
                logger.warning(
                    f"aggregate{label} round budget exhausted, keeping {len(groups)} "
                    "groups from successful segments"
                )
                return groups, last_raw
            return None, last_raw
        _, neg_depth, _, segment = heapq.heappop(pending)
        depth = -neg_depth
        rounds += 1
        segment_groups, raw = _aggregate_round(_build_facts_text_v2(segment), label)
        if segment_groups is not None:
            groups.extend(segment_groups)
            continue
        last_raw = raw
        if len(segment) < 2:
            if groups:
                logger.warning(
                    f"aggregate{label} single-item segment failed, keeping {len(groups)} "
                    "groups from successful segments"
                )
                return groups, raw
            return None, raw
        mid = len(segment) // 2
        reason = raw.kind if isinstance(raw, _LlmTimeout) else "invalid json"
        logger.warning(
            f"aggregate{label} failed for {len(segment)} memories ({reason}), "
            f"splitting in half ({max_rounds - rounds} rounds left)"
        )
        for part in (segment[:mid], segment[mid:]):
            seq += 1
            heapq.heappush(pending, (len(part), -(depth + 1), seq, part))
    return groups, None


def _run_aggregate_v2(
    memories: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]] | None, int]:
    """Phase 1 v2: batch aggregate -> cross-batch merge -> retain filter -> recursive merge until convergence.

    Returns (groups, rounds): groups being None only means a fatal failure in the first
    round (abort); rounds is the number of recursive rounds actually executed (not
    counting the first batching). Recursion only merges and never splits, so the group
    count is monotonically non-increasing and it must converge within
    AGGREGATE_MAX_ROUNDS; a failed recursive round keeps the current result and
    continues (non-fatal).
    """
    batches: list[list[dict[str, Any]]] = []
    if len(memories) > sum_constants.aggregate_batch_threshold():
        for i in range(0, len(memories), sum_constants.aggregate_batch_size()):
            batches.append(memories[i : i + sum_constants.aggregate_batch_size()])
    else:
        batches = [memories]

    groups: list[dict[str, Any]] = []
    for bi, batch in enumerate(batches):
        batch_label = (
            t("mcp.summary.batch_label", index=bi + 1, total=len(batches))
            if len(batches) > 1
            else ""
        )
        batch_groups, raw = _aggregate_batch(batch, batch_label)
        if batch_groups is None:
            if isinstance(raw, _LlmTimeout):
                write_error_log(
                    f"aggregate batch {bi + 1}/{len(batches)} LLM timeout ({raw.kind}) "
                    f"after {_MAX_BATCH_ROUNDS} rounds",
                    code="UNKNOWN",
                )
            else:
                write_error_log(
                    f"aggregate batch {bi + 1}/{len(batches)} LLM output invalid after {_MAX_BATCH_ROUNDS} rounds:\n{(raw or '')[:1000]}",
                    code="AGGREGATE_JSON",
                )
            return None, 0
        groups.extend(batch_groups)

    if not groups:
        print("aggregate produced no valid topics, skipping summary")
        return [], 0

    # When batch-aggregating, do a second cross-batch merge: groups with the same/similar topic converge into one
    if len(batches) > 1:
        groups = _merge_cross_batch_groups(groups)

    # Recursive merge: converges when the group count stops decreasing; at most AGGREGATE_MAX_ROUNDS rounds
    rounds = 0
    for rnd in range(1, sum_constants.aggregate_max_rounds() + 1):
        prev_len = len(groups)
        round_groups, _raw = _aggregate_round(
            _groups_to_facts(groups), t("mcp.summary.round_label", round=rnd)
        )
        if round_groups is None:
            logger.warning(
                f"recursive merge round {rnd} failed, keeping current grouping and continuing"
            )
            break
        groups = round_groups
        rounds = rnd
        logger.info(
            f"aggregate converged: round {rnd} {prev_len} -> {len(groups)} groups"
        )
        if len(groups) >= prev_len:
            break

    return _filter_retain(groups), rounds


def _merge_cross_batch_groups(
    groups: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Second cross-batch merge: converge groups with the same/similar topic into one (called when batch-aggregating)."""
    entries = "\n".join(
        f"- [{i}] {g.get('topic', '')}：{budget_text(str(g.get('facts', '')), sum_constants.summary_facts_max_chars(), 'cross-batch facts')}"
        for i, g in enumerate(groups)
    )
    prompt = prompt_loader.prompt(
        "merge_cross_batch",
        entries=entries,
    )
    raw = _llm_chat(
        prompt,
        temperature=sum_constants.aggregate_llm_temperature(),
        timeout=sum_constants.aggregate_llm_timeout(),
        max_tokens=16384,
        disable_thinking=True,
        retry=llm_client.BACKGROUND_RETRY,
    )
    if not raw:
        logger.warning(
            "cross-batch second merge LLM call failed, keeping original grouping"
        )
        return groups
    parsed: Any = _parse_json_any(raw)
    if not parsed or not parsed.get("groups"):
        logger.warning(
            "cross-batch second merge parse failed, keeping original grouping"
        )
        return groups
    merged: list[dict[str, Any]] = parsed["groups"]
    return merged
