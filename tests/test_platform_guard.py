"""PLT-01 AST guard: platform-specific APIs may live only in the capability layer."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

SLASH_TMP = "/" + "tmp"


ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = (
    ROOT / "src" / "agent_gateway",
    ROOT / "tests",
    ROOT / "scripts",
)
WHITELIST = frozenset(
    {
        ROOT / "src" / "agent_gateway" / "core" / "platform.py",
        ROOT / "src" / "agent_gateway" / "services" / "ipc" / "transport.py",
        ROOT / "tests" / "test_ports_daemon.py",
    }
)
FORBIDDEN_MODULES = frozenset(
    {"fcntl", "resource", "pwd", "grp", "termios", "posixpath", "msvcrt", "winreg"}
)
FORBIDDEN_CALLS = frozenset(
    {
        "os.getuid",
        "os.geteuid",
        "os.chmod",
        "os.kill",
        "asyncio.start_unix_server",
        "asyncio.open_unix_connection",
        "signal.signal",
        "add_signal_handler",
    }
)
FORBIDDEN_LITERALS = (
    SLASH_TMP + "/",
    "~" + "/.Trash",
    "/" + "etc/localtime",
    "/" + "etc/timezone",
    "/" + "usr/sbin/lsof",
    "/" + "usr/sbin/ss",
)


def scan_source(source: str, filename: str) -> list[str]:
    """Return `file:line: reason` violations for one Python source file."""
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in FORBIDDEN_MODULES:
                    violations.append(f"{filename}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in FORBIDDEN_MODULES:
                violations.append(
                    f"{filename}:{node.lineno}: from {node.module} import ..."
                )
        elif isinstance(node, ast.Call):
            target = ast.unparse(node.func)
            if target in FORBIDDEN_CALLS:
                violations.append(f"{filename}:{node.lineno}: call {target}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for literal in FORBIDDEN_LITERALS:
                if literal in node.value:
                    violations.append(f"{filename}:{node.lineno}: hardcoded {literal}")
    return violations


def scan_repo(
    roots: tuple[Path, ...] = SCAN_ROOTS,
    whitelist: frozenset[Path] = WHITELIST,
) -> list[str]:
    """Scan repository Python files, skipping the capability-layer whitelist."""
    violations: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            resolved = path.resolve()
            if resolved in whitelist:
                continue
            try:
                label = str(path.relative_to(ROOT))
            except ValueError:
                label = str(path)
            violations.extend(scan_source(path.read_text(encoding="utf-8"), label))
    return violations


class PlatformGuardTests(unittest.TestCase):
    def test_repo_has_no_platform_violations(self) -> None:
        violations = scan_repo()
        self.assertEqual(violations, [], "\n".join(violations))

    def test_violation_reports_file_and_line(self) -> None:
        source = "import os\ndef f():\n    os.chmod('x', 0o600)\n"
        violations = scan_source(source, "sample.py")
        self.assertEqual(violations, ["sample.py:3: call os.chmod"])

    def test_forbidden_literal_and_module_reported(self) -> None:
        source = f"import fcntl\nP = '{SLASH_TMP}/data'\n"
        violations = scan_source(source, "sample.py")
        self.assertEqual(
            violations,
            ["sample.py:1: import fcntl", f"sample.py:2: hardcoded {SLASH_TMP}/"],
        )

    def test_whitelist_excludes_capability_layer(self) -> None:
        self.assertTrue(all(p.is_file() for p in WHITELIST))


if __name__ == "__main__":
    unittest.main()
