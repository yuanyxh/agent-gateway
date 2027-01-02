"""Protocol and registry for CLI-specific heredoc adapters."""

from __future__ import annotations

from typing import Protocol, Sequence


class CliAdapter(Protocol):
    """Command matching and bounded scan for one CLI dialect."""

    name: str

    def matches_command(self, command: str) -> bool: ...

    def scan_script(
        self, code: str, allowed_write_prefixes: Sequence[str]
    ) -> tuple[bool, str]: ...


_ADAPTERS: dict[str, CliAdapter] = {}


def register_cli_adapter(adapter: CliAdapter) -> None:
    """Register an adapter by name; re-registering the same name replaces it."""
    name = str(adapter.name).strip()
    if not name:
        raise ValueError("adapter name must be non-empty")
    _ADAPTERS[name] = adapter


def get_cli_adapter(name: str) -> CliAdapter | None:
    return _ADAPTERS.get(name)


def cli_adapter_names() -> tuple[str, ...]:
    return tuple(sorted(_ADAPTERS))
