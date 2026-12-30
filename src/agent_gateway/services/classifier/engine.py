"""Classifier policy bundle loading, hot reload and evaluation entry point."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bash_classify.database import CommandDatabase, get_default_commands_dir

from agent_gateway.core import trace_context
from agent_gateway.core.identity import current_identity
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.observability import Event
from agent_gateway.core.paths import gateway_home
from agent_gateway.services.classifier.adapters import AdapterExtractConfig
from agent_gateway.services.classifier.facts import FactsExtractor
from agent_gateway.services.classifier.models import (
    ActionInput,
    Decision,
    LocalEvaluation,
)
from agent_gateway.services.classifier.policy import (
    PolicyConfigError,
    PolicySet,
    choose_decision,
    evaluate_policy,
    load_policy,
    policy_files,
)
from agent_gateway.services.classifier.providers import (
    LoadedProvider,
    load_providers,
)
from agent_gateway.services.classifier.request_action import extract_action
from agent_gateway.services.classifier.rewrite import (
    RewriteConfig,
    RewriteConfigError,
    load_rewrite_config,
)
from agent_gateway.services.classifier.shapes import (
    ShapeConfigError,
    ShapeSet,
    load_shapes,
    shape_files,
)

logger = setup_logging("token_proxy", json_format=True)

_DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"


class ClassifierLoadError(ValueError):
    """The policy bundle could not be loaded."""

    def __init__(self, source: str, file: str, reason: str):
        super().__init__(f"{source}/{file}: {reason}")
        self.source = source
        self.file = file
        self.reason = reason


@dataclass(frozen=True)
class _Bundle:
    policy: PolicySet
    shapes: ShapeSet
    providers: tuple[LoadedProvider, ...]
    extractor: FactsExtractor
    version: str
    rule_count: int
    shape_count: int
    provider_count: int
    rewrite: RewriteConfig


@dataclass(frozen=True)
class _BundlePaths:
    defaults_dir: Path
    user_dir: Path

    @property
    def shapes_dirs(self) -> tuple[tuple[str, Path], ...]:
        return (
            ("defaults", self.defaults_dir / "shapes"),
            ("user", self.user_dir / "shapes"),
        )

    @property
    def policy_dirs(self) -> tuple[tuple[str, Path], ...]:
        return (
            ("defaults", self.defaults_dir / "policy"),
            ("user", self.user_dir / "policy"),
        )

    @property
    def provider_files(self) -> tuple[Path, ...]:
        return (
            self.defaults_dir / "providers.yaml",
            self.user_dir / "providers.yaml",
        )

    @property
    def commands_dir(self) -> Path:
        return self.user_dir / "commands"

    @property
    def rewrite_file(self) -> Path:
        return self.user_dir / "rewrite.yaml"

    @property
    def rewrite_defaults_file(self) -> Path:
        return self.defaults_dir / "rewrite.yaml"

    def watched_files(self) -> tuple[Path, ...]:
        files: list[Path] = []
        for _, directory in self.shapes_dirs:
            if directory.is_dir():
                files.extend(sorted(directory.glob("*.yaml")))
        for _, directory in self.policy_dirs:
            if directory.is_dir():
                files.extend(sorted(directory.glob("*.yaml")))
        for path in self.provider_files:
            if path.is_file():
                files.append(path)
        for path in (self.rewrite_defaults_file, self.rewrite_file):
            if path.is_file():
                files.append(path)
        commands = self.commands_dir
        if commands.is_dir():
            files.extend(sorted(commands.glob("*.yaml")))
        return tuple(files)

    def signature(self) -> tuple[tuple[str, str], ...]:
        items: list[tuple[str, str]] = []
        for path in self.watched_files():
            try:
                content = path.read_bytes()
            except OSError:
                continue
            items.append((str(path), hashlib.sha256(content).hexdigest()))
        return tuple(items)


def _version_label(paths: _BundlePaths, path: Path) -> str:
    for label, root in (("defaults", paths.defaults_dir), ("user", paths.user_dir)):
        try:
            return f"{label}/{path.relative_to(root)}"
        except ValueError:
            continue
    return path.name


def _bundle_version(paths: _BundlePaths) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths.watched_files(), key=lambda item: str(item)):
        try:
            content = path.read_bytes()
        except OSError:
            continue
        digest.update(_version_label(paths, path).encode("utf-8"))
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.hexdigest()[:12]


def _load_bundle(paths: _BundlePaths) -> _Bundle:
    try:
        shapes = load_shapes(paths.shapes_dirs)
    except ShapeConfigError as exc:
        raise ClassifierLoadError(exc.source, exc.file, exc.reason) from exc
    try:
        policy = load_policy(paths.policy_dirs)
    except PolicyConfigError as exc:
        raise ClassifierLoadError(exc.source, exc.file, exc.reason) from exc
    providers, provider_errors = load_providers(paths.provider_files)
    for provider_error in provider_errors:
        if not provider_error.name:
            raise ClassifierLoadError(
                provider_error.source, "providers.yaml", provider_error.reason
            )
        logger.warning(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_LOCAL_ERROR,
                    "error": "provider_load_failed",
                    "reason": f"{provider_error.name}:{provider_error.reason}",
                    "fallback": "escalate",
                    "trace_id": trace_context.current() or "",
                }
            )
        )
    try:
        database = CommandDatabase(get_default_commands_dir(), paths.commands_dir)
    except Exception as exc:  # noqa: BLE001 - command DB load failure is a config error
        raise ClassifierLoadError(
            "user", "commands", f"{type(exc).__name__}: {exc}"
        ) from exc
    try:
        rewrite = load_rewrite_config(paths.rewrite_defaults_file, paths.rewrite_file)
    except RewriteConfigError as exc:
        raise ClassifierLoadError(exc.source, exc.file, exc.reason) from exc
    extractor = FactsExtractor(database, shapes.rules, providers)
    return _Bundle(
        policy=policy,
        shapes=shapes,
        providers=providers,
        extractor=extractor,
        version=_bundle_version(paths),
        rule_count=len(policy.rules),
        shape_count=len(shapes.rules),
        provider_count=len(providers),
        rewrite=rewrite,
    )


class ClassifierEngine:
    """Evaluate classifier actions against the YAML bundle; never logs action text."""

    def __init__(
        self,
        *,
        defaults_dir: Path | None = None,
        user_dir: Path | None = None,
    ):
        self._paths = _BundlePaths(
            defaults_dir=Path(defaults_dir)
            if defaults_dir is not None
            else _DEFAULTS_DIR,
            user_dir=Path(user_dir)
            if user_dir is not None
            else gateway_home() / "classifier",
        )
        self._lock = threading.Lock()
        self._signature = self._paths.signature()
        self._failed_signature: tuple[tuple[str, str], ...] | None = None
        self._bundle: _Bundle | None = None
        self._load_error = ""
        try:
            started = time.perf_counter()
            self._bundle = _load_bundle(self._paths)
            self._log_loaded("startup", started)
        except ClassifierLoadError as exc:
            self._record_load_error(exc)

    @property
    def policy_version(self) -> str:
        self._refresh()
        bundle = self._bundle
        return bundle.version if bundle is not None else ""

    @property
    def defaults_dir(self) -> Path:
        return self._paths.defaults_dir

    @property
    def user_dir(self) -> Path:
        return self._paths.user_dir

    @property
    def bundle_summary(self) -> dict[str, Any]:
        self._refresh()
        bundle = self._bundle
        if bundle is None:
            return {
                "loaded": False,
                "policyVersion": "",
                "rules": 0,
                "shapes": 0,
                "providers": 0,
                "error": self._load_error,
            }
        return {
            "loaded": True,
            "policyVersion": bundle.version,
            "rules": bundle.rule_count,
            "shapes": bundle.shape_count,
            "providers": bundle.provider_count,
            "error": self._load_error,
        }

    def _record_load_error(self, exc: ClassifierLoadError) -> None:
        self._load_error = f"{exc.source}/{exc.file}: {exc.reason}"
        logger.warning(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_POLICY_INVALID,
                    "source": exc.source,
                    "file": exc.file,
                    "reason": exc.reason,
                    "trace_id": trace_context.current() or "",
                }
            )
        )

    def _log_loaded(self, source: str, started: float) -> None:
        bundle = self._bundle
        if bundle is None:
            return
        logger.info(
            json.dumps(
                {
                    **current_identity(),
                    "msg": Event.CLASSIFIER_POLICY_LOADED,
                    "source": source,
                    "policy_version": bundle.version,
                    "rules": bundle.rule_count,
                    "shapes": bundle.shape_count,
                    "providers": bundle.provider_count,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "trace_id": trace_context.current() or "",
                }
            )
        )

    def _refresh(self) -> None:
        signature = self._paths.signature()
        if signature == self._signature or signature == self._failed_signature:
            return
        with self._lock:
            signature = self._paths.signature()
            if signature == self._signature or signature == self._failed_signature:
                return
            started = time.perf_counter()
            try:
                bundle = _load_bundle(self._paths)
            except ClassifierLoadError as exc:
                self._failed_signature = signature
                self._record_load_error(exc)
                return
            except Exception as exc:  # noqa: BLE001 - keep last good bundle
                self._failed_signature = signature
                self._record_load_error(
                    ClassifierLoadError(
                        "internal", "bundle", f"{type(exc).__name__}: {exc}"
                    )
                )
                return
            self._bundle = bundle
            self._signature = signature
            self._failed_signature = None
            self._load_error = ""
            self._log_loaded("reload", started)

    def validate(self) -> None:
        """Load the bundle and user command files or raise the first configuration error."""
        _load_bundle(self._paths)
        self._validate_user_commands()

    def _validate_user_commands(self) -> None:
        commands_dir = self._paths.commands_dir
        if not commands_dir.is_dir():
            return
        try:
            database = CommandDatabase(get_default_commands_dir(), commands_dir)
            for path in sorted(commands_dir.glob("*.yaml")):
                _ = database[path.stem]
        except Exception as exc:  # noqa: BLE001 - surface malformed command files
            raise ClassifierLoadError("user", "commands", str(exc)) from exc

    def rewrite_config(self) -> RewriteConfig | None:
        """Return the active rewrite config, or None when the bundle is unavailable."""
        self._refresh()
        bundle = self._bundle
        return bundle.rewrite if bundle is not None else None

    def evaluate_action(self, action: ActionInput) -> LocalEvaluation:
        started = time.perf_counter()
        self._refresh()
        bundle = self._bundle
        if bundle is None:
            return LocalEvaluation(
                decision=Decision.ESCALATE,
                severity=None,
                category="",
                rule_id="policy-unavailable",
                matched_rules=(),
                layer="local",
                policy_version="",
                action=action,
                facts=None,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                error=self._load_error or "policy_unavailable",
            )
        facts = bundle.extractor.extract(action)
        for name, values in facts.providers.items():
            if values.get("error") is True:
                logger.warning(
                    json.dumps(
                        {
                            **current_identity(),
                            "msg": Event.CLASSIFIER_LOCAL_ERROR,
                            "error": "provider_error",
                            "reason": f"{name}:{values.get('reason', '')}",
                            "fallback": "escalate",
                            "trace_id": trace_context.current() or "",
                        }
                    )
                )
        matched = evaluate_policy(bundle.policy, facts)
        chosen = choose_decision(matched)
        decisions = {item.decision for item in matched}
        if Decision.BLOCK in decisions and Decision.ALLOW in decisions:
            conflicting = ",".join(
                sorted(
                    item.rule_id
                    for item in matched
                    if item.decision in (Decision.ALLOW, Decision.BLOCK)
                )
            )
            logger.warning(
                json.dumps(
                    {
                        **current_identity(),
                        "msg": Event.CLASSIFIER_LOCAL_CONFLICT,
                        "policy_version": bundle.version,
                        "decision": chosen.decision.value,
                        "rule_id": chosen.rule_id,
                        "conflicting": conflicting,
                        "trace_id": trace_context.current() or "",
                    }
                )
            )
        severity: int | None
        if chosen.decision == Decision.ALLOW:
            severity = 0
        elif chosen.decision == Decision.BLOCK:
            severity = 100
        else:
            severity = None
        return LocalEvaluation(
            decision=chosen.decision,
            severity=severity,
            category=chosen.category,
            rule_id=chosen.rule_id,
            matched_rules=matched,
            layer="local",
            policy_version=bundle.version,
            action=action,
            facts=facts,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            error="",
        )

    def evaluate_request(
        self,
        body: Mapping[str, object],
        extract: AdapterExtractConfig | None = None,
    ) -> LocalEvaluation:
        started = time.perf_counter()
        action = extract_action(body, extract)
        if action is None:
            return LocalEvaluation(
                decision=Decision.ESCALATE,
                severity=None,
                category="",
                rule_id="action-not-found",
                matched_rules=(),
                layer="local",
                policy_version=self.policy_version,
                action=None,
                facts=None,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                error="action_not_found",
            )
        return self.evaluate_action(action)


_ENGINE_LOCK = threading.Lock()
_ENGINES: dict[tuple[str, str], ClassifierEngine] = {}


def get_engine(
    *,
    defaults_dir: Path | None = None,
    user_dir: Path | None = None,
) -> ClassifierEngine:
    """Return a cached engine for the resolved directories."""
    base_defaults = Path(defaults_dir) if defaults_dir is not None else _DEFAULTS_DIR
    base_user = (
        Path(user_dir) if user_dir is not None else gateway_home() / "classifier"
    )
    key = (str(base_defaults), str(base_user))
    with _ENGINE_LOCK:
        existing = _ENGINES.get(key)
        if existing is not None:
            return existing
        engine = ClassifierEngine(defaults_dir=base_defaults, user_dir=base_user)
        _ENGINES[key] = engine
        return engine


def reset_engines() -> None:
    """Drop cached engines (tests and config reloads)."""
    with _ENGINE_LOCK:
        _ENGINES.clear()


def list_config_files(engine: ClassifierEngine) -> list[str]:
    """List loaded configuration file labels for ``classifier validate``."""
    paths = engine._paths  # noqa: SLF001 - CLI diagnostics only
    labels: list[str] = []
    for source, directory in paths.shapes_dirs:
        labels.extend(
            f"{source}/shapes/{path.name}"
            for path in shape_files(((source, directory),))
        )
    for source, directory in paths.policy_dirs:
        labels.extend(
            f"{source}/policy/{path.name}"
            for path in policy_files(((source, directory),))
        )
    for source, path in (
        ("defaults", paths.provider_files[0]),
        ("user", paths.provider_files[1]),
    ):
        if path.is_file():
            labels.append(f"{source}/providers.yaml")
    rewrite_path = (
        paths.rewrite_file
        if paths.rewrite_file.is_file()
        else paths.rewrite_defaults_file
    )
    if rewrite_path.is_file():
        source = "user" if rewrite_path == paths.rewrite_file else "defaults"
        labels.append(f"{source}/rewrite.yaml")
    if paths.commands_dir.is_dir():
        labels.extend(
            f"user/commands/{path.name}"
            for path in sorted(paths.commands_dir.glob("*.yaml"))
        )
    return labels
