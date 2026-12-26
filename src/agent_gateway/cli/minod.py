"""Command-line entry for the agent gateway (`agent-gateway`).

`--check` validates the local environment, `--serve` starts the enabled services
and records their ports, `--export-contracts` writes the files consumers read.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from agent_gateway.cli import env_builder
from agent_gateway.core import config_loader, daemon, ports
from agent_gateway.core.tenant import TenantContext, TenantError, tenant_from_env

MIN_PYTHON = (3, 12)

#: service -> (config key for an explicit port, default start port)
SERVICE_PORTS = {
    daemon.SERVICE_GATEWAY_EDGE: ("server.mcp.port", 9001),
    daemon.SERVICE_PROXY: ("server.proxy.port", 8613),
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
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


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
    service: str, port: int | None, context: TenantContext | None = None
) -> dict[str, str]:
    env = dict(os.environ)
    if service == daemon.SERVICE_GATEWAY_EDGE:
        env.update(env_builder.mcp_environment(port or 9001, context))
    elif service == daemon.SERVICE_PROXY:
        env.update(env_builder.proxy_environment(port or 8613, context))
    else:
        env.update(env_builder.worker_environment(context))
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
    try:
        ordered = [name for name in SERVICE_MODULES if name in services]
        for service in ordered:
            port: int | None = None
            if service in SERVICE_PORTS:
                port = _resolve_port(service, context)
                if not ports_available(port):
                    print(f"[agent-gateway] {service}: port {port} is already in use")
                    return 1
            bootstrap = f"from {SERVICE_MODULES[service]} import main; main()"
            proc = subprocess.Popen(
                [sys.executable, "-c", bootstrap],
                env=_environment(service, port, context),
            )
            children[service] = proc
            if port is not None:
                ports[service] = port
                daemon.write_state_for(service, context, port=port, pid=proc.pid)
                print(f"[agent-gateway] {service} starting on {port} (pid {proc.pid})")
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
    register.add_argument("--scope-id", default="")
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
                scope_id=args.scope_id,
            )
            print(
                json.dumps(
                    {
                        "project_id": entry.project_id,
                        "root": entry.root,
                        "scope_id": entry.scope_id,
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
            "scope_id": entry.scope_id,
            "tenant_id": entry.tenant_id,
        }
        for entry in entries
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for row in rows:
            print(f"{row['project_id']}\t{row['root']}\t{row['scope_id']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    if args_in[:1] == ["graph"]:
        return graph_command(args_in[1:])
    if args_in[:1] == ["runtime"]:
        from agent_gateway.cli.runtime_status import runtime_command

        return runtime_command(args_in[1:])
    if args_in[:1] == ["projects"]:
        return projects_command(args_in[1:])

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
