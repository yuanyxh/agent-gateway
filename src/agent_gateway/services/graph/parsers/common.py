"""Shared tree-sitter helpers for graph parsers."""

from __future__ import annotations

from tree_sitter import Node

from agent_gateway.services.graph.model import FileAnalysis, SymbolDef


def text(source: bytes, node: Node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def compact(raw: str) -> str:
    return " ".join(raw.split())


def position(node: Node) -> tuple[int, int]:
    return node.start_point[0] + 1, node.end_point[0] + 1


def named(node: Node, kind: str) -> Node | None:
    for child in node.named_children:
        if child.type == kind:
            return child
    return None


def same_node(left: Node | None, right: Node | None) -> bool:
    if left is None or right is None:
        return False
    return (
        left.start_byte == right.start_byte
        and left.end_byte == right.end_byte
        and left.type == right.type
    )


def header(source: bytes, node: Node, end_byte: int | None) -> str:
    end = end_byte if end_byte is not None else node.end_byte
    return compact(source[node.start_byte : end].decode("utf-8", "replace"))


def add_symbol(
    analysis: FileAnalysis,
    name: str,
    kind: str,
    signature: str | None,
    node: Node,
) -> SymbolDef:
    start, end = position(node)
    symbol = SymbolDef(
        path=analysis.path,
        name=name,
        kind=kind,
        signature=signature,
        start_line=start,
        end_line=end,
    )
    analysis.symbols.append(symbol)
    return symbol
