"""Language-specific prefix and path-alias adapters for graph parsing."""

from __future__ import annotations

from agent_gateway.services.graph.adapters import js, objc

_SYSTEM_PREFIXES = {"objc": objc.SYSTEM_PREFIXES}
_PATH_ALIASES = {"javascript": js.PATH_ALIASES, "typescript": js.PATH_ALIASES}


def system_prefixes(language: str) -> tuple[str, ...]:
    return _SYSTEM_PREFIXES.get(language, ())


def path_aliases(language: str) -> tuple[str, ...]:
    return _PATH_ALIASES.get(language, ())


__all__ = ["js", "objc", "path_aliases", "system_prefixes"]
