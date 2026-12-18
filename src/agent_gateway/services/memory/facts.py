"""Controlled fact classification, slot validation and profile ordering helpers."""

from __future__ import annotations

from datetime import datetime

CATEGORIES = (
    "profile",
    "relation",
    "preference",
    "device",
    "task_meta",
    "technical",
    "other",
)
PERSONAL_CATEGORIES = frozenset({"profile", "relation", "preference", "device"})
SLOT_VALUES = (
    "residence",
    "spouse",
    "birthday",
    "employer",
    "occupation",
    "camera",
    "lens",
    "preference",
    "",
)
SINGLE_VALUE_SLOTS = frozenset(
    {"residence", "spouse", "birthday", "employer", "occupation", "camera"}
)
CORE_SLOTS = frozenset({"residence", "spouse", "camera"})
POLARITIES = ("positive", "negative", "neutral")


def normalize_category(value: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in CATEGORIES else "other"


def normalize_slot(value: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in SLOT_VALUES else ""


def normalize_polarity(value: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in POLARITIES else ""


def normalize_confidence(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def fact_columns(fact: dict) -> dict:
    return {
        "category": normalize_category(fact.get("category")),
        "slot": normalize_slot(fact.get("slot")),
        "polarity": normalize_polarity(fact.get("polarity")),
        "confidence": normalize_confidence(fact.get("confidence")),
    }


def is_single_value(slot: str) -> bool:
    return normalize_slot(slot) in SINGLE_VALUE_SLOTS


def is_personal(category: str) -> bool:
    return normalize_category(category) in PERSONAL_CATEGORIES


def _valid_from_ts(value: str | None) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def profile_sort_key(
    *,
    category: str,
    confidence: float | None,
    valid_from: str | None,
    supports: int,
    evidence_count: int,
    edge_id: int,
) -> tuple:
    """Structural ordering: personal first, then confidence, support and recency."""
    evidence_rank = 0 if int(evidence_count or 0) > 0 else 1
    conf = float(confidence) if isinstance(confidence, (int, float)) else 0.0
    return (
        0 if is_personal(category) else 1,
        evidence_rank,
        -conf,
        -int(supports or 0),
        -_valid_from_ts(valid_from),
        int(edge_id or 0),
    )
