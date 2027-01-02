"""Bing result parser adapter."""

from __future__ import annotations

import re

from .base import SearchResult, register_adapter, snippet_limit, text

_ENGINE_PAGES = (("www.bing.com", "/search"), ("cn.bing.com", "/search"))


def parse_bing(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(r'<li class="b_algo".*?</li>', raw, re.DOTALL):
        m = re.search(
            r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL
        )
        if not m or not m.group(1).startswith("http"):
            continue
        snippet = ""
        p = re.search(r"<p[^>]*>(.*?)</p>", block, re.DOTALL)
        if p:
            snippet = text(p.group(1))
        md = re.search(r"\d{4}年\d{1,2}月\d{1,2}日", snippet)
        out.append(
            {
                "title": text(m.group(2)),
                "url": m.group(1),
                "date": md.group(0) if md else "",
                "snippet": snippet[: snippet_limit()],
            }
        )
    return out


register_adapter("bing", parse_bing, engine_pages=_ENGINE_PAGES)
