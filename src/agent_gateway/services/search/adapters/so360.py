"""360 Search result parser adapter."""

from __future__ import annotations

import html as htmlmod
import re

from .base import SearchResult, register_adapter, snippet_limit, text

_ENGINE_PAGES = (("www.so.com", "/s"),)


def parse_so360(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(
        r'<li class="res-list[^"]*".*?(?=<li class="res-list|</ol>)', raw, re.DOTALL
    ):
        m = re.search(
            r'<h3[^>]*class="res-title[^"]*"[^>]*>\s*<a\s([^>]*)>(.*?)</a>',
            block,
            re.DOTALL,
        )
        if not m:
            continue
        md = re.search(r'data-mdurl="([^"]+)"', m.group(1))
        href = re.search(r'href="([^"]+)"', m.group(1))
        url = htmlmod.unescape(md.group(1) if md else (href.group(1) if href else ""))
        if not url.startswith("http"):
            continue
        snippet = ""
        p = re.search(
            r'<span[^>]*class="res-list-summary"[^>]*>(.*?)</span>', block, re.DOTALL
        )
        if p:
            snippet = text(p.group(1))
        d = re.search(r"\d{4}年\d{1,2}月\d{1,2}日", snippet)
        out.append(
            {
                "title": text(m.group(2)),
                "url": url,
                "date": d.group(0) if d else "",
                "snippet": snippet[: snippet_limit()],
            }
        )
    return out


register_adapter("so360", parse_so360, engine_pages=_ENGINE_PAGES)
