"""Verified tar.gz archiving before deleting expired source rows or files."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import tarfile
import threading
import time
from dataclasses import dataclass
from uuid import uuid4
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.identity import log_identity
from agent_gateway.core.platform import trash_dir
from agent_gateway.core.tenant import TenantContext, current_tenant_context

logger = logging.getLogger(__name__)

LEDGER_FILE = "ledger.json"
_ledger_lock = threading.RLock()


@dataclass(frozen=True)
class ArchiveSpec:
    name: str
    kind: str
    source: str
    retention_days: int = 365
    scope_id: str = ""


class ArchiveManager:
    """Export expired data to verified tar.gz before removing the source."""

    def __init__(self, context: TenantContext | None = None) -> None:
        self.context = (
            context
            if context is not None
            else current_tenant_context() or TenantContext.default_local()
        )
        self.root = Path(self.context.path("archives"))
        self.ledger_path = self.root / LEDGER_FILE

    def _load_ledger(self) -> dict[str, Any]:
        with _ledger_lock:
            return self._read_ledger()

    def _read_ledger(self) -> dict[str, Any]:
        if not self.ledger_path.is_file():
            return {"version": 1, "entries": [], "cursors": {}}
        try:
            data = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("entries", [])
                data.setdefault("cursors", {})
                return data
        except (OSError, ValueError):
            logger.warning("archive ledger unreadable; starting fresh")
        return {"version": 1, "entries": [], "cursors": {}}

    def _save_ledger(self, ledger: dict[str, Any]) -> None:
        with _ledger_lock:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / f".{LEDGER_FILE}.{uuid4().hex}.tmp"
            tmp.write_text(
                json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, self.ledger_path)

    def _budget(self) -> tuple[float, int, int]:
        ctx = self.context
        return (
            time.monotonic() + float(config.archive_max_seconds(ctx)),
            int(config.archive_max_rows(ctx)),
            int(config.archive_max_bytes(ctx)),
        )

    @staticmethod
    def _add_bytes(tar: tarfile.TarFile, name: str, raw: bytes) -> None:
        info = tarfile.TarInfo(name)
        info.size = len(raw)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(raw))

    def _write_archive(
        self,
        spec: ArchiveSpec,
        *,
        rows: list[dict[str, Any]] | None = None,
        files: list[Path] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> tuple[Path | None, str]:
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        folder = self.root / day
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = folder / f"{spec.name}-{stamp}.tar.gz"
        payload_meta = {
            "name": spec.name,
            "kind": spec.kind,
            "scope_id": spec.scope_id,
            "tenant_id": self.context.tenant_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "retention_days": spec.retention_days,
            **(meta or {}),
        }
        try:
            with tarfile.open(target, "w:gz", compresslevel=6) as tar:
                if rows is not None:
                    raw = "".join(
                        json.dumps(row, ensure_ascii=False, default=str) + "\n"
                        for row in rows
                    ).encode("utf-8")
                    payload_meta["row_count"] = len(rows)
                    payload_meta["columns"] = list(rows[0]) if rows else []
                    self._add_bytes(tar, "rows.jsonl", raw)
                if files is not None:
                    names: list[str] = []
                    for path in files:
                        arcname = f"files/{path.name}"
                        tar.add(path, arcname=arcname, recursive=False)
                        names.append(arcname)
                    payload_meta["files"] = names
                self._add_bytes(
                    tar,
                    "meta.json",
                    json.dumps(payload_meta, ensure_ascii=False).encode("utf-8"),
                )
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            with tarfile.open(target, "r:gz") as tar:
                member_names = set(tar.getnames())
                if "meta.json" not in member_names:
                    raise ValueError("missing meta.json")
                meta_file = tar.extractfile("meta.json")
                if meta_file is None:
                    raise ValueError("unreadable meta.json")
                loaded = json.loads(meta_file.read().decode("utf-8"))
                if loaded.get("name") != spec.name:
                    raise ValueError("archive name mismatch")
                if rows is not None:
                    if "rows.jsonl" not in member_names:
                        raise ValueError("missing rows.jsonl")
                    rows_file = tar.extractfile("rows.jsonl")
                    if rows_file is None:
                        raise ValueError("unreadable rows.jsonl")
                    content = rows_file.read()
                    if content.count(b"\n") != len(rows):
                        raise ValueError("archive row count mismatch")
                if files is not None and len(loaded.get("files", [])) != len(files):
                    raise ValueError("archive file count mismatch")
            return target, digest
        except (OSError, ValueError, tarfile.TarError) as exc:
            logger.warning(
                json.dumps(
                    {
                        "msg": "archive_verify_failed",
                        "name": spec.name,
                        "error": str(exc),
                        **log_identity(),
                    }
                )
            )
            corrupt = target.with_name(target.name + f".corrupt-{int(time.time())}")
            try:
                target.rename(corrupt)
            except OSError:
                pass
            return None, ""

    def _record(
        self,
        ledger: dict[str, Any],
        spec: ArchiveSpec,
        path: Path,
        digest: str,
        *,
        rows: int = 0,
        files: int = 0,
        next_cursor: int | None = None,
        truncated: bool = False,
    ) -> None:
        with _ledger_lock:
            ledger["entries"].append(
                {
                    "name": spec.name,
                    "kind": spec.kind,
                    "scope_id": spec.scope_id,
                    "path": str(path),
                    "sha256": digest,
                    "rows": rows,
                    "files": files,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "retention_days": spec.retention_days,
                }
            )
            cursor_key = f"{spec.name}:{spec.scope_id}"
            if next_cursor is not None:
                ledger["cursors"][cursor_key] = next_cursor
            ledger["truncated"] = truncated
            self._save_ledger(ledger)

    def archive_rows(
        self,
        spec: ArchiveSpec,
        conn: Any,
        query: str,
        delete_sql: str,
        *,
        query_params: tuple[Any, ...] = (),
        delete_params: tuple[Any, ...] = (),
        cursor_column: str = "id",
    ) -> dict[str, Any]:
        """Archive a bounded batch of rows then delete only those exact rows."""
        if not config.archive_enabled(self.context):
            return {"enabled": False, "archived": 0}
        ledger = self._load_ledger()
        cursor_key = f"{spec.name}:{spec.scope_id}"
        cursor = int(ledger["cursors"].get(cursor_key, 0) or 0)
        deadline, max_rows, max_bytes = self._budget()
        archived = 0
        truncated = False
        while time.monotonic() < deadline and archived < max_rows:
            remaining = max_rows - archived
            cur = conn.execute(query, (*query_params, cursor, remaining))
            columns = [d[0] for d in (cur.description or ())]
            raw_rows = cur.fetchall()
            if not raw_rows:
                break
            rows = [dict(zip(columns, row)) for row in raw_rows]
            max_id = int(rows[-1].get(cursor_column) or cursor)
            if max_id <= cursor:
                max_id = cursor + len(rows)
            target, digest = self._write_archive(
                spec, rows=rows, meta={"min_id": cursor, "max_id": max_id}
            )
            if target is None:
                return {"archived": archived, "error": "archive_verify_failed"}
            actual_bytes = target.stat().st_size
            self._record(
                ledger,
                spec,
                target,
                digest,
                rows=len(rows),
                next_cursor=max_id,
                truncated=False,
            )
            conn.execute(delete_sql, (*delete_params, cursor, max_id))
            conn.commit()
            archived += len(rows)
            cursor = max_id
            if actual_bytes >= max_bytes or len(rows) < remaining:
                break
            truncated = time.monotonic() >= deadline
        if truncated:
            ledger["truncated"] = True
            self._save_ledger(ledger)
        return {"archived": archived, "cursor": cursor, "truncated": truncated}

    def archive_batch(
        self,
        spec: ArchiveSpec,
        rows: list[dict[str, Any]],
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write a verified archive for a caller-owned batch before its delete."""
        if not config.archive_enabled(self.context):
            return {"enabled": False, "archived": 0}
        if not rows:
            return {"archived": 0}
        target, digest = self._write_archive(spec, rows=rows, meta=meta)
        if target is None:
            return {"archived": 0, "error": "archive_verify_failed"}
        ledger = self._load_ledger()
        self._record(ledger, spec, target, digest, rows=len(rows))
        return {"archived": len(rows), "path": str(target)}

    def archive_file(self, spec: ArchiveSpec, path: str | Path) -> dict[str, Any]:
        """Archive one file then move the consumed source to trash."""
        if not config.archive_enabled(self.context):
            return {"enabled": False, "archived": 0}
        source = Path(path)
        if not source.is_file():
            return {"archived": 0}
        target, digest = self._write_archive(
            spec, files=[source], meta={"source": str(source)}
        )
        if target is None:
            return {"archived": 0, "error": "archive_verify_failed"}
        ledger = self._load_ledger()
        self._record(ledger, spec, target, digest, files=1)
        trash = trash_dir() / f"{source.name}-{int(time.time() * 1000)}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        source.rename(trash)
        return {"archived": 1, "path": str(target), "source_trash": str(trash)}

    def archive_table_cutoff(
        self,
        spec: ArchiveSpec,
        conn: Any,
        table: str,
        cutoff: Any,
        *,
        time_column: str = "timestamp",
        cursor_column: str = "id",
    ) -> dict[str, Any]:
        """Archive rows older than cutoff on a timestamp column then delete them."""
        query = (
            f"SELECT * FROM {table} WHERE {time_column} < ? "
            f"AND {cursor_column} > ? ORDER BY {cursor_column} LIMIT ?"
        )
        delete_sql = (
            f"DELETE FROM {table} WHERE {time_column} < ? "
            f"AND {cursor_column} > ? AND {cursor_column} <= ?"
        )
        return self.archive_rows(
            spec,
            conn,
            query,
            delete_sql,
            query_params=(cutoff,),
            delete_params=(cutoff,),
            cursor_column=cursor_column,
        )

    def prune_archives(self) -> dict[str, Any]:
        """Move expired archives to trash and remove their ledger entries."""
        with _ledger_lock:
            ledger = self._read_ledger()
            kept: list[dict[str, Any]] = []
            moved = 0
            for entry in ledger["entries"]:
                created = datetime.fromisoformat(str(entry["created_at"]))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                days = int(
                    entry.get("retention_days")
                    or config.archive_retention_days(self.context)
                )
                age = (datetime.now(timezone.utc) - created).total_seconds() / 86400
                if age < days:
                    kept.append(entry)
                    continue
                path = Path(str(entry["path"]))
                if path.is_file():
                    stem = (
                        path.name[:-7] if path.name.endswith(".tar.gz") else path.stem
                    )
                    suffix = ".tar.gz" if path.name.endswith(".tar.gz") else path.suffix
                    target = trash_dir() / f"{stem}-{int(time.time() * 1000)}{suffix}"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    path.rename(target)
                entry["moved_to_trash"] = True
                moved += 1
            ledger["entries"] = kept
            self._save_ledger(ledger)
            return {"moved_to_trash": moved, "remaining": len(kept)}


def prune_archives(context: TenantContext | None = None) -> dict[str, Any]:
    return ArchiveManager(context).prune_archives()


def archive_batch(
    spec: ArchiveSpec,
    rows: list[dict[str, Any]],
    *,
    context: TenantContext | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return ArchiveManager(context).archive_batch(spec, rows, meta=meta)


def archive_file(
    spec: ArchiveSpec, path: str | Path, *, context: TenantContext | None = None
) -> dict[str, Any]:
    return ArchiveManager(context).archive_file(spec, path)
