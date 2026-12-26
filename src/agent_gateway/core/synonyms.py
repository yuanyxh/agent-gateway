"""User-defined retrieval synonym expansion.

Users configure `server.mcp.synonyms` (env `MCP_SYNONYMS`): keys match raw query terms,
values are split on whitespace and appended to the retrieval terms. No built-in
table is provided.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from agent_gateway.core import config
from agent_gateway.core.conventions import CONFIG_FILE_NAME
from agent_gateway.core.log_utils import setup_logging

if TYPE_CHECKING:
    from agent_gateway.core.tenant import TenantContext

logger = setup_logging("synonyms")

#: Env name for the user synonym map (cross-language contract with Swift
#: `MCPProcessManager.synonymsEnvKey`, asserted by the contract script).
SYNONYMS_ENV_KEY = "MCP_SYNONYMS"

#: Parse cache; env is fixed at process start, so the first read is reused.
_merged: dict[str, str] | None = None
_cache: dict[tuple[str, str, float, str], dict[str, str]] = {}


def _cache_key(context: TenantContext | None) -> tuple[str, str, float, str]:
    from pathlib import Path

    from agent_gateway.core.tenant import current_tenant_context

    ctx: TenantContext | None = (
        context if context is not None else current_tenant_context()
    )
    tenant_id = str(ctx.tenant_id) if ctx is not None else "local"
    root = str(ctx.root) if ctx is not None else ""
    mtime = 0.0
    if root:
        for candidate in (CONFIG_FILE_NAME, f"config/{CONFIG_FILE_NAME}"):
            path = Path(root) / candidate
            try:
                if path.is_file():
                    mtime = max(mtime, path.stat().st_mtime)
            except OSError:
                pass
    raw = config.mcp_synonyms_text(ctx).strip()
    return tenant_id, root, mtime, raw


def load_synonyms(context: TenantContext | None = None) -> dict[str, str]:
    """Return the tenant-scoped user-defined synonym map; empty when none configured."""
    global _merged
    key = _cache_key(context)
    cached = _cache.get(key)
    if cached is not None:
        _merged = cached
        return cached

    raw = key[3]
    merged: dict[str, str] = {}
    if raw:
        try:
            user = json.loads(raw)
        except ValueError as e:
            logger.error(
                f"{SYNONYMS_ENV_KEY} is not valid JSON; user synonyms ignored: {e}"
            )
            user = None
        if isinstance(user, dict):
            merged = {str(k): str(v) for k, v in user.items() if str(k).strip()}
        elif user is not None:
            logger.error(
                f"{SYNONYMS_ENV_KEY} is not an object (got {type(user).__name__}); ignored"
            )

    _cache[key] = merged
    _merged = merged
    return merged
