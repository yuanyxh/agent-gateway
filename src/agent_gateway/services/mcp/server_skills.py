"""Compatibility skill helpers; implementation lives in services.protocol.skills."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from mcp.server import MCPServer

from agent_gateway.services.protocol import skills as _skills
from agent_gateway.services.protocol.skills import (
    SKILL_SKIP_DIRS,
    find_skill_dir,
    normalize_name,
    parse_skill_frontmatter,
    skills_dir,
)

__all__ = [
    "SKILL_SKIP_DIRS",
    "find_skill_dir",
    "normalize_name",
    "parse_skill_frontmatter",
    "register_skill_tools",
    "scan_skills",
    "skills_dir",
]


def scan_skills() -> dict[str, dict[str, str]]:
    return _skills.scan_skills()


def _skill_reader(name: str) -> Callable[[], Awaitable[str]]:
    return _skills._skill_reader(name, scan_skills)


def _current_skills() -> dict[str, dict[str, str]]:
    return scan_skills()


def register_skill_tools(mcp: MCPServer) -> None:
    _skills.register_skill_tools(mcp, _current_skills)
