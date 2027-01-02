"""DuckDuckGo HTML result parser adapter."""

from __future__ import annotations

import re

from .base import SearchResult, register_adapter, snippet_limit, text, unredirect

_ENGINE_PAGES = (("html.duckduckgo.com", "/html/"),)


def parse_duckduckgo(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(
        r'<div class="result[^"]*".*?</div>\s*</div>', raw, re.DOTALL
    ):
        m = re.search(
            r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            re.DOTALL,
        )
        if not m:
            continue
        url = unredirect(m.group(1))
        if not url.startswith("http"):
            continue
        snippet = ""
        hit = re.search(r'<a class="result__snippet"[^>]*>(.*?)</a>', block, re.DOTALL)
        if hit:
            snippet = text(hit.group(1))
        out.append(
            {
                "title": text(m.group(2)),
                "url": url,
                "date": "",
                "snippet": snippet[: snippet_limit()],
            }
        )
    return out


register_adapter("duckduckgo", parse_duckduckgo, engine_pages=_ENGINE_PAGES)
