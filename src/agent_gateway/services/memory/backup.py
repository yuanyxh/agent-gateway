"""SQLite snapshot backups shared by migrations and maintenance scripts."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path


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
        for target_version in range(5, 14):
            if version < target_version:
                backup_via_connection(
                    connection, db_path, f"pre-v{target_version}", once=True
                )
