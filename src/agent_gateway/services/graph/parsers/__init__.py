"""Language adapters for the graph indexer.

A missing grammar disables only its own language; the service still answers
ping and indexes the remaining languages.
"""

from __future__ import annotations

import importlib
import json

from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.observability import Event
from agent_gateway.services.graph.constants import EXTENSIONS as EXTENSIONS
from agent_gateway.services.graph.logging_setup import graph_logger


def _log_parser_unavailable(language: str, exc: BaseException) -> None:
    graph_logger().warning(
        json.dumps(
            {
                "ts": format_utc_timestamp(),
                "msg": Event.GRAPH_PARSER_UNAVAILABLE,
                "language": language,
                "error": str(exc),
            },
            ensure_ascii=False,
        )
    )


_MODULES = {
    "python": "agent_gateway.services.graph.parsers.python",
    "swift": "agent_gateway.services.graph.parsers.swift",
    "javascript": "agent_gateway.services.graph.parsers.typescript",
    "typescript": "agent_gateway.services.graph.parsers.typescript",
    "java": "agent_gateway.services.graph.parsers.java",
    "kotlin": "agent_gateway.services.graph.parsers.kotlin",
    "vue": "agent_gateway.services.graph.parsers.vue",
    "objc": "agent_gateway.services.graph.parsers.objc",
}

PARSERS = {}
for _language, _module_name in _MODULES.items():
    try:
        PARSERS[_language] = importlib.import_module(_module_name).parse
    except Exception as exc:  # noqa: BLE001 - one missing grammar must not kill the rest
        _log_parser_unavailable(_language, exc)
