"""Search engine adapters: protocol, generic filters and engine-specific parsing."""

from __future__ import annotations

from . import baidu, brave, bing, duckduckgo, jumps, marginalia, sogou, so360, wikipedia
from .base import (
    SearchAdapter,
    SearchResult,
    adapters,
    engine_pages,
    is_ad_url,
    is_engine_page,
    jump_resolvers,
    parsers,
    text,
    unredirect,
)

__all__ = [
    "SearchAdapter",
    "SearchResult",
    "adapters",
    "baidu",
    "bing",
    "brave",
    "duckduckgo",
    "engine_pages",
    "is_ad_url",
    "is_engine_page",
    "jump_resolvers",
    "jumps",
    "marginalia",
    "parsers",
    "so360",
    "sogou",
    "text",
    "unredirect",
    "wikipedia",
]
