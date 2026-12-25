"""Prompt catalog exported to the host as `contracts/prompts.json`."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from agent_gateway.core.prompt_template import (
    PromptLoadError,
    PromptTemplate,
    parse_template,
)

BASELINE_LANG = "zh-Hans"
PROMPT_GROUP_SPECS: tuple[dict[str, Any], ...] = (
    {"id": "translation", "order": 10, "runtime": "swift"},
    {"id": "rss", "order": 20, "runtime": "swift"},
    {"id": "memory_summary", "order": 30, "runtime": "gateway"},
    {"id": "memory_brain", "order": 40, "runtime": "gateway"},
    {"id": "memory_anchor", "order": 45, "runtime": "gateway"},
    {"id": "quality", "order": 50, "runtime": "gateway"},
    {"id": "other", "order": 60, "runtime": "gateway"},
)
PROMPT_GROUPS = tuple(str(spec["id"]) for spec in PROMPT_GROUP_SPECS)
PROMPTS_ROOT = Path(__file__).resolve().parent.parent / "prompts"


def _validate_group_specs() -> None:
    seen_ids: set[str] = set()
    seen_orders: set[int] = set()
    for spec in PROMPT_GROUP_SPECS:
        group_id = spec.get("id")
        order = spec.get("order")
        runtime = spec.get("runtime")
        if not isinstance(group_id, str) or not group_id:
            raise PromptLoadError(f"invalid prompt group id: {group_id!r}")
        if group_id in seen_ids:
            raise PromptLoadError(f"duplicate prompt group id: {group_id}")
        seen_ids.add(group_id)
        if not isinstance(order, int) or isinstance(order, bool):
            raise PromptLoadError(f"group {group_id}: order must be integer")
        if order in seen_orders:
            raise PromptLoadError(f"duplicate prompt group order: {order}")
        seen_orders.add(order)
        if runtime not in ("swift", "gateway"):
            raise PromptLoadError(f"group {group_id}: invalid runtime {runtime!r}")


def _load_lang_dir(lang_dir: Path) -> dict[str, PromptTemplate]:
    templates: dict[str, PromptTemplate] = {}
    for path in sorted(lang_dir.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        templates[path.stem] = parse_template(raw, path.stem, path)
    return templates


def collect_prompts(root: Path | None = None) -> list[dict[str, object]]:
    """Scan language dirs and validate the prompt catalog contract."""
    _validate_group_specs()
    base = root or PROMPTS_ROOT
    baseline_dir = base / BASELINE_LANG
    if not baseline_dir.is_dir():
        raise PromptLoadError(f"prompt catalog missing baseline dir: {baseline_dir}")

    baseline = _load_lang_dir(baseline_dir)
    languages: dict[str, dict[str, PromptTemplate]] = {BASELINE_LANG: baseline}
    for directory in sorted(base.iterdir()):
        if not directory.is_dir() or directory.name == BASELINE_LANG:
            continue
        languages[directory.name] = _load_lang_dir(directory)

    for feature, tpl in baseline.items():
        if not tpl.group:
            raise PromptLoadError(f"{tpl.path}: missing group in front-matter")
        if tpl.group not in PROMPT_GROUPS:
            raise PromptLoadError(
                f"{tpl.path}: unknown group {tpl.group!r} "
                f"(allowed: {', '.join(PROMPT_GROUPS)})"
            )

    for lang, templates in languages.items():
        if lang == BASELINE_LANG:
            continue
        for feature, tpl in templates.items():
            ref = baseline.get(feature)
            if ref is None:
                raise PromptLoadError(
                    f"{tpl.path}: feature {feature!r} missing in {BASELINE_LANG}"
                )
            if tpl.group != ref.group:
                raise PromptLoadError(
                    f"{tpl.path}: group {tpl.group!r} != baseline {ref.group!r}"
                )
            if set(tpl.placeholders) != set(ref.placeholders):
                raise PromptLoadError(
                    f"{tpl.path}: placeholders {sorted(tpl.placeholders)} "
                    f"!= baseline {sorted(ref.placeholders)}"
                )
            if set(tpl.json_keys) != set(ref.json_keys):
                raise PromptLoadError(
                    f"{tpl.path}: json_keys {sorted(tpl.json_keys)} "
                    f"!= baseline {sorted(ref.json_keys)}"
                )

    order = {str(spec["id"]): int(spec["order"]) for spec in PROMPT_GROUP_SPECS}
    entries: list[dict[str, object]] = []
    for feature in sorted(baseline, key=lambda key: (order[baseline[key].group], key)):
        tpl = baseline[feature]
        present = [
            lang for lang, templates in languages.items() if feature in templates
        ]
        hashes = {
            lang: hashlib.sha256(
                (base / lang / f"{feature}.md").read_bytes()
            ).hexdigest()
            for lang in present
        }
        entries.append(
            {
                "key": feature,
                "group": tpl.group,
                "placeholders": list(tpl.placeholders),
                "json_keys": list(tpl.json_keys),
                "languages": present,
                "file_sha256": hashes,
            }
        )
    return entries


def prompts_contract(root: Path | None = None) -> dict[str, object]:
    return {
        "package": "agent-gateway",
        "prompts": collect_prompts(root),
        "group_metadata": [dict(spec) for spec in PROMPT_GROUP_SPECS],
    }
