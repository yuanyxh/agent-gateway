"""Anchor summary LLM generation with incremental section merging."""

from __future__ import annotations

import json
import time
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import anchors, anchor_summary_store, store

from agent_gateway.services.memory.anchor_summary_store import (
    SUMMARY_PROMPT_BUDGET,
    _log_refresh,
)


def _chunk_items(
    items: list[dict[str, Any]], subject: str, budget: int = SUMMARY_PROMPT_BUDGET
) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for item in items:
        item_size = len(anchor_summary_store._snapshot_line(item, subject)) + 1
        if current and size + item_size > budget:
            chunks.append(current)
            current = []
            size = 0
        current.append(item)
        size += item_size
    if current:
        chunks.append(current)
    return chunks


def generate_summary(
    anchor_id: str,
    *,
    force: bool = False,
    trigger: str = "access",
    db_path: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    lang = prompt_loader.current_lang()
    if scope_id is None:
        try:
            with store.connect(db_path) as connection:
                row = connection.execute(
                    "SELECT scope_id FROM anchors WHERE entity_id=? "
                    "ORDER BY CASE WHEN scope_id!='' THEN 0 ELSE 1 END, scope_id LIMIT 1",
                    (anchor_id,),
                ).fetchone()
            if row is not None and str(row[0] or ""):
                scope_id = str(row[0])
        except Exception:  # noqa: BLE001 - scope inference is best-effort
            scope_id = None
    profile = anchors.anchor_profile(
        anchor_id, max_related=0, db_path=db_path, scope_id=scope_id
    )
    if profile is None:
        _log_refresh(anchor_id, lang, trigger, "skipped", error_code="anchor_not_found")
        return {"ok": False, "error_code": "anchor_not_found"}
    name = str(profile.get("name") or anchor_id)
    facts = [
        fact
        for fact in profile.get("facts") or []
        if int(fact.get("evidence_count") or 0) > 0
    ]
    current_snapshot = anchor_summary_store.facts_snapshot(facts)
    current_hash = anchor_summary_store.facts_hash(current_snapshot)
    model = llm_client.model_identity()
    prompt_sha = anchor_summary_store._prompt_sha256()
    existing = anchor_summary_store._load_row(
        anchor_id, lang, db_path, scope_id=scope_id
    )
    now = anchor_summary_store._utc_now()
    if not force and existing is not None:
        if anchor_summary_store._in_backoff(existing, now):
            _log_refresh(
                anchor_id,
                lang,
                trigger,
                "skipped",
                facts_total=len(facts),
                error_code="backoff",
            )
            return {"ok": True, "skipped": "backoff", "mode": "none"}
        if (
            existing["status"] == "ok"
            and existing["content"]
            and existing["facts_hash"] == current_hash
            and existing["model"] == model
            and existing["prompt_sha256"] == prompt_sha
        ):
            _log_refresh(
                anchor_id,
                lang,
                trigger,
                "skipped",
                facts_total=len(facts),
                error_code="fresh",
            )
            return {"ok": True, "skipped": "fresh", "mode": "none"}
    if not facts:
        anchor_summary_store._write_success(
            anchor_id,
            lang,
            [],
            current_snapshot,
            current_hash,
            model,
            prompt_sha,
            0,
            db_path,
            scope_id=scope_id,
        )
        _log_refresh(
            anchor_id,
            lang,
            trigger,
            "ok",
            mode="full",
            latency_ms=(time.monotonic() - started) * 1000.0,
        )
        return {"ok": True, "mode": "full", "chunks": 0, "llm_calls": 0}
    mode = "full"
    base_sections: list[dict[str, Any]] = []
    delta_items = current_snapshot
    existing_ids: set[int] = set()
    changed_ids: set[int] = set()
    removed_ids: set[int] = set()
    delta_added = len(current_snapshot)
    delta_changed = 0
    delta_removed = 0
    if (
        not force
        and existing is not None
        and existing["status"] == "ok"
        and existing["content"]
        and existing["model"] == model
        and existing["prompt_sha256"] == prompt_sha
    ):
        old_sections = anchor_summary_store._parse_stored_sections(existing["content"])
        old_snapshot = anchor_summary_store._parse_stored_snapshot(
            existing["facts_snapshot"]
        )
        if old_sections is not None and old_snapshot is not None:
            delta = anchor_summary_store.delta_snapshot(old_snapshot, current_snapshot)
            removed_ids = set(int(item) for item in delta["removed_ids"])
            base_sections = anchor_summary_store.prune_sections(
                old_sections, removed_ids
            )
            delta_items = [*delta["added"], *delta["changed"]]
            delta_added = len(delta["added"])
            delta_changed = len(delta["changed"])
            delta_removed = len(removed_ids)
            existing_ids = {
                int(edge_id)
                for point in anchor_summary_store._flatten_sections(base_sections)
                for edge_id in point["edge_ids"]
            }
            changed_ids = {int(item["edge_id"]) for item in delta["changed"]}
            mode = "incremental"
            if not delta_items:
                anchor_summary_store._write_success(
                    anchor_id,
                    lang,
                    base_sections,
                    current_snapshot,
                    current_hash,
                    model,
                    prompt_sha,
                    len(facts),
                    db_path,
                    scope_id=scope_id,
                )
                _log_refresh(
                    anchor_id,
                    lang,
                    trigger,
                    "ok",
                    mode=mode,
                    facts_total=len(facts),
                    delta_added=0,
                    delta_changed=0,
                    delta_removed=delta_removed,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                )
                return {"ok": True, "mode": mode, "chunks": 0, "llm_calls": 0}
    if not llm_client.is_configured():
        _log_refresh(
            anchor_id,
            lang,
            trigger,
            "skipped",
            facts_total=len(facts),
            error_code="llm_unconfigured",
        )
        return {"ok": False, "error_code": "llm_unconfigured"}
    chunks = _chunk_items(delta_items, name)
    working = base_sections
    llm_calls = 0
    for chunk in chunks:
        existing_json = (
            json.dumps(
                {"sections": working},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if mode == "incremental"
            else ""
        )
        removed_text = (
            ",".join(str(item) for item in sorted(removed_ids))
            if mode == "incremental"
            else ""
        )
        rendered = prompt_loader.prompt(
            "anchor_summary",
            anchor_name=name,
            existing_summary=existing_json,
            facts_text=anchor_summary_store._items_text(chunk, name),
            removed_edge_ids=removed_text,
        )
        raw = llm_client.chat(
            rendered,
            temperature=0.0,
            disable_thinking=True,
            label="Anchor summary failed",
        )
        llm_calls += 1
        error_code = ""
        chunk_ids = {int(item["edge_id"]) for item in chunk}
        chunk_allowed = (
            (existing_ids | chunk_ids) if mode == "incremental" else chunk_ids
        )
        if raw is None:
            error_code = "llm_call_failed"
        else:
            parsed = anchor_summary_store.parse_summary_sections(
                raw, chunk_allowed, required_any_of=chunk_ids
            )
            if not parsed:
                error_code = "invalid_response"
        if error_code:
            attempts = anchor_summary_store._record_failure(
                anchor_id, lang, existing, error_code, db_path, scope_id=scope_id
            )
            _log_refresh(
                anchor_id,
                lang,
                trigger,
                "failed",
                mode=mode,
                facts_total=len(facts),
                delta_added=delta_added,
                delta_changed=delta_changed,
                delta_removed=delta_removed,
                chunks=len(chunks),
                llm_calls=llm_calls,
                latency_ms=(time.monotonic() - started) * 1000.0,
                error_code=error_code,
            )
            return {
                "ok": False,
                "error_code": error_code,
                "attempts": attempts,
                "mode": mode,
            }
        if parsed is None:
            return {"ok": False, "error_code": "invalid_response"}
        working_ids = {
            int(edge_id)
            for point in anchor_summary_store._flatten_sections(working)
            for edge_id in point["edge_ids"]
        }
        working = anchor_summary_store.merge_incremental(
            working,
            parsed,
            chunk_allowed | working_ids,
            changed_ids=changed_ids,
        )
        if mode == "incremental":
            existing_ids |= {
                int(edge_id)
                for point in anchor_summary_store._flatten_sections(parsed)
                for edge_id in point["edge_ids"]
            }
    anchor_summary_store._write_success(
        anchor_id,
        lang,
        working,
        current_snapshot,
        current_hash,
        model,
        prompt_sha,
        len(facts),
        db_path,
        scope_id=scope_id,
    )
    latency_ms = (time.monotonic() - started) * 1000.0
    _log_refresh(
        anchor_id,
        lang,
        trigger,
        "ok",
        mode=mode,
        facts_total=len(facts),
        delta_added=delta_added,
        delta_changed=delta_changed,
        delta_removed=delta_removed,
        chunks=len(chunks),
        llm_calls=llm_calls,
        latency_ms=latency_ms,
    )
    return {
        "ok": True,
        "mode": mode,
        "chunks": len(chunks),
        "llm_calls": llm_calls,
        "delta_added": delta_added,
        "delta_changed": delta_changed,
        "delta_removed": delta_removed,
        "latency_ms": round(latency_ms, 1),
    }
