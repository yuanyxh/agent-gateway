"""Gate that port and service-name literals live only in the authority files."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UTILITY = ROOT.parent / "utility"
PORT_PATTERN = re.compile(r"\b(9001|8613)\b")
SERVICE_PATTERN = re.compile(r"\b(demo-mcp|mino-brain)\b")
LEGACY_SERVICE_PATTERN = re.compile(r"\bdemo-mcp\b")
CONVENTIONS = Path("src/agent_gateway/core/conventions.py")


def _files(directory: Path, suffix: str) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.rglob(f"*{suffix}") if p.is_file())


def scan(root: Path) -> list[str]:
    violations: list[str] = []
    source = root / "src" / "agent_gateway"
    for path in _files(source, ".py"):
        rel = path.relative_to(root)
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if SERVICE_PATTERN.search(line) and rel != CONVENTIONS:
                violations.append(
                    f"{rel}:{lineno}: service literal outside conventions.py"
                )
            if rel != CONVENTIONS and PORT_PATTERN.search(line):
                violations.append(f"{rel}:{lineno}: port literal")
    mirrors = [
        (root / "contracts", ".json"),
        (UTILITY / "Sources" / "Gateway", ".json"),
        (UTILITY / "Sources" / "Core", "GatewayRuntimeContract.swift"),
    ]
    for directory, pattern in mirrors:
        if pattern.endswith(".swift"):
            candidates = (
                [directory / pattern] if (directory / pattern).is_file() else []
            )
        else:
            candidates = _files(directory, ".json")
        for path in candidates:
            text = path.read_text(encoding="utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                if LEGACY_SERVICE_PATTERN.search(line):
                    violations.append(
                        f"{path.relative_to(root.parent)}:{lineno}: legacy service literal demo-mcp"
                    )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    violations = scan(args.root.resolve())
    for item in violations:
        print(item, file=sys.stderr)
    if violations:
        print(
            f"port/service gate failed: {len(violations)} finding(s)", file=sys.stderr
        )
        return 1
    print("port/service gate ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
