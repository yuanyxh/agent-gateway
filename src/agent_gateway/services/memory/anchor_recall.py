"""Recall-time anchor selection, filtering and character budget trimming."""

from __future__ import annotations

import json
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.services.memory import anchors, fact_relevance, store

logger = setup_logging("server")
_UNJUDGED_WARNED: set[str] = set()


def select_relevant_facts(
    facts: list[dict[str, Any]],
    query_text: str,
    *,
    limit: int,
    meta: dict[str, Any] | None = None,
    db_path: str | None = None,
    persist_vectors: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    return fact_relevance.select_relevant(
        facts,
        query_text,
        limit=limit,
        db_path=db_path,
        meta=meta,
        persist_vectors=persist_vectors,
    )


def recall_anchors(
    text: str,
    *,
    user_id: str = "",
    limit: int = 3,
    max_related: int = 3,
    max_chars: int = 2000,
    fuzzy: bool = True,
    fuzzy_floor: float | None = None,
    touch: bool = True,
    query_text: str = "",
    db_path: str | None = None,
    meta: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    resolved_db_path = str(db_path or store.graph_db_path())
    resolved = anchors.resolve_anchors(
        text,
        user_id=user_id,
        limit=limit,
        fuzzy=fuzzy,
        fuzzy_floor=fuzzy_floor,
        recall=True,
        db_path=resolved_db_path,
    )
    judgment = store.anchor_judgment_stats(resolved_db_path)
    if judgment.get("unjudged"):
        warn_key = str(db_path or store.graph_db_path())
        if warn_key not in _UNJUDGED_WARNED:
            _UNJUDGED_WARNED.add(warn_key)
            logger.warning(
                "[anchors] anchor_worthy is NULL for %s/%s active fact edges "
                "(ratio=%s); automatic rejudge will process them with "
                "bounded retry/backoff",
                judgment.get("unjudged", 0),
                judgment.get("total", 0),
                judgment.get("ratio", 0.0),
            )
    max_facts = config.memory_anchors_recall_max_facts()
    profiles: list[dict[str, Any]] = []
    facts_remaining = 0
    candidates_truncated = False
    candidates_remaining = 0
    related_truncated = False
    related_remaining = 0
    relevance_filtered = 0
    limit_remaining = 0
    unjudged_count = 0
    relevance_details: list[dict[str, Any]] = []
    relevance_engines: set[str] = set()
    relevance_degraded = False
    for item in resolved:
        profile = anchors.anchor_profile(
            item["entity_id"],
            user_id=user_id,
            max_related=max_related,
            touch=touch,
            db_path=resolved_db_path,
        )
        if profile is None:
            continue
        unjudged_count += int(profile.get("unjudged_count") or 0)
        profile["facts"] = [
            fact
            for fact in profile.get("facts") or []
            if int(fact.get("evidence_count") or 0) > 0
        ]
        selection_meta: dict[str, Any] = {}
        profile["facts"], degraded = select_relevant_facts(
            profile["facts"],
            query_text,
            limit=max_facts,
            meta=selection_meta,
            db_path=resolved_db_path,
            persist_vectors=bool(touch),
        )
        selection_detail = selection_meta.get("relevance")
        if isinstance(selection_detail, dict):
            detail = dict(selection_detail)
            detail["anchor"] = profile.get("name")
            relevance_details.append(detail)
            relevance_engines.add(str(detail.get("engine") or ""))
            relevance_degraded = relevance_degraded or bool(detail.get("degraded"))
        facts_remaining += int(selection_meta.get("facts_remaining") or 0)
        candidates_truncated = candidates_truncated or bool(
            selection_meta.get("candidates_truncated")
        )
        candidates_remaining += int(selection_meta.get("candidates_remaining") or 0)
        relevance_filtered += int(selection_meta.get("relevance_filtered") or 0)
        limit_remaining += int(selection_meta.get("limit_remaining") or 0)
        if profile.get("related_truncated"):
            related_truncated = True
        related_remaining += int(profile.get("related_remaining") or 0)
        if degraded:
            profile["relevance_degraded"] = True
        profile["matched_alias"] = item.get("matched_alias") or profile["name"]
        profile["match_kind"] = item.get("match_kind") or "alias"
        profile["score"] = item.get("score")
        profiles.append(profile)
    pre_totals = {
        key: sum(len(profile.get(key) or []) for profile in profiles)
        for key in ("facts", "memories", "related")
    }
    trimmed, used = _trim_profiles(profiles, max_chars)
    if meta is not None:
        post_totals = {
            key: sum(len(profile.get(key) or []) for profile in trimmed)
            for key in ("facts", "memories", "related")
        }
        dropped = {
            key: pre_totals[key] - post_totals[key]
            for key in ("facts", "memories", "related")
        }
        dropped["profiles"] = max(0, len(profiles) - len(trimmed))
        meta["all_dropped"] = bool(profiles) and not trimmed
        meta["dropped"] = dropped
        meta["remaining"] = facts_remaining + related_remaining
        anchor_reasons: list[str] = []
        if bool(meta["all_dropped"]) or any(dropped.values()):
            anchor_reasons.append("chars")
        if (
            facts_remaining > 0
            or related_remaining > 0
            or limit_remaining > 0
            or candidates_truncated
            or related_truncated
        ):
            anchor_reasons.append("limit")
        if relevance_filtered > 0:
            anchor_reasons.append("relevance")
        meta["truncated"] = bool(anchor_reasons)
        meta["truncated_by"] = ",".join(anchor_reasons) if anchor_reasons else None
        meta["facts_remaining"] = facts_remaining
        meta["candidates_remaining"] = candidates_remaining
        meta["related_truncated"] = related_truncated
        meta["related_remaining"] = related_remaining
        meta["relevance_filtered"] = relevance_filtered
        meta["limit_remaining"] = limit_remaining
        meta["unjudged_count"] = unjudged_count
        meta["anchor_judgment"] = judgment
        meta["unjudged_fact_count"] = int(judgment.get("unjudged") or 0)
        meta["unjudged_fact_ratio"] = float(judgment.get("ratio") or 0.0)
        meta["anchor_backfill_required"] = bool(judgment.get("needs_backfill"))
        if len(relevance_engines) == 1:
            relevance_engine = next(iter(relevance_engines))
        elif relevance_engines:
            relevance_engine = "mixed"
        else:
            relevance_engine = "none"
        meta["relevance_engine"] = relevance_engine
        meta["relevance_degraded"] = relevance_degraded
        meta["relevance"] = {
            "engine": relevance_engine,
            "degraded": relevance_degraded,
            "anchors": relevance_details,
        }
    return trimmed, used


def _json_len(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _trim_profiles(
    profiles: list[dict[str, Any]], max_chars: int
) -> tuple[list[dict[str, Any]], int]:
    if not profiles:
        return [], 0
    if max_chars <= 0:
        return profiles, _json_len(profiles)
    result: list[dict[str, Any]] = []
    for item in profiles:
        copy = dict(item)
        copy["facts"] = []
        copy["memories"] = []
        copy["related"] = []
        copy["truncated"] = bool(item.get("truncated"))
        result.append(copy)
    truncated = False
    while len(result) > 1 and _json_len(result) > max_chars:
        result.pop()
        truncated = True
    if result and truncated:
        result[-1]["truncated"] = True
    current = _json_len(result)
    stop = False
    for key in ("facts", "memories", "related"):
        for index, original in enumerate(profiles):
            if index >= len(result) or stop:
                break
            for entry in original.get(key) or []:
                item_len = len(json.dumps(entry, ensure_ascii=False)) + 2
                if current + item_len > max_chars:
                    result[index]["truncated"] = True
                    truncated = True
                    stop = True
                    break
                result[index][key].append(entry)
                current += item_len
            if stop:
                break
        if stop:
            break
    final_len = _json_len(result)
    while len(result) > 1 and final_len > max_chars:
        result.pop()
        result[-1]["truncated"] = True
        final_len = _json_len(result)
    if final_len > max_chars:
        for index, item in enumerate(result):
            for key in ("related", "memories", "facts"):
                while item.get(key) and final_len > max_chars:
                    item[key].pop()
                    item["truncated"] = True
                    final_len = _json_len(result)
        while result and final_len > max_chars:
            result.pop()
            final_len = _json_len(result)
    return result, final_len
