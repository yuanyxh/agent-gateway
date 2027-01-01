"""Dreaming phases: collect, score, promote and document."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_gateway.core.platform import private_file
from agent_gateway.services.memory import store
from agent_gateway.services.storage.wiki_tools import wiki_dir

BATCH_SIZE = 20
STATE_NAME = ".dream-state.json"


def _wiki_root(context: Any = None) -> Path:
    return Path(wiki_dir(context))


def _state_path(context: Any = None) -> Path:
    return _wiki_root(context) / "memory" / STATE_NAME


def _read_state(context: Any = None) -> dict[str, Any]:
    path = _state_path(context)
    if not path.is_file():
        return {
            "cursor": "",
            "collected": [],
            "scored": [],
            "promoted": [],
            "pending": [],
            "pending_promoted": [],
        }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {
            "cursor": "",
            "collected": [],
            "scored": [],
            "promoted": [],
            "pending": [],
            "pending_promoted": [],
        }


def _write_state(state: dict[str, Any], *, dry_run: bool, context: Any = None) -> None:
    if dry_run:
        return
    path = _state_path(context)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.touch()
    private_file(tmp)
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def _append_note(path: Path, text: str, *, dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    if text in old:
        return
    path.write_text(
        (old.rstrip() + "\n\n" + text + "\n").lstrip("\n"), encoding="utf-8"
    )


def phase_dream_collect(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    state = _read_state(context)
    cursor = str(params.get("cursor") or state.get("cursor") or "")
    from agent_gateway.core.scope import current_scope_filter, legacy_unscoped_visible

    db_path = str(params.get("db_path") or store.graph_db_path())
    if not Path(db_path).is_file():
        rows: list[Any] = []
    else:
        where = "status='active' AND node_id > ?"
        args: list[Any] = [cursor]
        filt = current_scope_filter()
        if filt is not None:
            allowed = list(filt.readable_scope_ids)
            marks = ",".join("?" for _ in allowed)
            cond = f"(owner_scope_id IN ({marks}) OR visibility_scope_id IN ({marks}))"
            args.extend([*allowed, *allowed])
            if legacy_unscoped_visible():
                cond += (
                    " OR ((owner_scope_id IS NULL OR owner_scope_id='') "
                    "AND (visibility_scope_id IS NULL OR visibility_scope_id=''))"
                )
            where += f" AND ({cond})"
        sql = (
            "SELECT node_id, substr(coalesce(title, ''), 1, 240) AS text "
            f"FROM memory_nodes WHERE {where} ORDER BY node_id LIMIT ?"
        )
        with store.connect(db_path, readonly=True) as connection:
            rows = connection.execute(sql, (*args, BATCH_SIZE)).fetchall()
    items = [{"id": str(row[0]), "text": str(row[1] or "")} for row in rows]
    state["pending"] = items
    state["pending_promoted"] = []
    state["scored"] = []
    _write_state(state, dry_run=dry_run, context=context)
    return {
        "collected": len(items),
        "next_cursor": items[-1]["id"] if items else cursor,
    }


def phase_dream_score(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    state = _read_state(context)
    scored = []
    for item in state.get("pending") or []:
        text = str(item.get("text") or "")
        score = min(1.0, len(text) / 240.0)
        scored.append({**item, "score": round(score, 4)})
    scored.sort(key=lambda row: -row["score"])
    state["scored"] = scored[:BATCH_SIZE]
    _write_state(state, dry_run=dry_run, context=context)
    return {"scored": len(state["scored"])}


def phase_dream_promote(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    state = _read_state(context)
    promoted = list(state.get("promoted") or [])
    added = 0
    for item in state.get("scored") or []:
        if item["id"] in promoted or not item.get("text"):
            continue
        promoted.append(item["id"])
        added += 1
    state["pending_promoted"] = promoted
    _write_state(state, dry_run=dry_run, context=context)
    return {"promoted": 0 if dry_run else added, "found": added}


def phase_dream_document(
    params: dict[str, Any], *, dry_run: bool, context: Any
) -> dict[str, Any]:
    state = _read_state(context)
    root = _wiki_root(context)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    promoted = set(state.get("pending_promoted") or [])
    lines = [
        f"- {item['text']}"
        for item in state.get("scored") or []
        if item["id"] in promoted
    ]
    if lines:
        _append_note(root / "memory" / f"{today}.md", "\n".join(lines), dry_run=dry_run)
        _append_note(root / "MEMORY.md", "\n".join(lines[:5]), dry_run=dry_run)
        _append_note(
            root / "DREAMS.md", f"## {today}\n" + "\n".join(lines[:5]), dry_run=dry_run
        )
    if not dry_run:
        pending = list(state.get("pending") or [])
        state["promoted"] = list(promoted)
        state["collected"] = pending
        if pending:
            state["cursor"] = pending[-1]["id"]
        state["pending"] = []
        state["pending_promoted"] = []
        state["scored"] = []
        _write_state(state, dry_run=False, context=context)
    return {"documented": 0 if dry_run else len(lines)}
