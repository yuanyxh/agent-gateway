"""AST guard: no import-time config snapshots or tenant/path constants."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CONFIG_ACCESSORS = {
    "llm_timeout",
    "ui_language",
    "summary_model",
    "model_proxy_port",
    "llm_proxy_base_url",
    "internal_auth_token",
    "notes_dir",
    "data_dir",
    "summary_exclude_tags",
    "qdrant_path",
    "fastembed_cache_path",
    "embedder_model",
    "embedder_model_configured",
    "embedder_idle_unload_configured",
    "embedder_idle_unload_seconds",
    "mcp_synonyms_text",
    "mcp_tool_defaults_text",
    "proxy_providers_text",
    "proxies_payload",
    "proxy_classifier_model",
    "proxy_classifier_adapters_text",
    "proxy_client_text_text",
    "proxy_output_filter_text",
    "proxy_tool_output_dedup",
    "proxy_response_annotation_enabled",
    "proxy_context_warn_tokens",
    "memory_protect_importance",
    "memory_max_content_chars",
    "memory_max_summaries",
    "memory_max_summaries_per_episode",
    "gateway_user_id",
    "memory_neuron_enabled",
    "memory_neuron_build_enabled",
    "memory_neuron_maintenance_enabled",
    "memory_neuron_max_depth",
    "memory_neuron_beam",
    "memory_neuron_activation_floor",
    "memory_neuron_archive_days",
    "memory_neuron_trash_days",
    "memory_neuron_llm_pairs",
    "memory_neuron_orphan_sweep",
    "memory_neuron_orphan_llm_pairs",
    "memory_neuron_eval_freeze",
    "memory_brain_pair_mode",
    "memory_brain_attractor",
    "memory_brain_forgetting",
    "memory_brain_buffer",
    "memory_brain_replay",
    "memory_brain_semantic",
    "memory_brain_sparse_floor",
    "memory_anchors_enabled",
    "memory_anchors_auto_promote",
    "memory_anchors_min_mentions",
    "memory_anchors_min_fact_degree",
    "memory_anchors_min_importance",
    "memory_anchors_auto_max",
    "memory_anchors_fuzzy_match",
    "memory_anchors_fuzzy_floor",
    "memory_anchors_recall_max_anchors",
    "memory_anchors_recall_max_related",
    "memory_anchors_recall_max_chars",
    "memory_anchors_recall_max_facts",
    "memory_projects",
    "memory_neuron_review_concurrency",
    "rank_signal_weights",
    "log_max_size",
    "log_backup_count",
    "read_unsupported_hosts",
    "note_exclude_dirs",
    "note_extensions",
    "cfg_int",
    "cfg_float",
    "yaml_value",
    "raw",
    "get",
}
PATH_ACCESSORS = {"default_local", "gateway_home", "gateway_cache"}
SNAPSHOT_FACTORIES = {
    "from_config",
    "get_proxy_config",
    "load_quality_config",
}
ENV_KEYS = {
    "GATEWAY_HOME",
    "GATEWAY_CACHE",
    "GATEWAY_USER_ID",
    "GATEWAY_CONFIG",
}


def _is_pure_setting_name(name: str) -> bool:
    return (
        name.endswith(("_FIELD", "_MASK"))
        or name.startswith(("STATUS_", "ERR_", "PROCESSED_"))
        or name == "DEFAULT_NOTE_EXTENSIONS"
    )


def _is_env_read(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
        if func.value.attr == "environ" and func.attr in ("get", "setdefault"):
            if call.args and isinstance(call.args[0], ast.Constant):
                key = call.args[0].value
                if key in ENV_KEYS:
                    return str(key)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id == "environ" and func.attr in ("get", "setdefault"):
            if call.args and isinstance(call.args[0], ast.Constant):
                key = call.args[0].value
                if key in ENV_KEYS:
                    return str(key)
    if isinstance(func, ast.Name) and func.id == "getenv" and call.args:
        if isinstance(call.args[0], ast.Constant) and call.args[0].value in ENV_KEYS:
            return str(call.args[0].value)
    return None


def find_violations(source: str, filename: str = "") -> list[str]:
    """Return human-readable violations in one Python source string."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"parse error: {exc}"]
    config_modules: set[str] = set()
    direct_config: set[str] = set()
    tenant_modules: set[str] = set()
    paths_modules: set[str] = set()
    settings_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[-1]
                if alias.name == "agent_gateway.core.config":
                    config_modules.add(name)
                elif alias.name == "agent_gateway.core.tenant":
                    tenant_modules.add(name)
                elif alias.name == "agent_gateway.core.paths":
                    paths_modules.add(name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                local = alias.asname or alias.name
                if module in ("agent_gateway.core.config", "core.config"):
                    if alias.name == "config":
                        config_modules.add(local)
                    elif alias.name in CONFIG_ACCESSORS:
                        direct_config.add(alias.name)
                elif module in ("agent_gateway.core", "core"):
                    if alias.name == "config":
                        config_modules.add(local)
                    elif alias.name == "tenant":
                        tenant_modules.add(local)
                    elif alias.name == "paths":
                        paths_modules.add(local)
                elif module in ("agent_gateway.core.settings", "core.settings"):
                    if alias.name.isupper() and not _is_pure_setting_name(alias.name):
                        settings_imports.add(local)

    def forbidden_call(call: ast.Call) -> str | None:
        func = call.func
        if isinstance(func, ast.Name):
            if func.id in direct_config or func.id in settings_imports:
                return func.id
        elif isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name):
                receiver = func.value.id
                if receiver in config_modules and func.attr in CONFIG_ACCESSORS:
                    return f"config.{func.attr}"
                if receiver in tenant_modules and func.attr in PATH_ACCESSORS:
                    return f"tenant.{func.attr}"
                if receiver in paths_modules and func.attr in PATH_ACCESSORS:
                    return f"paths.{func.attr}"
            if func.attr in PATH_ACCESSORS or func.attr in SNAPSHOT_FACTORIES:
                return func.attr
        env_key = _is_env_read(call)
        if env_key is not None:
            return f"env:{env_key}"
        return None

    def first_forbidden(node: ast.AST) -> str | None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                found = forbidden_call(sub)
                if found:
                    return found
        return None

    violations: list[str] = []
    config_constants: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            if value is None:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            found = first_forbidden(value)
            if found:
                violations.append(
                    f"{filename}:{node.lineno}: module-level snapshot "
                    f"{','.join(names) or '<target>'} <- {found}"
                )
                config_constants.update(names)
            continue
        if isinstance(node, ast.If):
            found = first_forbidden(node.test)
            if found:
                violations.append(
                    f"{filename}:{node.lineno}: module-level branch reads {found}"
                )
            for child in [*node.body, *node.orelse]:
                if isinstance(child, (ast.Assign, ast.AnnAssign)) and child.value:
                    found = first_forbidden(child.value)
                    if found:
                        violations.append(
                            f"{filename}:{child.lineno}: module-level snapshot <- {found}"
                        )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = [
                item
                for item in [*node.args.defaults, *node.args.kw_defaults]
                if item is not None
            ]
            for default in defaults:
                found = first_forbidden(default)
                if found:
                    violations.append(
                        f"{filename}:{node.lineno}: default parameter uses {found}"
                    )
                    continue
                for sub in ast.walk(default):
                    if isinstance(sub, ast.Name) and (
                        sub.id in config_constants or sub.id in settings_imports
                    ):
                        violations.append(
                            f"{filename}:{node.lineno}: default parameter uses "
                            f"config snapshot {sub.id}"
                        )
                        break
    return violations


GUARDED_PATHS = (
    "src/agent_gateway/core/settings.py",
    "src/agent_gateway/core/embedder.py",
    "src/agent_gateway/core/models.py",
    "src/agent_gateway/services/memory",
    "src/agent_gateway/services/retrieval",
    "src/agent_gateway/services/proxy",
    "src/agent_gateway/services/quality",
    "src/agent_gateway/services/summarize",
    "src/agent_gateway/cli/summarize_contract.py",
    "src/agent_gateway/services/mcp/server_memory.py",
    "src/agent_gateway/services/mcp/server_memory_graph.py",
    "src/agent_gateway/services/mcp/server_recall_tools.py",
    "src/agent_gateway/services/mcp/server_anchor_tools.py",
    "src/agent_gateway/services/mcp/server_rest_api.py",
    "src/agent_gateway/cli/minod.py",
    "src/agent_gateway/cli/env_builder.py",
    "src/agent_gateway/cli/memory_contract.py",
    "scripts",
)


def guarded_files() -> list[Path]:
    files: list[Path] = []
    for rel in GUARDED_PATHS:
        path = ROOT / rel
        if path.is_file():
            files.append(path)
        else:
            files.extend(sorted(path.rglob("*.py")))
    return [path for path in files if "__pycache__" not in path.parts]


class ConfigReloadGuardTest(unittest.TestCase):
    def test_fixtures_are_rejected(self) -> None:
        bad_sources = {
            "top config constant": (
                "from agent_gateway.core import config\n"
                "HEAT_MAX = config.cfg_float('memory.heat.max', 1.0)\n"
            ),
            "top path constant": (
                "from pathlib import Path\n"
                "from agent_gateway.core import config\n"
                "NOTES = Path(config.notes_dir())\n"
            ),
            "top tenant constant": (
                "from agent_gateway.core.tenant import TenantContext\n"
                "CTX = TenantContext.default_local()\n"
            ),
            "top proxy snapshot": (
                "from agent_gateway.services.proxy.proxy_config import ProxyConfig\n"
                "CFG = ProxyConfig.from_config()\n"
            ),
            "top quality snapshot": (
                "from agent_gateway.services.quality.config import QualityConfig\n"
                "CFG = QualityConfig.from_config()\n"
            ),
            "top env path": ("import os\nCACHE = os.environ.get('GATEWAY_CACHE')\n"),
            "default config call": (
                "from agent_gateway.core import config\n"
                "def f(limit=config.cfg_int('memory.heat.max', 1)):\n"
                "    return limit\n"
            ),
            "default tenant call": (
                "from agent_gateway.core.tenant import TenantContext\n"
                "def f(ctx=TenantContext.default_local()):\n"
                "    return ctx\n"
            ),
            "default imported snapshot": (
                "from agent_gateway.core.settings import HEAT_MAX\n"
                "def f(limit=HEAT_MAX):\n"
                "    return limit\n"
            ),
        }
        for name, source in bad_sources.items():
            with self.subTest(name=name):
                self.assertTrue(find_violations(source, "fixture.py"))

    def test_pure_defaults_and_runtime_context_calls_are_allowed(self) -> None:
        good = (
            "from pathlib import Path\n"
            "from agent_gateway.core import config\n"
            "from agent_gateway.core.settings import STATUS_ACTIVE\n"
            "from agent_gateway.core.tenant import TenantContext\n"
            "def f(ctx: TenantContext | None = None, limit: int = 3):\n"
            "    current = ctx if ctx is not None else TenantContext.default_local()\n"
            "    return config.qdrant_path(current), STATUS_ACTIVE, limit\n"
        )
        self.assertEqual(find_violations(good, "good.py"), [])

    def test_refactored_modules_have_no_import_time_snapshots(self) -> None:
        violations: list[str] = []
        for path in guarded_files():
            rel = path.relative_to(ROOT).as_posix()
            violations.extend(find_violations(path.read_text(encoding="utf-8"), rel))
        self.assertEqual(violations, [])

    def test_guarded_scope_covers_core_consumers(self) -> None:
        guarded = {path.relative_to(ROOT).as_posix() for path in guarded_files()}
        for expected in (
            "src/agent_gateway/core/settings.py",
            "src/agent_gateway/core/embedder.py",
            "src/agent_gateway/services/proxy/proxy_config.py",
            "src/agent_gateway/services/quality/config.py",
            "src/agent_gateway/services/summarize/constants.py",
            "src/agent_gateway/services/retrieval/arms/recall.py",
            "src/agent_gateway/services/memory/hot.py",
        ):
            self.assertIn(expected, guarded)


if __name__ == "__main__":
    unittest.main()
