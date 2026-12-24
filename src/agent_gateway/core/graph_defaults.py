"""Default limits shared by project graph tools and MCP schemas."""

from agent_gateway.core.tool_defaults import arg_default

LOOKUP_DEFAULT_LIMIT = arg_default("project_lookup", "limit")
IMPACT_DEFAULT_LIMIT = arg_default("project_impact", "limit")
IMPACT_DEFAULT_DEPTH = arg_default("project_impact", "depth")
