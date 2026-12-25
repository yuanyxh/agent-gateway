"""summarize phase 3 rules-extraction module.

Split out of summarize.py (2026-08-30, refactor phase 3): extraction, trimming, and
rendering of rule/convention memories -> MCP/Rules/*.md. Code was moved as-is, logic
unchanged.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_gateway.core import config, prompt_loader
from agent_gateway.llm import client as llm_client
from agent_gateway.core.l10n import all_templates, t
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.services.summarize import constants as sum_constants
from agent_gateway.services.summarize.summary_llm import (
    _llm_chat,
    _parse_json_any,
    write_error_log,
)
from agent_gateway.services.summarize import summary_llm as sum_llm
from agent_gateway.services.summarize.textutil import budget_text

# ---------------------------------------------------------------------------
# Configuration (same as summarize.py before the split)
# ---------------------------------------------------------------------------

RULES_MIN_CANDIDATES = 3  # Skip extraction when this cycle's valid rule/convention memories are fewer than this value
RULES_MAX_PER_FILE = (
    60  # Max entries per rules file; over the limit they are pruned by the LLM
)
RULES_LLM_TEMPERATURE = (
    0.2  # Extraction allows generalization, consistent with aggregation
)


def mcp_dir() -> Path:
    return sum_constants.notes_dir_path() / "MCP"


def skills_rules_dir() -> Path:
    return mcp_dir() / "Rules"


def rules_llm_timeout() -> float:
    return sum_llm.summary_llm_timeout()


@dataclass(frozen=True)
class RuleLevel:
    id: str
    label: str
    scope_type: str = ""
    order: int = 100
    source_scope: str = ""
    version: str = ""


_DEFAULT_LEVEL_SPECS = (
    ("global", "system"),
    ("tenant", "tenant"),
    ("department", "department"),
    ("project", "project"),
    ("user", "personal"),
)


def _label_for(level_id: str, explicit: str = "") -> str:
    if explicit:
        return explicit
    try:
        return t(f"mcp.rules.level.{level_id}")
    except Exception:  # noqa: BLE001 - custom levels have no catalog entry
        return level_id


def _configured_levels(context: Any = None) -> tuple[RuleLevel, ...]:
    raw = config.yaml_value("memory.scopes", [], context=context)
    if not isinstance(raw, list) or not raw:
        return ()
    levels: list[RuleLevel] = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            level_id = item.strip()
            if not level_id:
                continue
            levels.append(
                RuleLevel(
                    id=level_id,
                    label=_label_for(level_id),
                    scope_type=level_id,
                    order=index * 10,
                    source_scope="config",
                )
            )
            continue
        if not isinstance(item, dict):
            continue
        level_id = str(item.get("id") or item.get("name") or "").strip()
        if not level_id:
            continue
        label = str(item.get("label") or "").strip()
        label_key = str(item.get("label_key") or item.get("labelKey") or "").strip()
        if not label and label_key:
            try:
                label = t(label_key)
            except Exception:  # noqa: BLE001
                label = level_id
        levels.append(
            RuleLevel(
                id=level_id,
                label=_label_for(level_id, label),
                scope_type=str(item.get("scope_type") or item.get("type") or level_id),
                order=int(item.get("order", index * 10)),
                source_scope=str(
                    item.get("source_scope")
                    or item.get("scope_id")
                    or item.get("scope")
                    or ""
                ),
                version=str(item.get("version") or ""),
            )
        )
    return tuple(levels)


def _scope_table_levels(context: Any = None) -> tuple[RuleLevel, ...]:
    from agent_gateway.core import storage
    from agent_gateway.core.tenant import current_tenant_context

    ctx = context if context is not None else current_tenant_context()
    if ctx is None:
        return ()
    path = Path(ctx.root) / storage.MEMORY_GRAPH_DB
    if not path.is_file():
        return ()
    try:
        import sqlite3

        connection = sqlite3.connect(str(path))
        try:
            rows = connection.execute(
                "SELECT scope_id, scope_type, parent_scope_id, name, config_json, updated_at "
                "FROM scopes WHERE tenant_id=?",
                (ctx.tenant_id,),
            ).fetchall()
        finally:
            connection.close()
    except Exception:  # noqa: BLE001 - rules fall back to configured defaults
        return ()
    type_to_level = {
        "tenant_public": "global",
        "system": "global",
        "tenant": "tenant",
        "department": "department",
        "project": "project",
        "personal": "user",
    }
    ordered = sorted(
        rows,
        key=lambda row: (
            0
            if type_to_level.get(str(row[1] or ""), str(row[1] or "")) == "global"
            else 1,
            str(row[0]),
        ),
    )
    levels: list[RuleLevel] = []
    seen: set[str] = set()
    for scope_id, scope_type, _parent, name, raw_config, updated_at in ordered:
        kind = str(scope_type or "custom")
        level_id = type_to_level.get(kind, kind)
        if level_id in seen:
            continue
        seen.add(level_id)
        version = ""
        try:
            parsed = json.loads(raw_config or "{}")
            if isinstance(parsed, dict):
                version = str(parsed.get("version") or "")
        except (TypeError, ValueError):
            version = ""
        levels.append(
            RuleLevel(
                id=level_id,
                label=_label_for(level_id, str(name or "").strip()),
                scope_type=kind,
                order=len(levels) * 10,
                source_scope=str(scope_id),
                version=version or str(updated_at or ""),
            )
        )
    return tuple(levels)


def rule_levels(context: Any = None) -> tuple[RuleLevel, ...]:
    configured = _configured_levels(context)
    if configured:
        return tuple(sorted(configured, key=lambda item: item.order))
    derived = _scope_table_levels(context)
    if derived:
        return derived
    return tuple(
        RuleLevel(
            id=level_id,
            label=_label_for(level_id),
            scope_type=scope_type,
            order=index * 10,
            source_scope="default",
        )
        for index, (level_id, scope_type) in enumerate(_DEFAULT_LEVEL_SPECS)
    )


def list_rules_levels(context: Any = None) -> tuple[RuleLevel, ...]:
    return rule_levels(context)


def configured_rules_levels(context: Any = None) -> tuple[RuleLevel, ...]:
    return rule_levels(context)


def resolve_rules_levels(
    scope_filter: Any = None,
    context: Any = None,
) -> tuple[RuleLevel, ...]:
    from agent_gateway.core.scope import current_scope_filter

    filt = scope_filter if scope_filter is not None else current_scope_filter()
    levels = rule_levels(context)
    if filt is None:
        return levels
    resolved: list[RuleLevel] = []
    seen: set[str] = set()
    for level in levels:
        if level.source_scope and level.source_scope not in (
            "config",
            "default",
        ):
            if not (filt.contains(level.source_scope) or level.id == "global"):
                continue
        if level.id in seen:
            continue
        seen.add(level.id)
        resolved.append(level)
    return tuple(resolved)


RULES_LEVELS = tuple(item.id for item in rule_levels())

logger = setup_logging("summarize")


def _level_label(level: str) -> str:
    for item in rule_levels():
        if item.id == level:
            return item.label
    return _label_for(level)


def _field_prefixes(key: str) -> tuple[str, ...]:
    """Leading labels of a field template across all languages (`- 领域:` / `- Domain:`)."""
    prefixes = []
    for template in all_templates(key).values():
        prefix = template.split("{value}")[0].strip()
        if prefix:
            prefixes.append(prefix)
    return tuple(dict.fromkeys(prefixes))


_FIELD_PREFIXES = {
    field: _field_prefixes(f"mcp.rules.field_{field}")
    for field in ("domain", "norm", "source", "date", "keywords")
}


def _match_field(line: str) -> tuple[str, str] | None:
    """Match an entry line against any language's field label."""
    for field, prefixes in _FIELD_PREFIXES.items():
        for prefix in prefixes:
            if line.startswith(prefix + " "):
                return field, line[len(prefix) + 1 :].strip()
    return None


def _parse_rules_entries(text: str) -> list[dict[str, Any]]:
    """Parse the entry list from the body of a rules file."""
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in text.splitlines():
        if line.startswith("### "):
            if cur:
                entries.append(cur)
            cur = {
                "title": line[4:].strip(),
                "domain": "",
                "norm": "",
                "source": "",
                "source_scope": "",
                "version": "",
                "date": "",
                "keywords": [],
            }
        elif cur and (matched := _match_field(line)):
            field, value = matched
            if field == "keywords":
                cur["keywords"] = [
                    k.strip() for k in re.split(r"[、,，]", value) if k.strip()
                ]
            else:
                cur[field] = value
        elif cur and line.startswith("- Scope:"):
            cur["source_scope"] = line[len("- Scope:") :].strip()
        elif cur and line.startswith("- Version:"):
            cur["version"] = line[len("- Version:") :].strip()
    if cur:
        entries.append(cur)
    return entries


def _render_rules_file(level: str, entries: list[dict[str, Any]]) -> str:
    """Render the full content of a rules file (frontmatter + entry section).

    `description` tailors the trigger wording to the level for readers of the file:
    - global: broad trigger spanning multiple domains
    - project type: triggered when starting development on that type of project
    Keywords stay in the body entries as a scope note, not in `description`.
    """
    label = _level_label(level)
    if level == "global":
        description = t("mcp.rules.global_description", count=len(entries))
    else:
        description = t("mcp.rules.level_description", label=label, count=len(entries))
    lines = [
        "---",
        f"name: norms_{level}",
        f"description: {description}",
        "---",
        "",
        t("mcp.rules.file_title", label=label),
        "",
        t("mcp.rules.header_note", limit=RULES_MAX_PER_FILE),
        "",
        t("mcp.rules.section_entries"),
        "",
    ]
    for e in entries:
        lines.append(f"### {e['title']}")
        lines.append(t("mcp.rules.field_domain", value=e.get("domain", "")))
        lines.append(t("mcp.rules.field_norm", value=e.get("norm", "")))
        if e.get("source_scope"):
            lines.append(f"- Scope: {e['source_scope']}")
        if e.get("version"):
            lines.append(f"- Version: {e['version']}")
        if e.get("keywords"):
            lines.append(
                t(
                    "mcp.rules.field_keywords",
                    value=t("mcp.rules.keywords_separator").join(e["keywords"]),
                )
            )
        lines.append(t("mcp.rules.field_source", value=e.get("source", "")))
        lines.append(t("mcp.rules.field_date", value=e.get("date", "")))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _load_rules_entries(level: str) -> tuple[list[dict[str, Any]], Path]:
    """Read the existing entries of the given-level rules file; returns an empty list and the target path when the file does not exist."""
    path = skills_rules_dir() / f"norms_{level}.md"
    if not path.exists():
        return [], path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning(f"Failed to read rules file {path}: {e}")
        return [], path
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            text = parts[2]
    return _parse_rules_entries(text), path


def _trim_rules_entries(
    level: str, entries: list[dict[str, Any]], meta: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """When over capacity, let the LLM prune the least reusable entries.

    Fallback and hard-cap paths never drop entries silently: `meta` receives
    `truncated`, `remaining` and the reason/overflow titles so callers can
    surface that work remains.
    """
    if meta is None:
        meta = {}
    meta.setdefault("truncated", False)
    meta.setdefault("remaining", 0)
    if len(entries) <= RULES_MAX_PER_FILE:
        return entries
    separator = t("mcp.rules.topic_separator")
    item_list = "\n".join(
        t(
            "mcp.rules.item_line",
            index=i,
            title=e["title"],
            sep=separator,
            summary=budget_text(
                str(e.get("norm", "")),
                sum_constants.summary_rule_summary_max_chars(),
                "rule summary",
            ),
        )
        for i, e in enumerate(entries)
    )
    prompt = prompt_loader.prompt(
        "prune_rules",
        level=_level_label(level),
        limit=str(RULES_MAX_PER_FILE),
        items=item_list,
    )
    raw = _llm_chat(
        prompt,
        temperature=0.1,
        timeout=rules_llm_timeout(),
        max_tokens=16384,
        disable_thinking=True,
        retry=llm_client.BACKGROUND_RETRY,
    )
    reason = ""
    kept: list[dict[str, Any]] = []
    if not raw:
        reason = "llm_failed"
        kept = entries[:RULES_MAX_PER_FILE]
    else:
        parsed = _parse_json_any(raw)
        keep_raw: Any = parsed.get("keep_indexes", []) if parsed else []
        keep = [int(i) for i in keep_raw if str(i).strip().isdigit()]
        kept = [entries[i] for i in keep if 0 <= i < len(entries)]
        if not kept:
            reason = "empty_pruning"
            kept = entries[:RULES_MAX_PER_FILE]
        elif len(kept) > RULES_MAX_PER_FILE:
            reason = "hard_cap"
            kept = kept[:RULES_MAX_PER_FILE]
    if len(entries) > len(kept):
        meta["truncated"] = True
        meta["remaining"] = len(entries) - len(kept)
        meta["overflow_titles"] = [
            str(entry.get("title", "")) for entry in entries if entry not in kept
        ][:20]
        if reason:
            meta["reason"] = reason
        logger.warning(
            "Rules-file %s truncated: kept %s of %s entries (reason=%s, remaining=%s)",
            level,
            len(kept),
            len(entries),
            reason or "pruned",
            meta["remaining"],
        )
    return kept


@contextmanager
def _scope_guard(
    scope: Any = None,
    scope_filter: Any = None,
) -> Iterator[None]:
    from agent_gateway.core.scope import bind_scope, bind_scope_filter

    if scope_filter is not None:
        with bind_scope_filter(scope_filter):
            yield
        return
    if scope is not None and hasattr(scope, "scope_id"):
        from agent_gateway.core.principal import ScopeFilter

        filt = ScopeFilter(
            tenant_id=scope.tenant_id,
            readable_scope_ids=(scope.scope_id,),
            active_scope_id=scope.scope_id,
            mode="authorized",
        )
        with bind_scope(scope), bind_scope_filter(filt):
            yield
        return
    yield


def _scope_id(context: Any = None) -> str:
    from agent_gateway.core.scope import request_scope_id

    return request_scope_id(context)


def resolve_rules(
    scope_filter: Any = None,
    context: Any = None,
) -> list[dict[str, Any]]:
    from agent_gateway.core.scope import bind_scope_filter, current_scope_filter

    filt = scope_filter if scope_filter is not None else current_scope_filter()
    with bind_scope_filter(filt):
        out: list[dict[str, Any]] = []
        for level in resolve_rules_levels(filt, context):
            entries, path = _load_rules_entries(level.id)
            for entry in entries:
                out.append(
                    {
                        **entry,
                        "level": level.id,
                        "source_scope": entry.get("source_scope") or level.source_scope,
                        "version": entry.get("version") or level.version,
                        "path": str(path),
                    }
                )
        return out


def resolve_rule_entries(
    scope_filter: Any = None,
    context: Any = None,
) -> list[dict[str, Any]]:
    return resolve_rules(scope_filter, context)


def load_rule_entries(
    scope_filter: Any = None,
    context: Any = None,
) -> list[dict[str, Any]]:
    return resolve_rules(scope_filter, context)


def _run_phase3(
    groups: list[dict[str, Any]],
    today_str: str,
    *,
    scope: Any = None,
    scope_filter: Any = None,
    context: Any = None,
) -> dict[str, Any]:
    """Phase 3: extract "rule/convention" specs from this cycle's aggregated memories, writing them to MCP/Rules/*.md.

    Only extract reusable, stable, actionable knowledge; incidental bugs, one-off
    fixes, and version-bound workarounds are not extracted. Skipped when this
    cycle's valid candidates < RULES_MIN_CANDIDATES.
    """
    if not groups:
        return {"skipped": "no_groups"}
    with _scope_guard(scope, scope_filter):
        return _run_phase3_impl(groups, today_str, context=context)


def _run_phase3_impl(
    groups: list[dict[str, Any]],
    today_str: str,
    *,
    context: Any = None,
) -> dict[str, Any]:
    levels = rule_levels(context)
    level_by_id = {item.id: item for item in levels}
    level_ids = tuple(item.id for item in levels)
    separator = t("mcp.rules.topic_separator")
    facts_text = "\n".join(
        f"- {g.get('topic', '')}{separator}{g.get('facts', '')}" for g in groups
    )

    # Existing title lists, so the LLM can avoid duplicates during extraction
    existing_titles: dict[str, list[str]] = {}
    for level in level_ids:
        entries, _ = _load_rules_entries(level)
        existing_titles[level] = [e["title"] for e in entries]
    empty = t("mcp.rules.empty_list")
    titles_block = "\n".join(
        f"[{level}] {'; '.join(titles)}" if titles else f"[{level}] {empty}"
        for level, titles in existing_titles.items()
    )
    level_labels = "\n".join(
        f"- {item.id}: {item.label} (scope={item.source_scope or '-'} "
        f"version={item.version or '-'})"
        for item in levels
    )

    prompt = prompt_loader.prompt(
        "extract_rules",
        facts_text=facts_text,
        level_labels=level_labels,
        titles_block=titles_block,
    )
    raw = _llm_chat(
        prompt,
        temperature=RULES_LLM_TEMPERATURE,
        timeout=rules_llm_timeout(),
        max_tokens=16384,
        disable_thinking=True,
        retry=llm_client.BACKGROUND_RETRY,
    )
    if not raw:
        write_error_log("Phase 3 rules extraction LLM call failed", code="RULES_LLM")
        return {"skipped": "llm_failed"}
    parsed = _parse_json_any(raw)
    if not parsed:
        write_error_log(
            f"Phase 3 rules extraction JSON parse error:\n{raw[:1000]}",
            code="RULES_JSON",
        )
        return {"skipped": "json_failed"}

    norms: Any = parsed.get("norms", []) or []
    # The gate is based on the norms actually extracted — one topic can yield several
    # norms, so the LLM's self-assessed topic count would not be a usable basis.
    if not norms:
        logger.info("Phase 3 skipped: no extracted rules entries")
        return {"skipped": "no_norms"}
    if len(norms) < RULES_MIN_CANDIDATES:
        logger.info(
            f"Phase 3 skipped: extracted rules {len(norms)} < {RULES_MIN_CANDIDATES}"
        )
        return {"skipped": "norms_lt_min", "count": len(norms)}

    updated: dict[str, int] = {}
    truncation: dict[str, Any] = {
        "truncated": False,
        "remaining": 0,
        "events": [],
    }
    fallback_level = level_ids[0] if level_ids else "global"
    for norm in norms:
        title = str(norm.get("title", "")).strip()
        level = str(norm.get("level", fallback_level)).strip()
        summary = str(norm.get("summary", "")).strip()
        if not title or not summary:
            continue
        if level not in level_by_id:
            level = fallback_level
        spec = level_by_id.get(level)
        source_scope = str(
            norm.get("source_scope")
            or norm.get("scope_id")
            or (spec.source_scope if spec else "")
            or _scope_id(context)
        )
        version = str(norm.get("version") or (spec.version if spec else "") or "")
        entries, path = _load_rules_entries(level)
        if any(e["title"] == title for e in entries):
            logger.info(f"Phase 3 skipping duplicate rule: {title}")
            continue
        # keywords is compatible with both forms: the LLM may return a string
        # (comma-separated) or an array
        kws = norm.get("keywords") or []
        if isinstance(kws, str):
            kws = re.split(r"[、,，]", kws)
        keywords = [k.strip() for k in kws if str(k).strip()]
        entries.append(
            {
                "title": title,
                "domain": _level_label(level),
                "norm": summary,
                "keywords": keywords,
                "source": str(norm.get("source", "")).strip(),
                "source_scope": source_scope,
                "version": version,
                "date": today_str,
            }
        )
        trim_meta: dict[str, Any] = {}
        entries = _trim_rules_entries(level, entries, trim_meta)
        if trim_meta.get("truncated"):
            truncation["truncated"] = True
            truncation["remaining"] += int(trim_meta.get("remaining") or 0)
            truncation["events"].append(
                {
                    "level": level,
                    "remaining": int(trim_meta.get("remaining") or 0),
                    "reason": trim_meta.get("reason") or "",
                    "overflow_titles": trim_meta.get("overflow_titles") or [],
                }
            )
        skills_rules_dir().mkdir(parents=True, exist_ok=True)
        path.write_text(_render_rules_file(level, entries), encoding="utf-8")
        updated[path.name] = updated.get(path.name, 0) + 1

    logger.info(f"Phase 3 done: {updated}")
    # Return an empty string when nothing was actually written; main() uses this to
    # skip git_commit and avoid an empty commit
    result: dict[str, Any] = {
        "updated": ", ".join(f"{k}+{v}" for k, v in updated.items())
    }
    if truncation["truncated"]:
        result.update(
            {
                "truncated": True,
                "remaining": truncation["remaining"],
                "next_action": "rerun_phase3_prune",
                "truncations": truncation["events"],
            }
        )
    return result
