"""Minimal tree-sitter-bash helpers shared by facts and providers."""

from __future__ import annotations

import re
from functools import lru_cache

import tree_sitter
import tree_sitter_bash

from agent_gateway.core.platform import split_command


_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
_SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})


@lru_cache(maxsize=1)
def _parser() -> tree_sitter.Parser:
    parser = tree_sitter.Parser()
    parser.language = tree_sitter.Language(tree_sitter_bash.language())
    return parser


def parse_shell(expression: str) -> tree_sitter.Node:
    """Parse a bash expression into a syntax tree root node."""
    return _parser().parse(expression.encode()).root_node


def collect_env_assignments(expression: str) -> tuple[str, ...]:
    """Return variable names assigned ahead of commands, including wrappers."""
    names: list[str] = []
    _walk_assignments(parse_shell(expression), names, 0)
    return tuple(dict.fromkeys(names))


def _node_text(node: tree_sitter.Node) -> str:
    return node.text.decode("utf-8", "replace") if node.text else ""


def _unquote_word(raw: str) -> str:
    try:
        parts = split_command(raw)
    except ValueError:
        parts = []
    if len(parts) == 1:
        return parts[0]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        return raw[1:-1]
    return raw


def _collect_wrapper_assignments(
    node: tree_sitter.Node, names: list[str], depth: int
) -> None:
    if depth > 8:
        names.append("DEEP_SHELL_WRAPPER")
        return
    children = list(node.children)
    name_node = next(
        (child for child in children if child.type == "command_name"), None
    )
    if name_node is None:
        return
    base = _node_text(name_node).strip().strip("'\"").rsplit("/", 1)[-1]
    args = [child for child in children[children.index(name_node) + 1 :]]
    if base == "env":
        for child in args:
            text = _node_text(child).strip()
            if child.type in {"word", "raw_string"}:
                match = _ASSIGNMENT_RE.match(text)
                if match:
                    names.append(match.group(1))
        return
    if base not in _SHELL_WRAPPERS:
        return
    for index, child in enumerate(args[:-1]):
        text = _node_text(child).strip()
        is_c = text == "-c" or (
            text.startswith("-")
            and not text.startswith("--")
            and "c" in text[1:]
            and text[1:].isalpha()
        )
        if not is_c:
            continue
        script = _unquote_word(_node_text(args[index + 1]))
        try:
            nested = parse_shell(script)
        except Exception:
            names.append("UNPARSED_SHELL_SCRIPT")
            return
        _walk_assignments(nested, names, depth + 1)
        return


def _walk_assignments(node: tree_sitter.Node, names: list[str], depth: int) -> None:
    if node.type == "heredoc_body":
        return
    if node.type == "variable_assignment":
        for child in node.children:
            if child.type == "variable_name":
                name = _node_text(child)
                if name:
                    names.append(name)
                return
    if node.type == "command":
        _collect_wrapper_assignments(node, names, depth)
    for child in node.children:
        _walk_assignments(child, names, depth)


def collect_heredoc_details(
    expression: str,
) -> tuple[tuple[str, str, bool], ...]:
    """Return ``(command_text, body, quoted)`` for each heredoc redirect."""
    found: list[tuple[str, str, bool]] = []
    _walk_heredocs(parse_shell(expression), found)
    return tuple(found)


def collect_heredoc_bodies(expression: str) -> tuple[tuple[str, str], ...]:
    """Return ``(command_text, body)`` pairs for heredocs attached to commands."""
    return tuple(
        (command, body) for command, body, _ in collect_heredoc_details(expression)
    )


def _command_text(command_node: tree_sitter.Node) -> str:
    return _node_text(command_node).strip()


def _heredoc_body(node: tree_sitter.Node) -> str:
    for child in node.children:
        if child.type == "heredoc_body":
            return _node_text(child)
    return ""


def _heredoc_quoted(node: tree_sitter.Node) -> bool:
    for child in node.children:
        if child.type == "heredoc_start":
            text = _node_text(child)
            return any(mark in text for mark in ("'", '"', "\\"))
    return False


def _walk_heredocs(node: tree_sitter.Node, found: list[tuple[str, str, bool]]) -> None:
    if node.type == "heredoc_redirect":
        body = _heredoc_body(node)
        parent = node.parent
        command = ""
        if parent is not None:
            for child in parent.children:
                if child.type == "command":
                    command = _command_text(child)
                    break
        found.append((command, body, _heredoc_quoted(node)))
        return
    if node.type == "heredoc_body":
        return
    for child in node.children:
        _walk_heredocs(child, found)
