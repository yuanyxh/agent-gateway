"""Project-local gateway state: graph cache under `.agent-gateway/`."""

from __future__ import annotations

import os
from pathlib import Path

from agent_gateway.core import config

DEFAULT_STATE_DIR = ".agent-gateway"
GRAPH_DB = "graph.sqlite"
PROJECT_CONFIG = "config.json"


def _name() -> str:
    raw = (os.environ.get("GATEWAY_PROJECT_DIR") or "").strip()
    if raw:
        return raw
    node = config.raw("graph.stateDir", DEFAULT_STATE_DIR)
    return node if isinstance(node, str) and node.strip() else DEFAULT_STATE_DIR


def project_state_dir(project_root: str) -> Path:
    raw = _name()
    candidate = Path(os.path.expanduser(raw))
    if candidate.is_absolute():
        return candidate
    return Path(os.path.abspath(project_root)) / candidate


def graph_db_path(project_root: str) -> Path:
    return project_state_dir(project_root) / GRAPH_DB


def ensure_state_dir(project_root: str) -> Path:
    target = project_state_dir(project_root)
    os.makedirs(target, exist_ok=True)
    return target
