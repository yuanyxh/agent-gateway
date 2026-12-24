#!/usr/bin/env python3
"""Reconcile memory projection outbox, tombstones and full scans."""

from __future__ import annotations

import argparse
import json
from contextlib import nullcontext
from typing import Any

from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext, validate_tenant_id
from agent_gateway.services.memory import projection
from agent_gateway.services.memory.runtime import MemoryRuntime
from agent_gateway.services.memory.sync_store import (
    SyncStore,
    readonly_connection,
    readonly_queue_stats,
    tenant_scope_for_id,
)

DEFAULT_LIMIT = 100


def _base_report(
    context: TenantContext,
    *,
    dry_run: bool,
    scan_id: str = "",
    next_cursor: str = "",
    truncated: bool = False,
    remaining: int | None = 0,
    status: str = "ok",
) -> dict[str, Any]:
    return {
        "tenant_id": context.tenant_id,
        "status": status,
        "dry_run": dry_run,
        "scan_id": scan_id,
        "truncated": truncated,
        "remaining": remaining if remaining is not None else 0,
        "next_cursor": next_cursor,
    }


def _dry_run_report(
    context: TenantContext,
    *,
    scan: bool,
    limit: int | None,
    cursor: str,
    requeue: bool,
    primary_provider: projection.PrimaryPageProvider | None = None,
) -> dict[str, Any]:
    path = str(SyncStore(context).path)
    stats = readonly_queue_stats(path)
    if scan:
        report = projection.scan_primary(
            context,
            scan_id=None,
            page_size=limit or projection.DEFAULT_PAGE_SIZE,
            cursor=cursor or None,
            limit=limit,
            primary_provider=primary_provider,
            dry_run=True,
        )
        report["tenant_id"] = context.tenant_id
        report["dry_run"] = True
        report["queue"] = stats
        if requeue:
            report["would_requeue"] = int(stats["quarantined"])
        return report
    report = _base_report(
        context,
        dry_run=True,
        truncated=bool(stats["remaining"] or stats["quarantined"]),
        remaining=int(stats["remaining"]),
    )
    report["queue"] = stats
    report["quarantined"] = int(stats["quarantined"])
    if requeue:
        report["would_requeue"] = int(stats["quarantined"])
    return report


def _has_primary_work(context: TenantContext) -> bool:
    path = str(SyncStore(context).path)
    stats = readonly_queue_stats(path)
    if stats["remaining"] or stats["quarantined"]:
        return True
    connection = readonly_connection(path)
    if connection is None:
        return False
    try:
        row = connection.execute(
            "SELECT COUNT(*) FROM memory_projection_tombstones WHERE status='pending'"
        ).fetchone()
        return bool(row and int(row[0]) > 0)
    except Exception:
        return False
    finally:
        connection.close()


def _error_payload(exc: Exception, *, dry_run: bool) -> dict[str, Any]:
    code = str(getattr(exc, "code", "") or type(exc).__name__)
    message = str(exc) if code == "tenant_invalid" else code
    return {
        "status": "error",
        "error_code": code,
        "error": message,
        "truncated": False,
        "remaining": 0,
        "next_cursor": "",
        "scan_id": "",
        "dry_run": dry_run,
    }


def run(
    *,
    tenant_id: str | None = None,
    context: TenantContext | None = None,
    dry_run: bool = True,
    scan: bool = False,
    limit: int | None = None,
    cursor: str = "",
    requeue_quarantine: bool = False,
    primary_provider: projection.PrimaryPageProvider | None = None,
    payload_provider: projection.PayloadProvider | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    if context is None:
        if tenant_id:
            validate_tenant_id(tenant_id)
        context = tenant_scope_for_id(tenant_id)
    effective_limit = max(1, int(limit)) if limit is not None else None
    if dry_run:
        return _dry_run_report(
            context,
            scan=scan,
            limit=effective_limit,
            cursor=str(cursor or ""),
            requeue=requeue_quarantine,
            primary_provider=primary_provider,
        )
    store_obj = SyncStore(context)
    requeued = 0
    if requeue_quarantine:
        requeued = store_obj.requeue_quarantine(effective_limit or 0)
    if scan:
        report = projection.scan_primary(
            context,
            scan_id=None,
            page_size=effective_limit or projection.DEFAULT_PAGE_SIZE,
            cursor=str(cursor or "") or None,
            limit=effective_limit,
            primary_provider=primary_provider,
            sync_store=store_obj,
            db_path=db_path,
        )
        report["tenant_id"] = context.tenant_id
        report["dry_run"] = False
    elif requeue_quarantine:
        stats = store_obj.queue_stats()
        report = _base_report(
            context,
            dry_run=False,
            truncated=bool(stats["remaining"]),
            remaining=int(stats["remaining"]),
        )
        report["queue"] = stats
        report["quarantined"] = int(stats["quarantined"])
    else:
        report = projection.reconcile_once(
            context,
            limit=effective_limit or DEFAULT_LIMIT,
            sync_store=store_obj,
            payload_provider=payload_provider,
            db_path=db_path,
        )
        report["tenant_id"] = context.tenant_id
        report["dry_run"] = False
    if requeue_quarantine:
        report["requeued"] = requeued
    return report


def _exit_code(report: dict[str, Any]) -> int:
    if report.get("status") in ("error", "busy"):
        return 1
    if int(report.get("failed") or 0) > 0 or int(report.get("errors") or 0) > 0:
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", default="")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--requeue-quarantine", action="store_true")
    args = parser.parse_args()
    dry_run = not args.apply or bool(args.dry_run)
    runtime: MemoryRuntime | None = None
    try:
        tenant_id = str(args.tenant_id or "").strip()
        if tenant_id:
            validate_tenant_id(tenant_id)
        context = tenant_scope_for_id(tenant_id or None)
        needs_primary = bool(args.scan) or (
            not args.requeue_quarantine and _has_primary_work(context)
        )
        activation: Any = nullcontext()
        if not dry_run and needs_primary:
            runtime = MemoryRuntime(StorageLayout.from_config(context), context)
            runtime.start(warm_hot=True)
            if not runtime.cold_ready:
                raise projection.PrimaryUnavailable(
                    runtime.cold_error or "cold primary unavailable"
                )
            activation = runtime.activate()
        with activation:
            report = run(
                context=context,
                dry_run=dry_run,
                scan=bool(args.scan),
                limit=args.limit,
                cursor=args.cursor,
                requeue_quarantine=bool(args.requeue_quarantine),
            )
    except Exception as exc:  # noqa: BLE001 - CLI reports structured errors
        report = _error_payload(exc, dry_run=dry_run)
    finally:
        if runtime is not None:
            runtime.stop()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return _exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
