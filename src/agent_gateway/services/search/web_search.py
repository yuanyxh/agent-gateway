"""Compatibility facade for the three-layer web pipeline.

Layers:
- engine search: :mod:`agent_gateway.services.search.engines`
- fetch: :mod:`agent_gateway.services.fetch.http`
- HTML → Markdown: :mod:`agent_gateway.services.markdown.html`

Existing callers import this module; new code should import the layer it needs
directly. Keeping this facade means the knowledge pipeline, RSS, MCP server,
and offline checks do not need to change during the split.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable, Sequence
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.url_identity import url_id
from agent_gateway.services.fetch import http
from agent_gateway.services.markdown import article as md_article
from agent_gateway.services.markdown import html as md
from agent_gateway.services.search import engines as engine_layer
from agent_gateway.services.search.engines import SEARCH_BUDGET, TIMEOUT

MAX_TOTAL_CHARS = 16000
PAGE_BUDGET = 25.0
PAGE_TIMEOUT = 15
DIAGNOSTIC_MAX_CHARS = 4096

logger = setup_logging("server")


def _clip(text: Any, limit: int) -> str:
    value = str(text)
    return value if len(value) <= limit else value[:limit] + "..."


def _diagnostic_url(url: Any) -> str:
    text = str(url)
    parts = urllib.parse.urlsplit(text)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    clean = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    return _clip(clean, 200)


def _sanitize_engine_status(engines: Any) -> dict[str, Any]:
    if not isinstance(engines, dict):
        return {}
    clean: dict[str, Any] = {}
    for name, info in engines.items():
        key = _clip(name, 60)
        if isinstance(info, dict):
            clean[key] = {
                str(k): (_clip(v, 300) if isinstance(v, str) else v)
                for k, v in info.items()
            }
        else:
            clean[key] = _clip(info, 300) if isinstance(info, str) else info
    return clean


html_to_markdown = md.html_to_markdown
fetch = engine_layer.fetch
wiki = engine_layer.wiki
engine_status = engine_layer.engine_status
reset_engine_health = engine_layer.reset_engine_health
reset_warm_state = engine_layer.reset_warm_state

# Private aliases kept for existing offline checks and callers.
_PARSERS = engine_layer._PARSERS
_parse_sogou = engine_layer._parse_sogou
_parse_baidu = engine_layer._parse_baidu
is_engine_page = engine_layer.is_engine_page
_is_engine_page = is_engine_page
_score_results = engine_layer._score_results
_respect_rate = http.respect_rate
_opener = http._opener
_proxy_map = http._proxy_map
_engine_ok = engine_layer._engine_ok
_record_failure = engine_layer._record_failure
_record_success = engine_layer._record_success


def proxy_status() -> dict[str, str]:
    return http.proxy_status()


def reset_http_state() -> None:
    """Clear cached openers/UAs and the Baidu warm-up flag (tests and proxy changes)."""
    http.reset_http_state()
    reset_warm_state()


def search_report(
    query: str,
    engines: str | Sequence[str] | None = None,
    min_results: int = 5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return engine_layer.search_report(query, engines, min_results)


def search(
    query: str,
    engines: str | Sequence[str] | None = None,
    min_results: int = 5,
) -> list[dict[str, Any]]:
    """Backward-compatible wrapper used by the knowledge pipeline."""
    return search_report(query, engines, min_results)[0]


def fetch_markdown(
    url: str, max_chars: int = 6000, timeout: float = TIMEOUT
) -> dict[str, Any]:
    host = urllib.parse.urlparse(url).netloc.lower()
    # Page fetches see the same transient SSL/EOF failures as search; retry once.
    final, raw, _ = http.get_text(
        url,
        profile="page",
        timeout=timeout,
        retries=1,
        rate_key="host:" + host,
        interval=0.8,
    )
    markdown = md_article.extract_article(raw, base_url=final, max_chars=max_chars)
    return {"url": final, "markdown": markdown, "chars": len(markdown)}


def websearch(
    query: str,
    limit: int = 5,
    fetch_top: int = 0,
    max_chars: int = 6000,
    engines: str | Sequence[str] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Search, then read the top `fetch_top` pages as Markdown (bounded by total budget)."""
    limit = max(1, min(int(limit), 10))
    fetch_top = max(0, min(int(fetch_top), 3))
    max_chars = max(1000, min(int(max_chars), 10000))
    total = 2 + fetch_top
    sent = 0

    def progress(value: int, message: str) -> None:
        nonlocal sent
        if on_progress is None or value <= sent:
            return
        sent = value
        try:
            on_progress(value, total, message)
        except Exception:
            pass

    progress(1, "searching")
    started = time.monotonic()
    results, report = search_report(query, engines=engines, min_results=limit)
    results = results[:limit]
    for result in results:
        result["id"] = url_id(result.get("url", ""))
    progress(2, f"{len(results)} results")
    pages: list[dict[str, Any]] = []
    page_errors: list[dict[str, Any]] = []
    page_diagnostics: list[dict[str, Any]] = []
    budget = MAX_TOTAL_CHARS
    page_deadline = started + SEARCH_BUDGET + PAGE_BUDGET
    # A top result can be anti-bot protected; try a couple more before giving up.
    for attempts, result in enumerate(results, 1):
        if len(pages) >= fetch_top or attempts > fetch_top + 2 or budget <= 0:
            break
        remaining = page_deadline - time.monotonic()
        if remaining <= 0:
            break
        page_started = time.monotonic()
        try:
            page = fetch_markdown(
                result["url"],
                max_chars=min(max_chars, budget),
                timeout=min(PAGE_TIMEOUT, remaining),
            )
            min_chars = int(config.yaml_value("read.minChars", 200))
            if page["chars"] < min_chars:
                error = f"page too short ({page['chars']} chars), skipped"
                page_errors.append(
                    {
                        "url": result["url"],
                        "title": result["title"],
                        "error": error,
                    }
                )
                page_diagnostics.append(
                    {
                        "url": _diagnostic_url(result["url"]),
                        "elapsed_ms": round(
                            (time.monotonic() - page_started) * 1000, 2
                        ),
                        "chars": page["chars"],
                        "error": _clip(error, 300),
                    }
                )
                continue
            pages.append(
                {
                    "id": url_id(page["url"]),
                    "url": page["url"],
                    "title": result["title"],
                    "markdown": page["markdown"],
                    "chars": page["chars"],
                }
            )
            page_diagnostics.append(
                {
                    "url": _diagnostic_url(page["url"]),
                    "elapsed_ms": round((time.monotonic() - page_started) * 1000, 2),
                    "chars": page["chars"],
                }
            )
            budget -= page["chars"]
            progress(2 + len(pages), f"fetched {len(pages)}/{fetch_top}")
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            page_errors.append(
                {
                    "url": result["url"],
                    "title": result["title"],
                    "error": error,
                }
            )
            page_diagnostics.append(
                {
                    "url": _diagnostic_url(result["url"]),
                    "elapsed_ms": round((time.monotonic() - page_started) * 1000, 2),
                    "error": _clip(error, 300),
                }
            )
    stopped = report.get("stopped_at")
    diagnostic = {
        "engine_status": _sanitize_engine_status(report.get("engines")),
        "attempted": report.get("attempted", 0),
        "stopped_at": _clip(stopped, 100) if isinstance(stopped, str) else stopped,
        "budget_exhausted": time.monotonic() >= page_deadline,
        "pages": page_diagnostics,
        "total_elapsed_ms": round((time.monotonic() - started) * 1000, 2),
        "truncated": False,
    }
    while True:
        encoded = json.dumps(diagnostic, ensure_ascii=False, default=str)
        if len(encoded) <= DIAGNOSTIC_MAX_CHARS or not diagnostic["pages"]:
            break
        diagnostic["pages"].pop()
        diagnostic["truncated"] = True
    if len(encoded) > DIAGNOSTIC_MAX_CHARS:
        diagnostic["engine_status"] = {}
        diagnostic["pages"] = []
        diagnostic["truncated"] = True
        encoded = json.dumps(diagnostic, ensure_ascii=False, default=str)
    if len(encoded) > DIAGNOSTIC_MAX_CHARS:
        diagnostic = {
            "truncated": True,
            "total_elapsed_ms": diagnostic["total_elapsed_ms"],
        }
        encoded = json.dumps(diagnostic, ensure_ascii=False)
    logger.info("[websearch] diagnostics " + encoded)
    progress(total, "done")
    payload = {
        "query": query,
        "results": results,
        "pages": pages,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if page_errors:
        payload["page_errors"] = page_errors
    if page_errors and not pages:
        payload["page_error"] = f"all page fetches failed ({len(page_errors)} tried)"
    if not results:
        if report.get("no_engines_available"):
            payload["error"] = (
                "no search engine available (all failed, cooling down, or skipped)"
            )
        elif report.get("all_failed"):
            detail = "; ".join(
                f"{name}: {info.get('error', info.get('status'))}"
                for name, info in report["engines"].items()
                if info.get("status") in ("failed", "cooldown", "parse_failed")
            )
            payload["error"] = f"all search engines failed: {detail or 'unknown error'}"
        else:
            ok = [
                name
                for name, info in report["engines"].items()
                if info.get("status") == "ok"
            ]
            payload["error"] = "no relevant results" + (
                f" (engines responded: {', '.join(ok)})" if ok else ""
            )
        payload["engine_report"] = report["engines"]
    return payload


if __name__ == "__main__":
    import sys

    query = " ".join(sys.argv[1:]) or "Python asyncio"
    print(websearch(query))
