"""Rule authority ordering and claim validity window evaluation."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_domain import (
    DEFAULT_RULE_AUTHORITY_LEVELS,
    PAGE_AUTHORITY,
    Claim,
    WikiPage,
)

if TYPE_CHECKING:
    from agent_gateway.services.summarize.summary_rules import RuleLevel

PAGE_AUTHORITY_ORDER = 999
logger = setup_logging("server", json_format=True)


def authority_order(authority: str, levels: tuple[RuleLevel, ...]) -> int:
    if authority == PAGE_AUTHORITY:
        return PAGE_AUTHORITY_ORDER
    for level in levels:
        if level.id == authority:
            return int(level.order)
    return DEFAULT_RULE_AUTHORITY_LEVELS.get(authority, PAGE_AUTHORITY_ORDER)


def authority_sort_key(
    authority: str, levels: tuple[RuleLevel, ...]
) -> tuple[int, str]:
    return (authority_order(authority, levels), authority)


def _parse_validity(value: str) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def in_validity_window_fields(
    valid_from_raw: str,
    valid_until_raw: str,
    *,
    claim_id: str = "",
    authority: str = "",
    now: datetime,
    trace_id: str = "",
) -> bool:
    current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    valid_from = _parse_validity(valid_from_raw)
    valid_until = _parse_validity(valid_until_raw)
    if (valid_from_raw and valid_from is None) or (
        valid_until_raw and valid_until is None
    ):
        logger.warning(
            json.dumps(
                {
                    "event": "authority_validity_invalid",
                    "trace_id": trace_id,
                    "claim_id": claim_id,
                    "authority": authority,
                },
                ensure_ascii=False,
            )
        )
        return False
    if valid_from is not None and current < valid_from:
        return False
    if valid_until is not None and current >= valid_until:
        return False
    return True


def in_validity_window(claim: Claim, now: datetime, *, trace_id: str = "") -> bool:
    return in_validity_window_fields(
        claim.valid_from,
        claim.valid_until,
        claim_id=claim.id,
        authority=claim.authority,
        now=now,
        trace_id=trace_id,
    )


def effective_claims(
    candidates: list[tuple[WikiPage, Claim]],
    *,
    now: datetime,
    levels: tuple[RuleLevel, ...],
    scores: dict[str, float] | None = None,
    trace_id: str = "",
) -> list[tuple[WikiPage, Claim]]:
    active = [
        (page, claim)
        for page, claim in candidates
        if in_validity_window(claim, now, trace_id=trace_id)
    ]
    score_map = scores or {}
    return sorted(
        active,
        key=lambda item: (
            authority_order(item[1].authority, levels),
            -score_map.get(item[1].id, 0.0),
            item[1].id,
        ),
    )


def log_authority_tiebreaks(
    levels: tuple[RuleLevel, ...], *, trace_id: str = ""
) -> bool:
    by_order: dict[int, list[str]] = defaultdict(list)
    for level in levels:
        by_order[int(level.order)].append(level.id)
    conflict = False
    for order, level_ids in sorted(by_order.items()):
        if len(level_ids) > 1:
            conflict = True
            logger.info(
                json.dumps(
                    {
                        "event": "authority_tiebreak",
                        "trace_id": trace_id,
                        "order": order,
                        "level_ids": sorted(level_ids),
                    },
                    ensure_ascii=False,
                )
            )
    return conflict


def resolve_levels(context: Any = None) -> tuple[RuleLevel, ...]:
    from agent_gateway.services.summarize import summary_rules

    return summary_rules.rule_levels(context)
