#!/usr/bin/env python3
"""Memory-summary pipeline entry point.

Triggered by the Utility TaskScheduler. Modules: constants, runtime, storage,
memory, quality, aggregate, textutil, refine, writer. This file keeps only main().
"""

import json
import sys
from datetime import date, datetime
from typing import Any

from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.core.memory_lifecycle import STATUS_ACTIVE
from agent_gateway.services.summarize.summary_llm import write_error_log
from agent_gateway.services.summarize import summary_llm as sum_llm
from agent_gateway.services.summarize.summary_rules import _run_phase3
from agent_gateway.services.summarize.summary_stats import _print_report_v2

from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize.runtime import (
    _acquire_single_instance,
    _mark_run_success,
    _throttle_ai_run,
)
from agent_gateway.services.summarize.memory import (
    _filter_by_tags,
    _filter_processed,
    _mark_processed,
    fetch_memories,
)
from agent_gateway.services.summarize.quality import _filter_memory_quality
from agent_gateway.services.summarize.storage import (
    git_commit,
    pending_cold_sync_blocks,
    retry_pending_cold_syncs,
    scan_notes_structure,
    warn_dead_letters,
)
from agent_gateway.services.summarize.aggregate import _run_aggregate_v2
from agent_gateway.services.summarize.refine import _run_refine
from agent_gateway.services.summarize.writer import _collect_tags, _write_articles_v2


logger = _log_setup("summarize")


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
        skip_keys = (
            "dup_skip",
            "too_short",
            "too_low_quality",
            "kw_empty",
            "kw_dead_letter",
        )
        completed = int(refine_stats.get("ok") or 0) + sum(
            int(refine_stats.get(key) or 0) for key in skip_keys
        )
    failed = int(refine_stats.get("failed_groups") or 0)
    return not failed and completed >= total and len(writes) <= total


def main() -> None:
    from agent_gateway.core.tenant import (
        TenantError,
        bind_tenant_context,
        tenant_from_env,
    )

    try:
        context = tenant_from_env()
    except TenantError as exc:
        logger.error(
            json.dumps(
                {
                    "msg": "startup_failed",
                    "error_code": "tenant_invalid",
                    "error": str(exc),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(2)
    with bind_tenant_context(context):
        _run_main()


def _run_main() -> None:
    if not _acquire_single_instance():
        print("⚠️ A summarize instance is already running, skipping this run")
        return

    if not sum_llm.is_llm_configured():
        write_error_log("LLM model not configured (ai.model)", code="CONFIG")
        print("❌ LLM model not configured (ai.model)")
        return

    if not _throttle_ai_run():
        return

    today = date.today()
    today_str = today.isoformat()
    sum_constants.extracts_dir().mkdir(parents=True, exist_ok=True)
    try:
        retry_stats = retry_pending_cold_syncs()
        if retry_stats.get("retried"):
            logger.info(f"cold sync retry: {retry_stats}")
    except Exception as e:  # noqa: BLE001 - retry must not block summarize
        logger.warning(f"cold sync retry failed: {e}")
    try:
        warn_dead_letters("run")
    except Exception as e:  # noqa: BLE001 - dead-letter reporting must not block summarize
        logger.warning(f"dead letter report failed: {e}")

    logger.info("Fetching memories from the configured lookback window via REST API...")
    fetched = fetch_memories(today)
    if fetched is None:
        print("❌ Failed to fetch memories")
        return
    recent_memories: list[dict[str, Any]]
    fetch_meta: dict[str, Any]
    if isinstance(fetched, list):
        recent_memories = fetched
        fetch_meta = {}
    else:
        recent_memories = fetched.get("results", []) or []
        fetch_meta = fetched
    if fetch_meta.get("truncated") or fetch_meta.get("remaining"):
        logger.warning(
            "memory fetch incomplete: truncated=%s remaining=%s next_cursor=%s",
            fetch_meta.get("truncated"),
            fetch_meta.get("remaining"),
            fetch_meta.get("next_cursor"),
        )
    if not recent_memories:
        print("No new memories in the lookback window, skipping summary")
        return

    # Input filtering: skip processed + excluded tags + quality gate (better none than a bad one); collect only the ids of passing memories
    skipped_processed = len(recent_memories)
    recent_memories = _filter_processed(recent_memories)
    skipped_processed -= len(recent_memories)
    skipped_tags = len(recent_memories)
    recent_memories = _filter_by_tags(recent_memories)
    skipped_tags -= len(recent_memories)
    skipped_quality = len(recent_memories)
    recent_memories = _filter_memory_quality(recent_memories)
    skipped_quality -= len(recent_memories)
    if skipped_processed or skipped_tags or skipped_quality:
        logger.info(
            f"input filtering: processed skipped {skipped_processed}, tag filter skipped {skipped_tags}, low-quality dropped {skipped_quality}, "
            f"{len(recent_memories)} remaining"
        )
    consumed_ids = [m["id"] for m in recent_memories if m.get("id")]
    if not recent_memories:
        print(
            "No processable new memories (all processed or failing quality), skipping summary"
        )
        return

    logger.info("Scanning notes directory structure...")
    dir_tree = scan_notes_structure(sum_constants.notes_dir_path())

    # Phase 1: memory aggregation (classify / merge / dedupe / timeline, recursive convergence)
    logger.info(f"Aggregating {len(recent_memories)} memories into groups...")
    groups, agg_rounds = _run_aggregate_v2(recent_memories)
    if groups is None:
        print("⚠️ Memory aggregation failed, skipping this summary")
        return
    if not groups:
        return

    # Phase 2: per group "keywords -> search Extracts -> decide merge/new -> think enable generate"
    logger.info(
        f"Phase 2: Refining {len(groups)} groups (keyword → search → merge/new)..."
    )
    writes, refine_stats = _run_refine(groups, dir_tree)
    try:
        _stats_dump = dict(refine_stats)
        if isinstance(_stats_dump.get("hit_files"), set):
            _stats_dump["hit_files"] = sorted(_stats_dump["hit_files"])
        print("REFINE_STATS=" + json.dumps(_stats_dump, ensure_ascii=False))
    except Exception:
        pass
    all_written = _all_groups_written(writes, refine_stats, require_written=False)
    if not writes and not all_written:
        print(
            "All article generation failed or content was too short, skipping summary"
        )
        return

    all_tags = _collect_tags(recent_memories)
    updated_files = _write_articles_v2(
        writes,
        today_str,
        all_tags,
        source_memory_ids=consumed_ids,
        source_status=STATUS_ACTIVE,
    )

    # Mark processed only when every group has an explicit outcome: written or a
    # legitimate covered skip (no_increment/dup_skip). Any generation/write
    # failure leaves the batch unprocessed for retry.
    written_items = [item for item in writes if item.get("written")]
    all_written = _all_groups_written(writes, refine_stats)
    cold_blocked = pending_cold_sync_blocks(consumed_ids)
    if consumed_ids and all_written and not cold_blocked:
        _mark_processed(consumed_ids)
    elif consumed_ids:
        logger.warning(
            "partial summary success: wrote %s/%s groups, completed %s/%s, cold_pending=%s, leaving %s memories unprocessed",
            len(written_items),
            len(writes),
            refine_stats.get("completed", refine_stats.get("ok", 0)),
            refine_stats.get("groups_total", 0),
            cold_blocked,
            len(consumed_ids),
        )

    # Phase 3: rules extraction (rule/convention memories -> MCP/Rules/*.md)
    phase3 = _run_phase3(groups, today_str)
    rules_updates = phase3.get("updated", "")
    if rules_updates:
        git_commit(t("mcp.summary.commit_rules", files=rules_updates), stage="rules")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    overview = t(
        "mcp.summary.commit_overview",
        time=now_str,
        facts=len(recent_memories),
        files=len(updated_files),
    )
    git_commit(overview, stage="after write")

    _mark_run_success()

    _print_report_v2(
        today_str,
        len(recent_memories),
        updated_files,
        rules_updates,
        refine_stats,
        agg_rounds,
        skipped_processed,
        skipped_quality,
    )


if __name__ == "__main__":
    main()
