"""User-defined retrieval synonym expansion.

Users configure `mcp.synonyms` (env `MCP_SYNONYMS`): keys match raw query terms,
values are split on whitespace and appended to the retrieval terms. No built-in
table is provided.
"""

from __future__ import annotations

import json

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging

logger = setup_logging("synonyms")

#: Env name for the user synonym map (cross-language contract with Swift
#: `MCPProcessManager.synonymsEnvKey`, asserted by the contract script).
SYNONYMS_ENV_KEY = "MCP_SYNONYMS"

#: Parse cache; env is fixed at process start, so the first read is reused.
_merged: dict[str, str] | None = None


def load_synonyms() -> dict[str, str]:
    """Return the user-defined synonym map; empty when none is configured."""
    global _merged
    if _merged is not None:
        return _merged

    merged: dict[str, str] = {}
    raw = config.mcp_synonyms_text().strip()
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

    _merged = merged
    return _merged
