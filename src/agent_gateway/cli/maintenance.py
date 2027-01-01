"""`agent-gateway maintenance` CLI for the unified maintenance protocol."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from agent_gateway.core.conventions import new_trace_id
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.platform import PlatformLockBusy, trash_dir
from agent_gateway.core.tenant import TenantError, bind_tenant_context, tenant_from_env
from agent_gateway.services.maintenance.protocol import maintenance_contract
from agent_gateway.services.maintenance.registry import register_defaults
from agent_gateway.services.maintenance.runner import run_maintenance
from agent_gateway.services.maintenance.state import read_state, state_path

logger = setup_logging("maintenance")


def _migrate_rules(
    source: Path, target: Path, wiki_root: Path, *, context: Any, trace_id: str
) -> dict[str, Any]:
    from agent_gateway.core.platform import private_file
    from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki

    if not source.is_dir():
        return {"copied": 0, "already_migrated": True, "source_trash": ""}
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in sorted(source.glob("norms_*.md")):
        dest = target / f"{item.stem}.rules"
        raw = item.read_bytes()
        if not dest.is_file() or dest.read_bytes() != raw:
            dest.write_bytes(raw)
            private_file(dest)
        copied += 1
    cursor = ""
    pages = 0
    claims = 0
    for _ in range(100):
        compiled = compile_rules_to_wiki(
            target, wiki_root, context=context, cursor=cursor, trace_id=trace_id
        )
        pages = compiled.compiled_pages
        claims = compiled.claims
        if (
            not compiled.truncated
            or not compiled.next_cursor
            or compiled.next_cursor == cursor
        ):
            break
        cursor = compiled.next_cursor
    remaining = sorted(
        path.name
        for path in source.iterdir()
        if path.is_file() and not path.name.startswith("norms_")
    )
    result: dict[str, Any] = {
        "copied": copied,
        "compiled_pages": pages,
        "compiled_claims": claims,
        "source_trash": "",
        "remaining_files": remaining,
    }
    if remaining:
        return result
    trash = trash_dir() / "maintenance-rules-migration"
    trash.mkdir(parents=True, exist_ok=True)
    dest_dir = trash / f"{source.name}-{source.stat().st_mtime_ns}"
    if dest_dir.exists():
        dest_dir = dest_dir.with_name(f"{dest_dir.name}-{time.time_ns()}")
    source.rename(dest_dir)
    result["source_trash"] = str(dest_dir)
    return result


def maintenance_command(argv: list[str]) -> int:
    register_defaults()
    contract: dict[str, Any] = maintenance_contract()
    choices = sorted(contract["adapters"])
    parser = argparse.ArgumentParser(prog="agent-gateway maintenance")
    action = parser.add_subparsers(dest="action", required=True)
    for name in ("run", "dry-run", "step", "status", "rollback"):
        sub = action.add_parser(name)
        sub.add_argument("--adapter", required=True, choices=choices)
        if name in ("run", "dry-run", "step"):
            sub.add_argument("--cursor", default="")
            sub.add_argument("--phase", default="")
            sub.add_argument("--trace-id", default="")
            sub.add_argument("--idempotency-key", default="")
    migrate = action.add_parser("migrate-rules")
    migrate.add_argument("--from", dest="source", required=True)
    migrate.add_argument("--to", dest="target", required=True)
    migrate.add_argument("--wiki-root", default="")
    args = parser.parse_args(argv)
    try:
        context = tenant_from_env()
    except TenantError as exc:
        print(f"[agent-gateway] tenant_invalid: {exc}")
        return 2
    with bind_tenant_context(context):
        if args.action == "migrate-rules":
            try:
                result = _migrate_rules(
                    Path(args.source),
                    Path(args.target),
                    Path(args.wiki_root)
                    if args.wiki_root
                    else Path(args.target).parent,
                    context=context,
                    trace_id=new_trace_id(),
                )
            except (OSError, ValueError) as exc:
                print(
                    json.dumps(
                        {
                            "status": "failed",
                            "error_items": [
                                {"reason_code": "phase_failed", "error": str(exc)}
                            ],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 1
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.action == "status":
            state = read_state(args.adapter, context=context)
            print(json.dumps(state.to_dict(), ensure_ascii=False, indent=2))
            return 0
        if args.action == "rollback":
            path = state_path(args.adapter, context=context)
            dest = trash_dir() / "maintenance-rollback"
            dest.mkdir(parents=True, exist_ok=True)
            moved: list[Path] = []
            for source in ([path] if path.is_file() else []) + sorted(
                (path.parent / "snapshots").glob(f"{args.adapter}-*.json")
            ):
                target = dest / f"{args.adapter}-{source.name}"
                if target.exists():
                    target = target.with_name(
                        f"{target.stem}-{source.stat().st_mtime_ns}{target.suffix}"
                    )
                source.rename(target)
                moved.append(target)
            print(f"[agent-gateway] moved {len(moved)} state files to {dest}")
            return 0
        params: dict[str, Any] = {}
        if args.idempotency_key:
            params["idempotency_key"] = args.idempotency_key
        try:
            report = run_maintenance(
                args.adapter,
                context=context,
                dry_run=args.action == "dry-run",
                cursor=args.cursor,
                phase=args.phase if args.action == "step" else "",
                trace_id=getattr(args, "trace_id", ""),
                params=params,
            )
        except PlatformLockBusy as exc:
            print(
                json.dumps(
                    {
                        "adapter": args.adapter,
                        "status": "failed",
                        "error_items": [
                            {"phase": "", "reason_code": "lock_busy", "error": str(exc)}
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if not report.error_items else 1
