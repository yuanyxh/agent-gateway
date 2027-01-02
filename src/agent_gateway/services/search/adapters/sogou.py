"""Sogou result parser and jump adapter."""

from __future__ import annotations

import html as htmlmod
import re

from .base import SearchResult, register_adapter, snippet_limit, text
from .jumps import resolve_sogou_jump

_ENGINE_PAGES = (("www.sogou.com", "/sogou"), ("www.sogou.com", "/web"))


def parse_sogou(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(
        r'<div class="vrwrap".*?(?=<div class="vrwrap"|</body>|\Z)', raw, re.DOTALL
    ):
        m = re.search(
            r'<h3[^>]*class="vr-title[^"]*"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            re.DOTALL,
        )
        if not m:
            continue
        url = htmlmod.unescape(m.group(1))
        if url.startswith("/link"):
            url = "https://www.sogou.com" + url
        if not url.startswith("http"):
            continue
        snippet = ""
        p = re.search(
            r'<(?:p|div)[^>]*class="[^"]*space-txt[^"]*"[^>]*>(.*?)</(?:p|div)>',
            block,
            re.DOTALL,
        )
        if p:
            snippet = text(p.group(1))
        out.append(
            {
                "title": text(m.group(2)),
                "url": url,
                "date": "",
                "snippet": snippet[: snippet_limit()],
            }
        )
    return out


register_adapter(
    "sogou",
    parse_sogou,
    engine_pages=_ENGINE_PAGES,
    resolve_jump=resolve_sogou_jump,
)
