"""Engine search layer: protocol, cascade, cooldowns and relevance ranking.

Engine-specific parsing, engine-page rules, Wikipedia API and jump resolution
live in :mod:`agent_gateway.services.search.adapters`. HTTP work is delegated to
:mod:`agent_gateway.services.fetch.http`, so this module contains no proxy,
cookie, or retry logic.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, TypeAlias

from agent_gateway.services.fetch import http
from agent_gateway.services.retrieval import tuning
from agent_gateway.services.search import adapters, engine_config
from agent_gateway.services.search.adapters import base as adapter_base

SearchResult: TypeAlias = dict[str, Any]
EngineStatus: TypeAlias = dict[str, Any]

TIMEOUT = http.TIMEOUT

# Engine specs come from built-in defaults plus config/env overrides. A provider
# (for example Google through a browser helper) is injected by the caller; this
# module never discovers host binaries on its own.
_ENGINES, _PROVIDERS, _ORDER = engine_config.load()
_RUNTIME = engine_config.load_runtime()
_ENDPOINTS = {name: spec.endpoint for name, spec in _ENGINES.items()}
_HOME = {name: spec.home for name, spec in _ENGINES.items()}
_MIN_INTERVAL = {name: spec.min_interval for name, spec in _ENGINES.items()}
_WARMUP = tuple(name for name, spec in _ENGINES.items() if spec.warmup)
CJK_ORDER = _ORDER["cjk"]
LATIN_ORDER = _ORDER["latin"]


def _candidate_target() -> int:
    return tuning.int_value("search.candidateTarget", 15)


def _min_score() -> float:
    return tuning.float_value("search.minScore", 0.25)


def _cjk_min_score() -> float:
    return tuning.float_value("search.cjkMinScore", 0.15)


def _snippet_limit() -> int:
    return adapter_base.snippet_limit()


ENGINE_COOLDOWN = 600.0
SEARCH_BUDGET = _RUNTIME.timeout_seconds
SEARCH_TIMEOUT = 12


def _search_timeout() -> int:
    return max(1, tuning.int_value("search.timeout", SEARCH_TIMEOUT))


_CJK_RE = re.compile(r"[㐀-鿿]")

# Protocol-level hooks provided by the adapter registry.
_PARSERS = adapter_base._LiveParsers()
_ENGINE_PAGES = adapter_base.engine_pages()
is_engine_page = adapter_base.is_engine_page
_is_engine_page = is_engine_page
is_ad_url = adapter_base.is_ad_url
_is_ad_url = is_ad_url
_text = adapter_base.text
_unredirect = adapter_base.unredirect
WIKI_LANGS = adapters.wikipedia.WIKI_LANGS
wiki = adapters.wikipedia.wiki
_marginalia_retry = adapters.jumps._marginalia_retry
_resolve_jumps = adapters.jumps.resolve_jumps
_resolve_one_jump = adapters.jumps.resolve_one_jump
_resolve_google_jump = adapters.jumps.resolve_google_jump
_resolve_baidu_jump = adapters.jumps.resolve_baidu_jump
_resolve_sogou_jump = adapters.jumps.resolve_sogou_jump
_parse_bing = adapters.bing.parse_bing
_parse_duckduckgo = adapters.duckduckgo.parse_duckduckgo
_parse_brave = adapters.brave.parse_brave
_parse_sogou = adapters.sogou.parse_sogou
_parse_so360 = adapters.so360.parse_so360
_parse_baidu = adapters.baidu.parse_baidu
_parse_marginalia = adapters.marginalia.parse_marginalia

# ── engine health ───────────────────────────────────────────────────────────

_health_lock = threading.Lock()
_health: dict[str, dict[str, Any]] = {}
_warm_lock = threading.Lock()
_warmed: set[str] = set()


def _engine_ok(engine: str) -> bool:
    with _health_lock:
        return time.monotonic() >= float(_health.get(engine, {}).get("until", 0.0))


def _record_failure(engine: str) -> None:
    with _health_lock:
        state = _health.setdefault(engine, {"failures": 0, "until": 0.0})
        state["failures"] += 1
        threshold = max(1, tuning.int_value("search.failureThreshold", 2))
        if state["failures"] >= threshold:
            cooldown = tuning.float_value("search.engineCooldown", ENGINE_COOLDOWN)
            state["until"] = time.monotonic() + cooldown
            state["failures"] = 0


def _record_success(engine: str) -> None:
    with _health_lock:
        _health[engine] = {"failures": 0, "until": 0.0}


def reset_engine_health() -> None:
    """Clear cooldowns (tests and manual recovery)."""
    with _health_lock:
        _health.clear()


def reset_warm_state() -> None:
    with _warm_lock:
        _warmed.clear()


def engine_status() -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    with _health_lock:
        return {
            name: {
                "failures": state["failures"],
                "cooldown_s": max(0, int(state["until"] - now)),
            }
            for name, state in sorted(_health.items())
        }


# ── transport adapters ──────────────────────────────────────────────────────


def _headers(engine: str) -> dict[str, str]:
    return http.engine_headers(engine, _HOME.get(engine, ""))


def _get(
    url: str,
    engine: str,
    timeout: int = TIMEOUT,
    retries: int = 2,
    deadline: float | None = None,
) -> tuple[str, str, int]:
    return http.get_text(
        url,
        profile=engine,
        headers=_headers(engine),
        timeout=timeout,
        retries=retries,
        rate_key=engine,
        interval=_MIN_INTERVAL.get(engine, 1.5),
        deadline=deadline,
    )


def _warm(engine: str, deadline: float | None = None) -> None:
    if engine not in _WARMUP:
        return
    with _warm_lock:
        if engine in _warmed:
            return
    remaining = 10.0 if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        return
    try:
        http.get_text(
            _HOME[engine],
            profile=engine,
            headers=_headers(engine),
            timeout=min(10.0, remaining),
            retries=0,
            rate_key=engine,
            interval=_MIN_INTERVAL.get(engine, 1.5),
            deadline=deadline,
        )
        time.sleep(min(0.4, max(0.0, remaining - 0.1)))
        with _warm_lock:
            _warmed.add(engine)
    except Exception:
        pass


def _run_provider(
    engine: str, query: str, limit: int, timeout: float | None = None
) -> list[SearchResult]:
    """Run an injected provider command and parse its last JSON line."""
    spec = _PROVIDERS.get(engine)
    if spec is None:
        raise RuntimeError(f"search provider '{engine}' is not configured")
    command = [
        part.replace("{q}", query).replace("{limit}", str(limit))
        for part in spec.command
    ]
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=spec.timeout if timeout is None else timeout,
    )
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(
            f"{engine} exit {proc.returncode}: {lines[-1] if lines else ''}"
        )
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        raise RuntimeError(f"{engine} returned no output")
    payload = json.loads(lines[-1])
    if not payload.get("ok"):
        status = payload.get("status", "failed")
        raise RuntimeError(f"{engine} {status}: {payload.get('error', '')}")
    return [
        {
            "title": str(item.get("title", "")).strip(),
            "url": str(item.get("url", "")).strip(),
            "date": "",
            "snippet": "",
        }
        for item in payload.get("results", [])
        if str(item.get("url", "")).startswith("http")
    ]


def fetch(url: str, engine: str = "bing", timeout: int = TIMEOUT) -> str:
    """Fetch raw HTML with a browser-like request (kept for the knowledge pipeline)."""
    host = urllib.parse.urlparse(url).netloc.lower()
    _, text, _ = http.get_text(
        url,
        profile=engine,
        headers=_headers(engine),
        timeout=timeout,
        retries=0,
        rate_key="host:" + host,
        interval=0.6,
    )
    return text


def _dedup(results: list[SearchResult], limit: int | None = None) -> list[SearchResult]:
    seen, out = set(), []
    for r in results:
        if r["url"] not in seen and r["title"]:
            seen.add(r["url"])
            out.append(r)
    return out if limit is None else out[:limit]


# ── relevance ───────────────────────────────────────────────────────────────

_ASCII_RUN_RE = re.compile(r"[a-z0-9]+")
_CJK_RUN_RE = re.compile(r"[㐀-鿿]+")


def _query_tokens(query: str) -> list[str]:
    """ASCII words plus CJK bigrams; no dictionary or tokenizer required."""
    q = query.lower()
    tokens = _ASCII_RUN_RE.findall(q)
    for run in _CJK_RUN_RE.findall(q):
        tokens += (
            [run] if len(run) == 1 else [run[i : i + 2] for i in range(len(run) - 1)]
        )
    return tokens


def _contains_token(text: str, token: str) -> bool:
    """ASCII tokens match whole words; CJK bigrams match substrings."""
    if token.isascii():
        pattern = rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return token in text


def _rank_key(result: SearchResult) -> tuple[float, int]:
    snippet = (result.get("snippet") or "").strip()
    min_chars = tuning.int_value("search.snippetMinChars", 20)
    penalty = (
        tuning.float_value("search.snippetPenalty", 0.15)
        if len(snippet) < min_chars
        else 0.0
    )
    return (-(result["score"] - penalty), len(result["title"]))


def _score_results(results: list[SearchResult], query: str) -> list[SearchResult]:
    """Rank candidates by query-token coverage with corpus-local IDF weights."""
    q = query.lower().strip()
    if not q or not results:
        return results
    tokens = _query_tokens(q) or [q]
    docs = [(r["title"] + " " + r.get("snippet", "")).lower() for r in results]
    n = len(docs)
    weights = {
        t: math.log(1 + n / (1 + sum(1 for d in docs if _contains_token(d, t))))
        for t in set(tokens)
    }
    total = sum(weights.values()) or 1.0
    unique = set(tokens)
    doc_boost = tuning.float_value("search.exactInDocBoost", 1.0)
    title_boost = tuning.float_value("search.exactInTitleBoost", 0.5)
    token_boost = tuning.float_value("search.titleTokenBoost", 0.1)
    for result, doc in zip(results, docs):
        title = result["title"].lower()
        matched = {t for t in unique if _contains_token(doc, t)}
        score = sum(weights[t] for t in matched) / total
        if q in doc:
            score += doc_boost
        elif len(unique) >= tuning.int_value("search.scoreGateMinTokens", 3) and len(
            matched
        ) < tuning.int_value("search.scoreGateMinMatched", 2):
            score = 0.0
        if q in title:
            score += title_boost
        elif any(_contains_token(title, t) for t in tokens):
            score += token_boost
        result["score"] = round(score, 4)
    return sorted(results, key=_rank_key)


def _order_for(query: str) -> tuple[str, ...]:
    return CJK_ORDER if _CJK_RE.search(query) else LATIN_ORDER


def _run_engine(
    engine: str, query: str, limit: int, deadline: float
) -> tuple[list[SearchResult], EngineStatus]:
    """Run one engine under the shared hard deadline; returns `(results, status)`."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return [], {"status": "skipped_budget"}

    if engine in _PROVIDERS:
        spec = _PROVIDERS[engine]
        try:
            parsed = _run_provider(
                engine, query, limit, timeout=min(float(spec.timeout), remaining)
            )
        except subprocess.TimeoutExpired:
            _record_failure(engine)
            return [], {"status": "failed", "error": "timeout"}
        except Exception as exc:
            _record_failure(engine)
            return [], {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        _record_success(engine)
        for r in parsed:
            r.setdefault("engine", engine)
        return parsed, {"status": "ok", "parsed": len(parsed)}

    if engine not in _PARSERS:
        return [], {"status": "unknown_engine"}

    _warm(engine, deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return [], {"status": "skipped_budget"}
    url = _ENDPOINTS[engine].format(q=urllib.parse.quote(query))
    try:
        _, raw, _ = _get(
            url,
            engine,
            timeout=int(max(1, min(_search_timeout(), remaining))),
            retries=1,
            deadline=deadline,
        )
    except Exception as exc:
        _record_failure(engine)
        return [], {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    _record_success(engine)
    if engine == "marginalia":
        raw = _marginalia_retry(raw, deadline)
    try:
        parsed = _PARSERS[engine](raw)
    except Exception as exc:
        return [], {"status": "parse_failed", "error": f"{type(exc).__name__}: {exc}"}
    for r in parsed:
        r.setdefault("engine", engine)
    return parsed, {"status": "ok", "parsed": len(parsed)}


def _cascade_parallel(
    query: str,
    runnable: Sequence[str],
    status: dict[str, EngineStatus],
    deadline: float,
) -> tuple[list[SearchResult], int, str | None]:
    """Fan out every runnable engine; unfinished ones are dropped at the deadline."""
    out: list[SearchResult] = []
    stopped_at: str | None = None
    pool = ThreadPoolExecutor(max_workers=_RUNTIME.concurrency)
    futures = {
        pool.submit(_run_engine, engine, query, _candidate_target(), deadline): engine
        for engine in runnable
    }
    remaining = max(0.0, deadline - time.monotonic())
    try:
        for future in as_completed(futures, timeout=remaining):
            engine = futures[future]
            try:
                parsed, info = future.result()
            except Exception as exc:
                parsed, info = (
                    [],
                    {
                        "status": "failed",
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
            status[engine] = info
            out.extend(r for r in parsed if not _is_engine_page(r["url"]))
            if len(out) >= _candidate_target():
                stopped_at = engine
                break
    except TimeoutError:
        pass
    finally:
        for future, engine in futures.items():
            if engine not in status:
                status[engine] = {"status": "skipped_budget"}
                future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
    return out, len(runnable), stopped_at


def search_report(
    query: str,
    engines: str | Sequence[str] | None = None,
    min_results: int = 5,
) -> tuple[list[SearchResult], dict[str, Any]]:
    """Cascade engines and return `(results, report)`; the report explains failures."""
    names: Sequence[str] = (
        tuple(e.strip() for e in engines.split(",") if e.strip())
        if isinstance(engines, str)
        else (engines or ())
    )
    order = tuple(names) if names else _order_for(query)
    min_results = max(1, int(min_results))
    out: list[SearchResult] = []
    status: dict[str, EngineStatus] = {}
    attempted = 0
    stopped_at = None
    deadline = time.monotonic() + SEARCH_BUDGET
    runnable = []
    for engine in order:
        if not _engine_ok(engine):
            status[engine] = {"status": "cooldown"}
        elif engine not in _PARSERS and engine not in _PROVIDERS:
            status[engine] = {"status": "unknown_engine"}
        else:
            runnable.append(engine)

    if _RUNTIME.parallel:
        out, attempted, stopped_at = _cascade_parallel(
            query, runnable, status, deadline
        )
    else:
        for engine in runnable:
            if time.monotonic() >= deadline:
                status[engine] = {"status": "skipped_budget"}
                continue
            attempted += 1
            parsed, info = _run_engine(engine, query, _candidate_target(), deadline)
            status[engine] = info
            out.extend(r for r in parsed if not _is_engine_page(r["url"]))
            if len(out) >= _candidate_target():
                stopped_at = engine
                break
    resolved = [
        r for r in _resolve_jumps(_dedup(out), deadline) if not is_ad_url(r["url"])
    ]
    ranked = _score_results(resolved, query)
    ranked = [r for r in ranked if not is_engine_page(r["url"])]
    min_score = _cjk_min_score() if _CJK_RE.search(query) else _min_score()
    results = [r for r in ranked if r.get("score", 0) >= min_score][:min_results]
    for engine, info in status.items():
        if info.get("status") == "ok":
            info["kept"] = sum(1 for r in results if r.get("engine") == engine)
    known = [e for e in order if e in _PARSERS or e in _PROVIDERS]
    all_failed = bool(known) and all(
        status.get(engine, {}).get("status") in ("failed", "cooldown", "parse_failed")
        for engine in known
    )
    report = {
        "total": len(results),
        "candidates": len(out),
        "engines": status,
        "attempted": attempted,
        "stopped_at": stopped_at,
        "all_failed": all_failed,
        "no_engines_available": attempted == 0,
    }
    return results, report


def search(
    query: str,
    engines: str | Sequence[str] | None = None,
    min_results: int = 5,
) -> list[SearchResult]:
    """Backward-compatible wrapper used by the knowledge pipeline."""
    return search_report(query, engines, min_results)[0]
