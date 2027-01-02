"""Brave result parser adapter."""

from __future__ import annotations

import re

from .base import SearchResult, register_adapter, snippet_limit, text

_ENGINE_PAGES = (("search.brave.com", "/search"),)


def parse_brave(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(
        r'<div class="snippet[^"]*".*?</div>\s*</div>', raw, re.DOTALL
    ):
        m = re.search(
            r'<a[^>]*class="result-header"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            re.DOTALL,
        ) or re.search(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not m or not m.group(1).startswith("http"):
            continue
        snippet = ""
        hit = re.search(
            r'<p class="snippet-description[^"]*"[^>]*>(.*?)</p>', block, re.DOTALL
        )
        if hit:
            snippet = text(hit.group(1))
        date = ""
        dm = re.search(r'<time[^>]*datetime="([^"]*)"', block, re.DOTALL)
        if dm:
            date = dm.group(1)[:10]
        out.append(
            {
                "title": text(m.group(2)),
                "url": m.group(1),
                "date": date,
                "snippet": snippet[: snippet_limit()],
            }
        )
    return out


register_adapter("brave", parse_brave, engine_pages=_ENGINE_PAGES)
