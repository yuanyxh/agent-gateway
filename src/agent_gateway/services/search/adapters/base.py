"""Shared protocol and generic filters for search engine adapters."""

from __future__ import annotations

import html as htmlmod
import json
import os
import re
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Protocol, TypeAlias

from agent_gateway.core import config
from agent_gateway.core.config_defaults import SEARCH_AD_FILTERS
from agent_gateway.services.retrieval import tuning

SearchResult: TypeAlias = dict[str, Any]
ParseFn: TypeAlias = Callable[[str], list[SearchResult]]
JumpFn: TypeAlias = Callable[[str], str]


class SearchAdapter(Protocol):
    name: str
    engine_pages: tuple[tuple[str, str], ...]
    parse: ParseFn
    resolve_jump: JumpFn | None


_REGISTRY: dict[str, Any] = {}
_ENGINE_PAGES: list[tuple[str, str]] = [
    ("www.google.com", "/search"),
    ("google.com", "/search"),
]


def register_adapter(
    name: str,
    parse: ParseFn,
    engine_pages: tuple[tuple[str, str], ...] = (),
    resolve_jump: JumpFn | None = None,
) -> None:
    _REGISTRY[name] = type(
        "RegisteredAdapter",
        (),
        {
            "name": name,
            "engine_pages": engine_pages,
            "parse": staticmethod(parse),
            "resolve_jump": staticmethod(resolve_jump) if resolve_jump else None,
        },
    )()
    for host, path in engine_pages:
        if (host, path) not in _ENGINE_PAGES:
            _ENGINE_PAGES.append((host, path))


def adapters() -> dict[str, Any]:
    return dict(_REGISTRY)


def parsers() -> dict[str, ParseFn]:
    return {name: adapter.parse for name, adapter in _REGISTRY.items()}


def jump_resolvers() -> dict[str, JumpFn]:
    return {
        name: adapter.resolve_jump
        for name, adapter in _REGISTRY.items()
        if adapter.resolve_jump is not None
    }


def engine_pages() -> tuple[tuple[str, str], ...]:
    return tuple(_ENGINE_PAGES)


def is_engine_page(url: str) -> bool:
    parts = urllib.parse.urlparse(url.lower())
    return any(
        parts.netloc == host and parts.path.startswith(path)
        for host, path in _ENGINE_PAGES
    )


class _LiveParsers(Mapping[str, ParseFn]):
    def __getitem__(self, key: str) -> ParseFn:
        return parsers()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(parsers())

    def __len__(self) -> int:
        return len(parsers())


def _ad_filters_raw() -> object:
    env_raw = os.environ.get("GATEWAY_SEARCH_ENGINES", "").strip()
    if env_raw:
        try:
            parsed = json.loads(env_raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "adFilters" in parsed:
            return parsed["adFilters"]
    return config.yaml_value("search.engines.adFilters", SEARCH_AD_FILTERS)


_AD_CACHE: tuple[tuple[str, ...], list[re.Pattern[str]]] | None = None


def _ad_patterns() -> list[re.Pattern[str]]:
    raw = _ad_filters_raw()
    if not isinstance(raw, list):
        raw = SEARCH_AD_FILTERS
    cleaned = [str(item).strip() for item in raw if str(item).strip()]
    key = tuple(cleaned)
    global _AD_CACHE
    if _AD_CACHE is not None and _AD_CACHE[0] == key:
        return _AD_CACHE[1]
    out: list[re.Pattern[str]] = []
    for pattern in cleaned:
        try:
            out.append(re.compile(pattern, re.IGNORECASE))
        except re.error:
            continue
    _AD_CACHE = (key, out)
    return out


def is_ad_url(url: str) -> bool:
    if not url:
        return True
    return any(pattern.search(url) for pattern in _ad_patterns())


def text(fragment: str) -> str:
    fragment = re.sub(r"<!--.*?-->", "", fragment, flags=re.DOTALL)
    fragment = re.sub(
        r"<(script|style)\b.*?</\1>", "", fragment, flags=re.DOTALL | re.I
    )
    return htmlmod.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def unredirect(url: str) -> str:
    if url.startswith("/url?q="):
        return url[8:].split("&")[0]
    if "uddg=" in url:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return q.get("uddg", [url])[0]
    return url


def snippet_limit() -> int:
    return max(1, tuning.int_value("search.snippetMaxChars", 200))
