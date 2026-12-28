"""Load and merge declarative command-shape rules (bash-classify format)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from bash_classify.rules import Rule, RulesError, load_rules


class ShapeConfigError(ValueError):
    """A shape file is unreadable or invalid."""

    def __init__(self, source: str, file: str, reason: str):
        super().__init__(f"{source}/{file}: {reason}")
        self.source = source
        self.file = file
        self.reason = reason


@dataclass(frozen=True)
class ShapeSet:
    rules: tuple[Rule, ...]


def _shape_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.yaml"))


def load_shapes(directories: Sequence[tuple[str, Path]]) -> ShapeSet:
    """Load ``shapes/*.yaml`` from each ``(source, dir)``; later files replace by name."""
    merged: dict[str, Rule] = {}
    for source, directory in directories:
        for path in _shape_files(directory):
            try:
                rules = load_rules(path)
            except RulesError as exc:
                raise ShapeConfigError(source, path.name, str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - unreadable/invalid encoding
                raise ShapeConfigError(
                    source, path.name, f"{type(exc).__name__}: {exc}"
                ) from exc
            for rule in rules:
                merged[rule.name] = rule
    return ShapeSet(rules=tuple(merged.values()))


def shape_files(directories: Sequence[tuple[str, Path]]) -> list[Path]:
    files: list[Path] = []
    for _, directory in directories:
        files.extend(_shape_files(directory))
    return files
