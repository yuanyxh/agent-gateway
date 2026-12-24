"""Compatibility re-exports for pure memory dimension helpers."""

from agent_gateway.core.memory_dimensions import (
    DIMENSION_MAX_CHARS,
    GROUPING_DIMENSIONS,
    INTERACTION_TYPES,
    LANGUAGE_TYPES,
    MEMORY_ROLES,
    MEMORY_TASK_TYPES,
    dimension_text,
    enum_value,
    language_of,
)

__all__ = [
    "DIMENSION_MAX_CHARS",
    "GROUPING_DIMENSIONS",
    "INTERACTION_TYPES",
    "LANGUAGE_TYPES",
    "MEMORY_ROLES",
    "MEMORY_TASK_TYPES",
    "dimension_text",
    "enum_value",
    "language_of",
]
