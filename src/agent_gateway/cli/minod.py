"""Command-line entry for the agent gateway (`agent-gateway`).

`--check` validates the local environment, `--serve` starts the enabled services
and records their ports, `--export-contracts` writes the files consumers read.
"""

from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from agent_gateway.cli import env_builder
from agent_gateway.core import config, config_loader, daemon, ports
from agent_gateway.core.conventions import DEFAULT_EDGE_PORT, DEFAULT_PROXY_PORT
from agent_gateway.core.llm_contract import INTERNAL_TOKEN_ENV
from agent_gateway.core.platform import (
    pid_alive,
    private_file,
    spawn_flags,
)
from agent_gateway.core.tenant import (
    TenantContext,
    TenantError,
    load_tenant_contexts_strict,
    tenant_from_env,
)

MIN_PYTHON = (3, 12)

#: service -> (config key for an explicit port, default start port)
SERVICE_PORTS = {
    daemon.SERVICE_GATEWAY_EDGE: ("server.mcp.port", DEFAULT_EDGE_PORT),
    daemon.SERVICE_PROXY: ("server.proxy.port", DEFAULT_PROXY_PORT),
}

#: service -> module exposing `main()`
SERVICE_MODULES = {
    daemon.SERVICE_MEMORY_WORKER: "agent_gateway.services.memory.worker",
    daemon.SERVICE_SCHEDULER_WORKER: "agent_gateway.services.scheduler.worker",
    daemon.SERVICE_GATEWAY_EDGE: "agent_gateway.services.edge.server",
    daemon.SERVICE_PROXY: "agent_gateway.services.proxy.token_proxy",
}

HEALTH_TIMEOUT = 90.0


def _report(passed: bool, message: str) -> bool:
    print(f"  {'ok  ' if passed else 'FAIL'}  {message}")
    return passed


def _config_parses(path: Path) -> tuple[bool, str]:
    try:
        import yaml
    except ImportError:
        return False, "PyYAML is not installed"
    try:
        yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return False, f"config parse error: {exc}"
    return True, f"config parses: {path}"


def _health_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/health"


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    return pid_alive(pid)


def _resolve_port(service: str, context: TenantContext) -> int:
    """Explicit config → recorded healthy service → first free port."""
    key, base = SERVICE_PORTS[service]
    document = config_loader.load_document(
        config_loader.config_file_for_root(context.root)
    )
    configured = config_loader.value_in(document, key, 0)
    if isinstance(configured, int) and configured > 0:
        return configured
    state = daemon.read_state_for(service, context)
    if state:
        port, pid = state.get("port"), state.get("pid")
        if isinstance(port, int) and _alive(pid):
            if daemon.health_ok(_health_url(port), timeout=0.5):
                return port
    return ports.find_available(base)


def _environment(
    service: str,
    port: int | None,
    context: TenantContext | None = None,
    *,
    proxy_port: int | None = None,
    internal_token: str = "",
) -> dict[str, str]:
    env = dict(os.environ)
    if service == daemon.SERVICE_GATEWAY_EDGE:
        env.update(env_builder.mcp_environment(port or DEFAULT_EDGE_PORT, context))
    elif service == daemon.SERVICE_PROXY:
        env.update(env_builder.proxy_environment(port or DEFAULT_PROXY_PORT, context))
    else:
        env.update(env_builder.worker_environment(context))
    if service != daemon.SERVICE_PROXY:
        env["MODEL_PROXY_PORT"] = str(proxy_port or config.model_proxy_port(context))
    if internal_token:
        env[INTERNAL_TOKEN_ENV] = internal_token
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def check(context: TenantContext | None = None) -> int:
    """Report whether a standalone run has everything it needs."""
    context = context if context is not None else TenantContext.default_local()
    ok = True
    root = str(context.root)
    ok = _report(bool(root), f"config root: {root}") and ok

    path = config_loader.config_file_for_root(context.root)
    if path.is_file():
        parsed, message = _config_parses(path)
        ok = _report(parsed, message) and ok
    else:
        _report(True, f"config file: {path} (missing, defaults in use)")

    version = ".".join(str(part) for part in sys.version_info[:3])
    ok = (
        _report(sys.version_info[:2] >= MIN_PYTHON, f"python {version} (need >= 3.12)")
        and ok
    )
    ok = (
        _report(
            bool(context.root) and Path(context.root).is_dir(),
            "runtime state dir resolvable",
        )
        and ok
    )

    for service in SERVICE_PORTS:
        port = _resolve_port(service, context)
        online = not ports.is_available(port) and daemon.health_ok(
            _health_url(port), timeout=0.5
        )
        ok = (
            _report(
                ports.is_available(port) or online,
                f"{service} port {port} free or healthy",
            )
            and ok
        )

    print(f"[agent-gateway] check {'passed' if ok else 'failed'}")
    return 0 if ok else 1


def _shutdown(
    children: dict[str, subprocess.Popen[bytes]], context: TenantContext
) -> None:
    for proc in children.values():
        if proc.poll() is None:
            proc.terminate()
    for proc in children.values():
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    for service in children:
        daemon.clear_state_for(service, context)


def serve(services: list[str], context: TenantContext | None = None) -> int:
    """Start the requested roles in order, record ports, stop them together."""
    context = context if context is not None else TenantContext.default_local()
    stop = threading.Event()
    daemon.install_stop_handlers(stop)
    children: dict[str, subprocess.Popen[bytes]] = {}
    ports: dict[str, int] = {}
    internal_token = os.environ.get(INTERNAL_TOKEN_ENV) or secrets.token_urlsafe(32)
    try:
        ordered = [name for name in SERVICE_MODULES if name in services]
        resolved_ports: dict[str, int] = {}
        for service in ordered:
            if service in SERVICE_PORTS:
                port = _resolve_port(service, context)
                if not ports_available(port):
                    print(f"[agent-gateway] {service}: port {port} is already in use")
                    return 1
                resolved_ports[service] = port
        proxy_port = resolved_ports.get(daemon.SERVICE_PROXY)
        for service in ordered:
            service_port = resolved_ports.get(service)
            bootstrap = f"from {SERVICE_MODULES[service]} import main; main()"
            proc = subprocess.Popen(
                [sys.executable, "-c", bootstrap],
                env=_environment(
                    service,
                    service_port,
                    context,
                    proxy_port=proxy_port,
                    internal_token=internal_token,
                ),
                **spawn_flags(),
            )
            children[service] = proc
            if service_port is not None:
                ports[service] = service_port
                daemon.write_state_for(
                    service, context, port=service_port, pid=proc.pid
                )
                print(
                    f"[agent-gateway] {service} starting on {service_port} (pid {proc.pid})"
                )
            else:
                print(f"[agent-gateway] {service} starting (pid {proc.pid})")

        for service, proc in children.items():
            if service in ports:
                port = ports[service]

                def _healthy(p: int = port) -> bool:
                    return daemon.health_ok(_health_url(p))

                if daemon.wait_until(_healthy, HEALTH_TIMEOUT):
                    print(f"[agent-gateway] {service} healthy")
                else:
                    print(f"[agent-gateway] {service} failed health check")
                    return 1
            else:
                socket_file = os.path.join(context.root, "run", f"{service}.sock")

                def _socket_ready(path: str = socket_file, p: Any = proc) -> bool:
                    return os.path.exists(path) and p.poll() is None

                if not daemon.wait_until(_socket_ready, HEALTH_TIMEOUT):
                    print(f"[agent-gateway] {service} failed to become ready")
                    return 1

        while not stop.is_set():
            if any(proc.poll() is not None for proc in children.values()):
                print("[agent-gateway] a service exited, shutting down")
                break
            stop.wait(0.5)
        return 0
    finally:
        _shutdown(children, context)


def ports_available(port: int) -> bool:
    return ports.is_available(port)


def graph_command(argv: list[str]) -> int:
    """`agent-gateway graph index|status --root <path>`."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="agent-gateway graph")
    action = parser.add_subparsers(dest="action", required=True)
    for name in ("index", "status"):
        sub = action.add_parser(name)
        sub.add_argument("--root", required=True)
        sub.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    from agent_gateway.services.graph import indexer, project_scan

    if args.action == "index":
        result = project_scan.sync(
            args.root, indexer.ENGINE_VERSION, indexer.SCHEMA_VERSION
        )
    else:
        result = indexer.handle_line(json.dumps({"op": "status", "root": args.root}))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"[agent-gateway] graph {args.action}: {result}")
    return 0 if result.get("ok") else 1


def projects_command(argv: list[str]) -> int:
    """`agent-gateway projects register|list --project-id --root`."""
    import argparse
    import getpass
    import json

    parser = argparse.ArgumentParser(prog="agent-gateway projects")
    action = parser.add_subparsers(dest="action", required=True)
    register = action.add_parser("register")
    register.add_argument("--project-id", required=True)
    register.add_argument("--root", required=True)
    listing = action.add_parser("list")
    listing.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        context = tenant_from_env()
    except TenantError as exc:
        print(f"[agent-gateway] invalid tenant: {exc}")
        return 2
    if context.tenant_id == "local" and not context.user_id:
        context = TenantContext("local", getpass.getuser(), context.root)

    from agent_gateway.core import project_registry

    try:
        if args.action == "register":
            entry = project_registry.register_project(
                context,
                args.project_id,
                args.root,
            )
            print(
                json.dumps(
                    {
                        "project_id": entry.project_id,
                        "root": entry.root,
                        "tenant_id": entry.tenant_id,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        entries = project_registry.list_projects(context)
    except (ValueError, OSError) as exc:
        print(f"[agent-gateway] projects failed: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - map scope errors to CLI failure
        print(f"[agent-gateway] projects failed: {exc}")
        return 2
    rows = [
        {
            "project_id": entry.project_id,
            "root": entry.root,
            "tenant_id": entry.tenant_id,
        }
        for entry in entries
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for row in rows:
            print(f"{row['project_id']}\t{row['root']}\t{row['tenant_id']}")
    return 0


def memories_command(argv: list[str]) -> int:
    """`agent-gateway memories promote ...` (local admin identity)."""
    import argparse
    import getpass
    import json

    parser = argparse.ArgumentParser(prog="agent-gateway memories")
    action = parser.add_subparsers(dest="action", required=True)
    promote = action.add_parser("promote")
    promote.add_argument("--source-scope", required=True)
    promote.add_argument("--target-scope", required=True)
    promote.add_argument("--memory-id", action="append", required=True)
    promote.add_argument("--reason", default="")
    args = parser.parse_args(argv)
    try:
        context = tenant_from_env()
    except TenantError as exc:
        print(f"[agent-gateway] invalid tenant: {exc}")
        return 2
    if context.tenant_id == "local" and not context.user_id:
        context = TenantContext("local", getpass.getuser(), context.root)
    from agent_gateway.core.principal import Principal, ScopeError, ScopeRef
    from agent_gateway.core.tenant import bind_tenant_context
    from agent_gateway.services.memory import promotion

    base = Principal.local(context.tenant_id, context.user_id or "local")
    scopes = list(base.readable_scope_ids)
    try:
        for scope in (args.source_scope, args.target_scope):
            ref = ScopeRef(context.tenant_id, scope)
            if ref.scope_id not in scopes:
                scopes.append(ref.scope_id)
        actor = Principal(
            tenant_id=base.tenant_id,
            user_id=base.user_id,
            roles=base.roles,
            readable_scope_ids=tuple(scopes),
            writable_scope_ids=tuple(scopes),
            active_scope_id=base.active_scope_id,
            mode="local",
        )
        with bind_tenant_context(context):
            result = promotion.promote_memories(
                args.source_scope,
                args.target_scope,
                args.memory_id,
                actor,
                reason=args.reason,
                context=context,
            )
    except (ScopeError, ValueError, OSError) as exc:
        print(f"[agent-gateway] promote failed: {exc}")
        return 2
    payload = dict(result.__dict__)
    payload["count"] = result.count
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _tenant_table() -> dict[str, TenantContext]:

    contexts = load_tenant_contexts_strict()
    if contexts:
        return {context.tenant_id: context for context in contexts}
    return {"local": TenantContext.default_local()}


def _members_from_config(raw: object, tenant_id: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, list):
        if not all(isinstance(item, str) for item in raw):
            raise ValueError("server.auth.members entries must be strings")
        return [item.strip() for item in raw if item.strip()]
    if isinstance(raw, dict):
        value = raw.get(tenant_id, raw.get("*", []))
        return _members_from_config(value, tenant_id)
    raise ValueError("server.auth.members must be a list, string or object")


def tenants_command(argv: list[str]) -> int:
    """`agent-gateway tenants validate`."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="agent-gateway tenants")
    action = parser.add_subparsers(dest="action", required=True)
    action.add_parser("validate")
    args = parser.parse_args(argv)
    if args.action != "validate":
        return 2
    try:
        contexts = load_tenant_contexts_strict()
        if not contexts:
            contexts = [tenant_from_env()]
        from agent_gateway.core.auth import load_auth_config
        from agent_gateway.core.tenant import MembershipResolver

        resolver = MembershipResolver(contexts)
        rows = []
        for context in contexts:
            members = resolver._members(context)
            if context.tenant_id != "local":
                config = load_auth_config(context)
                if config.mode == "jwt" and not members:
                    raise ValueError("server.auth.members is required for jwt tenants")
            rows.append(
                {
                    "tenant_id": context.tenant_id,
                    "root": context.root,
                    "members": len(members),
                }
            )
    except Exception as exc:  # noqa: BLE001 - CLI maps validation failures
        print(f"[agent-gateway] tenants invalid: {exc}")
        return 2
    print(json.dumps({"tenants": rows}, ensure_ascii=False))
    return 0


def members_command(argv: list[str]) -> int:
    """`agent-gateway members list|add|remove --tenant <id> --user <id>`."""
    import argparse
    import json
    import tempfile
    import time

    parser = argparse.ArgumentParser(prog="agent-gateway members")
    action = parser.add_subparsers(dest="action", required=True)
    for name in ("list", "add", "remove"):
        sub = action.add_parser(name)
        sub.add_argument("--tenant", required=True)
        if name != "list":
            sub.add_argument("--user", required=True)
    args = parser.parse_args(argv)
    try:
        contexts = _tenant_table()
        context = contexts.get(args.tenant)
        if context is None:
            raise ValueError("unknown tenant")
        from agent_gateway.core import config_loader

        path = config_loader.config_file_for_root(context.root)
        try:
            import yaml
        except ImportError as exc:
            raise ValueError("PyYAML is not installed") from exc
        document: dict[str, Any] = {}
        original = b""
        if path.is_file():
            original = path.read_bytes()
            loaded = yaml.safe_load(original.decode("utf-8"))
            if loaded is None:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("tenant config must be an object")
            document = loaded
        server = document.setdefault("server", {})
        if not isinstance(server, dict):
            raise ValueError("server must be an object")
        auth = server.setdefault("auth", {})
        if not isinstance(auth, dict):
            raise ValueError("server.auth must be an object")
        raw_members = auth.get("members")
        members = sorted(set(_members_from_config(raw_members, context.tenant_id)))
        if args.action == "add":
            if args.user not in members:
                members.append(args.user)
            members.sort()
        elif args.action == "remove":
            members = [item for item in members if item != args.user]
        else:
            print(
                json.dumps(
                    {"tenant_id": context.tenant_id, "members": members},
                    ensure_ascii=False,
                )
            )
            return 0
        if isinstance(raw_members, dict):
            updated = dict(raw_members)
            updated[context.tenant_id] = members
            auth["members"] = updated
        elif isinstance(raw_members, str):
            auth["members"] = ", ".join(members)
        else:
            auth["members"] = members
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = path.with_name(path.name + ".bak")
        if original:
            backup.write_bytes(original)
        text = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
        fd, temp_name = tempfile.mkstemp(
            prefix=".config-", suffix=".yaml", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            private_file(temp_name)
            os.replace(temp_name, path)
        except Exception:
            if original and backup.is_file():
                path.write_bytes(backup.read_bytes())
            raise
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
            config_loader.reset_cache()
        print(
            json.dumps(
                {
                    "event": "members_updated",
                    "tenant_id": context.tenant_id,
                    "action": args.action,
                    "user": args.user,
                    "count": len(members),
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI maps failures
        print(f"[agent-gateway] members failed: {exc}")
        return 2


def usage_command(argv: list[str]) -> int:
    """`agent-gateway usage cleanup [--tenant <id>] [--dry-run] [--no-vacuum]`."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="agent-gateway usage")
    action = parser.add_subparsers(dest="action", required=True)
    cleanup = action.add_parser("cleanup")
    cleanup.add_argument("--tenant", default="")
    cleanup.add_argument("--dry-run", action="store_true")
    cleanup.add_argument("--no-vacuum", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.tenant:
            context = _tenant_table().get(args.tenant)
            if context is None:
                raise ValueError("unknown tenant")
        else:
            context = tenant_from_env()
    except (TenantError, ValueError) as exc:
        print(f"[agent-gateway] usage cleanup failed: {exc}")
        return 2
    from agent_gateway.services.proxy.usage_db import cleanup_api_usage_history

    try:
        result = cleanup_api_usage_history(
            context,
            dry_run=args.dry_run,
            vacuum=not args.no_vacuum,
        )
    except Exception as exc:  # noqa: BLE001 - CLI maps failures
        print(f"[agent-gateway] usage cleanup failed: {exc}")
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


def supervisor_command(argv: list[str]) -> int:
    """`agent-gateway supervisor run`."""
    import argparse

    parser = argparse.ArgumentParser(prog="agent-gateway supervisor")
    action = parser.add_subparsers(dest="action", required=True)
    run = action.add_parser("run")
    run.add_argument("--interval", type=float, default=0.5)
    args = parser.parse_args(argv)
    if args.action != "run":
        return 2
    try:
        contexts = load_tenant_contexts_strict()
        if not contexts:
            contexts = [tenant_from_env()]
    except (TenantError, ValueError) as exc:
        print(f"[agent-gateway] tenant_invalid: {exc}")
        return 2
    from agent_gateway.services.supervisor.tenant_supervisor import (
        TenantProcessSupervisor,
    )

    supervisor = TenantProcessSupervisor(contexts)
    return supervisor.run_forever(interval=args.interval)


def main(argv: list[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    if args_in[:1] == ["graph"]:
        return graph_command(args_in[1:])
    if args_in[:1] == ["runtime"]:
        from agent_gateway.cli.runtime_status import runtime_command

        return runtime_command(args_in[1:])
    if args_in[:1] == ["projects"]:
        return projects_command(args_in[1:])
    if args_in[:1] == ["memories"]:
        return memories_command(args_in[1:])
    if args_in[:1] == ["tenants"]:
        return tenants_command(args_in[1:])
    if args_in[:1] == ["members"]:
        return members_command(args_in[1:])
    if args_in[:1] == ["classifier"]:
        from agent_gateway.cli.classifier import classifier_command

        return classifier_command(args_in[1:])
    if args_in[:1] == ["usage"]:
        return usage_command(args_in[1:])
    if args_in[:1] == ["supervisor"]:
        return supervisor_command(args_in[1:])
    if args_in[:1] == ["maintenance"]:
        from agent_gateway.cli.maintenance import maintenance_command

        return maintenance_command(args_in[1:])

    parser = argparse.ArgumentParser(
        prog="agent-gateway", description="AI capability layer for Utility clients"
    )
    parser.add_argument(
        "--check", action="store_true", help="verify the standalone environment"
    )
    parser.add_argument(
        "--serve", action="store_true", help="start the enabled services"
    )
    parser.add_argument(
        "--export-contracts",
        action="store_true",
        help="write contracts/*.json for consumers",
    )
    parser.add_argument(
        "--contracts-out",
        default="",
        help="output directory for --export-contracts (default: ./contracts)",
    )
    parser.add_argument(
        "--check-contracts",
        action="store_true",
        help="verify contracts/ matches a fresh export",
    )
    parser.add_argument(
        "--check-config-schema",
        action="store_true",
        help="report config keys read in source but missing from schema",
    )
    parser.add_argument(
        "--service",
        choices=(
            "gateway-edge",
            "memory-worker",
            "scheduler-worker",
            "proxy",
            "all",
        ),
        default="all",
    )
    args = parser.parse_args(argv)

    if args.check:
        try:
            return check(tenant_from_env())
        except TenantError as exc:
            print(f"[agent-gateway] check failed: {exc}")
            return 2
    if args.export_contracts:
        from pathlib import Path

        from agent_gateway.cli import contracts

        dest = Path(args.contracts_out) if args.contracts_out else None
        print(f"[agent-gateway] contracts written: {contracts.export(dest)}")
        return 0
    if args.check_config_schema:
        from agent_gateway.core import config_schema

        missing = config_schema.unregistered_config_keys()
        if missing:
            print("[agent-gateway] unregistered config keys:")
            for key in missing:
                print(f"  {key}")
            return 1
        print("[agent-gateway] config schema ok")
        return 0
    if args.check_contracts:
        from agent_gateway.cli import contracts

        differences = contracts.check_contracts()
        if differences:
            print("[agent-gateway] contracts out of sync:")
            for difference in differences:
                print(f"  {difference}")
            return 1
        print("[agent-gateway] contracts ok")
        return 0
    if not args.serve:
        parser.print_help()
        return 2

    try:
        context = tenant_from_env()
    except TenantError as exc:
        print(f"[agent-gateway] invalid tenant: {exc}")
        return 2
    requested = list(SERVICE_MODULES) if args.service == "all" else [args.service]
    mcp_on = env_builder.mcp_enabled(context)
    enabled = {
        daemon.SERVICE_MEMORY_WORKER: mcp_on,
        daemon.SERVICE_SCHEDULER_WORKER: mcp_on,
        daemon.SERVICE_GATEWAY_EDGE: mcp_on,
        daemon.SERVICE_PROXY: env_builder.proxy_enabled(context),
    }
    selected = [service for service in requested if enabled[service]]
    if not selected:
        print(
            "[agent-gateway] nothing to serve: gatewayEdge and modelProxy are both off"
        )
        return 1
    return serve(selected, context)


if __name__ == "__main__":
    sys.exit(main())
