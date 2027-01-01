"""Versioned narrow-waist memory domain contracts."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Any

from agent_gateway.core.conventions import (
    TIMESTAMP_PATTERN,
    TRACE_ID_PATTERN,
)
from agent_gateway.core.principal import (
    SCOPE_MODES,
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
)
from agent_gateway.core.types import (
    BoundaryError,
    JsonValue,
    require_int,
    require_object,
    require_string,
    require_string_list,
)

DOMAIN_CONTRACT_VERSION: int = 1
RECORD_LAYERS: tuple[str, ...] = (
    "hot",
    "cold",
    "archive",
    "wiki",
    "rules",
    "profile",
    "network",
)
RECORD_STATUSES: tuple[str, ...] = (
    "active",
    "archived",
    "deleted",
    "superseded",
    "hidden",
    "stale",
    "contested",
    "resolved",
)
SLEEP_PHASES: tuple[str, ...] = ("repair", "downscale", "clear", "dream", "verify")
SLEEP_PROFILES: tuple[str, ...] = ("nightly", "deep", "manual", "idle")
PAGE_AUTHORITY = "page"
AUTHORITY_PATTERN = r"^[a-z0-9_-]{1,32}$"
VALIDITY_PATTERN = rf"^(|{TIMESTAMP_PATTERN[1:-1]})$"
DEFAULT_RULE_AUTHORITY_LEVELS: dict[str, int] = {
    "global": 0,
    "tenant": 10,
    "department": 20,
    "project": 30,
    "user": 40,
}


class ClaimStatus(StrEnum):
    ACTIVE = "active"
    CONTESTED = "contested"
    RESOLVED = "resolved"
    STALE = "stale"


class DomainBoundaryError(BoundaryError):
    def __init__(
        self,
        where: str,
        message: str,
        *,
        reason_code: str = "invalid_request",
        trace_id: str = "",
        request_id: str = "",
        negotiation: tuple[str, ...] = (),
    ) -> None:
        super().__init__(where, message)
        self.reason_code = reason_code
        self.trace_id = trace_id
        self.request_id = request_id
        self.negotiation = negotiation


def _extract_diagnostics(raw: object) -> tuple[str, str]:
    if not isinstance(raw, dict):
        return "", ""
    diagnostics = raw.get("diagnostics")
    if not isinstance(diagnostics, dict):
        return "", ""
    trace_id = diagnostics.get("trace_id")
    request_id = diagnostics.get("request_id")
    valid_trace = (
        trace_id
        if isinstance(trace_id, str) and re.fullmatch(TRACE_ID_PATTERN, trace_id)
        else ""
    )
    valid_request = (
        request_id if isinstance(request_id, str) and request_id.strip() else ""
    )
    return valid_trace, valid_request


@dataclass(frozen=True)
class Diagnostics:
    trace_id: str
    request_id: str
    reason_code: str = ""
    negotiation: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not re.fullmatch(TRACE_ID_PATTERN, self.trace_id):
            raise DomainBoundaryError(
                "diagnostics.trace_id",
                "invalid trace_id",
                trace_id=self.trace_id,
                request_id=self.request_id,
            )
        if not self.request_id.strip():
            raise DomainBoundaryError(
                "diagnostics.request_id",
                "request_id is required",
                trace_id=self.trace_id,
                request_id=self.request_id,
            )
        object.__setattr__(self, "negotiation", tuple(self.negotiation))


@dataclass(frozen=True)
class MemoryRecord:
    id: str
    scope: ScopeRef
    kind: str
    layer: str
    status: str
    version: int
    content: str
    provenance: str
    evidence: tuple[str, ...]
    importance: int
    dimensions: dict[str, JsonValue]
    diagnostics: Diagnostics


@dataclass(frozen=True)
class RetrievalRequest:
    scope: ScopeRef
    access_mode: str
    text: str
    terms: tuple[str, ...]
    filters: dict[str, JsonValue]
    diagnostics: Diagnostics


@dataclass(frozen=True)
class RetrievalResult:
    items: tuple[MemoryRecord, ...]
    truncated: bool
    next_cursor: str
    diagnostics: Diagnostics


@dataclass(frozen=True)
class AccessPolicy:
    principal: Principal
    scope_filter: ScopeFilter
    mode: str
    diagnostics: Diagnostics


@dataclass(frozen=True)
class Evidence:
    id: str
    excerpt: str
    source_ref: str
    status: str
    diagnostics: Diagnostics


@dataclass(frozen=True)
class Claim:
    id: str
    claim: str
    confidence: float
    source: str
    updated: str
    status: ClaimStatus
    evidence: tuple[Evidence, ...]
    diagnostics: Diagnostics
    authority: str = PAGE_AUTHORITY
    valid_from: str = ""
    valid_until: str = ""


@dataclass(frozen=True)
class WikiPage:
    id: str
    path: str
    title: str
    scope: ScopeRef
    owner: str
    acl: tuple[str, ...]
    version: int
    content_hash: str
    claims: tuple[Claim, ...]
    status: str
    diagnostics: Diagnostics


@dataclass(frozen=True)
class ConsolidationJob:
    id: str
    scope: ScopeRef
    kind: str
    cursor: str
    budget: dict[str, JsonValue]
    status: str
    diagnostics: Diagnostics


@dataclass(frozen=True)
class SleepCycle:
    id: str
    scope: ScopeRef
    trigger: str
    profile: str
    phases: tuple[str, ...]
    budget: dict[str, JsonValue]
    diagnostics: Diagnostics


_DOMAIN_TYPES: tuple[type, ...] = (
    MemoryRecord,
    RetrievalRequest,
    RetrievalResult,
    AccessPolicy,
    WikiPage,
    Claim,
    Evidence,
    ConsolidationJob,
    SleepCycle,
)


def _schema_type(
    annotation: str, type_name: str = "", field_name: str = ""
) -> dict[str, Any]:
    if (type_name, field_name) == ("MemoryRecord", "layer"):
        return {"type": "string", "enum": list(RECORD_LAYERS)}
    if (type_name, field_name) == ("MemoryRecord", "status"):
        return {"type": "string", "enum": list(RECORD_STATUSES)}
    if (type_name, field_name) == ("Claim", "updated"):
        return {"type": "string", "pattern": TIMESTAMP_PATTERN}
    if (type_name, field_name) == ("Claim", "authority"):
        return {"type": "string", "pattern": AUTHORITY_PATTERN}
    if (type_name, field_name) in (
        ("Claim", "valid_from"),
        ("Claim", "valid_until"),
    ):
        return {"type": "string", "pattern": VALIDITY_PATTERN}
    if type_name in ("Claim", "Evidence") and field_name == "status":
        return {"type": "string", "enum": [status.value for status in ClaimStatus]}
    if annotation == "str":
        return {"type": "string"}
    if annotation == "ClaimStatus":
        return {"type": "string", "enum": [status.value for status in ClaimStatus]}
    if annotation in ("int",):
        return {"type": "integer"}
    if annotation in ("float",):
        return {"type": "number"}
    if annotation in ("bool",):
        return {"type": "boolean"}
    if annotation.startswith(("tuple[", "list[")):
        return {"type": "array"}
    if annotation.startswith("dict[") or annotation in (
        "ScopeRef",
        "Principal",
        "ScopeFilter",
        "Diagnostics",
    ):
        return {"type": "object"}
    raise ValueError(f"unsupported domain annotation: {annotation}")


def domain_schema() -> dict[str, Any]:
    types: dict[str, Any] = {}
    for cls in _DOMAIN_TYPES:
        types[cls.__name__] = {
            "type": "object",
            "properties": {
                item.name: _schema_type(str(item.type), cls.__name__, item.name)
                for item in fields(cls)
            },
            "required": [item.name for item in fields(cls)],
        }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "contract_version": DOMAIN_CONTRACT_VERSION,
        "types": types,
        "diagnostics": {
            "fields": ["trace_id", "request_id", "reason_code", "negotiation"],
            "trace_id_pattern": TRACE_ID_PATTERN,
        },
        "scope_modes": list(SCOPE_MODES),
        "claim_statuses": [status.value for status in ClaimStatus],
        "claim_authority": {
            "default": PAGE_AUTHORITY,
            "pattern": AUTHORITY_PATTERN,
            "validity_pattern": VALIDITY_PATTERN,
            "default_rule_levels": DEFAULT_RULE_AUTHORITY_LEVELS,
        },
        "sleep_phases": list(SLEEP_PHASES),
        "sleep_profiles": list(SLEEP_PROFILES),
        "record_layers": list(RECORD_LAYERS),
        "record_statuses": list(RECORD_STATUSES),
    }


def _require_diagnostics(raw: object, where: str) -> Diagnostics:
    obj = require_object(raw, f"{where}.diagnostics")
    trace_id = require_string(obj.get("trace_id"), f"{where}.diagnostics.trace_id")
    if not re.fullmatch(TRACE_ID_PATTERN, trace_id):
        raise DomainBoundaryError(
            f"{where}.diagnostics.trace_id",
            "invalid trace_id",
            reason_code="invalid_request",
        )
    request_id = require_string(
        obj.get("request_id"), f"{where}.diagnostics.request_id"
    )
    reason_code = require_string(
        obj.get("reason_code", ""), f"{where}.diagnostics.reason_code"
    )
    negotiation = require_string_list(
        obj.get("negotiation", []), f"{where}.diagnostics.negotiation"
    )
    try:
        return Diagnostics(
            trace_id=trace_id,
            request_id=request_id,
            reason_code=reason_code,
            negotiation=tuple(negotiation),
        )
    except DomainBoundaryError as exc:
        raise DomainBoundaryError(
            f"{where}.{exc.where}",
            exc.message,
            reason_code=exc.reason_code,
            trace_id=trace_id,
            request_id=request_id,
        ) from exc


def _require_scope(raw: object, where: str) -> ScopeRef:
    obj = require_object(raw, f"{where}.scope")
    try:
        return ScopeRef(
            tenant_id=require_string(obj.get("tenant_id"), f"{where}.scope.tenant_id"),
            scope_id=require_string(obj.get("scope_id"), f"{where}.scope.scope_id"),
            user_id=require_string(obj.get("user_id", ""), f"{where}.scope.user_id"),
        )
    except ScopeError as exc:
        raise DomainBoundaryError(
            f"{where}.scope", exc.code, reason_code=exc.code
        ) from exc


def _require_choice(value: object, choices: tuple[str, ...], where: str) -> str:
    text = require_string(value, where)
    if text not in choices:
        raise DomainBoundaryError(
            where, "unsupported value", reason_code="invalid_request"
        )
    return text


def _require_timestamp(value: object, where: str) -> str:
    text = require_string(value, where)
    if not re.fullmatch(TIMESTAMP_PATTERN, text):
        raise DomainBoundaryError(
            where, "invalid timestamp", reason_code="invalid_request"
        )
    return text


def _attach_diagnostics(raw: object, exc: BoundaryError) -> DomainBoundaryError:
    trace_id, request_id = _extract_diagnostics(raw)
    if isinstance(exc, DomainBoundaryError):
        if not exc.trace_id:
            exc.trace_id = trace_id
        if not exc.request_id:
            exc.request_id = request_id
        return exc
    return DomainBoundaryError(
        exc.where,
        exc.message,
        reason_code="invalid_request",
        trace_id=trace_id,
        request_id=request_id,
    )


def validate_record(raw: object) -> MemoryRecord:
    try:
        return _validate_record(raw)
    except BoundaryError as exc:
        raise _attach_diagnostics(raw, exc) from exc


def _validate_record(raw: object) -> MemoryRecord:
    obj = require_object(raw, "MemoryRecord")
    evidence = require_string_list(obj.get("evidence", []), "MemoryRecord.evidence")
    dimensions_obj = require_object(
        obj.get("dimensions", {}), "MemoryRecord.dimensions"
    )
    return MemoryRecord(
        id=require_string(obj.get("id"), "MemoryRecord.id"),
        scope=_require_scope(obj.get("scope"), "MemoryRecord"),
        kind=require_string(obj.get("kind"), "MemoryRecord.kind"),
        layer=_require_choice(obj.get("layer"), RECORD_LAYERS, "MemoryRecord.layer"),
        status=_require_choice(
            obj.get("status"), RECORD_STATUSES, "MemoryRecord.status"
        ),
        version=require_int(obj.get("version"), "MemoryRecord.version"),
        content=require_string(obj.get("content"), "MemoryRecord.content"),
        provenance=require_string(obj.get("provenance"), "MemoryRecord.provenance"),
        evidence=tuple(evidence),
        importance=require_int(obj.get("importance"), "MemoryRecord.importance"),
        dimensions=dimensions_obj,
        diagnostics=_require_diagnostics(obj.get("diagnostics"), "MemoryRecord"),
    )


def validate_claim(raw: object) -> Claim:
    try:
        return _validate_claim(raw)
    except BoundaryError as exc:
        raise _attach_diagnostics(raw, exc) from exc


def _validate_claim(raw: object) -> Claim:
    obj = require_object(raw, "Claim")
    status_text = require_string(obj.get("status"), "Claim.status")
    try:
        status = ClaimStatus(status_text)
    except ValueError as exc:
        raise DomainBoundaryError(
            "Claim.status", "unsupported claim status", reason_code="invalid_request"
        ) from exc
    raw_confidence = obj.get("confidence")
    if isinstance(raw_confidence, bool) or not isinstance(raw_confidence, (int, float)):
        raise DomainBoundaryError(
            "Claim.confidence", "expected finite number", reason_code="invalid_request"
        )
    confidence = float(raw_confidence)
    evidence = obj.get("evidence", [])
    if not isinstance(evidence, list):
        raise DomainBoundaryError(
            "Claim.evidence", "expected list", reason_code="invalid_request"
        )
    authority = require_string(obj.get("authority", PAGE_AUTHORITY), "Claim.authority")
    if not re.fullmatch(AUTHORITY_PATTERN, authority):
        raise DomainBoundaryError(
            "Claim.authority",
            "unsupported claim authority",
            reason_code="invalid_request",
        )
    valid_from = require_string(obj.get("valid_from", ""), "Claim.valid_from")
    valid_until = require_string(obj.get("valid_until", ""), "Claim.valid_until")
    for name, value in (("valid_from", valid_from), ("valid_until", valid_until)):
        if not re.fullmatch(VALIDITY_PATTERN, value):
            raise DomainBoundaryError(
                f"Claim.{name}",
                "invalid validity timestamp",
                reason_code="invalid_request",
            )
    return Claim(
        id=require_string(obj.get("id"), "Claim.id"),
        claim=require_string(obj.get("claim"), "Claim.claim"),
        confidence=confidence,
        source=require_string(obj.get("source"), "Claim.source"),
        updated=_require_timestamp(obj.get("updated"), "Claim.updated"),
        status=status,
        evidence=tuple(
            validate_evidence(item, f"Claim.evidence[{index}]")
            for index, item in enumerate(evidence)
        ),
        diagnostics=_require_diagnostics(obj.get("diagnostics"), "Claim"),
        authority=authority,
        valid_from=valid_from,
        valid_until=valid_until,
    )


def validate_evidence(raw: object, where: str = "Evidence") -> Evidence:
    try:
        return _validate_evidence(raw, where)
    except BoundaryError as exc:
        raise _attach_diagnostics(raw, exc) from exc


def _validate_evidence(raw: object, where: str = "Evidence") -> Evidence:
    obj = require_object(raw, where)
    return Evidence(
        id=require_string(obj.get("id"), f"{where}.id"),
        excerpt=require_string(obj.get("excerpt"), f"{where}.excerpt"),
        source_ref=require_string(obj.get("source_ref"), f"{where}.source_ref"),
        status=_require_choice(
            obj.get("status"), tuple(s.value for s in ClaimStatus), f"{where}.status"
        ),
        diagnostics=_require_diagnostics(obj.get("diagnostics"), where),
    )
