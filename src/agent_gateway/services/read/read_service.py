"""Built-in URL reader.

Runs a privacy-first cascade: fetch and convert locally first; only when the
caller opts into ``use_proxy`` are defuddle.md and r.jina.ai tried. Every
failure returns a structured payload with per-tier attempts and a hint, so the
agent can tell "network failed" apart from "the page is a login shell".

PDF extraction is intentionally unsupported: the runtime has no PDF library and
silently returning decoded binary would be worse than a clear error.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
from dataclasses import dataclass
from typing import Any

from agent_gateway.core import config
from agent_gateway.core.platform import split_command
from agent_gateway.core.conventions import (
    ERROR_ALL_TIERS_FAILED,
    ERROR_BLOCKED,
    ERROR_EMPTY_CONTENT,
    ERROR_FETCH_FAILED,
    ERROR_HTTP_401,
    ERROR_HTTP_403,
    ERROR_HTTP_404,
    ERROR_HTTP_410,
    ERROR_HTTP_429,
    ERROR_HTTP_ERROR,
    ERROR_INVALID_URL,
    ERROR_LOGIN_SHELL,
    ERROR_NETWORK_ERROR,
    ERROR_NETWORK_SSL,
    ERROR_PAYWALL,
    ERROR_RENDERER_UNAVAILABLE,
    ERROR_RENDER_FAILED,
    ERROR_RENDER_TIMEOUT,
    ERROR_UNKNOWN,
    ERROR_UNSUPPORTED_FORMAT,
    ERROR_UNSUPPORTED_SITE,
)
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.url_identity import url_id
from agent_gateway.services.fetch import http
from agent_gateway.services.markdown import article as md_article
from agent_gateway.services.markdown import html as md

logger = setup_logging("read")

RENDER_PROVIDER_ENV = "GATEWAY_RENDER_PROVIDER"

_MIN_CHARS = 200
_MIN_LINES = 5
_DEFAULT_SHELL_MARKERS = (
    "sign in to continue",
    "please sign in",
    "log in to continue",
    "请登录",
    "登录后查看",
    "just a moment...",
    "checking your browser",
    "enable javascript",
    "verify you are human",
    "访问验证",
)
_DEFAULT_SHORT_LOGIN_MARKERS = ("登录", "注册", "log in", "sign up")


def _assess(text: str) -> str:
    """Classify converted content as ok / thin / shell / empty."""
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    if http.looks_like_paywall(stripped):
        return ERROR_PAYWALL
    shell_markers = config.yaml_value("read.shellMarkers", _DEFAULT_SHELL_MARKERS)
    short_markers = config.yaml_value(
        "read.shortLoginMarkers", _DEFAULT_SHORT_LOGIN_MARKERS
    )
    short_page = config.yaml_value("read.shortPageChars", 1500)
    head_chars = config.yaml_value("read.headChars", 8000)
    min_chars = config.yaml_value("read.minChars", _MIN_CHARS)
    min_lines = config.yaml_value("read.minLines", _MIN_LINES)
    head = stripped[: max(1, int(head_chars))].lower()
    if any(str(marker).lower() in head for marker in shell_markers):
        return "shell"
    if len(stripped) < short_page and any(
        str(marker).lower() in head for marker in short_markers
    ):
        return "shell"
    lines = [line for line in stripped.splitlines() if line.strip()]
    if len(stripped) < min_chars or len(lines) < min_lines:
        return "thin"
    return "ok"


def _first_heading(text: str) -> str:
    match = re.search(r"^#\s+(.+)$", text or "", re.MULTILINE)
    return match.group(1).strip() if match else ""


def _apply_url_rewrites(url: str) -> str:
    rewrites = config.yaml_value("read.urlRewrites", [])
    if not isinstance(rewrites, list):
        return url
    current = url
    for item in rewrites:
        if not isinstance(item, dict):
            continue
        pattern = str(item.get("pattern", "") or "").strip()
        replacement = str(item.get("replacement", "") or "")
        if not pattern:
            continue
        try:
            current = re.sub(pattern, replacement, current)
        except re.error as exc:
            logger.warning("invalid read.urlRewrites pattern %r: %s", pattern, exc)
    return current


def _route(url: str) -> tuple[str, str | None]:
    """Return ``(fetch_url, error_code)``; error_code is set for unsupported input."""
    path = urllib.parse.urlparse(url).path.lower()
    if path.endswith(".pdf"):
        return url, ERROR_UNSUPPORTED_FORMAT
    host = urllib.parse.urlparse(url).netloc.lower().split(":")[0]
    if any(
        host == name or host.endswith("." + name)
        for name in config.read_unsupported_hosts()
    ):
        return url, ERROR_UNSUPPORTED_SITE
    return _apply_url_rewrites(url), None


def _success(
    *,
    requested: str,
    final_url: str,
    text: str,
    tier: str,
    max_chars: int,
    warnings: list[str],
    attempts: list[dict[str, object]],
) -> dict[str, object]:
    body, truncated = md.truncate_markdown(text, max_chars)
    payload: dict[str, object] = {
        "ok": True,
        "id": url_id(final_url),
        "requested_url": requested,
        "url": final_url,
        "title": _first_heading(body),
        "markdown": body,
        "chars": len(body),
        "truncated": truncated,
        "tier": tier,
        "attempts": attempts,
    }
    if warnings:
        payload["warnings"] = warnings
    return payload


def _failure(
    *,
    requested: str,
    error_code: str,
    message: str,
    attempts: list[dict[str, object]],
    hint: str = "",
    failure_kind: str = "",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "ok": False,
        "requested_url": requested,
        "error_code": error_code,
        "message": message,
        "attempts": attempts,
    }
    if failure_kind:
        payload["failure_kind"] = failure_kind
    if hint:
        payload["hint"] = hint
    return payload


def _exception_code(exc: Exception) -> tuple[str, bool]:
    """Return ``(error_code, terminal)`` for a failed fetch attempt.

    A 404/410 means the URL is wrong, so trying proxy tiers cannot help.
    SSL and generic network failures are retryable through the proxy cascade.
    """
    if isinstance(exc, http.Paywall):
        return ERROR_PAYWALL, True
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (404, 410):
            return (ERROR_HTTP_404 if exc.code == 404 else ERROR_HTTP_410), True
        if exc.code == 402:
            return ERROR_PAYWALL, True
        if exc.code in (401, 403, 429):
            return (
                {
                    401: ERROR_HTTP_401,
                    403: ERROR_HTTP_403,
                    429: ERROR_HTTP_429,
                }[exc.code]
            ), False
        return ERROR_HTTP_ERROR, False
    text = f"{type(exc).__name__}: {exc}"
    reason = getattr(exc, "reason", None)
    if reason is not None:
        text = f"{text} | {type(reason).__name__}: {reason}"
    lowered = text.lower()
    if "ssl" in lowered or "certificate" in lowered:
        return ERROR_NETWORK_SSL, False
    if "urlerror" in lowered or "timed out" in lowered:
        return ERROR_NETWORK_ERROR, False
    if "pdf" in lowered:
        return ERROR_UNSUPPORTED_FORMAT, True
    return ERROR_FETCH_FAILED, False


def _dominant_failure(attempts: list[dict[str, object]]) -> str:
    if any(a.get("error_code") == ERROR_INVALID_URL for a in attempts):
        return ERROR_INVALID_URL
    if any(
        a.get("error_code") == ERROR_PAYWALL or a.get("status") == ERROR_PAYWALL
        for a in attempts
    ):
        return ERROR_PAYWALL
    for code in (ERROR_NETWORK_SSL, ERROR_NETWORK_ERROR, ERROR_FETCH_FAILED):
        if any(a.get("error_code") == code for a in attempts):
            return code
    for code in (
        ERROR_RENDERER_UNAVAILABLE,
        ERROR_RENDER_TIMEOUT,
        ERROR_RENDER_FAILED,
    ):
        if any(a.get("error_code") == code for a in attempts):
            return code
    if any(a.get("status") == "empty" for a in attempts):
        return ERROR_EMPTY_CONTENT
    if any(a.get("status") == "shell" for a in attempts):
        return ERROR_LOGIN_SHELL
    if any(
        a.get("error_code") in (ERROR_HTTP_401, ERROR_HTTP_403, ERROR_HTTP_429)
        for a in attempts
    ):
        return ERROR_BLOCKED
    return ERROR_UNKNOWN


def normalize_max_chars(value: int) -> int:
    """0 = no limit; positive values keep a 1000-char floor but no ceiling."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    return 0 if value <= 0 else max(1000, value)


def _fetch_local(url: str) -> tuple[str, str]:
    host = urllib.parse.urlparse(url).netloc.lower()
    final, raw, _ = http.get_text(
        url,
        profile="page",
        timeout=http.TIMEOUT,
        retries=1,
        rate_key="host:" + host,
        interval=0.8,
        detect_challenge=False,
    )
    if raw.lstrip().startswith("%PDF-"):
        raise ValueError("PDF response is not supported")
    return final, md_article.extract_article(raw, base_url=final)


def _fetch_proxy(url: str, base: str) -> tuple[str, str]:
    final, text, _ = http.get_text(
        base + url,
        profile="read-proxy",
        timeout=30,
        retries=1,
        detect_challenge=False,
    )
    if text.lstrip().startswith("%PDF-"):
        raise ValueError("PDF response is not supported")
    return final, text


@dataclass(frozen=True)
class RendererSpec:
    command: tuple[str, ...]
    timeout: int = 30


class RenderError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_RENDER_STATUS_CODES = {
    "render_timeout": ERROR_RENDER_TIMEOUT,
    "network_error": ERROR_NETWORK_ERROR,
    "invalid_url": ERROR_INVALID_URL,
}


def _renderer_payload_error(payload: dict[str, Any], returncode: int) -> RenderError:
    """Preserve the renderer's structured status/error on a failed render."""
    status = str(payload.get("status") or "failed")
    detail = str(payload.get("error") or "").strip()
    code = _RENDER_STATUS_CODES.get(status, ERROR_RENDER_FAILED)
    message = (
        f"renderer exit {returncode} ({status})" if returncode else f"renderer {status}"
    )
    if detail:
        message = f"{message}: {detail}"
    return RenderError(code, message)


def _last_json_object(text: str) -> dict[str, Any] | None:
    lines = (text or "").strip().splitlines()
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): value for key, value in parsed.items()}


def _renderer_spec() -> RendererSpec | None:
    """Host-injected renderer command; the gateway never discovers the binary."""
    raw: dict[str, Any] = {}
    env_raw = os.environ.get(RENDER_PROVIDER_ENV, "").strip()
    if env_raw:
        try:
            parsed = json.loads(env_raw)
        except ValueError as exc:
            logger.warning(f"{RENDER_PROVIDER_ENV} is not valid JSON, ignored: {exc}")
        else:
            if isinstance(parsed, dict):
                raw = parsed
    command = raw.get("command", ())
    if isinstance(command, str):
        command = split_command(command)
    if not command:
        return None
    try:
        timeout = int(raw.get("timeout", 30))
    except (TypeError, ValueError):
        timeout = 30
    return RendererSpec(tuple(str(part) for part in command), max(5, timeout))


def _fetch_rendered(url: str) -> tuple[str, str]:
    """Run the host renderer and convert its live DOM through extract_article."""
    spec = _renderer_spec()
    if spec is None:
        raise RenderError(ERROR_RENDERER_UNAVAILABLE, "renderer is not configured")
    command = [
        part.replace("{url}", url).replace("{timeout}", str(spec.timeout))
        for part in spec.command
    ]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=spec.timeout + 5,
        )
    except subprocess.TimeoutExpired as exc:
        raise RenderError(
            ERROR_RENDER_TIMEOUT, f"renderer exceeded {spec.timeout}s"
        ) from exc
    except FileNotFoundError as exc:
        raise RenderError(ERROR_RENDERER_UNAVAILABLE, str(exc)) from exc
    if proc.returncode != 0:
        payload = _last_json_object(proc.stdout or "")
        if payload is not None and (payload.get("status") or payload.get("error")):
            raise _renderer_payload_error(payload, proc.returncode)
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RenderError(
            ERROR_RENDER_FAILED,
            f"renderer exit {proc.returncode}: {detail[-1] if detail else ''}",
        )
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        raise RenderError(ERROR_RENDER_FAILED, "renderer returned no output")
    try:
        payload = json.loads(lines[-1])
    except ValueError as exc:
        raise RenderError(ERROR_RENDER_FAILED, "renderer output is not JSON") from exc
    if not isinstance(payload, dict):
        raise RenderError(ERROR_RENDER_FAILED, "renderer output is not an object")
    typed_payload = {str(key): value for key, value in payload.items()}
    if not typed_payload.get("ok"):
        raise _renderer_payload_error(typed_payload, 0)
    html = str(typed_payload.get("html") or "")
    if not html.strip():
        raise RenderError(ERROR_RENDER_FAILED, "renderer returned empty html")
    final_url = str(typed_payload.get("final_url") or url)
    return final_url, md_article.extract_article(html, base_url=final_url)


def read_url(
    url: str,
    max_chars: int = 0,
    use_proxy: bool = False,
    render: bool = False,
) -> dict[str, object]:
    """Read ``url`` as Markdown with a local-first, opt-in proxy cascade."""
    requested = (url or "").strip()
    if not requested:
        return _failure(
            requested=requested,
            error_code=ERROR_INVALID_URL,
            message="url is empty",
            attempts=[],
        )
    parsed = urllib.parse.urlparse(requested)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return _failure(
            requested=requested,
            error_code=ERROR_INVALID_URL,
            message="only absolute http/https URLs are supported",
            attempts=[],
        )

    fetch_url, route_error = _route(requested)
    if route_error == ERROR_UNSUPPORTED_FORMAT:
        return _failure(
            requested=requested,
            error_code=ERROR_UNSUPPORTED_FORMAT,
            message="PDF reading is not supported by the built-in reader",
            attempts=[],
            hint="open the PDF in a browser and copy the relevant text",
        )
    if route_error == ERROR_UNSUPPORTED_SITE:
        return _failure(
            requested=requested,
            error_code=ERROR_UNSUPPORTED_SITE,
            message="This host requires an API adapter and is not readable by the built-in reader",
            attempts=[],
            hint="export the document or use the browser",
        )

    max_chars = normalize_max_chars(max_chars)
    attempts: list[dict[str, object]] = []
    warnings: list[str] = []
    local_thin: tuple[str, str] | None = None

    try:
        final_url, local_text = _fetch_local(fetch_url)
    except Exception as exc:
        code, terminal = _exception_code(exc)
        attempts.append(
            {
                "tier": "local",
                "status": "failed",
                "error_code": code,
                "reason": f"{type(exc).__name__}: {exc}",
            }
        )
        if terminal:
            hint = (
                "content requires a subscription or login"
                if code == ERROR_PAYWALL
                else "verify the URL; a 404/410 will not improve through proxy tiers"
            )
            return _failure(
                requested=requested,
                error_code=code,
                message=f"URL fetch stopped at the local tier: {code}",
                attempts=attempts,
                failure_kind=code,
                hint=hint,
            )
    else:
        state = _assess(local_text)
        attempts.append({"tier": "local", "status": state, "chars": len(local_text)})
        if state == "ok":
            return _success(
                requested=requested,
                final_url=final_url,
                text=local_text,
                tier="local",
                max_chars=max_chars,
                warnings=warnings,
                attempts=attempts,
            )
        if state == "thin":
            local_thin = (final_url, local_text)

    proxy_thin: tuple[str, str, str] | None = None
    if use_proxy:
        for tier, base in (
            ("defuddle", "https://defuddle.md/"),
            ("jina", "https://r.jina.ai/"),
        ):
            try:
                final_url, text = _fetch_proxy(fetch_url, base)
            except Exception as exc:
                code, _terminal = _exception_code(exc)
                attempts.append(
                    {
                        "tier": tier,
                        "status": "failed",
                        "error_code": code,
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            state = _assess(text)
            attempts.append({"tier": tier, "status": state, "chars": len(text)})
            if state == "ok":
                return _success(
                    requested=requested,
                    final_url=final_url,
                    text=text,
                    tier=tier,
                    max_chars=max_chars,
                    warnings=warnings,
                    attempts=attempts,
                )
            if state == "thin":
                if render:
                    proxy_thin = (final_url, text, tier)
                    break
                warnings.append("proxy returned short content; it may be incomplete")
                return _success(
                    requested=requested,
                    final_url=final_url,
                    text=text,
                    tier=tier,
                    max_chars=max_chars,
                    warnings=warnings,
                    attempts=attempts,
                )

    if render:
        try:
            final_url, rendered_text = _fetch_rendered(fetch_url)
        except RenderError as exc:
            attempts.append(
                {
                    "tier": "render",
                    "status": "failed",
                    "error_code": exc.code,
                    "reason": str(exc),
                }
            )
        except Exception as exc:
            attempts.append(
                {
                    "tier": "render",
                    "status": "failed",
                    "error_code": ERROR_RENDER_FAILED,
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            )
        else:
            state = _assess(rendered_text)
            attempts.append(
                {"tier": "render", "status": state, "chars": len(rendered_text)}
            )
            if state in ("ok", "thin"):
                if state == "thin":
                    warnings.append(
                        "rendered page is still short; content may be incomplete"
                    )
                return _success(
                    requested=requested,
                    final_url=final_url,
                    text=rendered_text,
                    tier="render",
                    max_chars=max_chars,
                    warnings=warnings,
                    attempts=attempts,
                )

    if proxy_thin is not None:
        warnings.append("proxy returned short content; it may be incomplete")
        final_url, text, tier = proxy_thin
        return _success(
            requested=requested,
            final_url=final_url,
            text=text,
            tier=tier,
            max_chars=max_chars,
            warnings=warnings,
            attempts=attempts,
        )

    if local_thin is not None:
        warnings.append(
            "content is short; the page may be a shell or require JavaScript"
        )
        if use_proxy or render:
            warnings.append(
                "local extraction was kept because fallback tiers did not improve it"
            )
        final_url, local_text = local_thin
        return _success(
            requested=requested,
            final_url=final_url,
            text=local_text,
            tier="local",
            max_chars=max_chars,
            warnings=warnings,
            attempts=attempts,
        )

    failure_kind = _dominant_failure(attempts)
    if failure_kind == ERROR_PAYWALL:
        hint = "content requires a subscription or login; it is behind a paywall"
    elif failure_kind == ERROR_NETWORK_SSL:
        hint = "TLS certificate verification failed; verify the URL or its certificate"
    elif failure_kind == ERROR_NETWORK_ERROR:
        hint = "the network request failed; check connectivity or retry later"
    elif failure_kind == ERROR_INVALID_URL:
        hint = "the URL is invalid; fix or clean the URL and do not retry via proxy"
    elif failure_kind in (
        ERROR_RENDERER_UNAVAILABLE,
        ERROR_RENDER_TIMEOUT,
        ERROR_RENDER_FAILED,
    ):
        hint = "the renderer could not produce content; verify the page or renderer command"
    elif not use_proxy:
        hint = (
            "the page may be JavaScript-rendered or login-protected; retry with "
            "use_proxy=true only if the URL is public and non-sensitive"
        )
    else:
        hint = "all tiers failed; open the URL in a browser to verify it is reachable"
    return _failure(
        requested=requested,
        error_code=ERROR_ALL_TIERS_FAILED,
        message="no readable content was extracted",
        attempts=attempts,
        failure_kind=failure_kind,
        hint=hint,
    )
