"""Fact provider for inline ``python3 - <<'PY'`` scripts.

It reports only facts (whether the body parsed and looks side-effect bounded);
the decision is made by YAML policy rules.
"""

from __future__ import annotations

import ast
import warnings
from collections.abc import Mapping

from agent_gateway.core.platform import (
    is_absolute_path,
    logical_join,
    logical_normpath,
    normalize_separators,
    path_within,
    split_command,
)
from agent_gateway.core.types import JsonValue
from agent_gateway.services.classifier.models import ActionInput
from agent_gateway.services.classifier.shell_ast import collect_heredoc_details

_ALLOWED_IMPORTS = frozenset(
    {
        "collections",
        "dataclasses",
        "datetime",
        "difflib",
        "functools",
        "itertools",
        "json",
        "math",
        "pathlib",
        "re",
        "textwrap",
        "typing",
    }
)
_DANGEROUS_BUILTINS = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "breakpoint",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
    }
)
_WRITE_METHODS = frozenset({"write_text", "write_bytes", "touch", "mkdir"})
_READ_METHODS = frozenset(
    {
        "read_text",
        "read_bytes",
        "exists",
        "is_file",
        "is_dir",
        "stat",
        "iterdir",
        "glob",
        "rglob",
    }
)
_REJECTED_PATH_METHODS = frozenset(
    {
        "unlink",
        "rmdir",
        "rename",
        "replace",
        "chmod",
        "symlink_to",
        "hardlink_to",
        "resolve",
    }
)


def _is_plain_python_heredoc_command(command: str) -> bool:
    try:
        argv = split_command(command)
    except ValueError:
        return False
    if not argv:
        return False
    base = argv[0].rsplit("/", 1)[-1]
    is_python = (
        base == "python"
        or base.startswith("python3")
        or (base.startswith("python") and base[6:].replace(".", "").isdigit())
    )
    if not is_python:
        return False
    return len(argv) == 1 or (len(argv) == 2 and argv[1] == "-")


def _literal_path(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and _call_name(node.func) in {"Path", "pathlib.Path"}:
        if len(node.args) == 1 and not node.keywords:
            return _literal_path(node.args[0])
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _literal_path(node.left)
        right = _literal_path(node.right)
        if left is not None and right is not None:
            return logical_join(left, right)
    return None


def _call_name(func: ast.AST) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name):
            return f"{func.value.id}.{func.attr}"
        return func.attr
    return ""


def _path_is_safe(target: str, allowed_prefixes: tuple[str, ...]) -> bool:
    if not target or "\x00" in target:
        return False
    if target.startswith("~"):
        return False
    normalized = normalize_separators(target)
    if is_absolute_path(target):
        return any(
            is_absolute_path(prefix) and path_within(prefix, normalized)
            for prefix in allowed_prefixes
        )
    logical = logical_normpath(normalized)
    return logical != ".." and not logical.startswith("../")


def _constant_mode(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _scan_script(code: str, allowed_prefixes: tuple[str, ...]) -> tuple[bool, str]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(code)
    except SyntaxError:
        return False, "syntax_error"
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and (
            node.id == "__builtins__" or node.id.startswith("__")
        ):
            return False, "dunder_access"
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False, "dunder_access"
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            return False, "private_attribute"
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in _ALLOWED_IMPORTS:
                    return False, "disallowed_import"
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if root not in _ALLOWED_IMPORTS:
                return False, "disallowed_import"
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in _DANGEROUS_BUILTINS:
                return False, "dangerous_builtin"
            if name in {"open"}:
                target = _literal_path(node.args[0]) if node.args else None
                mode_node: ast.AST | None = node.args[1] if len(node.args) > 1 else None
                for keyword in node.keywords:
                    if keyword.arg == "mode":
                        mode_node = keyword.value
                mode = _constant_mode(mode_node)
                if target is None:
                    return False, "dynamic_path"
                if any(flag in mode for flag in ("w", "a", "x", "+")):
                    if not _path_is_safe(target, allowed_prefixes):
                        return False, "unsafe_write"
                elif not _path_is_safe(target, allowed_prefixes):
                    return False, "unsafe_read"
            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr in _REJECTED_PATH_METHODS:
                    return False, "destructive_path_call"
                if attr == "open":
                    target = _literal_path(node.func.value)
                    mode_node = node.args[0] if node.args else None
                    for keyword in node.keywords:
                        if keyword.arg == "mode":
                            mode_node = keyword.value
                    mode = _constant_mode(mode_node)
                    if target is None:
                        return False, "dynamic_path"
                    if any(flag in mode for flag in ("w", "a", "x", "+")):
                        if not _path_is_safe(target, allowed_prefixes):
                            return False, "unsafe_write"
                    elif not _path_is_safe(target, allowed_prefixes):
                        return False, "unsafe_read"
                if attr in _WRITE_METHODS or attr in _READ_METHODS:
                    target = _literal_path(node.func.value)
                    if target is None:
                        return False, "dynamic_path"
                    if attr in _WRITE_METHODS:
                        if not _path_is_safe(target, allowed_prefixes):
                            return False, "unsafe_write"
                    elif not _path_is_safe(target, allowed_prefixes):
                        return False, "unsafe_read"
    return True, "ok"


def _allowed_prefixes(options: Mapping[str, JsonValue]) -> tuple[str, ...]:
    raw = options.get("allowed_write_prefixes")
    if not isinstance(raw, list):
        return ()
    prefixes: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            prefixes.append(item.strip())
    return tuple(prefixes)


def extract(
    action: ActionInput, options: Mapping[str, JsonValue]
) -> Mapping[str, JsonValue]:
    if action.tool != "Bash":
        return {
            "has_heredoc": False,
            "parsed": False,
            "safe": False,
            "reason": "not_bash",
        }
    details = [
        (body, quoted)
        for command, body, quoted in collect_heredoc_details(action.text)
        if _is_plain_python_heredoc_command(command)
    ]
    if not details:
        return {
            "has_heredoc": False,
            "parsed": False,
            "safe": False,
            "reason": "no_heredoc",
        }
    if len(details) > 1:
        return {
            "has_heredoc": True,
            "parsed": False,
            "safe": False,
            "reason": "multiple_heredocs",
        }
    body, quoted = details[0]
    if not quoted:
        return {
            "has_heredoc": True,
            "parsed": False,
            "safe": False,
            "reason": "unquoted_heredoc_delimiter",
        }
    safe, reason = _scan_script(body, _allowed_prefixes(options))
    return {
        "has_heredoc": True,
        "parsed": reason != "syntax_error",
        "safe": safe,
        "reason": reason,
    }
