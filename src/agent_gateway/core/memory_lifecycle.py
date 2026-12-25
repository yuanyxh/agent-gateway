"""Memory lifecycle constants shared by the MCP server and the summarize script.

Pure constants only: the summarize script runs standalone and must not import
server_constants (which requires QDRANT_PATH at import time).
"""

from __future__ import annotations

from collections.abc import Mapping

# Processed bitmask: bit0 = summarized, bit1 = retired (superseded/deleted).
PROCESSED_FIELD = "processed"
PROCESSED_SUMMARIZED_MASK = 1 << 0
PROCESSED_RETIRED_MASK = 1 << 1
PROCESSED_CONSUMED_MASK = PROCESSED_SUMMARIZED_MASK | PROCESSED_RETIRED_MASK

# Lifecycle status; legacy entries without the field count as active.
STATUS_FIELD = "status"
STATUS_ACTIVE = "active"
STATUS_SUPERSEDED = "superseded"
STATUS_ARCHIVED = "archived"
STATUS_DELETED = "deleted"
STATUS_HIDDEN = (STATUS_SUPERSEDED, STATUS_ARCHIVED, STATUS_DELETED)

SUPERSEDED_BY_FIELD = "superseded_by"
SUPERSEDED_AT_FIELD = "superseded_at"
SUPERSES_FIELD = "supersedes"
REVISION_FIELD = "revision"
ARCHIVED_AT_FIELD = "archived_at"
DISPUTED_AT_FIELD = "disputed_at"
DELETED_AT_FIELD = "deleted_at"

# Cold summaries derived from hot memories; superseding a source marks them stale.
COLD_SOURCE_MEMORY_IDS_FIELD = "source_memory_ids"
COLD_STALE_FIELD = "stale"

# Visibility. mem0 owns the agent scope (payload agent_id); this field is only for
# retrieval filtering, because mem0 drops identity keys written through metadata.
VISIBILITY_FIELD = "visibility"
OWNER_AGENT_FIELD = "owner_agent_id"
EPISODE_FIELD = "episode_id"


def is_public(meta: Mapping[str, object] | None) -> bool:
    """Only public memories may feed shared summaries and consolidation."""
    return str((meta or {}).get(VISIBILITY_FIELD) or "all") == "all"


def _reader_identity(reader: object) -> tuple[str, str, str]:
    if reader is None:
        return "", "", ""
    if isinstance(reader, Mapping):
        return (
            str(reader.get("agent_id") or ""),
            str(reader.get("user_id") or ""),
            str(reader.get("mode") or ""),
        )
    return (
        str(getattr(reader, "agent_id", "") or ""),
        str(getattr(reader, "user_id", "") or ""),
        str(getattr(reader, "mode", "") or ""),
    )


def visible_to(
    meta: Mapping[str, object] | None = None,
    agent_id: str = "",
    *args: object,
    reader: object = None,
    scope_filter: object = None,
    visibility: str | None = None,
) -> bool:
    """Visibility and scope gate; supports legacy `(meta, agent_id)` calls."""
    if not isinstance(meta, Mapping) and meta is not None:
        owner_agent = str(meta)
        owner_scope = str(agent_id or "")
        reader_obj = args[0] if len(args) > 0 else reader
        filt = args[1] if len(args) > 1 else scope_filter
        meta = {
            VISIBILITY_FIELD: visibility
            or str(getattr(reader_obj, "visibility", "") or "all"),
            OWNER_AGENT_FIELD: owner_agent,
            "owner_scope_id": owner_scope,
        }
        agent_id = owner_agent
        reader = reader_obj
        scope_filter = filt
    elif args and scope_filter is None:
        scope_filter = args[0]
    meta = meta or {}
    if scope_filter is not None:
        owner_scope = str(meta.get("owner_scope_id") or meta.get("scope_id") or "")
        vis_scope = str(meta.get("visibility_scope_id") or owner_scope)
        contains = getattr(scope_filter, "contains", None)
        if callable(contains) and (owner_scope or vis_scope):
            if not (contains(owner_scope) or contains(vis_scope)):
                return False
    principal = reader
    if principal is None:
        from agent_gateway.core.scope import current_principal

        principal = current_principal()
    reader_agent, reader_user, reader_mode = _reader_identity(principal)
    if reader_mode == "jwt":
        agent_id = reader_agent or "unknown"
        effective_reader = reader_agent or "unknown"
    else:
        effective_reader = agent_id or "unknown"
    visibility_value = str(meta.get(VISIBILITY_FIELD) or "all")
    if visibility_value == "user-only":
        owner_user = str(meta.get("user_id") or meta.get("owner_user_id") or "")
        if reader_mode == "jwt" and owner_user and reader_user:
            return owner_user == reader_user
        return False
    if visibility_value == "agent-specific":
        owner = str(meta.get(OWNER_AGENT_FIELD) or meta.get("agent_id") or "unknown")
        return owner == effective_reader
    return True
