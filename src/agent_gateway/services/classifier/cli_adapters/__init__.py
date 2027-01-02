"""Built-in CLI heredoc adapters and the shared CLI adapter registry."""

from __future__ import annotations

from agent_gateway.services.classifier.cli_adapters.cli_spec import (
    CliAdapter,
    cli_adapter_names,
    get_cli_adapter,
    register_cli_adapter,
)
from agent_gateway.services.classifier.cli_adapters.python_heredoc import (
    PythonHeredocAdapter,
)

register_cli_adapter(PythonHeredocAdapter())

__all__ = [
    "CliAdapter",
    "PythonHeredocAdapter",
    "cli_adapter_names",
    "get_cli_adapter",
    "register_cli_adapter",
]
