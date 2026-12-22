"""Architecture boundaries enforced statically: dependency direction and one config entry."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "agent_gateway"
SERVICES = SRC / "services"


def _module_parts(path: Path) -> list[str]:
    rel = path.relative_to(SRC.with_name(SRC.name)).with_suffix("").parts
    return ["agent_gateway", *rel]


def _imports(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = _module_parts(path)[: -node.level]
                base = ".".join(base_parts)
                if node.module:
                    base += f".{node.module}"
            else:
                base = node.module or ""
            if base:
                found.append((node.lineno, base))
            for alias in node.names:
                if alias.name != "*" and base:
                    found.append((node.lineno, f"{base}.{alias.name}"))
        elif isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
    return found


class ArchitectureTest(unittest.TestCase):
    def test_core_does_not_depend_on_services(self) -> None:
        offenders = []
        for path in (SRC / "core").rglob("*.py"):
            for line, module in _imports(path):
                if module.startswith("agent_gateway.services"):
                    offenders.append(f"{path.relative_to(SRC)}:{line} -> {module}")
        self.assertEqual(offenders, [])

    def test_domains_do_not_depend_on_mcp_transport(self) -> None:
        offenders = []
        for path in SERVICES.rglob("*.py"):
            if path.is_relative_to(SERVICES / "mcp"):
                continue
            for line, module in _imports(path):
                if module.startswith("agent_gateway.services.mcp"):
                    offenders.append(f"{path.relative_to(SRC)}:{line} -> {module}")
        self.assertEqual(offenders, [])

    def test_config_loader_is_reached_through_core_config(self) -> None:
        offenders = []
        for path in SRC.rglob("*.py"):
            rel = path.relative_to(SRC).as_posix()
            if rel in ("core/config_loader.py", "core/config.py") or rel.startswith(
                "cli/"
            ):
                continue
            for line, module in _imports(path):
                if module == "agent_gateway.core.config_loader":
                    offenders.append(f"{rel}:{line}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
