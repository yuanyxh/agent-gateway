"""Schedule one background graph rebuild per project.

Queries never scan the tree. They ask for a timer; the timer checks the indexer
registry again, takes ``refresh.lock`` and lets ``project_scan.sync`` decide
whether the graph is actually stale.
"""

from __future__ import annotations

import fcntl
import logging
import os
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from agent_gateway.core import project_paths
from agent_gateway.core.tenant import bind_tenant_context
from agent_gateway.services.graph import indexer_marker
from agent_gateway.services.graph.constants import ENGINE_VERSION, SCHEMA_VERSION

REFRESH_DELAY_SECONDS = 30.0
REFRESH_LOCK_NAME = "refresh.lock"

logger = logging.getLogger(__name__)

_TIMERS: dict[str, threading.Timer] = {}
_TIMERS_LOCK = threading.Lock()


def _lock_path(root: str, context: Any | None = None) -> Path:
    return project_paths.project_state_dir(root, context) / REFRESH_LOCK_NAME


def _timer_key(root: str, entry: Any | None = None) -> str:
    if entry is None:
        return root
    return (
        f"{getattr(entry, 'tenant_id', '')}:{getattr(entry, 'project_id', '')}:{root}"
    )


def schedule_project_graph_refresh(
    root: str,
    delay: float = REFRESH_DELAY_SECONDS,
    *,
    context: Any | None = None,
) -> bool:
    """Schedule a rebuild unless an indexer or an existing timer is active."""
    from agent_gateway.core.project_registry import (
        ProjectPathDenied,
        resolve_project_path,
    )
    from agent_gateway.core.tenant import current_tenant_context

    ctx = context if context is not None else current_tenant_context()
    entry = None
    if ctx is not None:
        try:
            entry = resolve_project_path(ctx, root)
        except ProjectPathDenied:
            return False
        root = entry.root
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        return False
    if indexer_marker.has_active(root):
        return False
    key = _timer_key(root, entry)
    with _TIMERS_LOCK:
        timer = _TIMERS.get(key)
        if timer is not None and timer.is_alive():
            return False
        timer = threading.Timer(
            delay,
            _run_refresh,
            args=(root,),
            kwargs={
                "context": ctx,
                "project_id": entry.project_id if entry is not None else "",
            },
        )
        timer.daemon = True
        _TIMERS[key] = timer
        timer.start()
    return True


def _run_refresh(
    root: str,
    *,
    context: Any | None = None,
    project_id: str = "",
) -> None:
    bound = bind_tenant_context(context) if context is not None else nullcontext()
    with bound:
        _run_refresh_impl(root, context=context, project_id=project_id)


def _run_refresh_impl(
    root: str,
    *,
    context: Any | None = None,
    project_id: str = "",
) -> None:
    lock_handle = None
    timer_key = root
    try:
        if context is not None and project_id:
            from agent_gateway.core.project_registry import (
                ProjectPathDenied,
                resolve_project_path,
            )

            try:
                entry = resolve_project_path(context, project_id)
            except ProjectPathDenied:
                return
            root = entry.root
            timer_key = _timer_key(root, entry)
        if indexer_marker.has_active(root):
            return
        project_paths.ensure_state_dir(root, context)
        lock_handle = open(_lock_path(root, context), "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        if indexer_marker.has_active(root):
            return
        from agent_gateway.services.graph import project_scan

        project_scan.sync(root, ENGINE_VERSION, SCHEMA_VERSION)
    except Exception:
        logger.exception("project graph refresh failed: %s", root)
    finally:
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_handle.close()
        with _TIMERS_LOCK:
            _TIMERS.pop(timer_key, None)
            _TIMERS.pop(root, None)
