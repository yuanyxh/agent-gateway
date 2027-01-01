"""Wiki Markdown layout, frontmatter mapping and tenant scope guards."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from agent_gateway.core.config import notes_dir
from agent_gateway.core.memory_domain import (
    AUTHORITY_PATTERN,
    PAGE_AUTHORITY,
    VALIDITY_PATTERN,
    Claim,
    ClaimStatus,
    Diagnostics,
    DomainBoundaryError,
    Evidence,
    WikiPage,
)
from agent_gateway.core.principal import ScopeRef
from agent_gateway.core.types import BoundaryError

WIKI_SUBDIRS: tuple[str, ...] = (
    "sources",
    "entities",
    "concepts",
    "syntheses",
    "reports",
    "_attachments",
    "_views",
    "memory",
)
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_PAGE_CHARS = 131072
_FENCE = "---\n"


def wiki_root(context: Any = None) -> Path:
    raw = str(notes_dir(context) or "")
    if not raw:
        raise BoundaryError("storage.scope", "scope_invalid: notes root unavailable")
    notes = Path(raw).resolve()
    return require_inside(notes, notes / "wiki")


def ensure_wiki_dirs(root: Path) -> None:
    for subdir in WIKI_SUBDIRS:
        (root / subdir).mkdir(parents=True, exist_ok=True)


def require_inside(root: Path, candidate: Path) -> Path:
    resolved_root = root.resolve()
    resolved = candidate.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise BoundaryError("storage.scope", "scope_invalid: path escapes wiki root")
    return resolved


def _encode_diagnostics(diag: Diagnostics) -> dict[str, Any]:
    return {
        "trace_id": diag.trace_id,
        "request_id": diag.request_id,
        "reason_code": diag.reason_code,
        "negotiation": list(diag.negotiation),
    }


def _decode_diagnostics(raw: dict[str, Any]) -> Diagnostics:
    return Diagnostics(
        trace_id=str(raw.get("trace_id") or ""),
        request_id=str(raw.get("request_id") or ""),
        reason_code=str(raw.get("reason_code") or ""),
        negotiation=tuple(str(item) for item in raw.get("negotiation") or ()),
    )


def _content_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _decode_authority(raw: Any) -> str:
    value = PAGE_AUTHORITY if raw is None else str(raw)
    if not re.fullmatch(AUTHORITY_PATTERN, value):
        raise DomainBoundaryError(
            "storage.wiki.authority",
            "unsupported claim authority",
            reason_code="scope_invalid",
        )
    return value


def _decode_validity(raw: Any, field: str) -> str:
    value = "" if raw is None else str(raw)
    if not re.fullmatch(VALIDITY_PATTERN, value):
        raise DomainBoundaryError(
            f"storage.wiki.{field}",
            "invalid claim validity timestamp",
            reason_code="invalid_request",
        )
    return value


def _encode_claim(claim: Claim) -> dict[str, Any]:
    return {
        "id": claim.id,
        "claim": claim.claim,
        "confidence": claim.confidence,
        "source": claim.source,
        "updated": claim.updated,
        "status": claim.status.value,
        "authority": claim.authority,
        "valid_from": claim.valid_from,
        "valid_until": claim.valid_until,
        "evidence": [
            {
                "id": item.id,
                "excerpt": item.excerpt,
                "source_ref": item.source_ref,
                "status": item.status,
                "diagnostics": _encode_diagnostics(item.diagnostics),
            }
            for item in claim.evidence
        ],
        "diagnostics": _encode_diagnostics(claim.diagnostics),
    }


def _decode_claim(raw: dict[str, Any], body: str = "") -> Claim:
    evidence = tuple(
        Evidence(
            id=str(item["id"]),
            excerpt=str(item.get("excerpt") or ""),
            source_ref=str(item.get("source_ref") or ""),
            status=str(item.get("status") or ""),
            diagnostics=_decode_diagnostics(item.get("diagnostics") or {}),
        )
        for item in raw.get("evidence") or ()
    )
    return Claim(
        id=str(raw.get("id") or ""),
        claim=body or str(raw.get("claim") or ""),
        confidence=float(raw.get("confidence") or 0.0),
        source=str(raw.get("source") or ""),
        updated=str(raw.get("updated") or ""),
        status=ClaimStatus(str(raw.get("status") or ClaimStatus.STALE.value)),
        evidence=evidence,
        diagnostics=_decode_diagnostics(raw.get("diagnostics") or {}),
        authority=_decode_authority(raw.get("authority")),
        valid_from=_decode_validity(raw.get("valid_from"), "valid_from"),
        valid_until=_decode_validity(raw.get("valid_until"), "valid_until"),
    )


def render_wiki_page(page: WikiPage) -> str:
    primary = page.claims[0] if page.claims else None
    payload: dict[str, Any] = {
        "id": page.id,
        "path": page.path,
        "title": page.title,
        "scope": {
            "tenant_id": page.scope.tenant_id,
            "scope_id": page.scope.scope_id,
            "user_id": page.scope.user_id,
        },
        "owner": page.owner,
        "acl": list(page.acl),
        "version": page.version,
        "status": page.status,
        "diagnostics": _encode_diagnostics(page.diagnostics),
        "claim_id": primary.id if primary else "",
        "claim": (primary.claim[:200] if primary else ""),
        "confidence": primary.confidence if primary else 0.0,
        "source": primary.source if primary else "",
        "updated": primary.updated if primary else "",
        "claim_status": primary.status.value if primary else ClaimStatus.STALE.value,
        "authority": primary.authority if primary else PAGE_AUTHORITY,
        "valid_from": primary.valid_from if primary else "",
        "valid_until": primary.valid_until if primary else "",
        "claim_diagnostics": _encode_diagnostics(primary.diagnostics)
        if primary
        else {},
        "evidence": (
            [
                {
                    "id": item.id,
                    "excerpt": item.excerpt,
                    "source_ref": item.source_ref,
                    "status": item.status,
                    "diagnostics": _encode_diagnostics(item.diagnostics),
                }
                for item in primary.evidence
            ]
            if primary
            else []
        ),
        "claims": [_encode_claim(claim) for claim in page.claims[1:]],
    }
    payload["content_hash"] = _content_hash(payload)
    body = primary.claim if primary else ""
    return (
        f"{_FENCE}{json.dumps(payload, ensure_ascii=False, indent=2)}\n{_FENCE}{body}\n"
    )


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith(_FENCE):
        raise BoundaryError("storage.wiki.frontmatter", "missing frontmatter")
    end = text.find("\n" + _FENCE, len(_FENCE))
    if end < 0:
        raise BoundaryError("storage.wiki.frontmatter", "unterminated frontmatter")
    try:
        payload = json.loads(text[len(_FENCE) : end])
    except (ValueError, TypeError) as exc:
        raise BoundaryError("storage.wiki.frontmatter", "invalid frontmatter") from exc
    if not isinstance(payload, dict):
        raise BoundaryError("storage.wiki.frontmatter", "frontmatter must be an object")
    expected = payload.get("content_hash")
    actual = _content_hash(
        {key: value for key, value in payload.items() if key != "content_hash"}
    )
    if expected != actual:
        raise BoundaryError("storage.wiki.frontmatter", "content hash mismatch")
    body = text[end + len("\n" + _FENCE) :].strip("\n")
    return payload, body


def extract_wiki_body(text: str) -> str:
    """Return the Markdown body from a validated wiki page."""
    return _split_frontmatter(text)[1]


def parse_wiki_page(path: Path) -> WikiPage:
    """Read-only parse: never rename or modify source pages."""
    return _parse_wiki_text(path.read_text(encoding="utf-8"))


def quarantine_corrupt_page(path: Path) -> Path:
    """Explicit write-path repair entry: isolate a corrupt page with a unique suffix."""
    suffix = f"{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    corrupt = path.with_name(f"{path.name}.corrupt-{suffix}")
    path.rename(corrupt)
    return corrupt


def _parse_wiki_text(text: str) -> WikiPage:
    payload, body = _split_frontmatter(text)
    expected = payload.get("content_hash")
    scope_raw = payload.get("scope") or {}
    scope = ScopeRef(
        tenant_id=str(scope_raw.get("tenant_id") or ""),
        scope_id=str(scope_raw.get("scope_id") or ""),
        user_id=str(scope_raw.get("user_id") or ""),
    )
    primary_raw = {
        "id": payload.get("claim_id") or "",
        "claim": payload.get("claim") or "",
        "confidence": payload.get("confidence") or 0.0,
        "source": payload.get("source") or "",
        "updated": payload.get("updated") or "",
        "status": payload.get("claim_status") or ClaimStatus.STALE.value,
        "evidence": payload.get("evidence") or (),
        "diagnostics": payload.get("claim_diagnostics") or {},
        "authority": payload.get("authority"),
        "valid_from": payload.get("valid_from"),
        "valid_until": payload.get("valid_until"),
    }
    claims = [_decode_claim(primary_raw, body)]
    claims.extend(
        _decode_claim(raw)
        for raw in payload.get("claims") or ()
        if isinstance(raw, dict)
    )
    return WikiPage(
        id=str(payload["id"]),
        path=str(payload.get("path") or ""),
        title=str(payload.get("title") or ""),
        scope=scope,
        owner=str(payload.get("owner") or ""),
        acl=tuple(str(item) for item in payload.get("acl") or ()),
        version=int(payload.get("version") or 1),
        content_hash=str(expected),
        claims=tuple(claims),
        status=str(payload.get("status") or ""),
        diagnostics=_decode_diagnostics(payload.get("diagnostics") or {}),
    )
