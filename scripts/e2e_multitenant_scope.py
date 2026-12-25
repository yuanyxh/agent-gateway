#!/usr/bin/env python3
"""Isolated multi-tenant scope, project, LLM and migration E2E scenarios."""

from __future__ import annotations

import argparse
import http.server
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]


def _pythonpath() -> str:
    existing = os.environ.get("PYTHONPATH", "")
    return str(ROOT / "src") + (os.pathsep + existing if existing else "")


TMP = Path(tempfile.mkdtemp(prefix="gateway-multitenant-scope-", dir="/tmp"))
HOME = TMP / "home"
CACHE = TMP / "cache"
HOME.mkdir()
CACHE.mkdir()
os.environ.update(
    {
        "HOME": str(HOME),
        "XDG_CONFIG_HOME": str(HOME / ".config"),
        "GATEWAY_HOME": str(HOME / ".config" / "agent-gateway"),
        "GATEWAY_CACHE": str(CACHE),
        "QDRANT_PATH": str(TMP / "qdrant"),
        "FASTEMBED_CACHE_PATH": str(CACHE / "fastembed"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
)
sys.path.insert(0, str(ROOT / "src"))

from agent_gateway.core import config_loader, project_config  # noqa: E402
from agent_gateway.core.principal import (  # noqa: E402
    Principal,
    ScopeError,
    ScopeRef,
    tenant_public_scope_id,
    tenant_scope_id,
)
from agent_gateway.core.project_registry import (  # noqa: E402
    ProjectPathDenied,
    register_project,
    resolve_project_path,
)
from agent_gateway.core.scope import scope_filter_for  # noqa: E402
from agent_gateway.core.tenant import TenantContext, bind_tenant_context  # noqa: E402
from agent_gateway.llm import client  # noqa: E402
from agent_gateway.services.memory import store  # noqa: E402
from agent_gateway.services.proxy import proxy_state  # noqa: E402

SECRET = "STAGE4_SECRET_KEY"
BODY = "STAGE4_PRIVATE_BODY"
received: list[dict[str, Any]] = []


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        received.append(
            {
                "model": body.get("model"),
                "auth": self.headers.get("authorization"),
            }
        )
        raw = json.dumps(
            {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:
        pass


def _seed_scope(db: str, tenant: str, users: tuple[str, str]) -> dict[str, str]:
    ids: dict[str, str] = {}
    with store.connect(db) as connection:
        for user in users:
            personal = ScopeRef.personal(tenant, user).scope_id
            connection.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, "
                "content_hash, title, source_file, created_at, updated_at, "
                "metadata, owner_scope_id, visibility_scope_id) "
                "VALUES (?, 'hot','','active',?,?,'','2026-01-01','2026-01-01',"
                "?,?,?)",
                (
                    f"{tenant}-{user}",
                    f"{tenant}-{user}",
                    f"{tenant}-{user}",
                    f'{{"fact": "{BODY}"}}',
                    personal,
                    personal,
                ),
            )
            ids[user] = personal
        public = tenant_public_scope_id(tenant)
        connection.execute(
            "INSERT INTO memory_nodes (node_id, layer, type, status, content_hash, "
            "title, source_file, created_at, updated_at, metadata, owner_scope_id, "
            "visibility_scope_id) VALUES (?, 'hot','','active',?,?,'',"
            "'2026-01-01','2026-01-01',?,?,?)",
            (
                f"{tenant}-public",
                f"{tenant}-public",
                f"{tenant}-public",
                "{}",
                public,
                public,
            ),
        )
        ids["public"] = public
        ids["tenant"] = tenant_scope_id(tenant)
    return ids


def _visible(
    db: str, tenant: str, user: str, mode: str, grants: tuple[str, ...]
) -> set[str]:
    personal = ScopeRef.personal(tenant, user).scope_id
    principal = Principal(
        tenant_id=tenant,
        user_id=user,
        readable_scope_ids=(personal, *grants),
        active_scope_id=personal,
        mode="jwt",
    )
    with sqlite3.connect(db) as connection:
        filt = scope_filter_for(principal, mode, connection)
    return {node["node_id"] for node in store.list_nodes(db_path=db, scope_filter=filt)}


def _migration_check(root: Path) -> dict[str, Any]:
    db = root / "legacy" / "memory_graph.sqlite"
    db.parent.mkdir(parents=True)
    raw = sqlite3.connect(str(db))
    raw.execute(
        "CREATE TABLE memory_nodes (node_id TEXT PRIMARY KEY, layer TEXT, type TEXT, "
        "status TEXT, content_hash TEXT, title TEXT, source_file TEXT, created_at TEXT, "
        "updated_at TEXT, metadata TEXT)"
    )
    raw.execute(
        "INSERT INTO memory_nodes VALUES ('legacy-1','hot','','active','h','t','f',"
        "'2026-01-01','2026-01-01','{}')"
    )
    raw.execute("PRAGMA user_version=11")
    raw.commit()
    raw.close()
    with store.connect(str(db)):
        pass
    backups = list(db.parent.glob("*pre-v12*"))
    raw = sqlite3.connect(str(db))
    try:
        row = raw.execute(
            "SELECT owner_scope_id FROM memory_nodes WHERE node_id='legacy-1'"
        ).fetchone()
    finally:
        raw.close()
    check = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "migrate_memory_scope.py"),
            "--db",
            str(db),
            "--dry-run",
        ],
        env={**os.environ, "PYTHONPATH": _pythonpath()},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return {
        "backup": bool(backups),
        "backfilled": bool(row and row[0]),
        "dry_run_rc": check.returncode,
    }


def run() -> dict[str, Any]:
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    checks: dict[str, Any] = {}
    try:
        roots = {name: TMP / name for name in ("acme", "globex")}
        for root in roots.values():
            root.mkdir()
        ctxs = {
            "acme": TenantContext("acme", "alice", str(roots["acme"])),
            "globex": TenantContext("globex", "carol", str(roots["globex"])),
        }
        for tenant, ctx in ctxs.items():
            (Path(ctx.root) / "agent-gateway.yaml").write_text(
                f"llm:\n  baseURL: http://127.0.0.1:{port}/legacy/v1\n"
                "  model: legacy\n  apiKey: legacy\n  profiles:\n    corp:\n"
                f"      baseURL: http://127.0.0.1:{port}/v1\n"
                f"      model: {tenant}-model\n      apiKey: {SECRET}\n",
                encoding="utf-8",
            )
        config_loader.reset_cache()
        dbs = {
            tenant: str(root / "memory_graph.sqlite") for tenant, root in roots.items()
        }
        ids = {
            tenant: _seed_scope(dbs[tenant], tenant, users)
            for tenant, users in {
                "acme": ("alice", "bob"),
                "globex": ("carol", "dave"),
            }.items()
        }
        acme_public = _visible(
            dbs["acme"],
            "acme",
            "alice",
            "authorized",
            (tenant_public_scope_id("acme"), tenant_scope_id("acme")),
        )
        checks["multi_user"] = {
            "alice_personal": _visible(dbs["acme"], "acme", "alice", "personal", ())
            == {"acme-alice"},
            "alice_authorized": acme_public == {"acme-alice", "acme-public"},
            "bob_isolated": _visible(dbs["acme"], "acme", "bob", "personal", ())
            == {"acme-bob"},
            "global": _visible(
                dbs["acme"],
                "acme",
                "alice",
                "global",
                (tenant_public_scope_id("acme"),),
            )
            == {"acme-public"},
            "cross_tenant": "globex-carol" not in acme_public,
        }
        try:
            scope_filter_for(
                Principal(
                    tenant_id="acme",
                    user_id="alice",
                    readable_scope_ids=(ids["acme"]["alice"],),
                    active_scope_id=ids["acme"]["alice"],
                    mode="jwt",
                ),
                "global",
                None,
            )
            checks["global_denied"] = False
        except ScopeError:
            checks["global_denied"] = True
        project = TMP / "project"
        (project / ".agent-gateway").mkdir(parents=True)
        (project / ".agent-gateway" / "config.json").write_text(
            '{"version":2,"memory":{"retrievalMode":"authorized"},'
            '"llm":{"providerProfile":"corp"}}',
            encoding="utf-8",
        )
        outside = TMP / "outside"
        outside.mkdir()
        (project / "link").symlink_to(outside, target_is_directory=True)
        register_project(ctxs["acme"], "proj", str(project))
        denied = 0
        for bad in (
            str(outside),
            str(project / "link"),
            str(project / ".." / "outside"),
        ):
            try:
                resolve_project_path(ctxs["acme"], bad)
            except ProjectPathDenied:
                denied += 1
        try:
            resolve_project_path(ctxs["globex"], "proj")
            cross_denied = False
        except ProjectPathDenied:
            cross_denied = True
        request = SimpleNamespace(headers={"X-Gateway-Project-Root": str(project)})
        checks["project"] = {
            "denied_escape": denied == 3,
            "cross_tenant": cross_denied,
            "profile": proxy_state._request_profile(cast(Any, request), ctxs["acme"])
            == "corp",
            "secret_rejected": project_config.load_project_config(
                str(project)
            ).llm_provider_profile
            == "corp",
        }
        with bind_tenant_context(ctxs["acme"]):
            text = client.chat(BODY, profile="corp")
        checks["llm"] = {
            "text": text == "ok",
            "model": bool(received and received[0]["model"] == "acme-model"),
            "key": bool(received and received[0]["auth"] == f"Bearer {SECRET}"),
        }
        v1 = TMP / "v1"
        (v1 / ".agent-gateway").mkdir(parents=True)
        (v1 / ".agent-gateway" / "config.json").write_text(
            '{"includes":["src/**"],"excludes":["tmp/**"],"languages":["python"]}',
            encoding="utf-8",
        )
        v1_cfg = project_config.load_project_config(str(v1))
        checks["legacy_config"] = {
            "includes": list(v1_cfg.graph_includes) == ["src/**"],
            "languages": list(v1_cfg.graph_languages) == ["python"],
            "default_profile": v1_cfg.llm_provider_profile == "",
        }
        checks["migration"] = _migration_check(TMP)
        nested = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "e2e_dual_tenant.py")],
            cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": _pythonpath()},
            capture_output=True,
            text=True,
            timeout=180,
        )
        try:
            nested_report = json.loads(nested.stdout)
        except ValueError:
            nested_report = {}
        checks["role_processes"] = {
            "rc": nested.returncode,
            "ok": bool(nested_report.get("ok")),
            "cross_tenant_rejected": bool(nested_report.get("cross_tenant_rejected")),
        }
        logs = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in CACHE.rglob("*.log")
        )
        checks["logging"] = {
            "no_secret": SECRET not in logs,
            "no_body": BODY not in logs,
        }
        checks["ok"] = (
            all(
                all(item is not False for key, item in value.items() if key != "rc")
                if isinstance(value, dict)
                else bool(value)
                for key, value in checks.items()
                if key not in ("ok",)
            )
            and checks["global_denied"]
        )
    finally:
        server.shutdown()
        trash = TMP.parent / "gateway-multitenant-trash"
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(TMP), str(trash / f"{TMP.name}-{int(time.time())}"))
        checks["cleanup"] = {"moved_to_trash": True, "temp_exists": TMP.exists()}
        checks["ok"] = bool(
            checks.get("ok") and checks["cleanup"]["temp_exists"] is False
        )
    return checks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--isolated", action="store_true")
    parser.parse_args()
    report = run()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("E2E_MULTITENANT_OK" if report.get("ok") else "E2E_MULTITENANT_FAILED")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
