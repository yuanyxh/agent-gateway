"""Usage field path resolution."""

from __future__ import annotations

from agent_gateway.core.observability import Event
import json
import re
from datetime import datetime, timezone
from typing import Any

from agent_gateway.llm import client as llm_client
from agent_gateway.core.db import conn as dbconn
from agent_gateway.core.tenant import TenantContext


from agent_gateway.services.proxy.usage_constants import (
    client_text,
    db_path,
    logger,
)

_TAG_RE_CACHE: dict[tuple[str, ...], re.Pattern[str]] = {}


def _tag_re(context: TenantContext | None = None) -> re.Pattern[str]:
    tags = client_text(context).injected_tags
    cached = _TAG_RE_CACHE.get(tags)
    if cached is None:
        cached = re.compile(
            r"</?(?:" + "|".join(re.escape(t) for t in tags) + r")\b[^>]*>",
            re.IGNORECASE,
        )
        _TAG_RE_CACHE[tags] = cached
    return cached


def strip_client_tags(text: str, context: TenantContext | None = None) -> str:
    return _tag_re(context).sub("", text)


class UsageFieldResolver:
    """Locate the usage field path from the response structure, never the model name."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _load_from_db(
        self, provider: str, model: str, context: TenantContext | None = None
    ) -> dict[str, Any] | None:
        try:
            with dbconn(db_path(context)) as conn:
                row = conn.execute(
                    "SELECT input_path, output_path, cache_read_path, cache_write_path "
                    "FROM usage_field_cache WHERE provider=? AND model=?",
                    (provider, model),
                ).fetchone()
            if row:
                return {
                    "input_path": row[0],
                    "output_path": row[1],
                    "cache_read_path": row[2],
                    "cache_write_path": row[3],
                }
        except Exception:
            pass
        return None

    def _save_to_db(
        self,
        provider: str,
        model: str,
        paths: dict[str, Any],
        context: TenantContext | None = None,
    ) -> None:
        try:
            with dbconn(db_path(context)) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO usage_field_cache "
                    "(provider, model, input_path, output_path, cache_read_path, cache_write_path, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        provider,
                        model,
                        paths.get("input_path", ""),
                        paths.get("output_path", ""),
                        paths.get("cache_read_path", ""),
                        paths.get("cache_write_path", ""),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
        except Exception:
            pass

    async def _ask_model(
        self, sample_response: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Call the main model to identify the usage field path."""
        if not llm_client.is_configured():
            return None

        prompt = (
            "Analyze this API response JSON and identify the exact field paths for token usage. "
            "Return ONLY a JSON object with these keys: "
            "input_path, output_path, cache_read_path, cache_write_path. "
            "Each value is a dot-separated path like 'usage.input_tokens'. "
            "If a field doesn't exist, use empty string.\n\n"
            "Note: streaming SSE responses may nest usage under 'delta', "
            "e.g. delta.usage.input_tokens. Use the ACTUAL structure in the sample.\n\n"
            f"Response sample:\n{json.dumps(sample_response, indent=2)[:2000]}"
        )

        raw = await llm_client.achat(
            prompt,
            temperature=0,
            max_tokens=300,
            timeout=15,
            label="usage_resolver_ask_failed",
        )
        return llm_client.parse_json(raw)

    def _get_by_path(self, obj: dict[str, Any], path: str) -> Any:
        """Get a value by dot-separated path."""
        if not path:
            return None
        parts = path.split(".")
        cur = obj
        for p in parts:
            if isinstance(cur, dict) and p in cur:
                cur = cur[p]
            else:
                return None
        return cur

    async def resolve(
        self,
        response_body: dict[str, Any],
        provider: str = "default",
        *,
        context: TenantContext | None = None,
    ) -> dict[str, int]:
        """Resolve usage fields and return token counts."""
        model = response_body.get("model", "unknown")
        root = (context if context is not None else TenantContext.default_local()).root
        key = (provider, model, root)

        paths = self._cache.get(key) or self._load_from_db(provider, model, context)

        if not paths:
            usage_data = response_body.get("usage", {})
            if isinstance(usage_data, dict):
                if "input_tokens" in usage_data:
                    paths = {
                        "input_path": "usage.input_tokens",
                        "output_path": "usage.output_tokens",
                        "cache_read_path": "usage.cache_read_input_tokens",
                        "cache_write_path": "usage.cache_creation_input_tokens",
                    }
                elif "prompt_tokens" in usage_data:
                    paths = {
                        "input_path": "usage.prompt_tokens",
                        "output_path": "usage.completion_tokens",
                        "cache_read_path": "usage.prompt_tokens_details.cached_tokens",
                        "cache_write_path": "",
                    }
            if paths:
                self._cache[key] = paths
                self._save_to_db(provider, model, paths, context)

        if not paths:
            # First time seeing this model; call the model to identify
            paths = await self._ask_model(response_body)
            if paths:
                self._cache[key] = paths
                self._save_to_db(provider, model, paths, context)
                logger.info(
                    json.dumps(
                        {
                            "msg": Event.USAGE_RESOLVER_NEW_MODEL,
                            "model": model,
                            "paths": paths,
                        }
                    )
                )
            else:
                # Cannot identify; return zero values
                return self._zero_usage()

        # Extract values using the cached paths
        usage: dict[str, int] = {
            "input_tokens": self._safe_int(
                self._get_by_path(response_body, paths.get("input_path", ""))
            ),
            "output_tokens": self._safe_int(
                self._get_by_path(response_body, paths.get("output_path", ""))
            ),
            "cache_read_tokens": self._safe_int(
                self._get_by_path(response_body, paths.get("cache_read_path", ""))
            ),
            "cache_write_tokens": self._safe_int(
                self._get_by_path(response_body, paths.get("cache_write_path", ""))
            ),
        }

        # If all extracted values are 0, the paths may be stale; refresh once
        if all(v == 0 for v in usage.values()):
            refreshed_paths = await self._ask_model(response_body)
            if refreshed_paths and refreshed_paths != paths:
                self._cache[key] = refreshed_paths
                self._save_to_db(provider, model, refreshed_paths, context)
                usage = {
                    "input_tokens": self._safe_int(
                        self._get_by_path(
                            response_body, refreshed_paths.get("input_path", "")
                        )
                    ),
                    "output_tokens": self._safe_int(
                        self._get_by_path(
                            response_body, refreshed_paths.get("output_path", "")
                        )
                    ),
                    "cache_read_tokens": self._safe_int(
                        self._get_by_path(
                            response_body, refreshed_paths.get("cache_read_path", "")
                        )
                    ),
                    "cache_write_tokens": self._safe_int(
                        self._get_by_path(
                            response_body, refreshed_paths.get("cache_write_path", "")
                        )
                    ),
                }
                logger.info(
                    json.dumps(
                        {
                            "msg": Event.USAGE_RESOLVER_REFRESHED,
                            "model": model,
                            "new_paths": refreshed_paths,
                        }
                    )
                )

        return usage

    @staticmethod
    def _safe_int(val: Any) -> int:
        if val is None:
            return 0
        try:
            return int(val)
        except (ValueError, TypeError):
            return 0

    @staticmethod
    def _zero_usage() -> dict[str, int]:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        }


resolver = UsageFieldResolver()
