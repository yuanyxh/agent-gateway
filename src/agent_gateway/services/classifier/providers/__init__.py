"""Fact provider registry loaded from declarative ``providers.yaml`` files."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from agent_gateway.core.types import JsonValue, require_object
from agent_gateway.services.classifier import cli_adapters  # noqa: F401 - register built-ins
from agent_gateway.services.classifier.models import ActionInput

ExtractFn = Callable[[ActionInput, Mapping[str, JsonValue]], Mapping[str, JsonValue]]


class ProviderConfigError(ValueError):
    """Invalid providers.yaml document."""


@dataclass(frozen=True)
class ProviderEntry:
    name: str
    module: str
    enabled: bool
    options: Mapping[str, JsonValue]


@dataclass(frozen=True)
class LoadedProvider:
    name: str
    extract: ExtractFn
    options: Mapping[str, JsonValue]


@dataclass(frozen=True)
class ProviderLoadError:
    source: str
    name: str
    reason: str


def _parse_entry(raw: object, where: str) -> ProviderEntry:
    if not isinstance(raw, dict):
        raise ProviderConfigError(f"{where}: provider entry must be a mapping")
    data = cast(dict[str, object], raw)
    name = data.get("name")
    module = data.get("module")
    if not isinstance(name, str) or not name.strip():
        raise ProviderConfigError(f"{where}: 'name' must be a non-empty string")
    if not isinstance(module, str) or not module.strip():
        raise ProviderConfigError(f"{where}: 'module' must be a non-empty string")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ProviderConfigError(f"{where}: 'enabled' must be a boolean")
    options_raw = data.get("options", {})
    options_obj = require_object(options_raw, f"{where}.options")
    unknown = sorted(set(data) - {"name", "module", "enabled", "options"})
    if unknown:
        raise ProviderConfigError(f"{where}: unknown key(s): {', '.join(unknown)}")
    return ProviderEntry(name=name, module=module, enabled=enabled, options=options_obj)


def load_provider_entries(paths: Sequence[Path]) -> list[ProviderEntry]:
    """Load and merge provider entries by name; later files replace earlier ones."""
    merged: dict[str, ProviderEntry] = {}
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ProviderConfigError(f"{path.name}: cannot read: {exc}") from exc
        try:
            loaded: object = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise ProviderConfigError(f"{path.name}: invalid YAML: {exc}") from exc
        if loaded is None:
            continue
        if not isinstance(loaded, dict):
            raise ProviderConfigError(f"{path.name}: top level must be a mapping")
        document = cast(dict[str, object], loaded)
        unknown = sorted(set(document) - {"providers"})
        if unknown:
            raise ProviderConfigError(
                f"{path.name}: unknown top-level key(s): {', '.join(unknown)}"
            )
        entries = document.get("providers")
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ProviderConfigError(f"{path.name}: 'providers' must be a list")
        for index, raw_entry in enumerate(entries):
            entry = _parse_entry(raw_entry, f"{path.name}: provider #{index}")
            merged[entry.name] = entry
    return [entry for entry in merged.values() if entry.enabled]


def _resolve_extract(module_name: str) -> ExtractFn:
    module = importlib.import_module(module_name)
    extract = getattr(module, "extract", None)
    if not callable(extract):
        raise ProviderConfigError(f"{module_name}: missing callable 'extract'")
    return cast(ExtractFn, extract)


def load_providers(
    paths: Sequence[Path],
) -> tuple[tuple[LoadedProvider, ...], tuple[ProviderLoadError, ...]]:
    """Resolve enabled providers; per-provider import failures are reported, not fatal."""
    try:
        entries = load_provider_entries(paths)
    except ProviderConfigError as exc:
        return (), (ProviderLoadError(source="providers", name="", reason=str(exc)),)
    loaded: list[LoadedProvider] = []
    errors: list[ProviderLoadError] = []
    for entry in entries:
        try:
            extract = _resolve_extract(entry.module)
        except Exception as exc:  # noqa: BLE001 - a broken plugin must not crash the proxy
            errors.append(
                ProviderLoadError(
                    source="providers",
                    name=entry.name,
                    reason=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        loaded.append(
            LoadedProvider(name=entry.name, extract=extract, options=entry.options)
        )
    return tuple(loaded), tuple(errors)


def accept_provider_facts(name: str, raw: object) -> dict[str, JsonValue]:
    """Validate one provider's output as a flat JSON object."""
    try:
        return require_object(raw, f"provider {name}")
    except Exception as exc:
        raise ProviderConfigError(str(exc)) from exc
