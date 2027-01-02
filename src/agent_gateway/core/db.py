"""Unified SQLite connection utilities for gateway state stores."""

from __future__ import annotations

import logging
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Generator, Iterator
from typing import Literal
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_gateway.core.platform import trash_dir as _platform_trash_dir

DURABLE_BUSY_TIMEOUT_MS = 5000
OPEN_ATTEMPTS = 5
_CORRUPT_CODES = {
    getattr(sqlite3, "SQLITE_CORRUPT", 11),
    getattr(sqlite3, "SQLITE_NOTADB", 26),
}
_CORRUPT_MARKERS = (
    "file is not a database",
    "database disk image is malformed",
    "malformed database schema",
    "database corruption",
)

logger = logging.getLogger(__name__)


class _ReadonlyConnection(sqlite3.Connection):
    _tmpdir: str | None = None

    def close(self) -> None:
        try:
            super().close()
        finally:
            tmpdir = getattr(self, "_tmpdir", None)
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)


def _open_readonly_uri(
    uri: str, *, timeout: float, check_same_thread: bool
) -> _ReadonlyConnection:
    return sqlite3.connect(
        uri,
        uri=True,
        timeout=timeout,
        check_same_thread=check_same_thread,
        factory=_ReadonlyConnection,
    )


def _probe_readonly(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA query_only=ON")
    connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()


def _copy_wal_snapshot(resolved: Path) -> tuple[str, Path]:
    tmpdir = tempfile.mkdtemp(prefix="gw-ro-")
    try:
        dest = Path(tmpdir) / resolved.name
        shutil.copy2(resolved, dest)
        wal = Path(f"{resolved}-wal")
        if wal.is_file():
            shutil.copy2(wal, Path(f"{dest}-wal"))
        return tmpdir, dest
    except OSError:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


def _is_wal_format(resolved: Path) -> bool:
    try:
        with resolved.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    return (
        len(header) == 20
        and header[:16] == b"SQLite format 3\x00"
        and header[18] == 2
        and header[19] == 2
    )


def connect_readonly(
    path: str, *, timeout: float = 5.0, check_same_thread: bool = True
) -> sqlite3.Connection:
    """Open an existing SQLite database read-only, including WAL databases.

    Probes the connection before returning so version-dependent lazy open
    failures are handled here. Complete WAL databases without pending frames
    use ``immutable=1`` when no sidecars exist; pending WAL snapshots without
    usable sidecars are copied to a temporary directory instead of opening a
    writable connection on the live file.
    """
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(path)
    resolved = target.resolve()
    uri = resolved.as_uri()
    wal = Path(f"{resolved}-wal")
    shm = Path(f"{resolved}-shm")
    pending_wal = wal.is_file() and wal.stat().st_size > 0
    journal = Path(f"{resolved}-journal")
    candidates = ["?mode=ro"]
    if (
        not pending_wal
        and not wal.exists()
        and not shm.exists()
        and not journal.is_file()
        and _is_wal_format(resolved)
    ):
        candidates = ["?mode=ro&immutable=1", "?mode=ro"]
    last_error: sqlite3.Error | None = None
    for suffix in candidates:
        connection: _ReadonlyConnection | None = None
        try:
            connection = _open_readonly_uri(
                uri + suffix, timeout=timeout, check_same_thread=check_same_thread
            )
            _probe_readonly(connection)
            return connection
        except sqlite3.Error as exc:
            last_error = exc
            if connection is not None:
                connection.close()
    if pending_wal:
        try:
            tmpdir, dest = _copy_wal_snapshot(resolved)
        except OSError as exc:
            raise sqlite3.OperationalError(str(exc)) from exc
        connection = None
        try:
            connection = _open_readonly_uri(
                dest.as_uri() + "?mode=ro",
                timeout=timeout,
                check_same_thread=check_same_thread,
            )
            connection._tmpdir = tmpdir
            _probe_readonly(connection)
            return connection
        except (OSError, sqlite3.Error) as exc:
            if connection is not None:
                connection.close()
            shutil.rmtree(tmpdir, ignore_errors=True)
            last_error = exc if isinstance(exc, sqlite3.Error) else last_error
    if last_error is not None:
        raise last_error
    raise sqlite3.OperationalError(f"cannot open database read-only: {path}")


def _tenant_id() -> str:
    from agent_gateway.core.tenant import current_tenant_context

    bound = current_tenant_context()
    return str(bound.tenant_id if bound is not None else "local")


@contextmanager
def conn(
    db_path: str, *, timeout: float | None = None
) -> Generator[sqlite3.Connection, None, None]:
    """SQLite connection context manager with commit/rollback and close."""
    connection = durable_connect(db_path, tenant_id=_tenant_id(), timeout=timeout)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def trash_dir(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    return _platform_trash_dir()


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    index = 1
    while True:
        candidate = path.with_name(f"{path.name}-{index}")
        if not candidate.exists():
            return candidate
        index += 1


def archive_corrupt_sqlite(
    path: str | Path,
    *,
    tenant_id: str,
    trash_root: str | Path | None = None,
) -> list[str]:
    """Move a corrupt database and its WAL sidecars into the trash."""
    source = Path(path).expanduser()
    if not source.exists():
        return []
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target_dir = trash_dir(trash_root)
    target_dir.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    targets = [
        (source, ""),
        (Path(f"{source}-wal"), "-wal"),
        (Path(f"{source}-shm"), "-shm"),
    ]
    for item, suffix in targets:
        if not item.exists():
            continue
        name = f"{item.name}.{tenant_id}.corrupt-{stamp}{suffix}"
        destination = _unique(target_dir / name)
        shutil.move(str(item), str(destination))
        moved.append(str(destination))
    return moved


def _busy_timeout_ms(timeout: float | None = None) -> int:
    if timeout is not None:
        return max(1, int(timeout * 1000))
    from agent_gateway.core.config import cfg_int

    return max(1, cfg_int("sqlite.busyTimeoutMs", DURABLE_BUSY_TIMEOUT_MS))


def _open_attempts() -> int:
    from agent_gateway.core.config import cfg_int

    return max(1, cfg_int("sqlite.openAttempts", OPEN_ATTEMPTS))


def _configure(
    connection: sqlite3.Connection,
    schema: str | None,
    *,
    busy_timeout_ms: int,
    wal: bool = True,
) -> None:
    connection.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
    if wal:
        mode = connection.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            connection.execute("PRAGMA journal_mode=WAL")
    if schema:
        connection.executescript(schema)
    connection.commit()


def _is_corruption(exc: sqlite3.DatabaseError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in _CORRUPT_CODES:
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPT_MARKERS)


def _is_transient_lock(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def durable_connect(
    path: str,
    *,
    tenant_id: str,
    schema: str | None = None,
    trash_root: str | Path | None = None,
    timeout: float | None = None,
    isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
    check_same_thread: bool = True,
    wal: bool = True,
) -> sqlite3.Connection:
    """Open a durable SQLite connection with retry, busy timeout and corrupt-file archival."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    busy_timeout_ms = _busy_timeout_ms(timeout)
    connect_timeout = busy_timeout_ms / 1000
    attempts = _open_attempts()
    connection: sqlite3.Connection | None = None
    archived = False
    for attempt in range(attempts):
        try:
            connection = sqlite3.connect(
                str(target),
                timeout=connect_timeout,
                isolation_level=isolation_level,
                check_same_thread=check_same_thread,
            )
            _configure(connection, schema, busy_timeout_ms=busy_timeout_ms, wal=wal)
            return connection
        except sqlite3.OperationalError as exc:
            if connection is not None:
                connection.close()
                connection = None
            if _is_transient_lock(exc) and attempt < attempts - 1:
                time.sleep(min(0.1 * (2**attempt), 1.0))
                continue
            logger.warning(
                "sqlite open failed",
                extra={
                    "event": "sqlite.open_failed",
                    "tenant_id": tenant_id,
                    "error_code": getattr(exc, "sqlite_errorcode", None),
                    "transient": _is_transient_lock(exc),
                },
            )
            raise
        except sqlite3.DatabaseError as exc:
            if connection is not None:
                connection.close()
                connection = None
            if _is_corruption(exc) and not archived:
                archived = True
                archive_corrupt_sqlite(
                    target, tenant_id=tenant_id, trash_root=trash_root
                )
                continue
            raise
        except Exception:
            if connection is not None:
                connection.close()
            raise
    raise sqlite3.OperationalError(f"cannot open durable sqlite store: {target}")


@contextmanager
def durable_connection(
    path: str,
    *,
    tenant_id: str,
    schema: str | None = None,
    trash_root: str | Path | None = None,
    timeout: float | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open a WAL SQLite store, trashing only a genuinely corrupt file."""
    connection = durable_connect(
        path,
        tenant_id=tenant_id,
        schema=schema,
        trash_root=trash_root,
        timeout=timeout,
    )
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
