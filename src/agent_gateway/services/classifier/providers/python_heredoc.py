"""Fact provider for bounded CLI heredoc scripts selected by a registered adapter."""

from __future__ import annotations

from collections.abc import Mapping

from agent_gateway.core.types import JsonValue
from agent_gateway.services.classifier.cli_adapters import get_cli_adapter
from agent_gateway.services.classifier.models import ActionInput
from agent_gateway.services.classifier.shell_ast import collect_heredoc_details


def _allowed_prefixes(options: Mapping[str, JsonValue]) -> tuple[str, ...]:
    raw = options.get("allowed_write_prefixes")
    if not isinstance(raw, list):
        return ()
    prefixes: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            prefixes.append(item.strip())
    return tuple(prefixes)


def extract(
    action: ActionInput, options: Mapping[str, JsonValue]
) -> Mapping[str, JsonValue]:
    if action.tool != "Bash":
        return {
            "has_heredoc": False,
            "parsed": False,
            "safe": False,
            "reason": "not_bash",
        }
    adapter_name = str(options.get("adapter") or "python_heredoc")
    adapter = get_cli_adapter(adapter_name)
    if adapter is None:
        return {
            "has_heredoc": False,
            "parsed": False,
            "safe": False,
            "reason": "unknown_adapter",
        }
    details = [
        (body, quoted)
        for command, body, quoted in collect_heredoc_details(action.text)
        if adapter.matches_command(command)
    ]
    if not details:
        return {
            "has_heredoc": False,
            "parsed": False,
            "safe": False,
            "reason": "no_heredoc",
        }
    if len(details) > 1:
        return {
            "has_heredoc": True,
            "parsed": False,
            "safe": False,
            "reason": "multiple_heredocs",
        }
    body, quoted = details[0]
    if not quoted:
        return {
            "has_heredoc": True,
            "parsed": False,
            "safe": False,
            "reason": "unquoted_heredoc_delimiter",
        }
    safe, reason = adapter.scan_script(body, _allowed_prefixes(options))
    return {
        "has_heredoc": True,
        "parsed": reason != "syntax_error",
        "safe": safe,
        "reason": reason,
    }
