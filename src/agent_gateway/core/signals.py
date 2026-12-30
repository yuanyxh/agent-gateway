"""Signal-safe stop-handler installation and restoration."""

from __future__ import annotations

from agent_gateway.core.platform import (
    capture_stop_handlers,
    ignore_stop_signals,
    restore_stop_handlers,
)

__all__ = [
    "capture_stop_handlers",
    "ignore_stop_signals",
    "restore_stop_handlers",
]
