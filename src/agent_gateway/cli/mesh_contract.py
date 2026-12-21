"""Mesh service-card, message, registry, inbox and HTTP route contract."""

from __future__ import annotations

from typing import Any

from agent_gateway.core.conventions import (
    CONTRACT_VERSION,
    DOMAIN_STATUSES,
    ERROR_NAMESPACES,
    GATEWAY_ID_PREFIX,
    MESSAGE_ID_PATTERN,
    SERVICE_ID_PATTERN,
    TRACE_ID_HEADER,
)
from agent_gateway.services.mesh import models, registry, settings
from agent_gateway.services.mesh.api import LOCAL_HOSTS, MESH_ROUTE_SPECS

__all__ = ["mesh_contract"]


def _model_fields(model: Any) -> dict[str, dict[str, Any]]:
    schema = model.model_json_schema()
    required = set(schema.get("required") or [])
    fields: dict[str, dict[str, Any]] = {}
    for name, prop in (schema.get("properties") or {}).items():
        info = model.model_fields.get(name)
        spec: dict[str, Any] = {
            "type": prop.get("type")
            or ("string|null" if "anyOf" in prop else "object"),
            "required": name in required,
        }
        if "enum" in prop:
            spec["enum"] = list(prop["enum"])
        if "default" in prop:
            default = prop["default"]
            if name == "heartbeat_at":
                spec["default"] = "now (UTC RFC3339)"
            else:
                spec["default"] = default
        elif info is not None and info.default_factory is not None:
            factory = getattr(
                info.default_factory, "__name__", str(info.default_factory)
            )
            spec["default"] = {
                "default_factory": factory,
                "note": "uuid4 hex"
                if name == "id" and model is models.MeshMessage
                else None,
            }
        if "format" in prop:
            spec["format"] = prop["format"]
        if prop.get("additionalProperties") is True:
            spec["additional_properties"] = True
        if "items" in prop:
            spec["items"] = prop["items"].get("type", "object")
        fields[name] = spec
    return fields


def _config_ref(path: str) -> dict[str, Any]:
    from agent_gateway.core.config_schema import CONFIG_KEYS

    entry = CONFIG_KEYS.get(path)
    if entry is None:
        return {"path": path}
    return {
        "path": path,
        "type": entry["type"],
        "default": entry["default"],
        "owner": entry["owner"],
    }


def mesh_contract() -> dict[str, Any]:
    mesh_errors = sorted(ERROR_NAMESPACES["mesh"])
    card_fields = _model_fields(models.ServiceCard)
    message_fields = _model_fields(models.MeshMessage)
    for name, spec in card_fields.items():
        if name in ("metadata", "heartbeat_at", "ttl_seconds"):
            spec["optional"] = True
    return {
        "package": "agent-gateway",
        "contract_version": CONTRACT_VERSION,
        "conventions_file": "conventions.json",
        "schema_version": models.SCHEMA_VERSION,
        "service_card": {
            "model": "agent_gateway.services.mesh.models.ServiceCard",
            "required_fields": ["id", "name", "endpoint"],
            "fields": card_fields,
            "id_pattern": SERVICE_ID_PATTERN,
            "defaults": {
                "schema_version": models.SCHEMA_VERSION,
                "kind": "agent",
                "owner_gateway": "",
                "transport": "directory",
                "capabilities": [],
                "metadata": {},
                "status": "ready",
                "start_command": None,
                "startable": False,
                "ttl_seconds": models.DEFAULT_TTL_SECONDS,
            },
            "field_order": list(models.ServiceCard.model_fields),
        },
        "message": {
            "model": "agent_gateway.services.mesh.models.MeshMessage",
            "required_fields": ["sender", "recipient"],
            "fields": message_fields,
            "id_pattern": MESSAGE_ID_PATTERN,
            "id_generation": "uuid4 hex",
            "payload_max_bytes": models.MAX_PAYLOAD_BYTES,
            "payload": {
                "type": "object",
                "default": {},
                "structure": {
                    "service_start": {"action": "start"},
                    "task_start_sender": "gateway",
                    "note": "arbitrary JSON object; control start uses {action:'start'}",
                },
            },
        },
        "enums": {
            "service_kinds": ["workspace", "agent", "gateway", "custom"],
            "transports": ["directory", "http"],
            "service_statuses": list(DOMAIN_STATUSES["mesh_service"]),
            "message_kinds": list(DOMAIN_STATUSES["mesh_message_kind"]),
            "absorb_kinds": ["workspace", "agent"],
            "host_used": {
                "kind": ["workspace"],
                "transport": ["directory"],
                "capability": ["agent"],
                "message_kinds": ["notify", "task", "reply", "control"],
                "gateway_capability": ["mesh"],
            },
        },
        "errors": {
            "namespace": "mesh",
            "conventions_ref": "conventions.json errors.namespaces.mesh",
            "codes": mesh_errors,
            "enum_values": [item.value for item in models.MeshErrorCode],
            "http_status": {
                code: ERROR_NAMESPACES["mesh"][code]["http_status"]
                for code in mesh_errors
            },
            "middleware_codes": ["invalid_origin", "invalid_host", "unauthorized"],
            "mesh_disabled": "mesh_disabled not in MeshErrorCode; disabled MCP tools return {ok:false,error_code:'mesh_disabled'}",
        },
        "registry": {
            "root": "<GATEWAY_HOME>/mesh (or server.mesh.dataDir)",
            "services_dir": registry.SERVICES_DIR,
            "trash_dir": f"{registry.SERVICES_DIR}/{registry.TRASH_DIR}",
            "card_file": f"{registry.SERVICES_DIR}/<service_id>.json",
            "card_list": "sorted glob *.json",
            "id_pattern": SERVICE_ID_PATTERN,
            "max_services": registry.MAX_SERVICES,
            "ttl_seconds_default": models.DEFAULT_TTL_SECONDS,
            "heartbeat_ttl_config": _config_ref("server.mesh.heartbeatTtlSeconds"),
            "gateway_id": {
                "config_key": "server.mesh.gatewayId",
                "default": f"{GATEWAY_ID_PREFIX}<hostname first label>",
            },
            "atomic_write": {
                "temp_prefix": ".<stem>-",
                "temp_suffix": ".tmp",
                "fsync": True,
                "mode": "0600",
                "replace": "os.replace",
            },
            "expiry": {
                "is_alive": "(now - heartbeat_at) <= ttl_seconds",
                "expired_status": "offline",
                "prune": "expired or unreadable cards move to .trash",
            },
            "remote_absorb": {
                "kinds": ["workspace", "agent"],
                "ttl_cap_seconds": 300,
                "existing_card": "not overwritten",
            },
        },
        "inbox": {
            "root": "<GATEWAY_HOME>/mesh/inbox (server transport root)",
            "mailbox": "card.endpoint; relative paths resolve inside inbox root; must be a strict subdirectory",
            "filename": "{sent_at_unix_ms}-{message_id}.json",
            "layout": {
                "root": "<inbox_root>/",
                "mailbox_dir": "<inbox_root>/<card.endpoint>/",
                "message_file": "<inbox_root>/<card.endpoint>/{sent_at_unix_ms}-{message_id}.json",
                "relative_endpoint": "resolved under inbox_root and must be a strict subdirectory",
                "absolute_endpoint": "accepted only inside inbox_root",
            },
            "format": "json",
            "encoding": "utf-8",
            "indent": 2,
            "listing": "sorted *.json reverse, then limit (default 20)",
            "atomic_write": {
                "temp_prefix": ".<stem>-",
                "temp_suffix": ".tmp",
                "fsync": True,
                "replace": "os.replace",
            },
            "owner_gateway": "local directory cards are owned by gateway_id",
        },
        "transport": {
            "directory": {
                "kind": "directory",
                "deliver": "write message JSON into card mailbox",
                "probe": "mailbox is_dir()",
            },
            "http": {
                "kind": "http",
                "timeout_seconds": 3.0,
                "deliver": "POST {peer.base_url}/mesh/send with Authorization: Bearer <peer.token> and body {message}",
                "probe": "GET {peer.base_url}/mesh/health",
                "list_peer": "GET {peer.base_url}/mesh/services?remote=0",
                "find": "GET {peer.base_url}/mesh/services/{service_id}",
                "peer_fields": ["name", "base_url", "token"],
                "peer_config": _config_ref("server.mesh.peers"),
                "peer_yaml_fields": ["name", "baseUrl", "token"],
            },
            "origin_validation": {
                "scheme": ["http", "https"],
                "userinfo_rejected": True,
                "default_ports": {"http": 80, "https": 443},
            },
        },
        "auth": {
            "loopback_hosts": sorted(LOCAL_HOSTS),
            "local_only_routes": ["/mesh/register", "/mesh/deregister"],
            "middleware": "remote_token_middleware",
            "scheme": "Bearer",
            "header": "Authorization",
            "comparison": "hmac.compare_digest",
            "rules": {
                "origin": "allowed_origins check when configured",
                "token": "Bearer token valid -> Host header must be valid; allowed",
                "local": "request.client.host in loopback hosts -> allowed",
                "else": "unauthorized",
            },
            "non_loopback_requires_token": {
                "config_key": "server.mesh.token",
                "startup_fails": True,
            },
            "register_local_only": "register and deregister reject non-local clients with unauthorized before parsing",
            "remote_register": "only absorbs authenticated peer sender_card of kind workspace/agent; ttl <= 300; no overwrite",
        },
        "routes": [
            {
                "path": spec["path"],
                "methods": list(spec["methods"]),
                "handler": spec["handler"],
                "guarded": True,
            }
            for spec in MESH_ROUTE_SPECS
        ],
        "gateway_card": {
            "id": "gateway_id",
            "name": "agent-gateway",
            "kind": "gateway",
            "owner_gateway": "gateway_id",
            "transport": "http",
            "endpoint": "endpoint_base",
            "capabilities": ["mesh"],
            "status": "ready",
            "path": "/.well-known/agent-card.json",
        },
        "settings": {
            "config_keys": {
                path: _config_ref(path)
                for path in (
                    "server.mesh.enabled",
                    "server.mesh.gatewayId",
                    "server.mesh.dataDir",
                    "server.mesh.token",
                    "server.mesh.heartbeatTtlSeconds",
                    "server.mesh.peers",
                    "server.mesh.advertiseUrl",
                )
            },
            "defaults": {
                "enabled": True,
                "gateway_id": f"{GATEWAY_ID_PREFIX}<hostname first label>",
                "data_dir": "<GATEWAY_HOME>/mesh",
                "heartbeat_ttl": settings.MeshSettings.__dataclass_fields__[
                    "heartbeat_ttl"
                ].default,
            },
        },
        "tools": {
            "names": [
                "service_list",
                "service_send",
                "service_register",
                "service_deregister",
                "service_heartbeat",
                "service_inbox",
                "service_probe",
                "service_start",
            ],
            "disabled_reply": {"ok": False, "error_code": "mesh_disabled"},
            "inbox_default_limit": 20,
        },
        "conventions": {
            "file": "conventions.json",
            "error_namespace": "mesh",
            "error_codes": mesh_errors,
            "trace_header": TRACE_ID_HEADER,
            "message_id_pattern": MESSAGE_ID_PATTERN,
            "service_id_pattern": SERVICE_ID_PATTERN,
        },
    }
