"""Wikipedia API adapter (extract, search and language links)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from typing import Any

from agent_gateway.services.fetch import http
from agent_gateway.services.retrieval import tuning

WIKI_LANGS = ("zh", "en")
_WIKI_GAP = 1.2
_wiki_clock = [0.0]
WIKI_UA = "agent-gateway/0.1 (personal use)"


def _wiki_get(url: str, retries: int = 2) -> dict[str, Any]:
    gap = tuning.float_value("search.wikiGap", _WIKI_GAP)
    for attempt in range(retries + 1):
        wait = gap - (time.monotonic() - _wiki_clock[0])
        if wait > 0:
            time.sleep(wait)
        _wiki_clock[0] = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": WIKI_UA})
        try:
            with urllib.request.urlopen(req, timeout=http.TIMEOUT) as resp:
                payload: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
                return payload
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == retries:
                raise
            time.sleep(3.0 * (attempt + 1))
        except Exception:
            if attempt == retries:
                raise
            time.sleep(1.5 * (attempt + 1))
    return {}


def _wiki_extract(title: str, lang: str) -> dict[str, Any] | None:
    url = (
        f"https://{lang}.wikipedia.org/w/api.php?action=query&prop=extracts"
        f"&explaintext=1&redirects=1&format=json&titles={urllib.parse.quote(title)}"
    )
    for p in _wiki_get(url).get("query", {}).get("pages", {}).values():
        if p.get("extract", "").strip():
            return {
                "title": p["title"],
                "lang": lang,
                "extract": p["extract"],
                "url": f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(p['title'])}",
            }
    return None


def _overlap(a: str, b: str) -> int:
    best = 0
    for i in range(len(a)):
        for j in range(i + best + 1, len(a) + 1):
            if a[i:j] in b:
                best = j - i
            else:
                break
    return best


def _wiki_title_for(term: str, lang: str) -> str | None:
    url = (
        f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search"
        f"&srsearch={urllib.parse.quote(term)}&format=json&srlimit=5"
    )
    for h in _wiki_get(url).get("query", {}).get("search", []):
        title: str = h["title"]
        required = max(
            1, min(len(term), tuning.int_value("search.wikiTitleOverlapChars", 4))
        )
        if _overlap(term.lower(), title.lower()) >= required:
            return title
    return None


def _wiki_langlink(title: str, src: str, dst: str) -> str | None:
    url = (
        f"https://{src}.wikipedia.org/w/api.php?action=query&prop=langlinks"
        f"&lllang={dst}&redirects=1&format=json&titles={urllib.parse.quote(title)}"
    )
    for p in _wiki_get(url).get("query", {}).get("pages", {}).values():
        links = p.get("langlinks") or []
        if links:
            link: str = links[0]["*"]
            return link
    return None


def _wiki_find(term: str, lang: str) -> dict[str, Any] | None:
    hit = _wiki_extract(term, lang)
    if hit:
        return hit
    alt = _wiki_title_for(term, lang)
    return _wiki_extract(alt, lang) if alt else None


def _wiki_lookup(
    term: str, langs: Sequence[str], min_chars: int
) -> dict[str, Any] | None:
    hit = None
    for lang in langs:
        hit = _wiki_find(term, lang)
        if hit:
            break
    if not hit or len(hit["extract"]) >= min_chars:
        return hit
    for other in langs:
        if other == hit["lang"]:
            continue
        alt_title = _wiki_langlink(hit["title"], hit["lang"], other)
        if not alt_title:
            continue
        alt = _wiki_extract(alt_title, other)
        if alt and len(alt["extract"]) > len(hit["extract"]):
            return alt
    return hit


def wiki(
    term: str, langs: Sequence[str] = WIKI_LANGS, min_chars: int | None = None
) -> dict[str, Any] | None:
    """Return the authoritative extract for a concept, or None."""
    if min_chars is None:
        min_chars = tuning.int_value("search.wikiMinChars", 600)
    try:
        return _wiki_lookup(term, langs, min_chars)
    except Exception:
        return None
