"""Usage recording configuration and shared logger."""

from __future__ import annotations

import os

from agent_gateway.core import config, storage
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.proxy.proxy_client import ClientText, load_client_text

API_USAGE_RETENTION_DAYS = 90
TOOL_OUTPUT_RETENTION_DAYS = 5
GATEWAY_LOG_SIZE_THRESHOLD = 512 * 1024
GATEWAY_LOG_RETENTION_DAYS = 90

#: Per-message caps kept from the original extraction behavior.
INPUT_PREVIEW_MESSAGE_CHARS = 200
ACTUAL_USER_INPUT_MESSAGE_CHARS = 500
#: Total caps for the persisted preview fields in ``token_usage.sqlite``.
INPUT_PREVIEW_MAX_CHARS = 1000
ACTUAL_USER_INPUT_MAX_CHARS = 2000
#: Appended when the joined preview exceeds its total cap.
PREVIEW_TRUNCATION_ELLIPSIS = "…"
#: Only core exchanges persist the full actual user input.
ACTUAL_USER_INPUT_STOP_REASON = "end_turn"


def db_dir(context: TenantContext | None = None) -> str:
    if context is not None:
        return context.root
    bound = current_tenant_context()
    ctx = bound if bound is not None else TenantContext.default_local()
    return ctx.root


def db_path(context: TenantContext | None = None) -> str:
    return os.path.join(db_dir(context), storage.TOKEN_USAGE_DB)


def tool_output_db_path(context: TenantContext | None = None) -> str:
    return os.path.join(db_dir(context), storage.TOOL_OUTPUT_DB)


def client_text(context: TenantContext | None = None) -> ClientText:
    return load_client_text(config.proxy_client_text_text(context))


logger = setup_logging("token_proxy", json_format=True)
