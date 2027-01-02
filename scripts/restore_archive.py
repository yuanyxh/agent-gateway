"""Preview or restore rows from a verified archive tar.gz."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import tarfile
from pathlib import Path
from typing import Any

ALLOWED_TABLES: dict[str, frozenset[str]] = {
    "api_usage": frozenset(
        {
            "id",
            "timestamp",
            "request_type",
            "context_summary",
            "input_preview",
            "actual_user_input",
            "input_message_count",
            "has_tool_result",
            "output_preview",
            "output_type",
            "stop_reason",
            "response_valid",
            "model",
            "requested_model",
            "upstream_model",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "latency_ms",
            "api_format",
            "request_level",
            "tool_name",
            "tool_names",
            "parent_id",
            "route_tier",
            "route_reason",
            "route_detail",
            "error_message",
            "trace_id",
            "tenant_id",
            "user_id",
            "scope_id",
            "agent_id",
            "session_key",
        }
    ),
    "tool_output_log": frozenset(
        {
            "id",
            "api_usage_id",
            "timestamp",
            "tool_name",
            "tool_call_id",
            "output_text",
            "output_text_raw",
            "output_size",
            "output_lines",
            "is_error",
            "stop_reason",
            "model",
            "route_tier",
            "session_key",
            "tenant_id",
            "user_id",
            "duration_ms",
        }
    ),
    "gateway_log": frozenset(
        {
            "id",
            "timestamp",
            "method",
            "path",
            "content_length",
            "status_code",
            "error_type",
            "error_message",
            "upstream",
            "latency_ms",
            "trace_id",
            "tenant_id",
            "user_id",
            "scope_id",
            "agent_id",
        }
    ),
    "quality_events": frozenset(
        {
            "id",
            "created_at",
            "trace_id",
            "profile",
            "engine",
            "status",
            "ok",
            "degraded",
            "score",
            "dimensions_json",
            "signals_json",
            "error_code",
            "chars",
            "truncated",
            "cached",
            "elapsed_ms",
            "tenant_id",
            "user_id",
            "scope_id",
        }
    ),
    "memory_projection_scans": frozenset(
        {
            "scan_id",
            "tenant_id",
            "user_id",
            "scope_id",
            "status",
            "cursor",
            "page_size",
            "layers",
            "processed",
            "pages",
            "orphan_candidates",
            "isolated_orphans",
            "error",
            "started_at",
            "updated_at",
            "completed_at",
        }
    ),
    "memory_projection_scan_seen": frozenset(
        {
            "scan_id",
            "layer",
            "source_id",
            "payload_digest",
            "first_seen_at",
            "last_seen_at",
        }
    ),
    "memory_projection_outbox": frozenset(
        {
            "job_id",
            "tenant_id",
            "user_id",
            "scope_id",
            "layer",
            "source_id",
            "operation",
            "generation",
            "payload_digest",
            "state",
            "attempts",
            "next_attempt_at",
            "lease_owner",
            "lease_until",
            "last_error",
            "created_at",
            "updated_at",
        }
    ),
}


def read_archive(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not path.is_file():
        raise FileNotFoundError(f"archive not found: {path}")
    with tarfile.open(path, "r:gz") as tar:
        meta_file = tar.extractfile("meta.json")
        if meta_file is None:
            raise ValueError("missing meta.json")
        meta: dict[str, Any] = json.loads(meta_file.read().decode("utf-8"))
        if "rows.jsonl" not in tar.getnames():
            return meta, []
        rows_file = tar.extractfile("rows.jsonl")
        if rows_file is None:
            raise ValueError("missing rows.jsonl")
        raw = rows_file.read().decode("utf-8")
    rows: list[dict[str, Any]] = [
        json.loads(line) for line in raw.splitlines() if line.strip()
    ]
    if len(rows) != int(meta.get("row_count", len(rows))):
        raise ValueError("archive row count mismatch")
    return meta, rows


def apply_rows(
    db_path: Path, table: str, rows: list[dict[str, Any]], columns: list[str]
) -> int:
    allowed = ALLOWED_TABLES.get(table)
    if allowed is None:
        raise ValueError(f"table not in restore whitelist: {table}")
    if not set(columns).issubset(allowed):
        raise ValueError(f"columns outside whitelist for {table}")
    col_sql = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            f"INSERT OR IGNORE INTO {table} ({col_sql}) VALUES ({placeholders})",
            [tuple(row.get(col) for col in columns) for row in rows],
        )
        conn.commit()
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--db", default="")
    parser.add_argument("--table", default="")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    path = Path(args.archive)
    try:
        meta, rows = read_archive(path)
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"[restore] {exc}", file=sys.stderr)
        return 1
    columns = list(meta.get("columns") or ())
    table = args.table or str(meta.get("name") or "")
    if table not in ALLOWED_TABLES:
        matches = [
            name
            for name, allowed in ALLOWED_TABLES.items()
            if columns and set(columns).issubset(allowed)
        ]
        if len(matches) == 1:
            table = matches[0]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(
        json.dumps(
            {
                "archive": str(path),
                "sha256": digest,
                "name": meta.get("name"),
                "table": table,
                "rows": len(rows),
                "files": len(meta.get("files") or []),
                "apply": args.apply,
            },
            ensure_ascii=False,
        )
    )
    if not args.apply:
        return 0
    if table not in ALLOWED_TABLES:
        print(f"[restore] table not in whitelist: {table}", file=sys.stderr)
        return 2
    if not args.db:
        print("[restore] --db is required with --apply", file=sys.stderr)
        return 2
    try:
        written = apply_rows(Path(args.db), table, rows, columns)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"[restore] {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"restored": written}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
