#!/usr/bin/env python3
"""Memory-summary pipeline entry point.

Triggered by the Utility TaskScheduler; delegates to the maintenance protocol
adapters `wiki` and `rules` through the unified runner.
"""

import json
import sys

from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.core.tenant import TenantError, bind_tenant_context, tenant_from_env
from agent_gateway.services.maintenance.adapters.sediment import _all_groups_written
from agent_gateway.services.maintenance.runner import run_maintenance
from agent_gateway.services.summarize.summary_llm import write_error_log
from agent_gateway.services.summarize import summary_llm as sum_llm

logger = _log_setup("summarize")

__all__ = ["_all_groups_written", "main"]


def main() -> None:
    try:
        context = tenant_from_env()
    except TenantError as exc:
        logger.error(
            json.dumps(
                {
                    "msg": "startup_failed",
                    "error_code": "tenant_invalid",
                    "error": str(exc),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(2)
    with bind_tenant_context(context):
        _run_main()


def _run_main() -> None:
    if not sum_llm.is_llm_configured():
        write_error_log("LLM model not configured (ai.model)", code="CONFIG")
        print("❌ LLM model not configured (ai.model)")
        return
    from agent_gateway.core.platform import PlatformLockBusy

    try:
        wiki = run_maintenance("wiki")
    except PlatformLockBusy as exc:
        print(
            "WIKI_ADAPTER="
            + json.dumps(
                {
                    "adapter": "wiki",
                    "status": "failed",
                    "error_items": [
                        {"phase": "", "reason_code": "lock_busy", "error": str(exc)}
                    ],
                },
                ensure_ascii=False,
            )
        )
        return
    print("WIKI_ADAPTER=" + json.dumps(wiki.to_dict(), ensure_ascii=False, default=str))
    if wiki.error_items:
        return
    try:
        rules = run_maintenance("rules")
    except PlatformLockBusy as exc:
        print(
            "RULES_ADAPTER="
            + json.dumps(
                {
                    "adapter": "rules",
                    "status": "failed",
                    "error_items": [
                        {"phase": "", "reason_code": "lock_busy", "error": str(exc)}
                    ],
                },
                ensure_ascii=False,
            )
        )
        return
    print(
        "RULES_ADAPTER=" + json.dumps(rules.to_dict(), ensure_ascii=False, default=str)
    )


if __name__ == "__main__":
    main()
