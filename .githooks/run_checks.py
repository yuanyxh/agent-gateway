"""Cross-platform quality gate entry point for hooks and CI."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _tool(name: str) -> str:
    venv = ROOT / ".venv" / "bin" / name
    if venv.is_file():
        return str(venv)
    found = shutil.which(name)
    return found or name


def _run(command: list[str], *, env: dict[str, str] | None = None) -> bool:
    print("+", " ".join(command), flush=True)
    result = subprocess.run(command, cwd=ROOT, env=env, check=False)
    return result.returncode == 0


def run_checks(*, include_tests: bool = False, include_build: bool = False) -> int:
    """Run the shared quality gate; return 0 when all checks pass."""
    python = _tool("python")
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ROOT / "src") + (os.pathsep + existing if existing else "")
    commands = [
        [_tool("ruff"), "format", "--check", "src", "tests", "scripts"],
        [_tool("ruff"), "check", "src", "tests", "scripts"],
        [_tool("mypy")],
        [python, "scripts/check_overfitting.py"],
        [python, "scripts/check_docs.py"],
        [python, "scripts/check_ports.py"],
        [python, "-m", "unittest", "tests.test_platform_guard"],
        [python, "-m", "unittest", "tests.test_observability_identity"],
        [python, "-m", "unittest", "tests.test_p3_claim_authority"],
        [
            python,
            "-c",
            "from agent_gateway.cli.minod import main; raise SystemExit(main())",
            "--check-contracts",
        ],
        [
            python,
            "-c",
            "from agent_gateway.cli.minod import main; raise SystemExit(main())",
            "--check-config-schema",
        ],
    ]
    if (ROOT / "tests" / "eval").is_dir():
        commands.append(
            [
                python,
                "scripts/check_overfitting.py",
                "--include-ignored",
                "--p0-only",
                "--repo",
                "tests/eval",
            ]
        )
    if include_tests:
        commands.append(
            [python, "-m", "unittest", "discover", "-s", "tests", "-t", "."]
        )
    if include_build:
        commands.append([python, "-m", "build"])
    for command in commands:
        if not _run(command, env=env):
            return 1
    return 0


def validate_commit_message(path: Path) -> int:
    """Validate the conventional commit subject line."""
    import re

    first = (
        path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        if path.is_file()
        else ""
    )
    if first.startswith(("Merge ", "Revert ", "fixup! ", "squash! ")):
        return 0
    pattern = r"^(feat|fix|refactor|test|docs|chore|perf|build)(\([^)]+\))?: .+"
    if re.match(pattern, first):
        return 0
    print("commit message must match type(scope): summary", file=sys.stderr)
    print(
        "allowed types: feat fix refactor test docs chore perf build", file=sys.stderr
    )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--all", action="store_true", help="include full unittest suite"
    )
    parser.add_argument("--build", action="store_true", help="include package build")
    parser.add_argument(
        "--commit-msg", type=Path, help="validate a commit message file"
    )
    args = parser.parse_args()
    if args.commit_msg is not None:
        return validate_commit_message(args.commit_msg)
    return run_checks(include_tests=args.all, include_build=args.build)


if __name__ == "__main__":
    raise SystemExit(main())
