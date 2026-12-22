"""The gateway must not depend on its former host name."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "agent_gateway"

IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+utility\b", re.MULTILINE)
HOST_PATH_TOKENS = (
    "UTILITY_",
    ".utility",
    "Sources/Gateway",
    "../utility",
)


class HostCouplingTest(unittest.TestCase):
    def test_no_host_coupling(self) -> None:
        hits: list[str] = []
        for path in sorted(SRC.rglob("*.py")):
            rel = path.relative_to(SRC).as_posix()
            text = path.read_text(encoding="utf-8")
            for token in HOST_PATH_TOKENS:
                if token in text:
                    hits.append(f"{rel}: {token}")
            if IMPORT_RE.search(text):
                hits.append(f"{rel}: imports utility")
        self.assertEqual(hits, [])
