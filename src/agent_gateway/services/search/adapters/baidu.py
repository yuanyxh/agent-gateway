"""Baidu result parser and jump adapter."""

from __future__ import annotations

import html as htmlmod
import re

from .base import SearchResult, is_ad_url, register_adapter, text
from .jumps import resolve_baidu_jump

_ENGINE_PAGES = (("www.baidu.com", "/s"),)
_SNIPPET_PATTERNS = (
    r'<div[^>]*class="[^"]*c-abstract[^"]*"[^>]*>(.*?)</div>',
    r'<span[^>]*class="[^"]*content-right[^"]*"[^>]*>(.*?)</span>',
    r'<div[^>]*class="[^"]*c-span-last[^"]*"[^>]*>(.*?)</div>',
)


def _summary(block: str) -> str:
    for pattern in _SNIPPET_PATTERNS:
        hit = re.search(pattern, block, re.DOTALL)
        if hit:
            return text(hit.group(1))
    return ""


def parse_baidu(raw: str) -> list[SearchResult]:
    out = []
    for block in re.findall(
        r'<div[^>]*class="result[^"]*c-container[^"]*".*?'
        r'(?=<div[^>]*class="result[^"]*c-container|</body>)',
        raw,
        re.DOTALL,
    ):
        m = re.search(
            r'<h3[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL
        )
        if not m:
            continue
        href = htmlmod.unescape(m.group(1)).strip()
        if is_ad_url(href):
            continue
        mu = re.search(r'\smu="([^"]*)"', block)
        url = htmlmod.unescape(mu.group(1)).strip() if mu else href
        if is_ad_url(url) or not url.startswith("http"):
            continue
        title = text(m.group(2))
        if not title:
            continue
        out.append(
            {
                "title": title,
                "url": url,
                "date": "",
                "snippet": _summary(block)[:200],
            }
        )
    return out


register_adapter(
    "baidu", parse_baidu, engine_pages=_ENGINE_PAGES, resolve_jump=resolve_baidu_jump
)
