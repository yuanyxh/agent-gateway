"""Engine-specific redirect and jump resolution adapters."""

from __future__ import annotations

import html as htmlmod
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.message import Message
from types import ModuleType
from typing import IO

from agent_gateway.services.fetch import http

from . import base
from .base import SearchResult


def _platform() -> ModuleType:
    from agent_gateway.services.search import engines

    return engines


def _marginalia_retry(raw: str, deadline: float | None = None) -> str:
    if "barraged by queries" not in raw.lower():
        return raw
    match = re.search(r'href="(/search\?[^"]+sst=[^"]+)"', raw)
    if not match:
        return raw
    remaining = 2.0 if deadline is None else deadline - time.monotonic()
    if remaining <= 2.0:
        return raw
    time.sleep(2.0)
    try:
        engines = _platform()
        _, retried, _ = engines._get(
            "https://old-search.marginalia.nu" + htmlmod.unescape(match.group(1)),
            "marginalia",
            timeout=max(1, int(min(engines._search_timeout(), remaining - 2.0))),
            retries=0,
            deadline=deadline,
        )
        return str(retried)
    except Exception:
        return raw


def resolve_sogou_jump(url: str) -> str:
    try:
        raw = _platform().fetch(url, "sogou", timeout=8)
    except Exception:
        return url
    m = re.search(r"location\.replace\(\s*[\"']([^\"']+)[\"']", raw)
    return htmlmod.unescape(m.group(1)) if m else url


def resolve_baidu_jump(url: str) -> str:
    try:
        final, _, _ = http.get_text(
            url,
            profile="baidu",
            headers=_platform()._headers("baidu"),
            timeout=8,
            retries=0,
            rate_key="baidu:jump",
            interval=0.5,
        )
        if final.startswith("http") and "baidu.com/link" not in final:
            return final
    except Exception:
        pass
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _google_location(url: str) -> str:
    try:
        request = urllib.request.Request(url, headers=_platform()._headers("google"))
        with _NO_REDIRECT_OPENER.open(request, timeout=8) as response:
            location: str = response.headers.get("Location", "")
            return location
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            return exc.headers.get("Location", "")
        return ""
    except Exception:
        return ""


def resolve_google_jump(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.endswith("google.com") and parsed.path == "/url":
        target = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
        if target.startswith("http"):
            return target
    final = _google_location(url)
    if final.startswith("http") and "google.com/url" not in final:
        return final
    return url


def resolve_one_jump(result: SearchResult) -> str:
    engine = str(result.get("engine") or "")
    registered = base.jump_resolvers().get(engine)
    if registered is not None:
        return registered(result["url"])
    resolvers = {
        "google": resolve_google_jump,
        "sogou": resolve_sogou_jump,
        "baidu": resolve_baidu_jump,
    }
    return resolvers.get(engine, resolve_baidu_jump)(result["url"])


def is_jump_url(url: str) -> bool:
    return "/link?url=" in url or "baidu.com/link?" in url or "google.com/url?" in url


def resolve_jumps(
    results: list[SearchResult], deadline: float | None = None
) -> list[SearchResult]:
    targets = [r for r in results if is_jump_url(r["url"])]
    if not targets:
        return results
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 1.0:
        return results
    pool = ThreadPoolExecutor(max_workers=3)
    futures = {pool.submit(resolve_one_jump, r): r for r in targets}
    try:
        for future in as_completed(futures, timeout=remaining):
            r = futures[future]
            try:
                r["url"] = future.result()
            except Exception:
                pass
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results
