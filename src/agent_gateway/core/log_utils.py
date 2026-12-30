"""Logging factory shared by gateway processes; import has no disk side effects."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
from typing import Any

from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.config import log_backup_count, log_max_size
from agent_gateway.core.identity import IDENTITY_FIELDS, identity_for_payload
from agent_gateway.core.paths import gateway_cache


EMPTY_IDENTITY: dict[str, str] = {key: "" for key in IDENTITY_FIELDS}


def log_unattributed(logger: logging.Logger, level: int, message: str) -> None:
    """Emit a log line with explicit empty identity for unresolvable requests."""
    logger.log(level, message, extra={"explicit_identity": EMPTY_IDENTITY})


class _IdentityFormatter(logging.Formatter):
    """Attach bound tenant/user/scope/agent identity to each log line."""

    def __init__(self, *, json_format: bool, fmt: str) -> None:
        super().__init__(fmt=fmt)
        self._json_format = json_format

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        identity = getattr(record, "explicit_identity", None) or identity_for_payload()
        if self._json_format:
            try:
                payload = json.loads(message)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict):
                merged = {**payload, **identity}
                if record.exc_info:
                    merged["exc_info"] = self.formatException(record.exc_info)
                return json.dumps(merged, ensure_ascii=False)
            row = {**identity, "msg": message}
            if record.exc_info:
                row["exc_info"] = self.formatException(record.exc_info)
            return json.dumps(row, ensure_ascii=False)
        prefix = " ".join(f"{key}={identity[key]}" for key in IDENTITY_FIELDS)
        return f"{prefix} {super().format(record)}"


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
        fmt = (
            "%(message)s"
            if self._json_format
            else "%(asctime)s [%(levelname)s] %(message)s"
        )
        handler.setFormatter(_IdentityFormatter(json_format=self._json_format, fmt=fmt))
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
    identity = identity_for_payload()
    for key in IDENTITY_FIELDS:
        entry[key] = identity[key]
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
