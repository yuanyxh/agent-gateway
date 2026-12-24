"""Independent semantic validation for candidate anchor-worthy facts."""

from __future__ import annotations

import asyncio
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import facts as fact_rules

logger = setup_logging("server")
VALIDATION_PROMPT_BUDGET = 24000
REQUIRED_GATES = (
    "subject_bound",
    "session_independent",
    "source_direct",
    "source_about_subject",
    "personal_attribute",
    "stable_general",
    "profile_value",
)


def needs_validation(fact: dict[str, Any]) -> bool:
    return fact_rules.normalize_flag(fact.get("anchor_worthy")) == 1


def node_source_text(node: dict[str, Any]) -> str:
    if not isinstance(node, dict):
        return ""
    meta = node.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
    parts = []
    title = str(node.get("title") or "").strip()
    context = str(meta.get("context") or "").strip()
    fact = str(meta.get("fact") or "").strip()
    if title:
        parts.append(f"title: {title}")
    if context:
        parts.append(f"context: {context}")
    if fact:
        parts.append(f"fact: {fact}")
    return "\n".join(parts)


def validation_item(
    item_id: str,
    source: dict[str, Any],
    *,
    reason: str = "",
    source_text: str = "",
) -> dict[str, Any]:
    return {
        "id": str(item_id),
        "subject": str(source.get("subject") or ""),
        "predicate": str(source.get("predicate") or ""),
        "object": str(source.get("object") or ""),
        "anchor_reason": fact_rules.normalize_reason(
            reason or source.get("anchor_reason")
        ),
        "source_text": str(
            source_text or source.get("source_text") or source.get("_source_text") or ""
        ).strip(),
    }


def _facts_text(items: list[dict[str, Any]]) -> str:
    blocks = []
    for item in items:
        lines = [
            f"{item['id']} | {item['subject']} | {item['predicate']} | "
            f"{item['object']} | {item['anchor_reason']}"
        ]
        source = str(item.get("source_text") or "").strip()
        if source:
            lines.append("SOURCE:")
            lines.append(source)
        else:
            lines.append("SOURCE: (missing)")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _chunk_items(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for item in items:
        item_size = len(_facts_text([item]))
        if current and size + item_size > VALIDATION_PROMPT_BUDGET:
            chunks.append(current)
            current = []
            size = 0
        current.append(item)
        size += item_size
    if current:
        chunks.append(current)
    return chunks


def parse_verdicts(raw: str, ids: set[str]) -> dict[str, dict[str, Any]] | None:
    parsed = llm_client.parse_json(str(raw or ""))
    if not isinstance(parsed, dict):
        return None
    facts = parsed.get("facts")
    if not isinstance(facts, list):
        return None
    verdicts: dict[str, dict[str, Any]] = {}
    for item in facts:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        if not item_id or item_id not in ids:
            continue
        verdicts[item_id] = {
            "anchor_worthy": fact_rules.normalize_flag(item.get("anchor_worthy")),
            "subject_bound": fact_rules.normalize_flag(item.get("subject_bound")),
            "session_independent": fact_rules.normalize_flag(
                item.get("session_independent")
            ),
            "source_direct": fact_rules.normalize_flag(item.get("source_direct")),
            "source_about_subject": fact_rules.normalize_flag(
                item.get("source_about_subject")
            ),
            "personal_attribute": fact_rules.normalize_flag(
                item.get("personal_attribute")
            ),
            "stable_general": fact_rules.normalize_flag(item.get("stable_general")),
            "profile_value": fact_rules.normalize_flag(item.get("profile_value")),
            "anchor_reason": fact_rules.normalize_reason(item.get("anchor_reason")),
        }
    return verdicts


def _resolve(
    source: dict[str, Any], verdict: dict[str, Any] | None
) -> tuple[int | None, str]:
    fallback_reason = fact_rules.normalize_reason(source.get("anchor_reason"))
    if not isinstance(verdict, dict):
        return None, ""
    source_text = str(
        source.get("source_text") or source.get("_source_text") or ""
    ).strip()
    reason = fact_rules.normalize_reason(verdict.get("anchor_reason"))
    worthy = fact_rules.normalize_flag(verdict.get("anchor_worthy"))
    gates = [fact_rules.normalize_flag(verdict.get(gate)) for gate in REQUIRED_GATES]
    if worthy == 0:
        return 0, reason or fallback_reason
    if any(value == 0 for value in gates):
        return 0, reason or fallback_reason or "validation rejected"
    if worthy != 1:
        return None, ""
    if not source_text or any(value != 1 for value in gates) or not reason:
        return None, ""
    return 1, reason


def apply_columns(
    source: dict[str, Any],
    columns: dict[str, Any],
    verdict: dict[str, Any] | None,
) -> dict[str, Any]:
    updated = dict(columns)
    worthy, reason = _resolve(source, verdict)
    updated["anchor_worthy"] = worthy
    updated["anchor_reason"] = reason
    return updated


def apply_fact(
    source: dict[str, Any], verdict: dict[str, Any] | None
) -> dict[str, Any]:
    updated = dict(source)
    worthy, reason = _resolve(source, verdict)
    updated["anchor_worthy"] = worthy
    updated["anchor_reason"] = reason
    return updated


def _record_verdicts(
    verdicts: dict[str, dict[str, Any]],
    chunk: list[dict[str, Any]],
    raw: str,
) -> bool:
    ids = {str(item["id"]) for item in chunk}
    parsed = parse_verdicts(raw, ids)
    if parsed is None:
        return False
    verdicts.update(parsed)
    return True


def validate_sync(
    items: list[dict[str, Any]], *, label: str = "Anchor validation failed"
) -> dict[str, dict[str, Any]] | None:
    if not items:
        return {}
    verdicts: dict[str, dict[str, Any]] = {}
    succeeded = False
    for chunk in _chunk_items(items):
        prompt = prompt_loader.prompt("anchor_validate", facts_text=_facts_text(chunk))
        try:
            raw = llm_client.chat(
                prompt,
                temperature=0.0,
                disable_thinking=True,
                label=label,
            )
        except Exception as e:  # noqa: BLE001 - validation must fail closed, not crash
            logger.warning(f"[anchors] anchor validation call failed: {e}")
            continue
        if raw is None:
            continue
        if _record_verdicts(verdicts, chunk, raw):
            succeeded = True
    return verdicts if succeeded else None


async def validate_async(
    items: list[dict[str, Any]],
    *,
    semaphore: asyncio.Semaphore | None = None,
    label: str = "Anchor validation failed",
    retry: llm_client.RetryPolicy | None = None,
) -> dict[str, dict[str, Any]] | None:
    if not items:
        return {}
    verdicts: dict[str, dict[str, Any]] = {}
    succeeded = False
    for chunk in _chunk_items(items):
        prompt = prompt_loader.prompt("anchor_validate", facts_text=_facts_text(chunk))
        try:
            if semaphore is None:
                raw = await llm_client.achat(
                    prompt,
                    temperature=0.0,
                    disable_thinking=True,
                    retry=retry,
                    label=label,
                )
            else:
                async with semaphore:
                    raw = await llm_client.achat(
                        prompt,
                        temperature=0.0,
                        disable_thinking=True,
                        retry=retry,
                        label=label,
                    )
        except Exception as e:  # noqa: BLE001 - validation must fail closed, not crash
            logger.warning(f"[anchors] anchor validation call failed: {e}")
            continue
        if raw is None:
            continue
        if _record_verdicts(verdicts, chunk, raw):
            succeeded = True
    return verdicts if succeeded else None


def _entry_source_text(
    memory_id: str,
    item: dict[str, Any],
    memory_texts: dict[str, str] | None,
    nodes: dict[str, dict[str, Any]],
) -> str:
    if memory_texts and memory_id in memory_texts:
        text = str(memory_texts.get(memory_id) or "").strip()
        if text:
            return text
    for key in ("memory_text", "text", "content"):
        text = str(item.get(key) or "").strip()
        if text:
            return text
    node = nodes.get(str(memory_id or ""))
    return node_source_text(node) if node else ""


def validate_parsed_facts(
    parsed: dict[str, dict[str, Any]],
    *,
    db_path: str | None = None,
    memory_texts: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    candidates: list[tuple[str, int, dict[str, Any]]] = []
    for memory_id, item in parsed.items():
        if not isinstance(item, dict):
            continue
        for index, fact in enumerate(item.get("facts") or []):
            if isinstance(fact, dict) and needs_validation(fact):
                candidates.append((memory_id, index, fact))
    if not candidates:
        return parsed
    result = {
        memory_id: {**item, "facts": list(item.get("facts") or [])}
        for memory_id, item in parsed.items()
    }
    missing_ids = [
        memory_id
        for memory_id, _index, _fact in candidates
        if not (memory_texts and str(memory_texts.get(memory_id) or "").strip())
    ]
    nodes: dict[str, dict[str, Any]] = {}
    if missing_ids:
        try:
            from agent_gateway.services.memory import store as memory_store

            nodes = memory_store.get_nodes(
                sorted({str(item) for item in missing_ids if str(item)}),
                db_path=db_path,
            )
        except Exception:  # noqa: BLE001 - missing source fails closed below
            nodes = {}
    ready: list[tuple[str, int, dict[str, Any], str]] = []
    for memory_id, fact_index, fact in candidates:
        source_text = _entry_source_text(
            str(memory_id or ""), parsed[memory_id], memory_texts, nodes
        )
        if not source_text:
            updated = dict(fact)
            updated["anchor_worthy"] = None
            updated["anchor_reason"] = ""
            result[memory_id]["facts"][fact_index] = updated
            continue
        ready.append((memory_id, fact_index, fact, source_text))
    if not ready:
        return result
    if not llm_client.is_configured():
        for memory_id, fact_index, fact, _source_text in ready:
            updated = dict(fact)
            updated["anchor_worthy"] = None
            updated["anchor_reason"] = ""
            result[memory_id]["facts"][fact_index] = updated
        return result
    items = [
        validation_item(str(index), fact, source_text=source_text)
        for index, (_memory_id, _fact_index, fact, source_text) in enumerate(ready)
    ]
    try:
        verdicts = validate_sync(items)
    except Exception as e:  # noqa: BLE001 - unavailable validation stays pending
        logger.warning(f"[anchors] anchor validation failed: {e}")
        verdicts = None
    for index, (memory_id, fact_index, fact, source_text) in enumerate(ready):
        verdict = None if verdicts is None else verdicts.get(str(index))
        updated = apply_fact({**fact, "_source_text": source_text}, verdict)
        updated.pop("_source_text", None)
        result[memory_id]["facts"][fact_index] = updated
    return result
