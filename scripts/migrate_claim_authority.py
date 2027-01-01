"""Resumable migration that fills fixed authority/validity defaults on legacy claims."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.memory_domain import PAGE_AUTHORITY
from agent_gateway.core.principal import Principal
from agent_gateway.core.scope import bind_identity, current_principal
from agent_gateway.core.tenant import current_tenant_context
from agent_gateway.core.types import BoundaryError
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage.budgets import calibrated_budget, emit_port_event
from agent_gateway.services.storage.wiki_tools import (
    COMPILE_BATCH,
    compile_claims,
    log_failure_context,
)

AUTHORITY_FIELDS = ("authority", "valid_from", "valid_until")


def _needs_migration(payload: dict[str, Any]) -> bool:
    for field in AUTHORITY_FIELDS:
        if field not in payload:
            return True
    for claim in payload.get("claims") or ():
        if isinstance(claim, dict) and any(
            field not in claim for field in AUTHORITY_FIELDS
        ):
            return True
    return False


def _fill_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    updated = dict(payload)
    for field in AUTHORITY_FIELDS:
        updated.setdefault(field, PAGE_AUTHORITY if field == "authority" else "")
    claims = []
    for claim in updated.get("claims") or ():
        if isinstance(claim, dict):
            row = dict(claim)
            for field in AUTHORITY_FIELDS:
                row.setdefault(field, PAGE_AUTHORITY if field == "authority" else "")
            claims.append(row)
        else:
            claims.append(claim)
    if "claims" in updated:
        updated["claims"] = claims
    updated.pop("content_hash", None)
    updated["content_hash"] = wiki_layout._content_hash(updated)
    return updated


def _pages(wiki_root: Path) -> list[Path]:
    if not wiki_root.is_dir():
        return []
    return sorted(
        (path for path in wiki_root.rglob("*.md") if ".corrupt-" not in path.name),
        key=lambda item: item.relative_to(wiki_root).as_posix(),
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _backup(notes: Path, wiki_root: Path, trace_id: str) -> Path:
    suffix = f"{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    target = notes / f".bak-p3-claim-authority-{suffix}"
    try:
        rel_wiki = wiki_root.relative_to(notes)
    except ValueError as exc:
        raise ValueError("wiki root must stay inside notes root") from exc
    for source in (notes / rel_wiki, notes / ".wiki-cache"):
        destination = target / source.relative_to(notes)
        if source.is_dir():
            shutil.copytree(source, destination)
            for item in source.rglob("*"):
                if item.is_file():
                    copied = destination / item.relative_to(source)
                    if _sha256(item) != _sha256(copied):
                        raise ValueError(f"backup hash mismatch: {item.name}")
        else:
            destination.mkdir(parents=True, exist_ok=True)
    (target / "trace_id.txt").write_text(trace_id, encoding="utf-8")
    return target


def _load_payload(path: Path) -> dict[str, Any] | None:
    try:
        return wiki_layout._split_frontmatter(path.read_text(encoding="utf-8"))[0]
    except (BoundaryError, OSError, ValueError):
        return None


def _parse_cursor(raw: str) -> int:
    if not raw:
        return 0
    if not raw.isdigit():
        raise ValueError(f"invalid cursor: {raw}")
    return int(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--notes-root", default="")
    parser.add_argument("--wiki-root", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=COMPILE_BATCH)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--trace-id", default="")
    parser.add_argument("--tenant-id", default="")
    parser.add_argument("--user-id", default="")
    args = parser.parse_args()
    if args.dry_run == args.apply:
        parser.error("choose exactly one of --dry-run or --apply")
    notes = Path(args.notes_root).resolve() if args.notes_root else Path.cwd().resolve()
    if args.notes_root:
        setattr(wiki_layout, "notes_dir", lambda context=None: str(notes))
    wiki_root = (
        Path(args.wiki_root).resolve()
        if Path(args.wiki_root).is_absolute()
        else (notes / args.wiki_root).resolve()
    )
    tid = args.trace_id or f"rt_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    budget = calibrated_budget("DocumentStore", trace_id=tid)

    ctx = current_tenant_context()
    tenant_id = args.tenant_id or str(getattr(ctx, "tenant_id", "") or "local")
    user_id = args.user_id or str(getattr(ctx, "user_id", "") or "migration")

    def _emit(kind: str, reason_code: str, elapsed_ms: int) -> None:
        if current_principal() is not None:
            emit_port_event(kind, budget, elapsed_ms, reason_code=reason_code)
            return
        with bind_identity(Principal.local(tenant_id, user_id)):
            emit_port_event(kind, budget, elapsed_ms, reason_code=reason_code)

    try:
        offset = _parse_cursor(args.cursor)
    except ValueError as exc:
        log_failure_context(
            "migrate_claim_authority",
            trace_id=tid,
            reason_code="invalid_request",
            where="migrate_claim_authority:_parse_cursor",
            cause="cursor_not_digit",
            wiki_root=str(wiki_root),
            cursor=args.cursor,
        )
        _emit("storage.port.reject", "invalid_request", 0)
        print(
            json.dumps(
                {
                    "pending": 0,
                    "updated": 0,
                    "remaining": 0,
                    "corrupt": 0,
                    "next_cursor": "",
                    "reason_code": "invalid_request",
                    "backup": "",
                    "trace_id": tid,
                    "error": str(exc),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 1
    start = time.monotonic()
    all_pages = _pages(wiki_root)
    payloads = [(_load_payload(path), path) for path in all_pages]
    pending = sum(
        1
        for payload, _ in payloads
        if payload is not None and _needs_migration(payload)
    )
    size = min(max(1, args.limit), budget.max_batch_size)
    batch = payloads[offset : offset + size]
    backup = ""
    updated = 0
    processed = 0
    reason_code = ""
    corrupt = 0
    for payload, path in batch:
        if time.monotonic() - start >= budget.timeout_seconds:
            reason_code = ERROR_BUDGET_EXCEEDED
            break
        processed += 1
        if payload is None:
            corrupt += 1
            reason_code = "invalid_request"
            log_failure_context(
                "migrate_claim_authority",
                trace_id=tid,
                reason_code="invalid_request",
                where="migrate_claim_authority:_load_payload",
                cause="wiki_page_parse_failed",
                wiki_root=str(wiki_root),
                cursor=args.cursor,
                page_id=path.stem,
            )
            if args.apply:
                wiki_layout.quarantine_corrupt_page(path)
                _emit(
                    "storage.port.reject",
                    "invalid_request",
                    int((time.monotonic() - start) * 1000),
                )
            continue
        if not _needs_migration(payload):
            continue
        if args.apply:
            if not backup:
                existing = sorted(notes.glob(".bak-p3-claim-authority-*"))
                backup = (
                    str(existing[-1])
                    if existing and args.cursor
                    else str(_backup(notes, wiki_root, tid))
                )
            filled = _fill_defaults(payload)
            body = wiki_layout._split_frontmatter(path.read_text(encoding="utf-8"))[1]
            path.write_text(
                f"---\n{json.dumps(filled, ensure_ascii=False, indent=2)}\n---\n{body}\n",
                encoding="utf-8",
            )
        updated += 1
    next_offset = offset + processed
    next_cursor = str(next_offset) if next_offset < len(payloads) else ""
    remaining = sum(
        1
        for payload, _ in payloads[next_offset:]
        if payload is not None and _needs_migration(payload)
    )
    if args.apply and not next_cursor and not reason_code:
        ccursor = ""
        while True:
            compiled = compile_claims(wiki_root, cursor=ccursor, trace_id=tid)
            if compiled.reason_code:
                reason_code = compiled.reason_code
                break
            ccursor = compiled.next_cursor
            if not ccursor:
                break
            if time.monotonic() - start >= budget.timeout_seconds:
                reason_code = ERROR_BUDGET_EXCEEDED
                break
    elapsed_ms = int((time.monotonic() - start) * 1000)
    _emit("storage.port.call", reason_code, elapsed_ms)
    if reason_code:
        kind = (
            "storage.port.reject"
            if reason_code in ("invalid_request", "scope_invalid")
            else "storage.port.budget_exceeded"
        )
        _emit(kind, reason_code, elapsed_ms)
    report = {
        "pending": pending,
        "updated": updated,
        "remaining": remaining,
        "corrupt": corrupt,
        "next_cursor": next_cursor,
        "reason_code": reason_code,
        "backup": backup,
        "trace_id": tid,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
