"""SQLite snapshot backups shared by migrations and maintenance scripts."""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from typing import Any

from agent_gateway.core import config
from agent_gateway.core.db import trash_dir

DEFAULT_BACKUP_RETENTION_DAYS = 5

logger = logging.getLogger(__name__)

_BACKUP_NAME_RE = re.compile(
    r"^(?P<stem>.+?)\.(?P<prefix>pre-v\d+|pre-[a-z][a-z0-9-]*|bak(?:-[a-z][a-z0-9-]*)?)"
    r"-(?P<stamp>\d{14}(?:\d{6})?)(?:-\d+)?"
    r"(?:\.sqlite(?:-(?:shm|wal|\d+))?|-(?:shm|wal))?$"
)


def _parse_stamp(stamp: str) -> datetime | None:
    try:
        return datetime.strptime(stamp[:14], "%Y%m%d%H%M%S").astimezone()
    except ValueError:
        return None


def _trash_dir(base: Path, trash_root: Path | None) -> Path:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    name = f"backup-cleanup-{stamp}-{uuid.uuid4().hex[:8]}"
    if trash_root is not None:
        return trash_root / name
    system_trash = trash_dir() / name
    try:
        system_trash.mkdir(parents=True, exist_ok=False)
    except OSError:
        return base.parent / ".trash" / name
    return system_trash


def _normalize_roots(roots: list[str] | tuple[str, ...]) -> list[Path]:
    resolved: list[Path] = []
    for raw in roots:
        path = Path(raw).expanduser().resolve()
        if not path.is_dir():
            continue
        if any(path == existing or existing in path.parents for existing in resolved):
            continue
        resolved[:] = [
            existing for existing in resolved if path not in existing.parents
        ]
        resolved.append(path)
    return resolved


def _target_path(
    source: Path,
    prefix: str,
    stamp: str,
    *,
    backup_dir: str,
    full_name: bool,
    once: bool,
) -> Path | None:
    target_dir = Path(backup_dir).expanduser() if backup_dir else source.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    if full_name:
        pattern = f"{source.name}.{prefix}-{stamp}"
        existing_pattern = f"{source.name}.{prefix}-*"
    else:
        pattern = f"{source.stem}.{prefix}-{stamp}.sqlite"
        existing_pattern = f"{source.stem}.{prefix}-*.sqlite"
    if once and any(target_dir.glob(existing_pattern)):
        return None
    target = target_dir / pattern
    suffix = 1
    while target.exists():
        if full_name:
            target = target_dir / f"{pattern}-{suffix}"
        else:
            target = target_dir / f"{source.stem}.{prefix}-{stamp}-{suffix}.sqlite"
        suffix += 1
    return target


def backup_via_connection(
    connection: sqlite3.Connection,
    db_path: str,
    prefix: str,
    *,
    once: bool = False,
    backup_dir: str = "",
    full_name: bool = False,
    stamp_format: str = "%Y%m%d%H%M%S",
) -> str | None:
    source = Path(db_path)
    if not source.is_file():
        return None
    stamp = datetime.now().strftime(stamp_format)
    target = _target_path(
        source, prefix, stamp, backup_dir=backup_dir, full_name=full_name, once=once
    )
    if target is None:
        return None
    try:
        connection.execute("VACUUM INTO ?", (str(target),))
    except BaseException:
        if target.exists():
            target.unlink()
        raise
    return str(target)


def backup_database(
    db_path: str,
    prefix: str,
    *,
    timeout: float = 5.0,
    once: bool = False,
    backup_dir: str = "",
    full_name: bool = False,
    stamp_format: str = "%Y%m%d%H%M%S",
) -> str:
    if not Path(db_path).is_file():
        raise RuntimeError(f"backup skipped for {db_path}")
    connection = sqlite3.connect(str(db_path), timeout=timeout)
    try:
        target = backup_via_connection(
            connection,
            db_path,
            prefix,
            once=once,
            backup_dir=backup_dir,
            full_name=full_name,
            stamp_format=stamp_format,
        )
    finally:
        connection.close()
    if target is None:
        raise RuntimeError(f"backup skipped for {db_path}")
    return target


def backup_before_upgrade(
    connection: sqlite3.Connection, db_path: str, version: int
) -> None:
    if version == 3:
        backup_via_connection(connection, db_path, "pre-v4", once=True)
    if version > 0:
        for target_version in range(5, 15):
            if version < target_version:
                backup_via_connection(
                    connection, db_path, f"pre-v{target_version}", once=True
                )


def cleanup_retention_days(context: Any | None = None) -> int:
    return config.yaml_value(
        "memory.backup.retentionDays", DEFAULT_BACKUP_RETENTION_DAYS, context=context
    )


def cleanup_old_backups(
    roots: list[str] | tuple[str, ...],
    *,
    days: int | None = None,
    now: datetime | None = None,
    max_depth: int = 4,
    trash_root: str | Path | None = None,
) -> dict[str, int]:
    """Move program-created backups older than `days` into a trash directory.

    Only files matching the shared backup naming scheme are considered. Manual
    backups, active databases and anything already inside a trash directory are
    left untouched.
    """
    days = max(0, int(DEFAULT_BACKUP_RETENTION_DAYS if days is None else days))
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    cutoff = moment - timedelta(days=days)
    report = {"scanned": 0, "expired": 0, "moved": 0, "failed": 0}
    pending_by_root: list[tuple[Path, list[Path]]] = []
    for root in _normalize_roots(roots):
        pending: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            depth = Path(dirpath).relative_to(root).parts
            if len(depth) >= max_depth:
                dirnames[:] = []
            dirnames[:] = [
                name for name in dirnames if name not in (".trash", ".Trash")
            ]
            for filename in filenames:
                match = _BACKUP_NAME_RE.match(filename)
                if match is None:
                    continue
                report["scanned"] += 1
                stamp = _parse_stamp(match.group("stamp"))
                if stamp is None or stamp > cutoff:
                    continue
                report["expired"] += 1
                pending.append(Path(dirpath) / filename)
        if pending:
            pending_by_root.append((root, pending))
    if not pending_by_root:
        return report
    explicit_trash = Path(trash_root).expanduser() if trash_root else None
    trash = _trash_dir(pending_by_root[0][0], explicit_trash)
    trash.mkdir(parents=True, exist_ok=True)
    for root_index, (root, pending) in enumerate(pending_by_root):
        for source in pending:
            target = trash / f"root-{root_index}" / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            unique = 1
            while target.exists():
                target = target.with_name(f"{target.name}-{unique}")
                unique += 1
            try:
                shutil.move(str(source), str(target))
            except OSError as exc:
                logger.warning(
                    "backup cleanup failed source=%s target=%s error=%s",
                    source,
                    target,
                    exc,
                )
                report["failed"] += 1
            else:
                report["moved"] += 1
    return report
