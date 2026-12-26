"""Unified project config at `.agent-gateway/config.json` (v1 read, v2 read/write)."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_gateway.core import project_paths
from agent_gateway.core.conventions import format_utc_timestamp
from agent_gateway.core.observability import Event
from agent_gateway.core.principal import (
    ScopeError,
    ScopeRef,
    personal_scope_id,
    validate_scope_id,
)
from agent_gateway.core.types import JsonValue

logger = logging.getLogger("graph")

_RETRIEVAL_MODES = frozenset({"personal", "authorized", "global"})
_SECRET_KEY = re.compile(
    r"token|secret|password|authorization|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credential",
    re.I,
)
_TOP_LEVEL_V2 = frozenset({"version", "project", "ownership", "memory", "llm", "graph"})
_TOP_LEVEL_V1 = frozenset({"version", "includes", "excludes", "languages"})
_SECTION_KEYS: dict[str, frozenset[str]] = {
    "project": frozenset({"id", "name"}),
    "ownership": frozenset({"tenant", "organization", "department", "owner"}),
    "memory": frozenset({"scope", "retrievalMode"}),
    "llm": frozenset({"providerProfile"}),
    "graph": frozenset({"includes", "excludes", "languages"}),
}


@dataclass(frozen=True)
class ProjectConfig:
    version: int = 2
    project_id: str = ""
    project_name: str = ""
    tenant: str = ""
    organization: str = ""
    department: str = ""
    owner: str = ""
    memory_scope: str = "personal"
    retrieval_mode: str = "personal"
    llm_provider_profile: str = ""
    graph_includes: tuple[str, ...] = ()
    graph_excludes: tuple[str, ...] = ()
    graph_languages: tuple[str, ...] = ()
    unknown: dict[str, JsonValue] = field(default_factory=dict)
    section_unknown: dict[str, dict[str, JsonValue]] = field(default_factory=dict)


_DEFAULT = ProjectConfig()
_CACHE: dict[str, tuple[tuple[int, ...], ProjectConfig]] = {}


def project_config_path(project_root: str) -> str:
    return str(project_paths.project_config_path(project_root))


def _text(node: object) -> str:
    return node.strip() if isinstance(node, str) else ""


def _strings(node: object) -> tuple[str, ...]:
    if not isinstance(node, list):
        return ()
    return tuple(
        item.strip() for item in node if isinstance(item, str) and item.strip()
    )


def _object(node: object) -> dict[str, JsonValue]:
    return node if isinstance(node, dict) else {}


def _log(
    event: Event, fields: dict[str, JsonValue], *, level: int = logging.WARNING
) -> None:
    payload: dict[str, JsonValue] = {
        "ts": format_utc_timestamp(),
        "msg": str(event),
        "event": str(event),
    }
    payload.update(fields)
    logger.log(level, json.dumps(payload, ensure_ascii=False))


def _strip_secrets(value: JsonValue, path: str = "") -> JsonValue:
    if isinstance(value, dict):
        cleaned: dict[str, JsonValue] = {}
        for key, item in value.items():
            dotted = f"{path}.{key}" if path else key
            if _SECRET_KEY.search(key):
                _log(Event.PROJECT_CONFIG_SECRET_REJECTED, {"key": dotted})
                continue
            cleaned[key] = _strip_secrets(item, dotted)
        return cleaned
    if isinstance(value, list):
        return [_strip_secrets(item, path) for item in value]
    return value


def _section_unknown(
    data: dict[str, JsonValue], sections: dict[str, dict[str, JsonValue]]
) -> dict[str, dict[str, JsonValue]]:
    nested: dict[str, dict[str, JsonValue]] = {}
    for section in ("project", "ownership", "memory", "llm", "graph"):
        node = sections.get(section)
        if not isinstance(node, dict):
            continue
        reserved = _SECTION_KEYS[section]
        extra = {key: value for key, value in node.items() if key not in reserved}
        if extra:
            nested[section] = extra
    return nested


def _parse(raw: JsonValue) -> ProjectConfig:
    data = _object(_strip_secrets(raw))
    version_node = data.get("version")
    version = (
        version_node
        if isinstance(version_node, int) and not isinstance(version_node, bool)
        else 1
    )
    if version >= 2:
        project = _object(data.get("project"))
        ownership = _object(data.get("ownership"))
        memory = _object(data.get("memory"))
        llm = _object(data.get("llm"))
        sections = {
            "project": project,
            "ownership": ownership,
            "memory": memory,
            "llm": llm,
            "graph": _object(data.get("graph")),
        }
        reserved = _TOP_LEVEL_V2
    else:
        project = {}
        ownership = {}
        memory = {}
        llm = {}
        sections = {"graph": _object(data.get("graph"))}
        reserved = _TOP_LEVEL_V1
    graph_node = sections.get("graph")
    source = (
        graph_node
        if isinstance(graph_node, dict) and isinstance(data.get("graph"), dict)
        else data
    )
    includes = _strings(source.get("includes"))
    excludes = _strings(source.get("excludes"))
    languages = _strings(source.get("languages"))
    retrieval = _text(memory.get("retrievalMode"))
    if retrieval not in _RETRIEVAL_MODES:
        retrieval = "personal"
    scope = _text(memory.get("scope")) or "personal"
    try:
        scope = validate_scope_id(scope)
    except ScopeError as exc:
        raise ValueError("invalid memory.scope") from exc
    unknown = {key: value for key, value in data.items() if key not in reserved}
    nested = _section_unknown(data, sections)
    return ProjectConfig(
        version=2 if version >= 2 else 1,
        project_id=_text(project.get("id")),
        project_name=_text(project.get("name")),
        tenant=_text(ownership.get("tenant")),
        organization=_text(ownership.get("organization")),
        department=_text(ownership.get("department")),
        owner=_text(ownership.get("owner")),
        memory_scope=scope,
        retrieval_mode=retrieval,
        llm_provider_profile=_text(llm.get("providerProfile")),
        graph_includes=includes,
        graph_excludes=excludes,
        graph_languages=languages,
        unknown=unknown,
        section_unknown=nested,
    )


def _cache_key(stat: os.stat_result) -> tuple[int, ...]:
    return (
        stat.st_mtime_ns,
        stat.st_ctime_ns,
        stat.st_size,
        stat.st_ino,
    )


def _check_ownership(config: ProjectConfig, context: Any) -> None:
    if context is None:
        return
    tenant = str(getattr(context, "tenant_id", "") or "")
    if not tenant or tenant == "local":
        return
    if not config.tenant or config.tenant != tenant:
        _log(
            Event.PROJECT_PATH_DENIED,
            {
                "reason": "tenant_mismatch",
                "tenant_id": tenant,
                "config_tenant": config.tenant,
            },
        )
        raise ScopeError(
            "project ownership.tenant does not match tenant",
            code="project_path_denied",
        )


def load_project_config(project_root: str, context: Any = None) -> ProjectConfig:
    path = project_config_path(project_root)
    ctx = context if context is not None else project_paths.context_or_default(None)
    try:
        stat = os.stat(path)
    except OSError:
        _check_ownership(_DEFAULT, ctx)
        return _DEFAULT
    key = _cache_key(stat)
    cached = _CACHE.get(path)
    if cached is not None and cached[0] == key:
        config = cached[1]
        _check_ownership(config, ctx)
        return config
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw: JsonValue = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("project config root must be an object")
        config = _parse(raw)
    except (OSError, ValueError, TypeError) as exc:
        _log(Event.PROJECT_CONFIG_INVALID, {"error": type(exc).__name__})
        config = _DEFAULT
    else:
        _log(
            Event.PROJECT_CONFIG_LOADED,
            {
                "version": config.version,
                "project_id": config.project_id,
                "project_name": config.project_name,
                "tenant": config.tenant,
            },
            level=logging.INFO,
        )
    _CACHE[path] = (key, config)
    _check_ownership(config, ctx)
    return config


def resolve_project_memory_scope(
    context: Any,
    principal: Any,
    project_cfg: ProjectConfig | None = None,
    project_entry: Any = None,
    *,
    require_write: bool = False,
) -> str:
    """Resolve the effective memory scope for a project-scoped tool call."""
    tenant_id = str(getattr(context, "tenant_id", "") or "")
    user_id = str(
        getattr(principal, "user_id", "") or getattr(context, "user_id", "") or ""
    )
    raw = (
        str(getattr(project_cfg, "memory_scope", "") or "").strip()
        if project_cfg is not None
        else ""
    )
    if project_cfg is not None:
        owner_tenant = str(getattr(project_cfg, "tenant", "") or "").strip()
        if owner_tenant and owner_tenant != tenant_id:
            raise ScopeError("project tenant does not match", code="scope_invalid")
    if not raw or raw == "personal":
        scope_id = personal_scope_id(tenant_id, user_id)
    else:
        try:
            scope_id = validate_scope_id(raw)
            ScopeRef(tenant_id, scope_id)
        except ScopeError as exc:
            raise ScopeError(str(exc), code="scope_invalid") from exc
    mode = str(getattr(principal, "mode", "") or "")
    local = mode == "local"
    if require_write:
        allowed = local or principal.can_write(scope_id)
        if not allowed:
            raise ScopeError("project scope is not writable", code="scope_forbidden")
    else:
        allowed = local or principal.has_scope(scope_id)
        if not allowed:
            raise ScopeError("project scope is not readable", code="scope_forbidden")
    return scope_id


def project_config_payload(config: ProjectConfig) -> dict[str, JsonValue]:
    includes: list[JsonValue] = list(config.graph_includes)
    excludes: list[JsonValue] = list(config.graph_excludes)
    languages: list[JsonValue] = list(config.graph_languages)
    graph_node: dict[str, JsonValue] = {
        "includes": includes,
        "excludes": excludes,
        "languages": languages,
    }
    payload: dict[str, JsonValue] = {
        "version": 2,
        "project": {"id": config.project_id, "name": config.project_name},
        "ownership": {
            "tenant": config.tenant,
            "organization": config.organization,
            "department": config.department,
            "owner": config.owner,
        },
        "memory": {
            "scope": config.memory_scope,
            "retrievalMode": config.retrieval_mode,
        },
        "llm": {"providerProfile": config.llm_provider_profile},
        "graph": graph_node,
        "includes": includes,
        "excludes": excludes,
        "languages": languages,
    }
    for section, extra in config.section_unknown.items():
        node = payload.get(section)
        if isinstance(node, dict):
            for key, value in extra.items():
                node.setdefault(key, value)
    for key, value in config.unknown.items():
        payload.setdefault(key, value)
    return payload


def write_project_config(project_root: str, config: ProjectConfig) -> str:
    target = Path(project_config_path(project_root))
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(project_config_payload(config), ensure_ascii=False, indent=2)
    fd, temp_name = tempfile.mkstemp(
        prefix=".config-", suffix=".json", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    _CACHE.pop(str(target), None)
    return str(target)
