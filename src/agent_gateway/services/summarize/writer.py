"""Writing refined facts into note files."""

import re
from pathlib import Path
from typing import Any

from agent_gateway.core.l10n import t
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.services.summarize.summary_llm import (
    write_error_log,
)

from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize.storage import (
    _normalize_slug,
    record_cold_sync_pending,
    resolve_target_file,
    write_to_cold_layer,
)
from agent_gateway.services.summarize.textutil import _max_segment_similarity


logger = _log_setup("summarize")


def _collect_tags(memories: list[dict[str, Any]]) -> list[str]:
    return list(
        set(t for m in memories for t in (m.get("metadata") or {}).get("tags", []))
    )


def _strip_leading_h1(content: str) -> str:
    """Strip a leading # heading from the body, so it does not duplicate the file title written by the script."""
    lines = content.splitlines()
    while lines and re.match(r"^#\s+\S", lines[0]):
        lines.pop(0)
    return "\n".join(lines).strip()


def _extract_root() -> Path:
    return sum_constants.extracts_dir().resolve()


def _inside_extracts(path: Path) -> Path:
    resolved = path.resolve()
    root = _extract_root()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path outside extracts directory: {path}") from exc
    if resolved == root:
        raise ValueError(f"path must point inside extracts directory: {path}")
    return resolved


def _prepare_extract_dir(target_dir: Path) -> None:
    _inside_extracts(target_dir / ".parent_check")
    target_dir.mkdir(parents=True, exist_ok=True)
    _inside_extracts(target_dir / ".parent_check")


def _merge_into_file(
    filepath: Path,
    title: str,
    content: str,
    today_str: str,
    is_append: bool,
    supersedes: bool = False,
) -> bool:
    """Write the file. Creates it when new; on append, merges by H1 section: a same-named
    H1 section is replaced (deduplicated), otherwise a new section is added at the end
    (history preserved). Returns whether the write succeeded."""
    _inside_extracts(filepath)
    content = _strip_leading_h1(content)
    supplement = t("mcp.summary.supplement_header", date=today_str)
    block = f"# {title}\n\n{supplement}\n\n{content}\n"
    if not is_append:
        with filepath.open("x", encoding="utf-8") as handle:
            handle.write(
                f"# {title}\n\n{t('mcp.summary.auto_summary_header', date=today_str)}\n\n{content}\n"
            )
        return True

    old = filepath.read_text(encoding="utf-8")
    target_slug = _normalize_slug(title)
    segments = re.split(r"(?m)^(?=#\s)", old)
    replaced = False
    out = []
    for seg in segments:
        head = seg.splitlines()[0] if seg.strip() else ""
        seg_slug = _normalize_slug(re.sub(r"^#\s+", "", head))
        if seg_slug and seg_slug == target_slug:
            # Same-named H1 section: keep the old content, append the new content as a
            # sub-section (prevents overwriting history). content has had its leading H1
            # stripped by _strip_leading_h1, so the added section needs # {title} to avoid a title-less block.
            old = seg.rstrip()
            if supersedes:
                # Correction type: mark the old section as deprecated at its end, to avoid old and new conclusions coexisting and contradicting each other
                old += "\n\n" + t("mcp.summary.deprecated_note")
            out.append(
                old
                + "\n\n---\n\n# "
                + title
                + "\n\n"
                + supplement
                + "\n\n"
                + content
                + "\n"
            )
            replaced = True
        else:
            out.append(seg)
    merged = "".join(out) if replaced else old.rstrip() + "\n\n---\n\n" + block
    filepath.write_text(merged.rstrip() + "\n", encoding="utf-8")
    return True


def _sanitize_new_dir(dir_name: str) -> str:
    """Return one safe directory name; reject separators, dot segments and traversal."""
    raw = str(dir_name or "").strip()
    if (
        not raw
        or "/" in raw
        or "\\" in raw
        or "\x00" in raw
        or raw in (".", "..")
        or raw in sum_constants.summary_exclude_dirs()
    ):
        if raw:
            logger.warning(f"unsafe new directory {dir_name!r}, using extracts root")
        return ""
    parts = Path(raw).parts
    if len(parts) != 1 or parts[0] != raw:
        logger.warning(f"unsafe new directory {dir_name!r}, using extracts root")
        return ""
    return raw


def _write_articles_v2(
    results: list[dict[str, Any]],
    today_str: str,
    all_tags: list[str],
    source_memory_ids: list[str] | None = None,
) -> dict[str, str]:
    """Phase 2 write: merge/fallback_merge write directly to the judged target; new goes
    through resolve_target_file's fallback to prevent collisions.
    Write exceptions are caught per item with try/except and logged as WRITE errors,
    without interrupting the remaining writes.
    Batch-write blind-spot fix: _run_refine's dup_skip reads the file "before batch
    write", so it cannot see earlier pending writes in the same run (same target, merge
    then fallback_merge); the write layer re-checks against the on-disk content before persisting."""
    updated: dict[str, str] = {}
    for item in results:
        try:
            if item["action"] in ("merge", "fallback_merge"):
                filepath = sum_constants.extracts_dir() / item["target"]
                _inside_extracts(filepath)
                _prepare_extract_dir(filepath.parent)
                is_append = True
                # Batch-write blind-spot fix (a): when the same run already wrote this file
                # earlier, re-read the current on-disk content for a similarity re-check,
                # catching fallback_merge re-appending something highly similar to an earlier
                # section (measured sim 0.919).
                if str(filepath) in updated:
                    cur_text = filepath.read_text(encoding="utf-8")
                    sim = _max_segment_similarity(item.get("content", ""), cur_text)
                    if sim > sum_constants.summary_dup_sim_threshold():
                        logger.warning(
                            f"batch-write re-check: {item['target']} similarity {sim:.2f} to an"
                            f" earlier write in the same run too high, skipping"
                        )
                        continue
            else:
                dir_name = _sanitize_new_dir(item["dir"])
                target_dir = (
                    sum_constants.extracts_dir() / dir_name
                    if dir_name
                    else sum_constants.extracts_dir()
                )
                _prepare_extract_dir(target_dir)
                filepath, is_append = resolve_target_file(target_dir, item["title"])
                _inside_extracts(filepath)
            ok = _merge_into_file(
                filepath,
                item["title"],
                item["content"],
                today_str,
                is_append,
                supersedes=bool(item.get("supersedes", False)),
            )
            if not ok:
                continue
            # Lightweight QC: warn on abnormal file size (does not block)
            try:
                size = filepath.stat().st_size
                if size > 500_000:
                    logger.warning(f"QC: {filepath} abnormal size ({size // 1024}KB)")
            except OSError:
                pass
            updated[str(filepath)] = "append" if is_append else "new"
            item["written"] = True
            item["cold_synced"] = False
            try:
                cold_ok = write_to_cold_layer(
                    content=item["content"],
                    source_file=str(filepath),
                    category=filepath.parent.name or "Extracts",
                    tags=all_tags,
                    confidence=1.0,
                    source_memory_ids=source_memory_ids,
                )
            except Exception as e:
                write_error_log(f"cold sync failed {filepath}: {e}", code="COLD_SYNC")
                cold_ok = False
            item["cold_synced"] = bool(cold_ok)
            if not cold_ok:
                record_cold_sync_pending(
                    item["content"],
                    str(filepath),
                    filepath.parent.name or "Extracts",
                    tags=all_tags,
                    confidence=1.0,
                    source_memory_ids=source_memory_ids,
                )
        except Exception as e:
            write_error_log(
                f"write failed {item.get('topic', '')!r}: {e}", code="WRITE"
            )
            continue
    return updated
