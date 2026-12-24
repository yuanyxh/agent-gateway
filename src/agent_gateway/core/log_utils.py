"""Logging factory shared by gateway processes; import has no disk side effects."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
from typing import Any

from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.config import log_backup_count, log_max_size
from agent_gateway.core.paths import gateway_cache


class _LazyRotatingHandler(logging.Handler):
    """Defer directory creation, config reads and file handler setup to first emit."""

    def __init__(self, name: str, json_format: bool, path: str | None) -> None:
        super().__init__()
        self._name = name
        self._json_format = json_format
        self._path = path
        self._handler: logging.Handler | None = None

    def _build(self) -> logging.Handler:
        base = str(gateway_cache())
        role = (os.environ.get("GATEWAY_LOG_ROLE") or "").strip()
        tenant = (os.environ.get("GATEWAY_TENANT_ID") or "local").strip()
        suffix = f"-{role}-{tenant}" if role else ""
        log_path = self._path or os.path.join(base, f"{self._name}{suffix}.log")
        os.makedirs(os.path.dirname(log_path) or base, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            filename=log_path,
            maxBytes=log_max_size(),
            backupCount=log_backup_count(),
            encoding="utf-8",
            delay=True,
        )
        if self._json_format:
            handler.setFormatter(logging.Formatter("%(message)s"))
        else:
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            )
        return handler

    def emit(self, record: logging.LogRecord) -> None:
        if self._handler is None:
            self._handler = self._build()
        self._handler.emit(record)

    def close(self) -> None:
        if self._handler is not None:
            self._handler.close()
            self._handler = None
        super().close()


def setup_logging(
    name: str,
    level: int = logging.INFO,
    json_format: bool = False,
    path: str | None = None,
) -> logging.Logger:
    root = logging.getLogger(name)
    root.setLevel(level)
    if root.handlers:
        return root
    root.addHandler(_LazyRotatingHandler(name, json_format, path))
    for lib in ("httpx", "httpcore", "uvicorn.access", "uvicorn.error"):
        logging.getLogger(lib).setLevel(logging.WARNING)
    return root


def write_error_log(log_path: str, entry: dict[str, Any]) -> None:
    entry["timestamp"] = format_utc_timestamp()
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
