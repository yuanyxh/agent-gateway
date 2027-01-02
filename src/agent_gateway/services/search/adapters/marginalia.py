"""Marginalia result parser adapter."""

from __future__ import annotations

import html as htmlmod
import re

from .base import SearchResult, register_adapter, snippet_limit, text

_ENGINE_PAGES = (("old-search.marginalia.nu", "/search"),)


def parse_marginalia(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(
        r'<section[^>]*class="[^"]*search-result[^"]*".*?</section>', raw, re.DOTALL
    ):
        m = re.search(
            r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL
        )
        if not m or not m.group(1).startswith("http"):
            continue
        snippet = ""
        hit = re.search(r'<p class="description"[^>]*>(.*?)</p>', block, re.DOTALL)
        if hit:
            snippet = text(hit.group(1))
        out.append(
            {
                "title": text(m.group(2)),
                "url": htmlmod.unescape(m.group(1)),
                "date": "",
                "snippet": snippet[: snippet_limit()],
            }
        )
    return out


register_adapter("marginalia", parse_marginalia, engine_pages=_ENGINE_PAGES)
