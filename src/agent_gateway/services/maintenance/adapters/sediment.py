"""Sediment phases: rules extraction and memory-to-wiki articles."""

from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path
from typing import Any

from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.memory_lifecycle import STATUS_ACTIVE
from agent_gateway.core.platform import private_file, trash_dir
from agent_gateway.services.maintenance.state import state_path
from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
from agent_gateway.services.storage.wiki_tools import wiki_dir
from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize import summary_llm as sum_llm
from agent_gateway.services.summarize.aggregate import _run_aggregate_v2
from agent_gateway.services.summarize.memory import (
    _filter_by_tags,
    _filter_processed,
    _mark_processed,
    fetch_memories,
)
from agent_gateway.services.summarize.quality import _filter_memory_quality
from agent_gateway.services.summarize.refine import _run_refine
from agent_gateway.services.summarize.storage import (
    git_commit,
    pending_cold_sync_blocks,
    retry_pending_cold_syncs,
    scan_notes_structure,
    warn_dead_letters,
)
from agent_gateway.services.summarize.summary_rules import _run_phase3
from agent_gateway.services.summarize.writer import _collect_tags, _write_articles_v2

logger = setup_logging("maintenance")


def _all_groups_written(
    writes: list[dict[str, Any]],
    refine_stats: dict[str, Any],
    *,
    require_written: bool = True,
) -> bool:
    if require_written:
        written = [
            item
            for item in writes
            if item.get("written") and item.get("cold_synced", True) is not False
        ]
        if len(written) != len(writes):
            return False
    total = refine_stats.get("groups_total")
    if total is None or total <= 0:
        return False
    completed = refine_stats.get("completed")
    if completed is None:
        completed = int(refine_stats.get("ok") or 0) + sum(
            int(refine_stats.get(key) or 0)
            for key in (
                "dup_skip",
                "too_short",
                "too_low_quality",
                "kw_empty",
                "kw_dead_letter",
            )
        )
    failed = int(refine_stats.get("failed_groups") or 0)
    return not failed and completed >= total and len(writes) <= total


def _fetch_filtered(today: date) -> list[dict[str, Any]]:
    fetched = fetch_memories(today)
    if fetched is None:
        return []
    memories = fetched.get("results", []) if isinstance(fetched, dict) else fetched
    memories = _filter_processed(list(memories or []))
    memories = _filter_by_tags(memories)
    return _filter_memory_quality(memories)


def _groups_cache_path(context: Any = None) -> Path:
    return state_path("wiki", context).parent / "wiki-groups.json"


def _cache_groups(groups: list[dict[str, Any]], today_str: str, context: Any) -> None:
    path = _groups_cache_path(context)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.touch()
    private_file(tmp)
    tmp.write_text(
        json.dumps({"date": today_str, "groups": groups}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _read_cached_groups(today_str: str, context: Any) -> list[dict[str, Any]]:
    path = _groups_cache_path(context)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict) or payload.get("date") != today_str:
        return []
    return list(payload.get("groups") or [])


def _consume_cached_groups(today_str: str, context: Any) -> None:
    path = _groups_cache_path(context)
    if not _read_cached_groups(today_str, context):
        return
    dest = trash_dir() / "maintenance-groups-cache"
    dest.mkdir(parents=True, exist_ok=True)
    path.rename(dest / f"{path.name}.{path.stat().st_mtime_ns}")


def _groups(
    today: date, params: dict[str, Any], context: Any = None
) -> list[dict[str, Any]]:
    if params.get("groups") is not None:
        return list(params["groups"])
    cached = _read_cached_groups(today.isoformat(), context)
    if cached:
        return cached
    memories = _fetch_filtered(today)
    if not memories:
        return []
    groups, _ = _run_aggregate_v2(memories)
    return list(groups or [])


def phase_wiki_write(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}
    if not sum_llm.is_llm_configured():
        return {"skipped": "llm_not_configured"}
    today = date.today()
    today_str = today.isoformat()
    sum_constants.extracts_dir().mkdir(parents=True, exist_ok=True)
    try:
        retry_pending_cold_syncs()
        warn_dead_letters("run")
    except Exception as exc:  # noqa: BLE001 - reporting must not block sediment
        logger.warning("pre-run maintenance failed: %s", exc)
    memories = _fetch_filtered(today)
    if not memories:
        return {"skipped": "no_memories"}
    dir_tree = scan_notes_structure(sum_constants.notes_dir_path())
    groups, agg_rounds = _run_aggregate_v2(memories)
    if not groups:
        return {"skipped": "no_groups"}
    _cache_groups(groups, today_str, context)
    writes, refine_stats = _run_refine(groups, dir_tree)
    print("REFINE_STATS=" + json.dumps(refine_stats, ensure_ascii=False, default=str))
    if not writes and not _all_groups_written(writes, refine_stats):
        return {"skipped": "refine_failed"}
    consumed_ids = [m["id"] for m in memories if m.get("id")]
    updated_files = _write_articles_v2(
        writes,
        today_str,
        _collect_tags(memories),
        source_memory_ids=consumed_ids,
        source_status=STATUS_ACTIVE,
    )
    if (
        consumed_ids
        and _all_groups_written(writes, refine_stats)
        and not pending_cold_sync_blocks(consumed_ids)
    ):
        _mark_processed(consumed_ids)
    git_commit(
        t(
            "mcp.summary.commit_overview",
            time=today_str,
            facts=len(memories),
            files=len(updated_files),
        ),
        stage="after write",
    )
    return {
        "facts": len(memories),
        "files": len(updated_files),
        "agg_rounds": agg_rounds,
        "groups": len(groups),
    }


def phase_rules_compile(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    if dry_run:
        return {"skipped": "dry_run"}
    if not sum_llm.is_llm_configured():
        return {"skipped": "llm_not_configured"}
    today = date.today()
    groups = _groups(today, params, context)
    if not groups:
        return {"skipped": "no_groups"}
    phase3 = _run_phase3(groups, today.isoformat(), context=context)
    rules_updates = phase3.get("updated", "")
    rules_root = Path(wiki_dir(context)) / "Rules"
    wiki_root = Path(wiki_dir(context))
    cursor = ""
    compiled_pages = 0
    compiled_claims = 0
    for _ in range(100):
        compiled = compile_rules_to_wiki(
            rules_root,
            wiki_root,
            context=context,
            cursor=cursor,
            trace_id=str(params.get("trace_id") or ""),
        )
        compiled_pages = compiled.compiled_pages
        compiled_claims = compiled.claims
        if (
            not compiled.truncated
            or not compiled.next_cursor
            or compiled.next_cursor == cursor
        ):
            break
        cursor = compiled.next_cursor
    if rules_updates or compiled_pages or compiled_claims:
        files = rules_updates or f"rules compiled: {compiled_pages} pages"
        git_commit(t("mcp.summary.commit_rules", files=files), stage="rules")
    _consume_cached_groups(today.isoformat(), context)
    return {
        "phase3": phase3,
        "compiled_pages": compiled_pages,
        "compiled_claims": compiled_claims,
        "reason_code": compiled.reason_code,
    }
