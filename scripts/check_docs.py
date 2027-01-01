#!/usr/bin/env python3
"""Validate documentation structure, links, bilingual symmetry and contract coverage."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
LANGUAGES = ("zh", "en")
ROOT_DOCS = ("README.md", "README.zh.md", "CLAUDE.md")

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
FENCE_RE = re.compile(r"^\s*```(.*)$")
SNAKE_IDENTIFIER_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?![A-Za-z0-9_./-])"
)
FIELD_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
FIELD_LIST_TRIGGER_RE = re.compile(
    r"响应(?:包含|返回|带|含|给出|列出)|状态(?:返回|包含|给出|列出)|返回字段|"
    r"response (?:contains|returns|includes|carries|has)|"
    r"status (?:returns|contains|includes|gives)|returns? .*fields?",
    re.IGNORECASE,
)
HUMAN_DOC_NAMES = ("README.md", "README.zh.md")
REFERENCE_DOCS = ("reference/mcp-tools.md", "reference/rest-api.md")

ALLOWED_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")
CLASSIFIER_CONFIG_IDENTIFIERS = frozenset(
    {
        "action_matches",
        "alias_of",
        "all_invocations",
        "allowed_write_prefixes",
        "any_arg_matches",
        "any_invocation",
        "any_option",
        "arg_matches",
        "command_prefix",
        "env_assignments",
        "env_matches",
        "except_option",
        "has_heredoc",
        "has_option",
        "has_parse_warning",
        "has_sensitive_path",
        "max_action_chars",
        "max_tokens",
        "max_transcript_chars",
        "max_transcript_lines",
        "python_heredoc",
        "read_path_matches",
        "relative_program",
        "write_path_matches",
    }
)


def _strip_fragment(target: str) -> str:
    return target.split("#", 1)[0].strip()


def _doc_files() -> list[Path]:
    files: list[Path] = []
    for name in ROOT_DOCS:
        path = ROOT / name
        if path.is_file():
            files.append(path)
    for path in sorted(DOCS.rglob("*.md")):
        files.append(path)
    return files


def _check_markdown(path: Path, errors: list[str]) -> int:
    rel = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        errors.append(f"{rel}: missing trailing newline")
    lines = text.splitlines()
    headings: dict[str, int] = {}
    in_fence = False
    fence_lang = ""
    fence_start = 0
    h1_count = 0
    previous_level = 0
    previous_kind = "start"
    checked = 0
    for index, line in enumerate(lines, start=1):
        if line.rstrip() != line:
            errors.append(f"{rel}:{index}: trailing whitespace")
        fence_match = FENCE_RE.match(line)
        if fence_match:
            if not in_fence:
                in_fence = True
                fence_lang = fence_match.group(1).strip()
                fence_start = index
                if not fence_lang:
                    errors.append(f"{rel}:{index}: fenced code block has no language")
                if previous_kind not in ("start", "blank", "list", "text"):
                    errors.append(
                        f"{rel}:{index}: code fence needs a blank line before it"
                    )
                previous_kind = "fence"
            else:
                in_fence = False
                fence_lang = ""
            previous_level = 0
            continue
        if in_fence:
            continue
        if not line.strip():
            previous_kind = "blank"
            continue
        heading = HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            if level == 1:
                h1_count += 1
            if previous_level and level > previous_level + 1:
                errors.append(
                    f"{rel}:{index}: heading level skips from {previous_level} to {level}"
                )
            if title in headings:
                errors.append(
                    f"{rel}:{index}: duplicate heading '{title}' (first at {headings[title]})"
                )
            else:
                headings[title] = index
            if index > 1 and previous_kind != "blank":
                errors.append(f"{rel}:{index}: heading needs a blank line before it")
            previous_level = level
            previous_kind = "heading"
            continue
        if line.lstrip().startswith("|") and line.rstrip().endswith("|"):
            if previous_kind in ("heading", "text", "fence"):
                errors.append(f"{rel}:{index}: table needs a blank line before it")
            previous_kind = "table"
            continue
        if line.lstrip().startswith(("- ", "* ", "+ ")) or re.match(
            r"^\s*\d+\.\s", line
        ):
            if previous_kind in ("heading", "text", "fence", "table"):
                errors.append(f"{rel}:{index}: list needs a blank line before it")
            previous_kind = "list"
        else:
            if previous_kind in ("heading", "table") and line.strip():
                errors.append(
                    f"{rel}:{index}: content needs a blank line after heading or table"
                )
            previous_kind = "text"
        for match in LINK_RE.finditer(line):
            target = match.group(1).strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            if not target or target.startswith(ALLOWED_LINK_PREFIXES):
                continue
            clean = _strip_fragment(target)
            if not clean:
                continue
            resolved = (path.parent / clean).resolve()
            if not resolved.exists():
                errors.append(f"{rel}:{index}: broken link '{target}'")
        checked += 1
    if in_fence:
        errors.append(f"{rel}:{fence_start}: unclosed fenced code block ({fence_lang})")
    if h1_count != 1:
        errors.append(f"{rel}: expected exactly one H1, found {h1_count}")
    return checked


def _human_doc_files() -> list[Path]:
    files: list[Path] = []
    for name in HUMAN_DOC_NAMES:
        path = ROOT / name
        if path.is_file():
            files.append(path)
    for path in sorted(DOCS.rglob("*.md")):
        files.append(path)
    return files


def _snake_alias(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _collect_schema_properties(schema: object, out: set[str]) -> None:
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, value in properties.items():
                out.add(str(key))
                _collect_schema_properties(value, out)
        enum = schema.get("enum")
        if isinstance(enum, list):
            for value in enum:
                if isinstance(value, str) and SNAKE_IDENTIFIER_RE.fullmatch(value):
                    out.add(value)
        for key in ("items", "anyOf", "oneOf", "allOf", "additionalProperties"):
            _collect_schema_properties(schema.get(key), out)
    elif isinstance(schema, list):
        for item in schema:
            _collect_schema_properties(item, out)


def _collect_config_field_aliases(node: object, out: set[str]) -> None:
    if isinstance(node, dict):
        fields = node.get("fields")
        if isinstance(fields, dict):
            for field in fields:
                alias = _snake_alias(str(field))
                if SNAKE_IDENTIFIER_RE.fullmatch(alias):
                    out.add(alias)
                if SNAKE_IDENTIFIER_RE.fullmatch(str(field)):
                    out.add(str(field))
        for value in node.values():
            _collect_config_field_aliases(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_config_field_aliases(item, out)


def _collect_keys(value: object, out: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if SNAKE_IDENTIFIER_RE.fullmatch(str(key)):
                out.add(str(key))
            _collect_keys(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_keys(item, out)


def _prompt_front_matter_keys() -> set[str]:
    keys: set[str] = set()
    prompts_dir = ROOT / "src/agent_gateway/prompts"
    if not prompts_dir.is_dir():
        return keys
    for path in sorted(prompts_dir.rglob("*.md")):
        lines = path.read_text(encoding="utf-8").splitlines()
        if not lines or lines[0].strip() != "---":
            continue
        for line in lines[1:]:
            if line.strip() == "---":
                break
            match = re.match(r"^([A-Za-z0-9_-]+):", line)
            if match:
                keys.add(match.group(1))
    return keys


def _public_identifiers() -> set[str]:
    """Derive the human-doc identifier whitelist from public contracts."""
    allowed: set[str] = set()
    tools = json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))
    for tool in tools.get("tools", []):
        allowed.add(str(tool.get("name", "")))
        _collect_schema_properties(tool.get("input_schema"), allowed)
        _collect_schema_properties({"properties": tool.get("properties", {})}, allowed)
    prompts = json.loads((ROOT / "contracts/prompts.json").read_text(encoding="utf-8"))
    allowed.update(str(group) for group in prompts.get("groups", []))
    for spec in prompts.get("group_metadata", []):
        allowed.add(str(spec.get("id", "")))
    for prompt in prompts.get("prompts", []):
        allowed.add(str(prompt.get("key", "")))
        for item in prompt.get("placeholders", []):
            allowed.add(str(item))
        for item in prompt.get("json_keys", []):
            allowed.add(str(item))
    allowed.update(_prompt_front_matter_keys())
    allowed.update({"name", "group", "placeholders", "json_keys"})
    config = json.loads((ROOT / "contracts/config.json").read_text(encoding="utf-8"))
    # Public config keys and their lower_snake environment/JSON aliases.
    for path, spec in config.get("keys", {}).items():
        for part in str(path).split("."):
            if SNAKE_IDENTIFIER_RE.fullmatch(part):
                allowed.add(part)
        if isinstance(spec, dict):
            _collect_schema_properties(spec.get("constraints"), allowed)
            _collect_config_field_aliases(spec.get("constraints"), allowed)
            env = spec.get("env")
            if isinstance(env, str) and SNAKE_IDENTIFIER_RE.fullmatch(env):
                allowed.add(env)
            default = spec.get("default")
            if isinstance(default, str) and SNAKE_IDENTIFIER_RE.fullmatch(default):
                allowed.add(default)
    # Public maintenance protocol phases/adapters and convention error codes.
    maintenance = json.loads(
        (ROOT / "contracts/maintenance.json").read_text(encoding="utf-8")
    )
    allowed.update(maintenance.get("phases", {}))
    allowed.update(maintenance.get("adapters", {}))
    allowed.update(maintenance.get("error_codes", []))
    conventions = json.loads(
        (ROOT / "contracts/conventions.json").read_text(encoding="utf-8")
    )
    for namespace in (conventions.get("errors", {}).get("namespaces") or {}).values():
        if isinstance(namespace, dict):
            allowed.update(namespace)
    # Public local-classifier rule DSL and rule-file configuration keys.
    allowed.update(CLASSIFIER_CONFIG_IDENTIFIERS)
    # Public tenant-table JSON fields (GATEWAY_TENANTS).
    allowed.update({"tenant_id", "user_id"})
    allowed.discard("")
    return allowed


def _reference_identifiers(name: str) -> set[str]:
    """Derive public API/tool reference fields from contracts for reference pages."""
    allowed: set[str] = set()
    api = json.loads((ROOT / "contracts/api.json").read_text(encoding="utf-8"))
    auth = api.get("authentication") or {}
    if isinstance(auth, dict):
        jwt = auth.get("jwt") or {}
        if isinstance(jwt, dict):
            claims = jwt.get("claims") or {}
            if isinstance(claims, dict):
                _collect_keys(claims, allowed)
    for route in api.get("routes", []):
        for key in ("request", "response"):
            _collect_keys(route.get(key), allowed)
        for code in route.get("error_codes", []) or []:
            if SNAKE_IDENTIFIER_RE.fullmatch(str(code)):
                allowed.add(str(code))
        for param in route.get("path_params", []) or []:
            if isinstance(param, str) and SNAKE_IDENTIFIER_RE.fullmatch(param):
                allowed.add(param)
    if name == "reference/mcp-tools.md":
        tools = json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))
        for tool in tools.get("tools", []):
            response = tool.get("response") or {}
            if isinstance(response, dict):
                for field in response.get("fields", []) or []:
                    if SNAKE_IDENTIFIER_RE.fullmatch(str(field)):
                        allowed.add(str(field))
                for status in response.get("status_values", []) or []:
                    if SNAKE_IDENTIFIER_RE.fullmatch(str(status)):
                        allowed.add(str(status))
            for code in tool.get("error_codes", []) or []:
                if SNAKE_IDENTIFIER_RE.fullmatch(str(code)):
                    allowed.add(str(code))
    conventions = json.loads(
        (ROOT / "contracts/conventions.json").read_text(encoding="utf-8")
    )
    for namespace in (conventions.get("errors", {}).get("namespaces") or {}).values():
        if isinstance(namespace, dict):
            for code in namespace:
                if SNAKE_IDENTIFIER_RE.fullmatch(str(code)):
                    allowed.add(str(code))
    statuses = conventions.get("domain_statuses") or {}
    if isinstance(statuses, dict):
        for values in statuses.values():
            if isinstance(values, list):
                for value in values:
                    if SNAKE_IDENTIFIER_RE.fullmatch(str(value)):
                        allowed.add(str(value))
    return allowed


def _internal_field_violations(
    rel: str, text: str, allowed: set[str] | None = None
) -> list[str]:
    if allowed is None:
        allowed = _public_identifiers()
    reference_allowed: set[str] = set()
    for suffix in REFERENCE_DOCS:
        if rel.endswith(suffix):
            reference_allowed = _reference_identifiers(suffix)
            break
    errors: list[str] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for token in SNAKE_IDENTIFIER_RE.findall(line):
            if token in allowed or token in reference_allowed:
                continue
            errors.append(
                f"{rel}:{line_number}: internal or uncontracted identifier "
                f"'{token}' (DOC-20: describe user-visible behavior, not internal fields)"
            )
    return errors


def _response_field_list_violations(rel: str, text: str) -> list[str]:
    if any(rel.endswith(suffix) for suffix in REFERENCE_DOCS):
        return []
    errors: list[str] = []
    in_fence = False
    for line_number, line in enumerate(text.splitlines(), start=1):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence or not FIELD_LIST_TRIGGER_RE.search(line):
            continue
        tokens = {
            token.strip()
            for token in re.findall(r"`([^`]+)`", line)
            if FIELD_TOKEN_RE.fullmatch(token.strip())
        }
        if len(tokens) >= 2:
            errors.append(
                f"{rel}:{line_number}: response/status field list in human doc "
                "(DOC-20: describe observable results, not internal fields)"
            )
    return errors


def _check_internal_fields(errors: list[str]) -> None:
    allowed = _public_identifiers()
    for path in _human_doc_files():
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        errors.extend(_internal_field_violations(rel, text, allowed=allowed))
        errors.extend(_response_field_list_violations(rel, text))


def _check_symmetry(errors: list[str]) -> None:
    zh = {p.relative_to(DOCS / "zh").as_posix() for p in (DOCS / "zh").rglob("*.md")}
    en = {p.relative_to(DOCS / "en").as_posix() for p in (DOCS / "en").rglob("*.md")}
    for name in sorted(zh - en):
        errors.append(f"docs/zh/{name}: missing English counterpart docs/en/{name}")
    for name in sorted(en - zh):
        errors.append(f"docs/en/{name}: missing Chinese counterpart docs/zh/{name}")


def _contains_all(path: Path, values: list[str], label: str, errors: list[str]) -> None:
    if not path.is_file():
        errors.append(f"{path.relative_to(ROOT).as_posix()}: missing required document")
        return
    text = path.read_text(encoding="utf-8")
    missing = [value for value in values if value not in text]
    if missing:
        sample = ", ".join(missing[:8])
        suffix = "" if len(missing) <= 8 else f" (+{len(missing) - 8} more)"
        errors.append(
            f"{path.relative_to(ROOT).as_posix()}: missing {label}: {sample}{suffix}"
        )


def _check_contract_coverage(errors: list[str]) -> None:
    tools = sorted(
        t["name"]
        for t in json.loads((ROOT / "contracts/tools.json").read_text())["tools"]
    )
    routes = sorted(
        {
            r["path"]
            for r in json.loads((ROOT / "contracts/api.json").read_text())["routes"]
        }
    )
    for lang in LANGUAGES:
        _contains_all(
            DOCS / lang / "reference/mcp-tools.md", tools, "MCP tool names", errors
        )
        _contains_all(
            DOCS / lang / "reference/rest-api.md", routes, "REST route paths", errors
        )


def _check_hub_links(errors: list[str]) -> None:
    for lang in LANGUAGES:
        hub = DOCS / lang / "README.md"
        if not hub.is_file():
            errors.append(
                f"{hub.relative_to(ROOT).as_posix()}: missing required document"
            )
            continue
        text = hub.read_text(encoding="utf-8")
        linked: set[Path] = set()
        for match in LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target or target.startswith(ALLOWED_LINK_PREFIXES):
                continue
            clean = _strip_fragment(target)
            if clean:
                linked.add((hub.parent / clean).resolve())
        for path in sorted((DOCS / lang).rglob("*.md")):
            if path != hub and path.resolve() not in linked:
                errors.append(
                    f"{path.relative_to(ROOT).as_posix()}: not linked from "
                    f"{hub.relative_to(ROOT).as_posix()}"
                )


def _check_readme_cross_links(errors: list[str]) -> None:
    cases = {
        "README.md": "docs/en/README.md",
        "README.zh.md": "docs/zh/README.md",
    }
    for name, expected in cases.items():
        path = ROOT / name
        if not path.is_file():
            errors.append(f"{name}: missing README")
            continue
        if expected not in path.read_text(encoding="utf-8"):
            errors.append(f"{name}: must link to {expected}")


def main() -> int:
    errors: list[str] = []
    _check_symmetry(errors)
    files = _doc_files()
    total_lines = 0
    for path in files:
        total_lines += _check_markdown(path, errors)
    _check_contract_coverage(errors)
    _check_internal_fields(errors)
    _check_hub_links(errors)
    _check_readme_cross_links(errors)
    if errors:
        print(f"[docs] {len(errors)} issue(s):")
        for item in errors:
            print(f"  - {item}")
        return 1
    print(
        f"[docs] ok: {len(files)} markdown files, {total_lines} content lines, "
        f"bilingual trees and contract coverage verified"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
