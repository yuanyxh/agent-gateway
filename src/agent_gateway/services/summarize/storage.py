"""Cold-layer sync, note scanning, target paths, and git commits."""

import hashlib
import json
import re
import sqlite3
import subprocess
from datetime import date
from pathlib import Path
from typing import Any, Callable

from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.core.db import _tenant_id
from agent_gateway.services.storage.enterprise_sqlite import (
    is_enterprise_sqlite,
    open_store as durable_connect,
)
from agent_gateway.core.memory_lifecycle import (
    COLD_SOURCE_MEMORY_IDS_FIELD,
)
from agent_gateway.services.memory import store as memory_store
from agent_gateway.services.summarize.summary_llm import (
    _HTTP,
    write_error_log,
)

from agent_gateway.services.summarize import constants as sum_constants


logger = _log_setup("summarize")

MAX_COLD_SYNC_ATTEMPTS = 5
MAX_KW_FAIL_ATTEMPTS = 3


def _cold_sync_hash(content: str, source_file: str) -> str:
    return hashlib.sha256(f"{source_file}|{content}".encode("utf-8")).hexdigest()


def _cold_sync_available() -> bool:
    path = sum_constants.cold_sync_db()
    return is_enterprise_sqlite(path) or path.is_file()


def _cold_already_synced(content: str, source_file: str) -> bool:
    """Check whether this source/content hash was confirmed synced to the cold layer."""
    h = _cold_sync_hash(content, source_file)
    try:
        if not _cold_sync_available():
            return False
        conn = durable_connect(
            str(sum_constants.cold_sync_db()), tenant_id=_tenant_id()
        )
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS synced (hash TEXT PRIMARY KEY, at TEXT)"
            )
            return (
                conn.execute("SELECT 1 FROM synced WHERE hash=?", (h,)).fetchone()
                is not None
            )
        finally:
            conn.close()
    except Exception:
        if is_enterprise_sqlite(sum_constants.cold_sync_db()):
            raise
        return False


def _mark_cold_synced(content: str, source_file: str) -> None:
    h = _cold_sync_hash(content, source_file)
    try:
        sum_constants.gateway_home_dir().mkdir(parents=True, exist_ok=True)
        sum_constants.cold_sync_db().parent.mkdir(parents=True, exist_ok=True)
        conn = durable_connect(
            str(sum_constants.cold_sync_db()), tenant_id=_tenant_id()
        )
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS synced (hash TEXT PRIMARY KEY, at TEXT)"
            )
            conn.execute(
                "INSERT INTO synced (hash, at) VALUES (?, ?) "
                "ON CONFLICT(hash) DO UPDATE SET at=excluded.at",
                (h, date.today().isoformat()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"Cold sync stamp write failed: {e}")


def _ensure_pending_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cold_sync_pending ("
        "hash TEXT PRIMARY KEY, payload TEXT NOT NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)"
    )


def _ensure_dead_letter_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cold_sync_dead_letter ("
        "hash TEXT PRIMARY KEY, payload TEXT NOT NULL, "
        "attempts INTEGER NOT NULL, dead_at TEXT NOT NULL)"
    )


def record_cold_sync_pending(
    content: str,
    source_file: str,
    category: str,
    tags: list[str] | None = None,
    confidence: float = 1.0,
    source_memory_ids: list[str] | None = None,
) -> bool:
    h = _cold_sync_hash(content, source_file)
    payload = json.dumps(
        {
            "content": content,
            "source_file": source_file,
            "category": category,
            "tags": tags or [],
            "confidence": confidence,
            "source_memory_ids": list(source_memory_ids or []),
        },
        ensure_ascii=False,
    )
    try:
        sum_constants.gateway_home_dir().mkdir(parents=True, exist_ok=True)
        sum_constants.cold_sync_db().parent.mkdir(parents=True, exist_ok=True)
        conn = durable_connect(
            str(sum_constants.cold_sync_db()), tenant_id=_tenant_id()
        )
        try:
            _ensure_pending_table(conn)
            conn.execute(
                "INSERT INTO cold_sync_pending (hash, payload, attempts, updated_at) "
                "VALUES (?, ?, 0, ?) ON CONFLICT(hash) DO UPDATE SET "
                "payload=excluded.payload, updated_at=excluded.updated_at",
                (h, payload, date.today().isoformat()),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as e:
        logger.warning(f"Cold sync pending ledger write failed: {e}")
        return False


def _ledger_read(
    table: str,
    columns: str,
    order_by: str,
    error_msg: str,
) -> list[Any]:
    if not _cold_sync_available():
        return []
    try:
        conn = durable_connect(
            str(sum_constants.cold_sync_db()), tenant_id=_tenant_id()
        )
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                return []
            return list(
                conn.execute(
                    f"SELECT {columns} FROM {table} ORDER BY {order_by}"
                ).fetchall()
            )
        finally:
            conn.close()
    except Exception as e:
        if is_enterprise_sqlite(sum_constants.cold_sync_db()):
            raise
        logger.warning(f"{error_msg}: {e}")
        return []


def _ledger_entry(raw: Any) -> dict[str, Any] | None:
    try:
        item = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return item if isinstance(item, dict) else None


def _clear_ledger_row(
    table: str,
    key_col: str,
    key: str,
    *,
    ensure_tables: Callable[[sqlite3.Connection], None],
    error_msg: str,
    require_file: bool = False,
) -> None:
    if require_file and not _cold_sync_available():
        return
    try:
        conn = durable_connect(
            str(sum_constants.cold_sync_db()), tenant_id=_tenant_id()
        )
        try:
            ensure_tables(conn)
            conn.execute(f"DELETE FROM {table} WHERE {key_col}=?", (key,))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"{error_msg}: {e}")


def _ensure_cold_sync_tables(conn: sqlite3.Connection) -> None:
    _ensure_pending_table(conn)
    _ensure_dead_letter_table(conn)


def _bump_ledger_attempt(
    *,
    table: str,
    key_col: str,
    key: str,
    dead_table: str,
    max_attempts: int,
    error_msg: str,
    ensure_tables: Callable[[sqlite3.Connection], None],
    payload_col: bool,
    insert_missing: bool,
) -> tuple[int, str]:
    try:
        if insert_missing:
            sum_constants.gateway_home_dir().mkdir(parents=True, exist_ok=True)
            sum_constants.cold_sync_db().parent.mkdir(parents=True, exist_ok=True)
        conn = durable_connect(
            str(sum_constants.cold_sync_db()), tenant_id=_tenant_id()
        )
        try:
            ensure_tables(conn)
            select_cols = f"{'payload, ' if payload_col else ''}attempts"
            row = conn.execute(
                f"SELECT {select_cols} FROM {table} WHERE {key_col}=?",
                (key,),
            ).fetchone()
            payload: Any = None
            if row is None:
                if not insert_missing:
                    return 0, "missing"
                attempts = 1
            else:
                if payload_col:
                    payload = row[0]
                    attempts = int(row[1] or 0) + 1
                else:
                    attempts = int(row[0] or 0) + 1
            now = date.today().isoformat()
            if attempts >= max_attempts:
                dead_cols = (
                    [key_col]
                    + (["payload"] if payload_col else [])
                    + ["attempts", "dead_at"]
                )
                dead_values = (
                    [key] + ([payload] if payload_col else []) + [attempts, now]
                )
                updates = ", ".join(
                    f"{col}=excluded.{col}" for col in dead_cols if col != key_col
                )
                placeholders = ", ".join("?" for _ in dead_cols)
                conn.execute(
                    f"INSERT INTO {dead_table} ({', '.join(dead_cols)}) "
                    f"VALUES ({placeholders}) "
                    f"ON CONFLICT({key_col}) DO UPDATE SET {updates}",
                    dead_values,
                )
                conn.execute(f"DELETE FROM {table} WHERE {key_col}=?", (key,))
                conn.commit()
                return attempts, "dead_letter"
            if insert_missing:
                conn.execute(
                    f"INSERT INTO {table} ({key_col}, attempts, updated_at) "
                    "VALUES (?, ?, ?) "
                    f"ON CONFLICT({key_col}) DO UPDATE SET "
                    "attempts=excluded.attempts, updated_at=excluded.updated_at",
                    (key, attempts, now),
                )
            else:
                conn.execute(
                    f"UPDATE {table} SET attempts=?, updated_at=? WHERE {key_col}=?",
                    (attempts, now, key),
                )
            conn.commit()
            return attempts, "pending"
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"{error_msg}: {e}")
        return 0, "error"


def pending_cold_syncs() -> list[dict[str, Any]]:
    rows = _ledger_read(
        "cold_sync_pending",
        "hash, payload, attempts",
        "updated_at",
        "Cold sync pending ledger read failed",
    )
    entries: list[dict[str, Any]] = []
    for h, raw, attempts in rows:
        item = _ledger_entry(raw)
        if item is None:
            continue
        item["hash"] = str(h)
        item["attempts"] = int(attempts or 0)
        entries.append(item)
    return entries


def pending_cold_sync_blocks(memory_ids: list[str] | None) -> bool:
    entries = pending_cold_syncs()
    if not entries:
        return False
    target = {str(item) for item in memory_ids or [] if str(item)}
    for entry in entries:
        source_ids = {
            str(item) for item in entry.get("source_memory_ids") or [] if str(item)
        }
        if source_ids and source_ids & target:
            return True
    return False


def _clear_cold_sync_pending(h: str) -> None:
    _clear_ledger_row(
        "cold_sync_pending",
        "hash",
        h,
        ensure_tables=_ensure_pending_table,
        error_msg="Cold sync pending ledger clear failed",
    )


def _bump_cold_sync_attempt(h: str) -> str:
    _, status = _bump_ledger_attempt(
        table="cold_sync_pending",
        key_col="hash",
        key=h,
        dead_table="cold_sync_dead_letter",
        max_attempts=MAX_COLD_SYNC_ATTEMPTS,
        error_msg="Cold sync pending ledger update failed",
        ensure_tables=_ensure_cold_sync_tables,
        payload_col=True,
        insert_missing=False,
    )
    return status


def cold_sync_dead_letters() -> list[dict[str, Any]]:
    rows = _ledger_read(
        "cold_sync_dead_letter",
        "hash, payload, attempts, dead_at",
        "dead_at",
        "Cold sync dead letter read failed",
    )
    entries: list[dict[str, Any]] = []
    for h, raw, attempts, dead_at in rows:
        item = _ledger_entry(raw)
        if item is None:
            continue
        item["hash"] = str(h)
        item["attempts"] = int(attempts or 0)
        item["dead_at"] = str(dead_at or "")
        entries.append(item)
    return entries


def _ensure_kw_fail_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kw_fail_ledger ("
        "topic TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kw_fail_dead_letter ("
        "topic TEXT PRIMARY KEY, attempts INTEGER NOT NULL, dead_at TEXT NOT NULL)"
    )


def record_kw_fail_attempt(topic: str) -> tuple[int, bool]:
    key = str(topic or "").strip()
    if not key:
        return 0, False
    attempts, status = _bump_ledger_attempt(
        table="kw_fail_ledger",
        key_col="topic",
        key=key,
        dead_table="kw_fail_dead_letter",
        max_attempts=MAX_KW_FAIL_ATTEMPTS,
        error_msg="Keyword failure ledger write failed",
        ensure_tables=_ensure_kw_fail_tables,
        payload_col=False,
        insert_missing=True,
    )
    if status == "error":
        return 0, False
    return attempts, status == "dead_letter"


def clear_kw_fail(topic: str) -> None:
    key = str(topic or "").strip()
    if not key:
        return
    _clear_ledger_row(
        "kw_fail_ledger",
        "topic",
        key,
        ensure_tables=_ensure_kw_fail_tables,
        error_msg="Keyword failure ledger clear failed",
        require_file=True,
    )


def kw_fail_dead_letters() -> list[dict[str, Any]]:
    rows = _ledger_read(
        "kw_fail_dead_letter",
        "topic, attempts, dead_at",
        "dead_at, topic",
        "Keyword dead letter read failed",
    )
    return [
        {
            "topic": str(topic),
            "attempts": int(attempts or 0),
            "dead_at": str(dead_at or ""),
        }
        for topic, attempts, dead_at in rows
    ]


def dead_letter_counts() -> dict[str, int]:
    return {
        "cold_sync": len(cold_sync_dead_letters()),
        "kw_fail": len(kw_fail_dead_letters()),
    }


def warn_dead_letters(context: str = "summarize") -> dict[str, int]:
    counts = dead_letter_counts()
    if counts["cold_sync"] or counts["kw_fail"]:
        logger.warning(
            "dead letters pending manual action (%s): cold_sync=%s kw_fail=%s",
            context,
            counts["cold_sync"],
            counts["kw_fail"],
        )
    return counts


def retry_pending_cold_syncs() -> dict[str, int]:
    entries = pending_cold_syncs()
    summary: dict[str, int] = {
        "pending": len(entries),
        "retried": 0,
        "succeeded": 0,
        "failed": 0,
        "dead_lettered": 0,
        "remaining": len(entries),
    }
    for entry in entries:
        summary["retried"] += 1
        ok = write_to_cold_layer(
            content=str(entry.get("content") or ""),
            source_file=str(entry.get("source_file") or ""),
            category=str(entry.get("category") or ""),
            tags=entry.get("tags") or [],
            confidence=float(entry.get("confidence") or 1.0),
            source_memory_ids=entry.get("source_memory_ids") or [],
        )
        if ok:
            _clear_cold_sync_pending(str(entry.get("hash") or ""))
            summary["succeeded"] += 1
        else:
            summary["failed"] += 1
            outcome = _bump_cold_sync_attempt(str(entry.get("hash") or ""))
            if outcome == "dead_letter":
                summary["dead_lettered"] += 1
                logger.warning(
                    "Cold sync pending moved to dead letter after %s attempts: hash=%s source_file=%s",
                    MAX_COLD_SYNC_ATTEMPTS,
                    entry.get("hash"),
                    entry.get("source_file"),
                )
                write_error_log(
                    f"Cold sync moved to dead letter after {MAX_COLD_SYNC_ATTEMPTS} attempts: {entry.get('source_file')}",
                    code="COLD_SYNC_DEAD_LETTER",
                )
    summary["remaining"] = len(pending_cold_syncs())
    return summary


def _inherited_importance(source_memory_ids: list[str] | None) -> tuple[int, str]:
    """Keep the strongest source importance and whether any source was scored."""
    try:
        nodes = memory_store.get_nodes(list(source_memory_ids or []))
    except Exception as exc:  # noqa: BLE001 - a lookup failure must not block the write
        logger.warning("inherited importance lookup failed: %s", exc)
        return 5, "default"
    metas = [(node.get("metadata") or {}) for node in nodes.values()]
    values = [int(meta.get("importance") or 5) for meta in metas]
    from agent_gateway.services.memory import projection as memory_projection

    sources = [memory_projection.importance_source(meta) for meta in metas]
    return (max(values) if values else 5), (
        "scored" if "scored" in sources else "default"
    )


def write_to_cold_layer(
    content: str,
    source_file: str,
    category: str,
    tags: list[str] | None = None,
    confidence: float = 1.0,
    source_memory_ids: list[str] | None = None,
) -> bool:
    if _cold_already_synced(content, source_file):
        return True
    importance, importance_source = _inherited_importance(source_memory_ids)
    try:
        resp = _HTTP.post(
            f"{sum_constants.memory_server_url()}/api/memory/add_knowledge",
            json={
                "content": content,
                "source_file": source_file,
                "created_at": date.today().isoformat(),
                "category": category,
                "tags": tags or [],
                "confidence": confidence,
                "importance": importance,
                "importance_source": importance_source,
                COLD_SOURCE_MEMORY_IDS_FIELD: source_memory_ids or [],
            },
        )
        ok = 200 <= int(resp.status_code) < 300
        if ok:
            try:
                body = resp.json()
            except Exception:
                body = None
            if isinstance(body, dict) and body.get("success") is False:
                ok = False
        if not ok:
            message = f"Cold layer write failed: {resp.status_code} {getattr(resp, 'text', '')[:200]}"
            logger.warning(message)
            write_error_log(message, code="COLD_SYNC")
            return False
        _mark_cold_synced(content, source_file)
        return True
    except Exception as e:
        message = f"Cold layer write failed: {e}"
        logger.warning(message)
        write_error_log(message, code="COLD_SYNC")
        return False


def scan_notes_structure(root: Path, max_depth: int = 3) -> str:
    EXCLUDED = sum_constants.summary_exclude_dirs()

    def _scan(dir_path: Path, depth: int = 0) -> list[str]:
        if depth > max_depth:
            return ["  " * depth + "  ..."]
        lines = []
        try:
            for entry in sorted(dir_path.iterdir()):
                name = entry.name
                if name.startswith(".") or name in EXCLUDED:
                    continue
                if entry.is_dir():
                    lines.append("  " * depth + f"- {name}/")
                    lines.extend(_scan(entry, depth + 1))
                elif entry.suffix.lower() in sum_constants.summary_note_extensions():
                    lines.append("  " * depth + f"- {name}")
        except PermissionError:
            lines.append("  " * depth + t("mcp.summary.no_permission"))
        return lines

    return "\n".join(_scan(root)) if root.exists() else t("mcp.summary.empty_tree")


def _normalize_slug(s: str) -> str:
    """Normalize a title/slug for fuzzy dedup matching."""
    # Remove parenthetical content: （...）(...)
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    # Strip the .md suffix to avoid producing a .md.md double-suffix filename
    s = re.sub(r"\.md$", "", s, flags=re.IGNORECASE)
    # Normalize spaces, colons, slashes to underscores
    s = re.sub(r"[\s:/]+", "_", s)
    # Collapse multiple underscores
    s = re.sub(r"_+", "_", s).strip("_")
    return s.lower()


def resolve_target_file(target_dir: Path, title: str) -> tuple[Path, bool]:
    slug = _normalize_slug(title)
    if not slug:
        slug = t("mcp.summary.uncategorized")
    filepath = target_dir / f"{slug}.md"

    # Collect all existing .md files across all extract dirs
    all_extract_files: list[tuple[Path, str]] = []
    if sum_constants.extracts_dir().exists():
        for d in sum_constants.extracts_dir().rglob("*"):
            if d.is_file() and d.suffix == ".md":
                stem = d.stem
                existing_slug = re.sub(r"_\d{4}-\d{2}-\d{2}$", "", stem)
                existing_slug = _normalize_slug(existing_slug)
                if existing_slug:
                    all_extract_files.append((d, existing_slug))

    # Priority 1: exact slug match in the same directory
    for existing_path, existing_slug in all_extract_files:
        if existing_slug == slug and existing_path.parent == target_dir:
            return existing_path, True

    return filepath, False


def git_commit(message: str, stage: str = "") -> bool:
    try:
        label = f" ({stage})" if stage else ""
        r_add = subprocess.run(
            ["git", "-C", str(sum_constants.notes_dir_path()), "add", "-A"],
            capture_output=True,
            timeout=sum_constants.summary_git_timeout(),
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if r_add.returncode != 0:
            err = (r_add.stderr or "").strip()
            write_error_log(f"git add failed{label}: {err[:300]}", code="GIT_ADD")
            return False
        r_cmt = subprocess.run(
            ["git", "-C", str(sum_constants.notes_dir_path()), "commit", "-m", message],
            capture_output=True,
            timeout=sum_constants.summary_git_timeout(),
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out = ((r_cmt.stdout or "") + (r_cmt.stderr or "")).strip()
        if r_cmt.returncode == 0:
            logger.info(f"[git]{label} {out[:200]}")
            return True
        elif r_cmt.returncode == 1 and "nothing to commit" in (r_cmt.stdout or ""):
            logger.info(f"[git]{label} no changes, skipping commit")
            return True
        else:
            write_error_log(f"git commit failed{label}: {out[:300]}", code="GIT_COMMIT")
            logger.warning(f"[git]{label} commit failed: {out[:200]}")
            return False
    except subprocess.TimeoutExpired:
        write_error_log(f"git operation timed out{label}", code="GIT_TIMEOUT")
        return False
    except Exception as e:
        write_error_log(f"git exception{label}: {e}", code="GIT_ERROR")
        logger.warning(f"[git]{label} commit failed: {e}")
        return False


def _existing_extract_tops() -> set[str]:
    """Set of existing top-level directory names in Extracts (reused for the directory whitelist / LLM prompt)."""
    if not sum_constants.extracts_dir().exists():
        return set()
    return {d.name for d in sum_constants.extracts_dir().iterdir() if d.is_dir()}
